import tempfile
import unittest
from pathlib import Path

from apply_rules import (
    RuleError,
    apply_all,
    apply_rules_to_map,
    block_removal,
    insert_after,
    insert_before,
    remove_balanced_block,
    replace_exact,
    replace_regex,
    revert_hybrid_rules,
)


class ApplyRulesTests(unittest.TestCase):
    def test_replace_insert_and_regex_primitives(self):
        rules = (
            replace_exact('r1', 'a.rs', 'const X: u8 = 1;', 'const X: u8 = 2;'),
            insert_after('r2', 'a.rs', 'const X: u8 = 2;\n', 'const Y: u8 = 3;\n'),
            insert_before('r3', 'a.rs', 'fn main()', '/// entry\n'),
            replace_regex('r4', 'a.rs', r'fn main\(\) \{[^}]*\}', 'fn main() { ok(); }'),
        )
        out = apply_rules_to_map({'a.rs': 'const X: u8 = 1;\nfn main() { old(); }\n'}, rules)
        self.assertEqual(
            out['a.rs'],
            'const X: u8 = 2;\nconst Y: u8 = 3;\n/// entry\nfn main() { ok(); }\n',
        )

    def test_missing_or_duplicate_anchor_fails_closed(self):
        with self.assertRaises(RuleError) as ctx:
            apply_rules_to_map({'a.rs': 'hello\n'}, (replace_exact('missing', 'a.rs', 'nope', 'yes'),))
        self.assertIn('a.rs', str(ctx.exception))
        self.assertIn('missing', str(ctx.exception))

        with self.assertRaises(RuleError) as ctx:
            apply_rules_to_map({'a.rs': 'dup\ndup\n'}, (replace_exact('dup_id', 'a.rs', 'dup', 'one'),))
        self.assertIn('dup_id', str(ctx.exception))
        self.assertIn('found 2', str(ctx.exception))

    def test_remove_balanced_block_respects_strings_and_comments(self):
        sample = (
            'fn keep() {}\n'
            '\n'
            '#[test]\n'
            '/// Doc comment\n'
            'fn drop_me() {\n'
            '    let s = "} not the end {";\n'
            '    let r = r#"} still not the end {"#;\n'
            '    // } comment brace\n'
            '    /* { nested /* } */ } */\n'
            '    let c = \'}\';\n'
            '    let x: &\'static str = "ok";\n'
            '    if true { println!("{s}{r}{c}{x}"); }\n'
            '}\n'
            '\n'
            'fn also_keep() {}\n'
        )
        cleaned = remove_balanced_block(
            sample,
            't.rs',
            'drop_me',
            'fn drop_me() {',
            include_leading_attr=True,
        )
        self.assertIn('fn keep() {}', cleaned)
        self.assertIn('fn also_keep() {}', cleaned)
        self.assertNotIn('drop_me', cleaned)
        self.assertNotIn('Doc comment', cleaned)
        self.assertNotIn('#[test]', cleaned)

    def test_atomic_failure_leaves_disk_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / 'upstream'
            overlay = root / 'overlay'
            (upstream / 'launcher/src').mkdir(parents=True)
            (overlay / 'launcher/src').mkdir(parents=True)
            (overlay / 'launcher/src/new_file.rs').write_text('pub fn hi() {}\n', encoding='utf-8', newline='\n')
            target = upstream / 'launcher/src/lib.rs'
            target.write_text('pub mod other_launchers;\n', encoding='utf-8', newline='\n')

            with self.assertRaises(RuleError):
                apply_all(upstream, overlay)

            self.assertFalse((upstream / 'launcher/src/new_file.rs').exists())
            self.assertEqual(target.read_text(encoding='utf-8'), 'pub mod other_launchers;\n')

    def test_overlay_rejects_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / 'upstream'
            overlay = root / 'overlay'
            upstream.mkdir()
            overlay.mkdir()
            (overlay / 'bad.rs').write_bytes(b'fn bad() {}\r\n')
            with self.assertRaises(RuleError) as ctx:
                apply_all(upstream, overlay)
            self.assertIn('CR', str(ctx.exception))

    def test_revert_hybrid_rules_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream = Path(tmp)
            account_rs = upstream / 'launcher/src/account.rs'
            account_tests = upstream / 'launcher/src/account/tests.rs'
            account_rs.parent.mkdir(parents=True)
            account_tests.parent.mkdir(parents=True)

            orig_account = (
                '/// Doc comment\n'
                'pub const SERVICE: &str = "dev.playhorizon.launcher";\n'
                'pub const NOT_CONFIGURED: &str = "This build of the launcher has no Microsoft sign-in (HORIZON_MSA_CLIENT_ID), so it can\'t start the game.";\n'
                '\n'
                '#[cfg(test)]\n'
                'mod tests;\n'
            )
            orig_tests = (
                'fn before_one() {}\n'
                '\n'
                '#[test]\n'
                'fn the_game_plays_only_as_an_account_that_owns_it() {\n'
                '    assert!(true);\n'
                '}\n'
                '\n'
                'fn between() {}\n'
                '\n'
                '#[test]\n'
                'fn files_from_launchers_with_offline_names_load_and_lose_them_on_save() {\n'
                '    assert!(true);\n'
                '}\n'
                '\n'
                'fn before_three() {}\n'
                '\n'
                '#[test]\n'
                'fn play_as_picks_a_signed_in_account() {\n'
                '    assert!(true);\n'
                '}\n'
                '\n'
                'fn after() {}\n'
            )
            account_rs.write_text(orig_account, encoding='utf-8', newline='\n')
            account_tests.write_text(orig_tests, encoding='utf-8', newline='\n')

            from apply_rules import HYBRID_RULES
            applied = apply_rules_to_map(
                {'launcher/src/account.rs': orig_account, 'launcher/src/account/tests.rs': orig_tests},
                HYBRID_RULES,
            )
            account_rs.write_text(applied['launcher/src/account.rs'], encoding='utf-8', newline='\n')
            account_tests.write_text(applied['launcher/src/account/tests.rs'], encoding='utf-8', newline='\n')

            self.assertIn('privacy-patcher', account_rs.read_text(encoding='utf-8'))
            self.assertIn('mod privacy_tests;', account_rs.read_text(encoding='utf-8'))
            self.assertNotIn('play_as_picks_a_signed_in_account', account_tests.read_text(encoding='utf-8'))

            count = revert_hybrid_rules(
                upstream,
                head_contents={'launcher/src/account/tests.rs': orig_tests},
            )
            self.assertEqual(count, len(HYBRID_RULES))
            self.assertEqual(account_rs.read_text(encoding='utf-8'), orig_account)
            self.assertEqual(account_tests.read_text(encoding='utf-8'), orig_tests)


if __name__ == '__main__':
    unittest.main()
