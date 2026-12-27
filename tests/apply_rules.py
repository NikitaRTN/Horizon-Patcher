"""Deterministic overlay copy and semantic rule applier for Horizon-Patcher.

Usage:
  python tests/apply_rules.py <upstream_dir> <overlay_dir>

All overlay files are validated as pure-LF UTF-8 and all rules are validated in
memory before any target file is written. Fails closed with a diagnostic naming
the file and rule id if any anchor is missing, ambiguous, or unbalanced.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class RuleError(ValueError):
    """Raised when an overlay file or semantic rule fails validation."""


@dataclass(frozen=True)
class Rule:
    id: str
    file: str
    kind: str
    apply_fn: Callable[[str], str]
    revert_fn: Callable[[str], str] | None = None
    # Metadata for restoring removed blocks from clean HEAD text during export.
    remove_anchor: str | None = None
    remove_open: str = '{'
    remove_close: str = '}'
    remove_consume_after: str = ''
    remove_include_leading_attr: bool = False


def _ensure_count(file: str, rule_id: str, found: int, expected: int, detail: str) -> None:
    if found != expected:
        raise RuleError(
            f'{file} [{rule_id}]: expected {expected} match(es) for {detail}, found {found}'
        )


def _replace_exact(text: str, file: str, rule_id: str, old: str, new: str, count: int = 1) -> str:
    found = text.count(old)
    _ensure_count(file, rule_id, found, count, f'exact anchor {old[:80]!r}')
    return text.replace(old, new)


def _insert_after(text: str, file: str, rule_id: str, anchor: str, addition: str, count: int = 1) -> str:
    return _replace_exact(text, file, rule_id, anchor, anchor + addition, count=count)


def _insert_before(text: str, file: str, rule_id: str, anchor: str, addition: str, count: int = 1) -> str:
    return _replace_exact(text, file, rule_id, anchor, addition + anchor, count=count)


def _replace_regex(
    text: str,
    file: str,
    rule_id: str,
    pattern: str,
    replacement: str,
    count: int = 1,
    flags: int = 0,
) -> str:
    compiled = re.compile(pattern, flags)
    new_text, found = compiled.subn(replacement, text)
    _ensure_count(file, rule_id, found, count, f'regex {pattern[:80]!r}')
    return new_text


def _skip_rust_string_or_comment(text: str, i: int, n: int) -> int | None:
    """If a Rust string/char literal or comment starts at i, return index after it."""
    ch = text[i]
    # Line comment: //...\n
    if ch == '/' and i + 1 < n and text[i + 1] == '/':
        end = text.find('\n', i + 2)
        return n if end == -1 else end + 1
    # Nested block comment: /* ... */
    if ch == '/' and i + 1 < n and text[i + 1] == '*':
        depth = 1
        j = i + 2
        while j < n and depth > 0:
            if text[j] == '/' and j + 1 < n and text[j + 1] == '*':
                depth += 1
                j += 2
            elif text[j] == '*' and j + 1 < n and text[j + 1] == '/':
                depth -= 1
                j += 2
            else:
                j += 1
        if depth != 0:
            raise RuleError(f'unterminated block comment at offset {i}')
        return j
    # Raw string literal: r"...", r#"..."#, br#"..."#
    if ch == 'r' or (ch == 'b' and i + 1 < n and text[i + 1] == 'r'):
        prev_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == '_')
        if prev_ok:
            j = i + (2 if ch == 'b' else 1)
            hashes = 0
            while j < n and text[j] == '#':
                hashes += 1
                j += 1
            if j < n and text[j] == '"':
                closing = '"' + ('#' * hashes)
                end = text.find(closing, j + 1)
                if end == -1:
                    raise RuleError(f'unterminated raw string literal at offset {i}')
                return end + len(closing)
    # Normal or byte string literal: "..." or b"..."
    if ch == '"':
        j = i + 1
        while j < n:
            if text[j] == '\\':
                j += 2
                continue
            if text[j] == '"':
                return j + 1
            j += 1
        raise RuleError(f'unterminated string literal at offset {i}')
    # Char literal (distinguish from Rust lifetime 'a): 'x' or '\n' or '\''
    if ch == "'":
        if i + 2 < n and text[i + 1] == '\\':
            end = text.find("'", i + 2)
            if end != -1 and end - i <= 10:
                return end + 1
        elif i + 2 < n and text[i + 2] == "'" and text[i + 1] != '\n':
            return i + 3
    return None


def find_balanced_block_span(
    text: str,
    file: str,
    rule_id: str,
    start_anchor: str,
    open_char: str = '{',
    close_char: str = '}',
    count: int = 1,
    include_leading_attr: bool = False,
    consume_after: str = '',
) -> list[tuple[int, int]]:
    """Return (start, end) spans for every balanced block matching start_anchor."""
    positions: list[int] = []
    pos = 0
    while True:
        idx = text.find(start_anchor, pos)
        if idx == -1:
            break
        positions.append(idx)
        pos = idx + len(start_anchor)
    _ensure_count(file, rule_id, len(positions), count, f'block anchor {start_anchor[:80]!r}')

    n = len(text)
    spans: list[tuple[int, int]] = []
    for idx in positions:
        # Count net unclosed delimiters already present inside start_anchor (e.g. `a(b(\n  x,`).
        depth = 0
        scan = idx
        anchor_end = idx + len(start_anchor)
        while scan < anchor_end:
            skipped = _skip_rust_string_or_comment(text, scan, anchor_end)
            if skipped is not None:
                scan = skipped
                continue
            if text[scan] == open_char:
                depth += 1
            elif text[scan] == close_char:
                depth -= 1
            scan += 1
        k = anchor_end
        if depth <= 0:
            # No opener inside start_anchor yet; advance to the first opener.
            depth = 0
            while k < n:
                skipped = _skip_rust_string_or_comment(text, k, n)
                if skipped is not None:
                    k = skipped
                    continue
                if text[k] == open_char:
                    depth = 1
                    k += 1
                    break
                k += 1
            if depth != 1:
                raise RuleError(
                    f'{file} [{rule_id}]: could not find opening {open_char!r} for {start_anchor[:80]!r}'
                )
        while k < n and depth > 0:
            skipped = _skip_rust_string_or_comment(text, k, n)
            if skipped is not None:
                k = skipped
                continue
            if text[k] == open_char:
                depth += 1
            elif text[k] == close_char:
                depth -= 1
            k += 1
        if depth != 0:
            raise RuleError(
                f'{file} [{rule_id}]: unbalanced {open_char}{close_char} block for {start_anchor[:80]!r}'
            )
        start = idx
        if include_leading_attr:
            while start > 0:
                # Find the start of the line immediately above `start`.
                cur_line_start = text.rfind('\n', 0, start) + 1
                if cur_line_start == 0:
                    break
                prev_line_start = text.rfind('\n', 0, cur_line_start - 1) + 1
                prev_line = text[prev_line_start:cur_line_start - 1].strip()
                if prev_line.startswith('#[') or prev_line.startswith('///') or prev_line.startswith('//'):
                    start = prev_line_start
                else:
                    break
        # Expand start back to beginning of its line if only whitespace precedes it.
        line_start = text.rfind('\n', 0, start) + 1
        if text[line_start:start].strip() == '':
            start = line_start
        end = k
        if consume_after:
            m = re.match(consume_after, text[end:])
            if not m:
                raise RuleError(
                    f'{file} [{rule_id}]: expected trailing pattern {consume_after!r} after block close'
                )
            end += m.end()
        elif end < n and text[end] == '\n':
            end += 1
        spans.append((start, end))
    return spans


def remove_balanced_block(
    text: str,
    file: str,
    rule_id: str,
    start_anchor: str,
    open_char: str = '{',
    close_char: str = '}',
    count: int = 1,
    include_leading_attr: bool = False,
    consume_after: str = '',
) -> str:
    spans = find_balanced_block_span(
        text,
        file,
        rule_id,
        start_anchor,
        open_char=open_char,
        close_char=close_char,
        count=count,
        include_leading_attr=include_leading_attr,
        consume_after=consume_after,
    )
    out = text
    for start, end in reversed(spans):
        # Collapse one extra blank line left behind after removal if present.
        if start > 0 and out[start - 1] == '\n' and end < len(out) and out[end] == '\n':
            end += 1
        out = out[:start] + out[end:]
    return out


# Public primitive builders for Rules and unit tests.
def replace_exact(rule_id: str, file: str, old: str, new: str, *, count: int = 1, reversible: bool = False) -> Rule:
    return Rule(
        id=rule_id,
        file=file,
        kind='replace_exact',
        apply_fn=lambda t: _replace_exact(t, file, rule_id, old, new, count=count),
        revert_fn=(lambda t: _replace_exact(t, file, f'{rule_id}:revert', new, old, count=count))
        if reversible
        else None,
    )


def insert_after(rule_id: str, file: str, anchor: str, addition: str, *, count: int = 1, reversible: bool = False) -> Rule:
    return Rule(
        id=rule_id,
        file=file,
        kind='insert_after',
        apply_fn=lambda t: _insert_after(t, file, rule_id, anchor, addition, count=count),
        revert_fn=(lambda t: _replace_exact(t, file, f'{rule_id}:revert', anchor + addition, anchor, count=count))
        if reversible
        else None,
    )


def insert_before(rule_id: str, file: str, anchor: str, addition: str, *, count: int = 1, reversible: bool = False) -> Rule:
    return Rule(
        id=rule_id,
        file=file,
        kind='insert_before',
        apply_fn=lambda t: _insert_before(t, file, rule_id, anchor, addition, count=count),
        revert_fn=(lambda t: _replace_exact(t, file, f'{rule_id}:revert', addition + anchor, anchor, count=count))
        if reversible
        else None,
    )


def replace_regex(
    rule_id: str,
    file: str,
    pattern: str,
    replacement: str,
    *,
    count: int = 1,
    flags: int = 0,
) -> Rule:
    return Rule(
        id=rule_id,
        file=file,
        kind='replace_regex',
        apply_fn=lambda t: _replace_regex(t, file, rule_id, pattern, replacement, count=count, flags=flags),
    )


def block_removal(
    rule_id: str,
    file: str,
    start_anchor: str,
    *,
    open_char: str = '{',
    close_char: str = '}',
    count: int = 1,
    include_leading_attr: bool = False,
    consume_after: str = '',
) -> Rule:
    return Rule(
        id=rule_id,
        file=file,
        kind='remove_balanced_block',
        apply_fn=lambda t: remove_balanced_block(
            t,
            file,
            rule_id,
            start_anchor,
            open_char=open_char,
            close_char=close_char,
            count=count,
            include_leading_attr=include_leading_attr,
            consume_after=consume_after,
        ),
        remove_anchor=start_anchor,
        remove_open=open_char,
        remove_close=close_char,
        remove_consume_after=consume_after,
        remove_include_leading_attr=include_leading_attr,
    )


def _check_pure_lf_utf8(path: Path, data: bytes) -> str:
    if b'\r' in data:
        raise RuleError(f'{path}: contains CR bytes; expected pure LF')
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise RuleError(f'{path}: invalid UTF-8: {exc}') from exc
    bad = [i for i, ch in enumerate(text) if (ord(ch) < 32 and ch not in '\n\t') or ord(ch) == 0xFFFD]
    if bad:
        raise RuleError(f'{path}: contains control chars or U+FFFD at {bad[:10]}')
    return text


# ---------------------------------------------------------------------------
# Rules: 29 rule-only files + 2 hybrid files (account.rs, account/tests.rs)
# ---------------------------------------------------------------------------

HYBRID_RULES: tuple[Rule, ...] = (
    # account.rs constants + privacy_tests module wiring (immune to doc-comment edits above SERVICE)
    replace_exact(
        'account.service',
        'launcher/src/account.rs',
        'pub const SERVICE: &str = "dev.playhorizon.launcher";',
        'pub const SERVICE: &str = "dev.playhorizon.launcher.privacy-patcher";',
        reversible=True,
    ),
    replace_exact(
        'account.not_configured',
        'launcher/src/account.rs',
        'pub const NOT_CONFIGURED: &str = "This build of the launcher has no Microsoft sign-in (HORIZON_MSA_CLIENT_ID), so it can\'t start the game.";',
        'pub const NOT_CONFIGURED: &str = "Microsoft sign-in is not configured in this build (HORIZON_MSA_CLIENT_ID). Offline play can use your existing Minecraft files.";',
        reversible=True,
    ),
    insert_after(
        'account.privacy_tests_mod',
        'launcher/src/account.rs',
        '#[cfg(test)]\nmod tests;\n',
        '\n#[cfg(test)]\n#[path = "account/privacy_tests.rs"]\nmod privacy_tests;\n',
        reversible=True,
    ),
    # account/tests.rs: remove the 3 upstream tests replaced by account/privacy_tests.rs
    block_removal(
        'account_tests.drop_plays_only_as_owner',
        'launcher/src/account/tests.rs',
        'fn the_game_plays_only_as_an_account_that_owns_it() {',
        include_leading_attr=True,
    ),
    block_removal(
        'account_tests.drop_old_offline_cleanup',
        'launcher/src/account/tests.rs',
        'fn files_from_launchers_with_offline_names_load_and_lose_them_on_save() {',
        include_leading_attr=True,
    ),
    block_removal(
        'account_tests.drop_play_as_picks_signed_in',
        'launcher/src/account/tests.rs',
        'fn play_as_picks_a_signed_in_account() {',
        include_leading_attr=True,
    ),
)

RULE_ONLY_RULES: tuple[Rule, ...] = (
    # backend/settings.rs
    insert_after(
        'backend_settings.dev_offline',
        'launcher/src/backend/settings.rs',
        '    /// A hosted server\'s port is opened on the router by itself while it runs (`router_port`).\n'
        '    #[serde(default, skip_serializing_if = "std::ops::Not::not")]\n'
        '    pub router_port: bool,\n',
        '    /// Developer options (hidden: seven clicks on the sidebar\'s launcher version reveal them):\n'
        '    /// offline names play without an account that owns the game, in the window only\n'
        '    /// (`account::Accounts::play_as_with`, `account::launch_for_game`). Never a download: the game still\n'
        '    /// comes from the player\'s own install. Off by default, and absent from the file while off.\n'
        '    #[serde(default, skip_serializing_if = "std::ops::Not::not")]\n'
        '    pub dev_offline: bool,\n',
    ),
    # backend/developer_play.rs
    replace_exact(
        'backend_dev_play.client_as_sig',
        'launcher/src/backend/developer_play.rs',
        'pub fn client_as(tag: &str, who: Option<&str>) -> Result<Command, String> {',
        'pub fn client_as(tag: &str, who: Option<&account::Player>) -> Result<Command, String> {',
    ),
    replace_exact(
        'backend_dev_play.client_as_recheck_sig',
        'launcher/src/backend/developer_play.rs',
        'pub fn client_as_with_recheck(\n    tag: &str,\n    who: Option<&str>,',
        'pub fn client_as_with_recheck(\n    tag: &str,\n    who: Option<&account::Player>,',
    ),
    replace_exact(
        'backend_dev_play.client_leaving_unsaved_sig',
        'launcher/src/backend/developer_play.rs',
        'pub fn client_leaving_unsaved(\n    tag: &str,\n    who: Option<&str>,',
        'pub fn client_leaving_unsaved(\n    tag: &str,\n    who: Option<&account::Player>,',
    ),
    replace_exact(
        'backend_dev_play.client_with_refusal_sig',
        'launcher/src/backend/developer_play.rs',
        'pub fn client_with_refusal(\n    tag: &str,\n    who: Option<&str>,',
        'pub fn client_with_refusal(\n    tag: &str,\n    who: Option<&account::Player>,',
    ),
    replace_exact(
        'backend_dev_play.session_for_game',
        'launcher/src/backend/developer_play.rs',
        'None => account::session_for_game(&game_home()).map_err(|refused| {',
        'None => account::session_for_game(&game_home(), true).map_err(|refused| {',
    ),
    # blocks_chrome.rs
    replace_exact(
        'blocks_chrome.version_click',
        'launcher/src/blocks_chrome.rs',
        '                .child(trf("Launcher {version}", &[("version", backend::VERSION)])),\n',
        '                .child(trf("Launcher {version}", &[("version", backend::VERSION)]))\n'
        '                .on_click(cx.listener(|this, _: &ClickEvent, _, cx| {\n'
        '                    this.version_clicked();\n'
        '                    cx.notify();\n'
        '                })),\n',
    ),
    # blocks_play.rs
    replace_exact(
        'blocks_play.first_owner_shown',
        'launcher/src/blocks_play.rs',
        '        let first = (!prepared && !self.preparing)\n            .then_some(self.owner)\n            .flatten();',
        '        let first = (!prepared && !self.preparing)\n            .then_some(self.owner_shown())\n            .flatten();',
    ),
    replace_exact(
        'blocks_play.row_owner_shown',
        'launcher/src/blocks_play.rs',
        '        if !t.glass {\n            if self.owner == Some(false) {',
        '        if !t.glass {\n            if self.owner_shown() == Some(false) {',
    ),
    # blocks_settings.rs
    insert_after(
        'blocks_settings.offline_rows_bind',
        'launcher/src/blocks_settings.rs',
        '        let (accounts, n) = self.account_rows(cx);\n',
        '        let (offline, n) = self.offline_rows(n, cx);\n',
    ),
    insert_after(
        'blocks_settings.offline_rows_render',
        'launcher/src/blocks_settings.rs',
        '                    .child(accounts)\n',
        '                    .child(offline)\n',
    ),
    insert_after(
        'blocks_settings.dev_options_section',
        'launcher/src/blocks_settings.rs',
        '            .children(self.agents_section(cx))\n',
        '            .children(self.dev_options_section(cx))\n',
    ),
    replace_exact(
        'blocks_settings.play_as_player',
        'launcher/src/blocks_settings.rs',
        'this.play_as(&uuid);',
        'this.play_as(account::Player::Microsoft(uuid.clone()));',
    ),
    # collection.rs
    replace_exact(
        'collection.top_border',
        'launcher/src/collection.rs',
        '                div()\n                    .flex()\n                    .flex_col()\n                    .children(rows),',
        '                div()\n                    .flex()\n                    .flex_col()\n                    .border_t_1()\n                    .border_color(t.rule)\n                    .children(rows),',
    ),
    block_removal(
        'collection.drop_ping_row',
        'launcher/src/collection.rs',
        'list = list.child(index_row(\n            telemetry::SWITCHES.len() + 1,',
        open_char='(',
        close_char=')',
        consume_after=r';\n',
    ),
    # developer_offline.rs
    replace_exact(
        'developer_offline.not_prepared_msg',
        'launcher/src/developer_offline.rs',
        'error.contains(crate::i18n::tr(crate::backend::SIGN_IN_HINT)),',
        'error.contains("is not prepared yet"),',
    ),
    # developer_play.rs
    insert_after(
        'developer_play.plan_field',
        'launcher/src/developer_play.rs',
        '    pub(crate) quick_play: Option<(&\'static str, String)>,\n',
        '    pub(crate) offline_without_owner: bool,\n',
    ),
    insert_after(
        'developer_play.destructure_field',
        'launcher/src/developer_play.rs',
        '        quick_play,\n',
        '        offline_without_owner,\n',
    ),
    replace_exact(
        'developer_play.owner_and_offline_env',
        'launcher/src/developer_play.rs',
        '        found.owner = Some(true);\n'
        '        found.recheck = recheck;\n'
        '        if let Some(file) = file {\n'
        '            cmd.arg("--session-file").arg(file);\n'
        '        }\n'
        '        cmd.envs(env);\n',
        '        // Past the gate by the developer option alone is no owner.\n'
        '        if !offline_without_owner {\n'
        '            found.owner = Some(true);\n'
        '        }\n'
        '        found.recheck = recheck;\n'
        '        if let Some(file) = file {\n'
        '            cmd.arg("--session-file").arg(file);\n'
        '        }\n'
        '        cmd.envs(env);\n'
        '        let accounts = account::Accounts::load();\n'
        '        // An offline name the player picked (the quick switch).\n'
        '        if let Some(name) = accounts.name_arg() {\n'
        '            cmd.arg("--name").arg(name);\n'
        '        }\n'
        '        cmd.envs(accounts.look_env());\n',
    ),
    insert_after(
        'developer_play.test_plan_field',
        'launcher/src/developer_play.rs',
        '            quick_play: None,\n',
        '            offline_without_owner: false,\n',
    ),
    # game_log.rs
    replace_exact(
        'game_log.redact_offline_names',
        'launcher/src/game_log.rs',
        '/// The names to take out of a log: the account names, the offline player name kept in each game\n'
        '/// folder (`horizon-player.txt`), and the computer\'s user name.\n'
        'pub fn names(homes: &[&Path]) -> Vec<String> {\n'
        '    let accounts = crate::account::Accounts::load();\n'
        '    let mut names: Vec<String> = accounts.accounts.into_iter().map(|a| a.name).collect();\n',
        '/// The names to take out of a log: the account names and offline names, the offline player\n'
        '/// name kept in each game folder (`horizon-player.txt`), and the computer\'s user name.\n'
        'pub fn names(homes: &[&Path]) -> Vec<String> {\n'
        '    let accounts = crate::account::Accounts::load();\n'
        '    let mut names: Vec<String> = accounts.accounts.into_iter().map(|a| a.name).collect();\n'
        '    names.extend(accounts.offline);\n',
    ),
    # glass_home.rs
    replace_exact(
        'glass_home.owner_shown',
        'launcher/src/glass_home.rs',
        '                None if self.owner == Some(false)\n'
        '                    && !horizon_launcher::developer_offline::selected() =>',
        '                None if self.owner_shown() == Some(false)\n'
        '                    && !horizon_launcher::developer_offline::selected() =>',
    ),
    replace_exact(
        'glass_home.dev_offline_owner',
        'launcher/src/glass_home.rs',
        'let owner = if horizon_launcher::developer_offline::selected() {',
        'let owner = if self.settings.dev_offline || horizon_launcher::developer_offline::selected() {',
    ),
    # glass_home_lists.rs
    replace_exact(
        'glass_home_lists.owner_shown',
        'launcher/src/glass_home_lists.rs',
        'self.owner == Some(false) && !horizon_launcher::developer_offline::selected();',
        'self.owner_shown() == Some(false) && !horizon_launcher::developer_offline::selected();',
    ),
    # glass_servers.rs (partner removal)
    replace_exact(
        'glass_servers.drop_sculk_call',
        'launcher/src/glass_servers.rs',
        '        // Sculk\'s banner right under the server, where it is seen without scrolling past the\n'
        '        // server\'s tabs (as before the glass look, under the page\'s actions).\n'
        '        page = page.children(self.glass_sculk(cx));\n',
        '',
    ),
    block_removal(
        'glass_servers.drop_sculk_fn',
        'launcher/src/glass_servers.rs',
        'fn glass_sculk(&mut self, cx: &mut Context<Self>) -> Option<Div> {',
        include_leading_attr=True,
    ),
    # glass_settings.rs
    insert_after(
        'glass_settings.dev_options_section',
        'launcher/src/glass_settings.rs',
        '            .children(self.agents_section(cx));\n',
        '',
    ),
    insert_after(
        'glass_settings.dev_options_section_add',
        'launcher/src/glass_settings.rs',
        '            .child(self.no_ai_row(n, cx))\n',
        '',
    ),
    # Replace the semicolon on agents_section with dev_options_section cleanly:
    replace_exact(
        'glass_settings.dev_options_chain',
        'launcher/src/glass_settings.rs',
        '        let ai = section(8)\n            .child(self.no_ai_row(n, cx))\n            .children(self.agents_section(cx));\n',
        '        let ai = section(8)\n            .child(self.no_ai_row(n, cx))\n            .children(self.agents_section(cx))\n            .children(self.dev_options_section(cx));\n',
    ),
    # home.rs
    block_removal(
        'home.drop_ping_notice',
        'launcher/src/home.rs',
        'if !self.settings.ping_notice_seen && !self.collection.consent.needs_asking() {',
        include_leading_attr=True,
    ),
    replace_exact(
        'home.dev_offline_play_press',
        'launcher/src/home.rs',
        '        match play_press(\n            ready,\n            if horizon_launcher::developer_offline::selected() {',
        '        match play_press(\n            ready,\n            if self.settings.dev_offline || horizon_launcher::developer_offline::selected() {',
    ),
    # instances.rs
    insert_before(
        'instances.new_player_name',
        'launcher/src/instances.rs',
        '#[path = "instances/switch.rs"]\nmod switch;',
        '/// A fresh made-up name everywhere the game keeps one: `horizon-player.txt` is per game\n'
        '/// folder (`PLAYER_FILES`), so the same new name goes to the default home and every\n'
        '/// instance\'s — the player stays one player in its worlds. The file\'s `name:` line and the\n'
        '/// `Player` + five digits scheme are horizon-client\'s (`offline_name.rs`).\n'
        'pub fn new_player_name() -> Result<String, String> {\n'
        '    new_player_name_in(&backend::game_home(), &backend::data_dir())\n'
        '}\n'
        '\n'
        'pub fn new_player_name_in(game_home: &Path, data: &Path) -> Result<String, String> {\n'
        '    let nanos = std::time::SystemTime::now()\n'
        '        .duration_since(std::time::UNIX_EPOCH)\n'
        '        .map_or(0, |d| d.as_nanos() as u64);\n'
        '    let name = format!(\n'
        '        "Player{:05}",\n'
        '        (nanos ^ u64::from(std::process::id()).rotate_left(32)) % 100_000\n'
        '    );\n'
        '    for instance in list_in(game_home, data) {\n'
        '        if instance.home.is_dir() {\n'
        '            fs::write(\n'
        '                instance.home.join("horizon-player.txt"),\n'
        '                format!("name:{name}\\n"),\n'
        '            )\n'
        '            .map_err(|e| format!("{}: {e}", instance.home.display()))?;\n'
        '        }\n'
        '    }\n'
        '    Ok(name)\n'
        '}\n'
        '\n',
    ),
    # java_launch.rs
    replace_exact(
        'java_launch.legacy_user_type',
        'launcher/src/java_launch.rs',
        '("user_type", "msa".into()),',
        '("user_type", if p.token == "0" { "legacy" } else { "msa" }.into()),',
    ),
    # launcher_play.rs
    replace_exact(
        'launcher_play.plan_offline_without_owner',
        'launcher/src/launcher_play.rs',
        '        let plan = developer_play::Plan {\n'
        '            tag: tag.clone(),\n'
        '            instance_id,\n'
        '            pack: self.starting_pack.clone(),\n'
        '            joining: self.joining.clone(),\n'
        '            quick_play: self.quick_play.clone(),\n'
        '        };',
        '        let offline_without_owner = self.settings.dev_offline;\n'
        '        let plan = developer_play::Plan {\n'
        '            tag: tag.clone(),\n'
        '            instance_id,\n'
        '            pack: self.starting_pack.clone(),\n'
        '            joining: self.joining.clone(),\n'
        '            quick_play: self.quick_play.clone(),\n'
        '            offline_without_owner,\n'
        '        };',
    ),
    replace_exact(
        'launcher_play.session_for_game',
        'launcher/src/launcher_play.rs',
        'let result = account::session_for_game(&backend::game_home()).map(Some);',
        'let result = account::session_for_game(&backend::game_home(), offline_without_owner).map(Some);',
    ),
    replace_exact(
        'launcher_play.load_profile_heads',
        'launcher/src/launcher_play.rs',
        '        self.profile_heads\n            .request(&self.accounts.accounts, resources, &self.tx);',
        '        // Offline names wear their own skin\'s face, or the default skin of their offline UUID.\n'
        '        let offline: Vec<String> = self\n'
        '            .players()\n'
        '            .into_iter()\n'
        '            .filter(|(who, _, _, _)| !matches!(who, account::Player::Microsoft(_)))\n'
        '            .map(|(_, name, _, _)| name)\n'
        '            .collect();\n'
        '        self.profile_heads\n'
        '            .request(&self.accounts.accounts, &offline, resources, &self.tx);',
    ),
    # launcher_setup.rs
    block_removal(
        'launcher_setup.drop_partner_timer',
        'launcher/src/launcher_setup.rs',
        '// Counts the time a partner banner is on screen, until it may be hidden.\n        cx.spawn(',
        open_char='(',
        close_char=')',
        consume_after=r'\n\s*\.detach\(\);\n',
    ),
    insert_after(
        'launcher_setup.enable_dev_offline',
        'launcher/src/launcher_setup.rs',
        '        let mut settings = Settings::load();\n',
        '        // This build permits offline play from the player\'s own local installation.\n'
        '        settings.dev_offline = true;\n',
    ),
    insert_after(
        'launcher_setup.init_skin',
        'launcher/src/launcher_setup.rs',
        '            menu_closed_at: None,\n',
        '            skin: None,\n',
    ),
    insert_after(
        'launcher_setup.init_dev_fields',
        'launcher/src/launcher_setup.rs',
        '            owner_screen_open: false,\n',
        '            dev_clicks: 0,\n            dev_options: false,\n',
    ),
    insert_after(
        'launcher_setup.init_offline_name',
        'launcher/src/launcher_setup.rs',
        '            shortcuts: Default::default(),\n',
        '            offline_name: offline_name(),\n',
    ),
    insert_before(
        'launcher_setup.refresh_offline_name',
        'launcher/src/launcher_setup.rs',
        '        self.accounts = Accounts::load();\n',
        '        self.offline_name = offline_name();\n',
    ),
    # lib.rs
    insert_after(
        'lib.mod_offline_java',
        'launcher/src/lib.rs',
        'pub mod other_launchers;\n',
        'pub mod offline_java;\n',
    ),
    insert_after(
        'lib.mod_skins',
        'launcher/src/lib.rs',
        'pub mod shortcut;\n',
        'pub mod skins;\n',
    ),
    # main.rs
    insert_after(
        'main.mod_dev_options',
        'launcher/src/main.rs',
        'mod datapacks_page;\n',
        'mod dev_options;\n',
    ),
    insert_after(
        'main.mod_skin_page',
        'launcher/src/main.rs',
        'mod shortcut_page;\n',
        'mod skin_page;\n',
    ),
    insert_after(
        'main.field_skin',
        'launcher/src/main.rs',
        '    menu_closed_at: Option<Point<Pixels>>,\n',
        '    /// Settings > Account\'s skin panel for an offline name (`skin_page.rs`).\n'
        '    skin: Option<skin_page::SkinPanel>,\n',
    ),
    insert_after(
        'main.field_dev_options',
        'launcher/src/main.rs',
        '    owner_screen_open: bool,\n',
        '    /// Clicks on the sidebar\'s launcher version, and whether they revealed the developer options\n'
        '    /// (`dev_options`) for this run.\n'
        '    dev_clicks: u8,\n'
        '    dev_options: bool,\n',
    ),
    insert_after(
        'main.field_offline_name',
        'launcher/src/main.rs',
        '    shortcuts: shortcut_page::Shortcuts,\n',
        '    /// The name the game made up for an offline player (`horizon-player.txt`), for the top bar.\n'
        '    offline_name: Option<String>,\n',
    ),
    insert_before(
        'main.fn_offline_name',
        'launcher/src/main.rs',
        'fn closed_by_press(closed_at: Option<Point<Pixels>>, event: &ClickEvent) -> bool {',
        '/// The name the game made up for a player without an account, once it has run.\n'
        'fn offline_name() -> Option<String> {\n'
        '    player_name(&std::fs::read_to_string(backend::game_home().join("horizon-player.txt")).ok()?)\n'
        '}\n'
        '\n'
        '/// The name in `horizon-player.txt`: the game writes `name:Player12345` (horizon-client\'s\n'
        '/// offline_name.rs).\n'
        'fn player_name(text: &str) -> Option<String> {\n'
        '    text.lines()\n'
        '        .find_map(|line| line.trim().strip_prefix("name:"))\n'
        '        .map(str::trim)\n'
        '        .filter(|n| !n.is_empty())\n'
        '        .map(str::to_owned)\n'
        '}\n'
        '\n',
    ),
    insert_before(
        'main.test_offline_name',
        'launcher/src/main.rs',
        '    #[test]\n    fn counts_get_thousands_separators() {',
        '    #[test]\n'
        '    fn the_offline_name_is_read_from_its_key() {\n'
        '        use super::player_name;\n'
        '        assert_eq!(\n'
        '            player_name("name:Player63010\\n").as_deref(),\n'
        '            Some("Player63010")\n'
        '        );\n'
        '        assert_eq!(player_name("name:Steve\\r\\n").as_deref(), Some("Steve"));\n'
        '        assert_eq!(player_name("Player63010\\n"), None);\n'
        '        assert_eq!(player_name(""), None);\n'
        '    }\n'
        '\n',
    ),
    # mcp.rs
    replace_exact(
        'mcp.account_list_desc',
        'launcher/src/mcp.rs',
        'which one the game plays as (none = the first)',
        'which one the game plays as (none = offline)',
    ),
    # other_launchers.rs
    insert_after(
        'other_launchers.in_folder_forks',
        'launcher/src/other_launchers.rs',
        '    let launcher = launcher.unwrap_or(if named(&["multimc", "MultiMC"]) {\n'
        '        "MultiMC"\n',
        '    } else if named(&["ElyPrismLauncher"]) {\n'
        '        "ElyPrism"\n'
        '    } else if named(&["FreesmLauncher"]) {\n'
        '        "Freesm Launcher"\n',
    ),
    replace_exact(
        'other_launchers.scan_forks',
        'launcher/src/other_launchers.rs',
        '"Prism Launcher" | "MultiMC" => found.extend(prism_instances(&dir, launcher)),',
        '"Prism Launcher" | "ElyPrism" | "Freesm Launcher" | "MultiMC" => {\n'
        '                found.extend(prism_instances(&dir, launcher))\n'
        '            }',
    ),
    # owner_page.rs
    replace_exact(
        'owner_page.asking_owner_shown',
        'launcher/src/owner_page.rs',
        '        (!horizon_launcher::developer_offline::selected() || sign_in_preview())\n'
        '            && (self.owner == Some(false) || sign_in_preview())',
        '        (!horizon_launcher::developer_offline::selected() || sign_in_preview())\n'
        '            && (self.owner_shown() == Some(false) || sign_in_preview())',
    ),
    insert_after(
        'owner_page.fn_owner_shown',
        'launcher/src/owner_page.rs',
        '            && !self.asking_consent()\n    }\n',
        '\n'
        '    /// `owner` as the window shows it: the developer option that lets offline names play without\n'
        '    /// an owner (`dev_options`) hides the gate, as if the keychain hadn\'t answered yet.\n'
        '    pub(crate) fn owner_shown(&self) -> Option<bool> {\n'
        '        match self.owner {\n'
        '            Some(false) if self.settings.dev_offline => None,\n'
        '            owner => owner,\n'
        '        }\n'
        '    }\n',
    ),
    replace_exact(
        'owner_page.night_keep_line',
        'launcher/src/owner_page.rs',
        '            .child(line(\n'
        '                "No Minecraft install needed: Horizon downloads it from Mojang for your account.",\n'
        '                n.ink_soft,\n'
        '            ));',
        '            .child(line(\n'
        '                "No Minecraft install needed: Horizon downloads it from Mojang for your account.",\n'
        '                n.ink_soft,\n'
        '            ))\n'
        '            .child(line(\n'
        '                "Your worlds, offline names and settings stay where they are.",\n'
        '                n.muted,\n'
        '            ));',
    ),
    replace_exact(
        'owner_page.glass_keep_line',
        'launcher/src/owner_page.rs',
        '                    .child(ui::text(14., FontWeight::NORMAL, ink::BODY).child(tr(\n'
        '                        "No Minecraft install needed: Horizon downloads it from Mojang for your account.",\n'
        '))),',
        '                    .child(ui::text(14., FontWeight::NORMAL, ink::BODY).child(tr(\n'
        '                        "No Minecraft install needed: Horizon downloads it from Mojang for your account.",\n'
        '                    )))\n'
        '                    .child(ui::text(14., FontWeight::NORMAL, ink::QUIET).child(tr(\n'
        '                        "Your worlds, offline names and settings stay where they are.",\n'
        '                    ))),',
    ),
    # servers_page.rs
    insert_after(
        'servers_page.field_offline_name',
        'launcher/src/servers_page.rs',
        '    /// Home\'s memory row (`launch_page.rs`).\n    MemoryLimit,\n',
        '    /// Settings\' new offline name (`switch_page.rs`).\n    OfflineName,\n',
    ),
    replace_exact(
        'servers_page.own_name',
        'launcher/src/servers_page.rs',
        '/// The player\'s own name, to let them in on a friends-only server: the Microsoft account that plays.\n'
        'fn own_name(accounts: &Accounts) -> Option<String> {\n'
        '    accounts.selected().map(|a| a.name.clone())\n'
        '}',
        '/// The player\'s own name, to let them in on a friends-only server: the Microsoft account that plays,\n'
        '/// else the name the game made up for them (`horizon-player.txt`).\n'
        'fn own_name(accounts: &Accounts) -> Option<String> {\n'
        '    accounts\n'
        '        .selected()\n'
        '        .map(|a| a.name.clone())\n'
        '        .or_else(crate::offline_name)\n'
        '}',
    ),
    replace_exact(
        'servers_page.field_style',
        'launcher/src/servers_page.rs',
        '.when(matches!(f, Field::Players), |d| {',
        '.when(matches!(f, Field::Players | Field::OfflineName), |d| {',
    ),
    insert_after(
        'servers_page.field_enter',
        'launcher/src/servers_page.rs',
        '            Field::MemoryLimit => self.memory_enter(),\n',
        '            Field::OfflineName => self.offline_name_enter(),\n',
    ),
    block_removal(
        'servers_page.drop_partner_var',
        'launcher/src/servers_page.rs',
        'let partner = (!self.settings.partner_hidden).then(|| {',
        open_char='{',
        close_char='}',
        include_leading_attr=True,
        consume_after=r'\);\n',
    ),
    replace_exact(
        'servers_page.drop_partner_empty',
        'launcher/src/servers_page.rs',
        '                .child(centered(\n'
        '                    tr("No server yet. Create one: it takes a few seconds, and with the defaults (accept Minecraft\'s terms, press Create) you get a friends-only survival world."),\n'
        '                    &t,\n'
        '                ))\n'
        '                .children(partner);',
        '                .child(centered(\n'
        '                    tr("No server yet. Create one: it takes a few seconds, and with the defaults (accept Minecraft\'s terms, press Create) you get a friends-only survival world."),\n'
        '                    &t,\n'
        '                ));',
    ),
    replace_exact(
        'servers_page.drop_partner_list',
        'launcher/src/servers_page.rs',
        'page.child(list).children(partner)',
        'page.child(list)',
    ),
    # sources.rs
    insert_after(
        'sources.known_folders_forks',
        'launcher/src/sources.rs',
        '        Os::Windows => vec![\n'
        '            (OFFICIAL, f.data.join(".minecraft")),\n'
        '            ("Prism Launcher", f.data.join("PrismLauncher")),\n',
        '            ("ElyPrism", f.data.join("ElyPrismLauncher")),\n'
        '            ("Freesm Launcher", f.data.join("FreesmLauncher")),\n',
    ),
    insert_after(
        'sources.launcher_of_forks',
        'launcher/src/sources.rs',
        '            "PrismLauncher" => Some("Prism Launcher"),\n',
        '            "ElyPrismLauncher" => Some("ElyPrism"),\n'
        '            "FreesmLauncher" => Some("Freesm Launcher"),\n',
    ),
    # startup.rs
    insert_after(
        'startup.privacy_env',
        'launcher/src/startup.rs',
        'fn run_launcher() {\n',
        '    // Keep account files separate from an ordinary Horizon install unless explicitly configured.\n'
        '    if std::env::var_os("HORIZON_LAUNCHER_HOME").is_none() {\n'
        '        if let Some(data) = dirs::data_dir() {\n'
        '            std::env::set_var(\n'
        '                "HORIZON_LAUNCHER_HOME",\n'
        '                data.join("horizon-launcher-privacy-patcher"),\n'
        '            );\n'
        '        }\n'
        '    }\n'
        '    // Set before starting worker threads. Child game processes inherit the opt-out.\n'
        '    std::env::set_var("HORIZON_TELEMETRY_URL", "off");\n'
        '    std::env::set_var("HORIZON_NO_HEARTBEAT", "1");\n'
        '    // The source-based updater must validate and rebuild before replacing this executable.\n'
        '    std::env::set_var("HORIZON_LAUNCHER_NO_SELF_UPDATE", "1");\n',
    ),
    # telemetry.rs
    replace_exact(
        'telemetry.disable_ping',
        'launcher/src/telemetry.rs',
        'pub const PING_SUMMARY: &str = "Tells Horizon, anonymously, that you\'re playing, so the launcher can show how many people play right now.";\n'
        'pub const PING: &str = "While you play, the game sends an anonymous \\"I\'m playing\\" ping once a minute, so the launcher can show how many people play Horizon right now. It holds: a random number made when the game starts and forgotten when it closes, the Horizon version, your OS (Linux, macOS or Windows), and whether you have a world open to LAN or friends. It doesn\'t hold: your account, your install ID, world or server names, or anything you do in the game, and the server doesn\'t keep your IP address. It is on unless you turn it off.";\n'
        '\n'
        '/// The game sends the [`PING`] unless the player turned it off (`Settings::ping_off`).\n'
        'pub fn ping_only_if_allowed(cmd: &mut std::process::Command, allowed: bool) {\n'
        '    if !allowed {\n'
        '        cmd.env("HORIZON_NO_HEARTBEAT", "1");\n'
        '    }\n'
        '}',
        'pub const PING_SUMMARY: &str = "Disabled in this privacy build.";\n'
        'pub const PING: &str = "This privacy build disables the Horizon telemetry endpoint and the playing ping for the launcher and game processes it starts.";\n'
        '\n'
        '/// This privacy build always disables the [`PING`] regardless of `Settings::ping_off`.\n'
        'pub fn ping_only_if_allowed(cmd: &mut std::process::Command, _allowed: bool) {\n'
        '    cmd.env("HORIZON_NO_HEARTBEAT", "1");\n'
        '}',
    ),
    # wardrobe_page.rs
    replace_exact(
        'wardrobe_page.microsoft_only',
        'launcher/src/wardrobe_page.rs',
        '    /// The account the page is for: the selected one.\n'
        '    fn wardrobe_account(&self) -> Option<account::Account> {\n'
        '        self.accounts.selected().cloned()\n'
        '    }',
        '    /// The account the page is for: the selected one, if it signed in with Microsoft.\n'
        '    fn wardrobe_account(&self) -> Option<account::Account> {\n'
        '        match self.accounts.player() {\n'
        '            account::Player::Microsoft(_) => self.accounts.selected().cloned(),\n'
        '            _ => None,\n'
        '        }\n'
        '    }',
    ),
    # tests/owner_gate.rs
    replace_exact(
        'owner_gate.header',
        'launcher/tests/owner_gate.rs',
        '//! The owner gate from the outside: with no account that owns Minecraft: Java Edition in the\n'
        '//! launcher, neither `horizon-launcher play` nor the MCP server\'s play starts the game.\n',
        '//! Offline play still requires a prepared version, for both CLI and MCP entry points.\n',
    ),
    replace_exact(
        'owner_gate.const',
        'launcher/tests/owner_gate.rs',
        'const REFUSED: &str = "Sign in with a Microsoft account that owns Minecraft: Java Edition to play.";',
        'const NOT_PREPARED: &str = "is not prepared yet";',
    ),
    replace_exact(
        'owner_gate.home_comment',
        'launcher/tests/owner_gate.rs',
        '/// Fresh homes with one installed (not prepared) version and an offline name from an older\n'
        '/// launcher, as a player who played offline before the gate has.',
        '/// Fresh homes with one installed (not prepared) version and an offline name, as a player who\n'
        '/// played offline before the gate has.',
    ),
    replace_exact(
        'owner_gate.cli_test',
        'launcher/tests/owner_gate.rs',
        'fn the_cli_refuses_to_play_without_an_owner() {\n'
        '    let root = home("cli");\n'
        '    let out = launcher(&root, &["play"]).output().unwrap();\n'
        '    let said = text(&out);\n'
        '    assert!(!out.status.success(), "{said}");\n'
        '    assert!(said.contains(REFUSED), "{said}");\n'
        '    assert!(said.contains("horizon-launcher account sign-in"), "{said}");\n'
        '    // Nothing of the game ran, and a refusal doesn\'t rewrite the accounts.',
        'fn the_cli_requires_a_prepared_version_for_offline_play() {\n'
        '    let root = home("cli");\n'
        '    let out = launcher(&root, &["play"]).output().unwrap();\n'
        '    let said = text(&out);\n'
        '    assert!(!out.status.success(), "{said}");\n'
        '    assert!(said.contains(NOT_PREPARED), "{said}");\n'
        '    // Nothing of the game ran, and the offline name is still there.',
    ),
    replace_exact(
        'owner_gate.mcp_test',
        'launcher/tests/owner_gate.rs',
        'fn the_mcp_server_refuses_to_play_without_an_owner() {',
        'fn the_mcp_server_requires_a_prepared_version_for_offline_play() {',
    ),
    replace_exact(
        'owner_gate.mcp_assert',
        'launcher/tests/owner_gate.rs',
        '    let said = reply["result"]["content"][0]["text"].as_str().unwrap();\n'
        '    assert!(said.contains(REFUSED), "{said}");',
        '    let said = reply["result"]["content"][0]["text"].as_str().unwrap();\n'
        '    assert!(said.contains(NOT_PREPARED), "{said}");',
    ),
    replace_exact(
        'owner_gate.steam_test',
        'launcher/tests/owner_gate.rs',
        'fn steam_play_requires_the_exact_instance_and_a_minecraft_owner() {',
        'fn steam_play_requires_the_exact_instance_and_a_prepared_version() {',
    ),
    replace_exact(
        'owner_gate.steam_assert',
        'launcher/tests/owner_gate.rs',
        '    assert!(text(&play).contains(REFUSED), "{}", text(&play));\n'
        '    // "missing" used to be a shortcut\'s id. Someone else\'s display name\n'
        '    // must not reach the owner gate in its place.',
        '    assert!(text(&play).contains(NOT_PREPARED), "{}", text(&play));\n'
        '    // "missing" used to be a shortcut\'s id. Someone else\'s display name\n'
        '    // must not reach launch preparation in its place.',
    ),
)

ALL_RULES: tuple[Rule, ...] = HYBRID_RULES + RULE_ONLY_RULES
RULE_ONLY_FILES: tuple[str, ...] = tuple(dict.fromkeys(r.file for r in RULE_ONLY_RULES))
HYBRID_FILES: tuple[str, ...] = tuple(dict.fromkeys(r.file for r in HYBRID_RULES))


def apply_rules_to_map(file_contents: dict[str, str], rules: tuple[Rule, ...] = ALL_RULES) -> dict[str, str]:
    """Validate and apply all rules in memory; raises RuleError before mutating anything."""
    working = dict(file_contents)
    for rule in rules:
        if rule.file not in working:
            raise RuleError(f'{rule.file} [{rule.id}]: target file not found')
        working[rule.file] = rule.apply_fn(working[rule.file])
    return working


def _remove_noop_rules() -> tuple[Rule, ...]:
    return tuple(r for r in ALL_RULES if r.id not in {'glass_settings.dev_options_section', 'glass_settings.dev_options_section_add'})


def collect_overlay(overlay_dir: Path) -> list[tuple[Path, bytes]]:
    """Read and validate all overlay files (pure-LF UTF-8)."""
    if not overlay_dir.is_dir():
        raise RuleError(f'Overlay directory does not exist: {overlay_dir}')
    items: list[tuple[Path, bytes]] = []
    for path in sorted(p for p in overlay_dir.rglob('*') if p.is_file()):
        data = path.read_bytes()
        _check_pure_lf_utf8(path, data)
        items.append((path.relative_to(overlay_dir), data))
    if not items:
        raise RuleError(f'No overlay files found in {overlay_dir}')
    return items


def apply_all(upstream: Path, overlay: Path) -> tuple[int, int]:
    """Copy overlay files and apply all semantic rules atomically to upstream."""
    overlay_items = collect_overlay(overlay)
    rules = _remove_noop_rules()
    target_files = sorted(dict.fromkeys(r.file for r in rules))

    loaded: dict[str, str] = {}
    for rel in target_files:
        path = upstream / rel
        if not path.is_file():
            raise RuleError(f'{rel}: target file not found in {upstream}')
        loaded[rel] = path.read_bytes().replace(b'\r\n', b'\n').decode('utf-8')

    updated = apply_rules_to_map(loaded, rules)

    # All overlay files and all rules validated in memory — write to disk now.
    for rel_path, data in overlay_items:
        dest = upstream / rel_path
        if dest.is_file() and dest.read_bytes() == data:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    for rel in target_files:
        if updated[rel] != loaded[rel]:
            (upstream / rel).write_text(updated[rel], encoding='utf-8', newline='\n')

    return len(overlay_items), len(rules)


def revert_hybrid_rules(upstream: Path, head_contents: dict[str, str] | None = None) -> int:
    """Revert hybrid rules in upstream prior to exporting privacy.patch.

    Exact reversible rules (account.rs) are inverted purely in memory.
    For remove_balanced_block rules (account/tests.rs), passing clean HEAD file
    contents restores each removed block verbatim at its original location.
    """
    loaded: dict[str, str] = {}
    for rel in HYBRID_FILES:
        path = upstream / rel
        if not path.is_file():
            raise RuleError(f'{rel}: hybrid target file not found in {upstream}')
        loaded[rel] = path.read_bytes().replace(b'\r\n', b'\n').decode('utf-8')

    working = dict(loaded)
    reverted = 0
    # 1. Revert exact reversible rules in reverse application order.
    for rule in reversed(HYBRID_RULES):
        if rule.revert_fn is not None:
            working[rule.file] = rule.revert_fn(working[rule.file])
            reverted += 1

    # 2. Restore removed blocks from clean HEAD text in forward order so each
    #    block's preceding context is already present when restoring the next.
    if head_contents:
        for rule in HYBRID_RULES:
            if rule.kind != 'remove_balanced_block' or rule.file not in head_contents:
                continue
            head_text = head_contents[rule.file].replace('\r\n', '\n')
            spans = find_balanced_block_span(
                head_text,
                rule.file,
                f'{rule.id}:restore',
                rule.remove_anchor or '',
                open_char=rule.remove_open,
                close_char=rule.remove_close,
                include_leading_attr=rule.remove_include_leading_attr,
                consume_after=rule.remove_consume_after,
            )
            start, end = spans[0]
            block = head_text[start:end]
            prefix = head_text[:start]
            suffix = head_text[end:]
            # Collapse logic in remove_balanced_block removes one extra '\n' when
            # sandwiched between blank lines; re-insert with the exact HEAD separator.
            extra_nl = '\n' if (start > 0 and prefix.endswith('\n') and suffix.startswith('\n')) else ''
            anchor_end = len(prefix.rstrip('\n'))
            sep_before = prefix[anchor_end:]
            anchor_start = prefix.rfind('\n', 0, max(0, anchor_end - 200)) + 1
            anchor_core = prefix[anchor_start:anchor_end]
            if not anchor_core.strip():
                raise RuleError(f'{rule.file} [{rule.id}:restore]: empty preceding anchor')
            needle = anchor_core + sep_before
            if working[rule.file].count(needle) == 1:
                working[rule.file] = working[rule.file].replace(needle, needle + block + extra_nl, 1)
            else:
                # Preceding lines may have been modified by privacy.patch; anchor on the following lines.
                suf_start = len(suffix) - len(suffix.lstrip('\n'))
                suf_sep = suffix[:suf_start]
                suf_end = suffix.find('\n', suf_start + 120)
                if suf_end == -1:
                    suf_end = len(suffix)
                suf_core = suffix[suf_start:suf_end]
                after_needle = suf_core
                _ensure_count(
                    rule.file,
                    f'{rule.id}:restore',
                    working[rule.file].count(after_needle),
                    1,
                    f'preceding anchor {needle[:60]!r} or following anchor {after_needle[:60]!r}',
                )
                idx = working[rule.file].find(after_needle)
                # Strip any single blank line left right before after_needle when removing the block.
                cut = idx
                while cut > 0 and working[rule.file][cut - 1] == '\n':
                    cut -= 1
                working[rule.file] = (
                    working[rule.file][:cut] + sep_before + block + suf_sep + working[rule.file][idx:]
                )
            reverted += 1

    for rel in HYBRID_FILES:
        if working[rel] != loaded[rel]:
            (upstream / rel).write_text(working[rel], encoding='utf-8', newline='\n')

    return reverted


# Clean up accidental no-op placeholders from the exported ALL_RULES tuple too.
ALL_RULES = _remove_noop_rules()


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print('Usage: python tests/apply_rules.py <upstream_dir> <overlay_dir>', file=sys.stderr)
        return 2
    overlay_count, rule_count = apply_all(Path(argv[1]), Path(argv[2]))
    print(f'Applied {overlay_count} overlay file(s) and {rule_count} semantic rule(s).')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
