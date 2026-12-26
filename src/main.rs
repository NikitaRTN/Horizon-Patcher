#![cfg_attr(windows, windows_subsystem = "windows")]

use flate2::read::GzDecoder;
use sha2::{Digest, Sha256};
use std::{
    env,
    fs::{self, File, OpenOptions},
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

const PAYLOAD: &[u8] = include_bytes!(env!("PATCH_PAYLOAD"));
const PAYLOAD_SHA: &str = env!("PATCH_PAYLOAD_SHA256");
const ORIGINAL_SHA: &str = env!("OFFICIAL_SHA256");
const BUILD_TAG: &str = env!("PATCHER_BUILD_TAG");
const API: &str = "https://api.github.com/repos/NikitaRTN/Horizon-Patcher/releases/latest";
const ASSET_PREFIX: &str = "https://github.com/NikitaRTN/Horizon-Patcher/releases/download/";

// The release tag binds the supported launcher version to this payload.
fn compatible_version(tag: &str) -> Option<&str> {
    let rest = tag.strip_prefix("patcher-")?;
    let (version, revision) = rest.split_once('-')?;
    if revision.len() != 8 || !revision.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let parts: Vec<&str> = version.split('.').collect();
    if parts.len() != 3
        || parts
            .iter()
            .any(|p| p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit()))
    {
        return None;
    }
    Some(version)
}
#[cfg(test)]
fn official_setup_url(version: &str) -> String {
    format!("https://github.com/horizon-rust/horizon/releases/download/launcher%40{version}/horizon-launcher-setup.exe")
}

fn hash_bytes(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
fn hash_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| e.to_string())?;
    let mut h = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f.read(&mut buf).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(format!("{:x}", h.finalize()))
}
fn eligible(actual: &str, original: &str, previous: Option<&str>) -> bool {
    actual.eq_ignore_ascii_case(original)
        || previous.is_some_and(|s| actual.eq_ignore_ascii_case(s))
}
fn canonical(path: &Path) -> Result<PathBuf, String> {
    let m = fs::symlink_metadata(path).map_err(|e| e.to_string())?;
    if !m.is_file() || m.file_type().is_symlink() {
        return Err("Target must be a regular file, not a symlink".into());
    }
    path.canonicalize().map_err(|e| e.to_string())
}
fn state_dir(target: &Path) -> Result<PathBuf, String> {
    let base = env::var_os("LOCALAPPDATA").ok_or("LOCALAPPDATA not set")?;
    let id = hash_bytes(target.to_string_lossy().to_lowercase().as_bytes());
    Ok(PathBuf::from(base)
        .join("HorizonPrivacyPatcher")
        .join(&id[..24]))
}
fn state(target: &Path) -> Option<serde_json::Value> {
    let d = state_dir(target).ok()?;
    let v: serde_json::Value =
        serde_json::from_slice(&fs::read(d.join("state.json")).ok()?).ok()?;
    if v.get("target")?.as_str()? != target.to_string_lossy() {
        return None;
    }
    Some(v)
}
fn hidden_command(program: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut command = Command::new(program);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000); // CREATE_NO_WINDOW for console children
    }
    command
}
#[cfg(windows)]
mod gui;
#[cfg(windows)]
fn run_gui() -> Result<(), String> {
    gui::run(false)
}
#[cfg(not(windows))]
fn run_gui() -> Result<(), String> {
    Err("GUI requires Windows".into())
}
#[cfg(windows)]
fn show_startup_error(message: &str) {
    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(
            hwnd: *mut std::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            kind: u32,
        ) -> i32;
    }
    let text: Vec<u16> = message.encode_utf16().chain(Some(0)).collect();
    let title: Vec<u16> = "Horizon Privacy Patcher"
        .encode_utf16()
        .chain(Some(0))
        .collect();
    unsafe {
        MessageBoxW(std::ptr::null_mut(), text.as_ptr(), title.as_ptr(), 0x10);
    }
}
#[cfg(not(windows))]
fn show_startup_error(_message: &str) {}
fn ps(script: &str, vars: &[(&str, &str)]) -> Result<std::process::Output, String> {
    let mut c = hidden_command("powershell.exe");
    c.env_remove("PSModulePath");
    c.args([
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-STA",
        "-Command",
        script,
    ]);
    for (k, v) in vars {
        c.env(k, v);
    }
    c.output().map_err(|e| e.to_string())
}
fn plain_windows_path(path: &Path) -> String {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        rest.to_owned()
    } else {
        s.into_owned()
    }
}
// Replace the target atomically without retaining an on-disk backup.
#[cfg(windows)]
fn replace_without_backup(target: &Path, replacement: &Path) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;
    #[link(name = "Kernel32")]
    extern "system" {
        fn ReplaceFileW(
            replaced: *const u16,
            replacement: *const u16,
            backup: *const u16,
            flags: u32,
            exclude: *mut std::ffi::c_void,
            reserved: *mut std::ffi::c_void,
        ) -> i32;
    }
    let target: Vec<u16> = target.as_os_str().encode_wide().chain(Some(0)).collect();
    let replacement: Vec<u16> = replacement
        .as_os_str()
        .encode_wide()
        .chain(Some(0))
        .collect();
    let result = unsafe {
        ReplaceFileW(
            target.as_ptr(),
            replacement.as_ptr(),
            std::ptr::null(),
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    if result == 0 {
        return Err(format!(
            "Windows could not replace the launcher: {}",
            io::Error::last_os_error()
        ));
    }
    Ok(())
}
#[cfg(not(windows))]
fn replace_without_backup(target: &Path, replacement: &Path) -> Result<(), String> {
    fs::rename(replacement, target).map_err(|e| e.to_string())
}
fn is_not_running(target: &Path) -> Result<(), String> {
    let t = plain_windows_path(target);
    let script = r#"$ErrorActionPreference='Stop'; $target=$env:PATCH_TARGET; $name=[IO.Path]::GetFileNameWithoutExtension($target); foreach($p in @(Get-Process -Name $name -ErrorAction SilentlyContinue)){try {$path=$p.Path; if (-not $path -or [string]::Equals([IO.Path]::GetFullPath($path),[IO.Path]::GetFullPath($target),[StringComparison]::OrdinalIgnoreCase)){exit 2}} catch {exit 3}}; exit 0"#;
    let out = ps(script, &[("PATCH_TARGET", &t)])?;
    if !out.status.success() {
        return Err(
            "Close the selected launcher first (or process status could not be checked)".into(),
        );
    }
    Ok(())
}
struct ApplyLock(PathBuf);
impl Drop for ApplyLock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}
fn write_and_verify_payload(
    parent: &Path,
    unique: &str,
    expected_sha: &str,
) -> Result<PathBuf, String> {
    let temporary = parent.join(format!(".horizon-patcher-{unique}.tmp"));
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)
        .map_err(|e| e.to_string())?;
    // Decompress into a sibling temporary file, then verify before replacing anything.
    // The bound prevents corrupt payloads from expanding indefinitely.
    let written = io::copy(
        &mut GzDecoder::new(PAYLOAD).take(150 * 1024 * 1024 + 1),
        &mut f,
    )
    .and_then(|n| f.sync_all().map(|_| n));
    drop(f);
    if let Err(e) = &written {
        let _ = fs::remove_file(&temporary);
        return Err(format!("Could not decompress payload: {e}"));
    }
    if written.unwrap() > 150 * 1024 * 1024
        || hash_file(&temporary).ok().as_deref() != Some(expected_sha)
    {
        let _ = fs::remove_file(&temporary);
        return Err("Payload verification failed; launcher was not modified".into());
    }
    Ok(temporary)
}
fn write_state(target: &Path, installed_sha: &str, unique: &str) -> Result<(), String> {
    let d = state_dir(target)?;
    fs::create_dir_all(&d).map_err(|e| e.to_string())?;
    let record = serde_json::json!({"target":target.to_string_lossy(),"installed_sha256":installed_sha,"build_tag":BUILD_TAG});
    let temp_state = d.join(format!("state-{unique}.new"));
    fs::write(
        &temp_state,
        serde_json::to_vec_pretty(&record).map_err(|e| e.to_string())?,
    )
    .map_err(|e| e.to_string())?;
    let state = d.join("state.json");
    let result = if state.exists() {
        replace_without_backup(&state, &temp_state)
    } else {
        fs::rename(&temp_state, &state).map_err(|e| e.to_string())
    };
    if result.is_err() {
        let _ = fs::remove_file(&temp_state);
    }
    result
}
fn unique_suffix() -> Result<String, String> {
    Ok(format!(
        "{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(|e| e.to_string())?
            .as_nanos()
    ))
}
fn apply(target: &Path) -> Result<(), String> {
    let target = canonical(target)?;
    let lock_dir = state_dir(&target)?;
    fs::create_dir_all(&lock_dir).map_err(|e| e.to_string())?;
    let lock_path = lock_dir.join("apply.lock");
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&lock_path)
        .map_err(|_| "Another patch may be running or a stale apply.lock needs inspection")?;
    let _lock = ApplyLock(lock_path);
    let prior = state(&target);
    let old = hash_file(&target)?;
    let new = PAYLOAD_SHA.to_lowercase();
    if old == new {
        let record = prior.ok_or("This file already matches the payload, but has no patch state; refusing to register auto-update")?;
        if record["installed_sha256"].as_str() != Some(new.as_str()) {
            return Err("Patch state does not match the installed file".into());
        }
        write_state(&target, &new, &unique_suffix()?)?;
        println!("Already patched: {}", plain_windows_path(&target));
        return Ok(());
    }
    let prior_sha = prior
        .as_ref()
        .and_then(|s| s.get("installed_sha256"))
        .and_then(|s| s.as_str());
    if !eligible(&old, ORIGINAL_SHA, prior_sha) {
        return Err(format!(
            "Unsupported or modified launcher (SHA-256 {old}). Nothing changed."
        ));
    }
    is_not_running(&target)?;
    let parent = target.parent().ok_or("Target has no parent")?;
    let unique = unique_suffix()?;
    let temporary = write_and_verify_payload(parent, &unique, &new)?;
    if hash_file(&target)? != old {
        let _ = fs::remove_file(&temporary);
        return Err("Launcher changed during patching; no replacement made".into());
    }
    if let Err(e) = replace_without_backup(&target, &temporary) {
        let _ = fs::remove_file(&temporary);
        return Err(e);
    }
    write_state(&target, &new, &unique)?;
    println!("Patched {}", plain_windows_path(&target));
    Ok(())
}
#[cfg(windows)]
fn default_install_path() -> Result<PathBuf, String> {
    let base = env::var_os("LOCALAPPDATA").ok_or("LOCALAPPDATA not set")?;
    Ok(PathBuf::from(base)
        .join("Programs")
        .join("Horizon Launcher")
        .join("horizon-launcher.exe"))
}
#[cfg(windows)]
fn ensure_desktop_shortcut(target: &Path) {
    let Some(profile) = env::var_os("USERPROFILE") else {
        return;
    };
    let desktop = PathBuf::from(profile).join("Desktop");
    if !desktop.is_dir() {
        return;
    }
    let link = desktop.join("Horizon Launcher.lnk");
    if link.exists() {
        return;
    }
    let target_s = plain_windows_path(target);
    let Some(parent) = target.parent() else {
        return;
    };
    let workdir_s = plain_windows_path(parent);
    let link_s = plain_windows_path(&link);
    let script = r#"$ErrorActionPreference='Stop'; $s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:HP_LNK); $s.TargetPath=$env:HP_TARGET; $s.WorkingDirectory=$env:HP_WORKDIR; $s.Save()"#;
    let _ = ps(
        script,
        &[
            ("HP_LNK", &link_s),
            ("HP_TARGET", &target_s),
            ("HP_WORKDIR", &workdir_s),
        ],
    );
}
#[cfg(windows)]
fn install_supported() -> Result<PathBuf, String> {
    let target = install_supported_to(&default_install_path()?)?;
    ensure_desktop_shortcut(&target);
    Ok(target)
}
// Explicitly installs the verified, embedded patched launcher into `target`,
// even if no launcher exists yet or a different upstream version is installed.
#[cfg(any(windows, test))]
fn install_supported_to(target: &Path) -> Result<PathBuf, String> {
    let parent = target.parent().ok_or("Target has no parent")?;
    let name = target.file_name().ok_or("Target has no file name")?;
    fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    let parent_canon = parent.canonicalize().map_err(|e| e.to_string())?;
    let dest = parent_canon.join(name);
    let existed = match fs::symlink_metadata(&dest) {
        Ok(m) => {
            if !m.is_file() || m.file_type().is_symlink() {
                return Err("Target must be a regular file, not a symlink".into());
            }
            true
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => false,
        Err(e) => return Err(e.to_string()),
    };
    let lock_dir = state_dir(&dest)?;
    fs::create_dir_all(&lock_dir).map_err(|e| e.to_string())?;
    let lock_path = lock_dir.join("apply.lock");
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&lock_path)
        .map_err(|_| "Another patch may be running or a stale apply.lock needs inspection")?;
    let _lock = ApplyLock(lock_path);
    if existed {
        remove_legacy_task(&dest)?;
    }
    let new = PAYLOAD_SHA.to_lowercase();
    let unique = unique_suffix()?;
    if existed {
        is_not_running(&dest)?;
        if hash_file(&dest)? == new {
            write_state(&dest, &new, &unique)?;
            return Ok(dest);
        }
    }
    let temporary = write_and_verify_payload(&parent_canon, &unique, &new)?;
    if existed {
        if let Err(e) = replace_without_backup(&dest, &temporary) {
            let _ = fs::remove_file(&temporary);
            return Err(e);
        }
    } else if let Err(e) = fs::rename(&temporary, &dest) {
        let _ = fs::remove_file(&temporary);
        return Err(e.to_string());
    }
    let final_path = canonical(&dest)?;
    write_state(&final_path, &new, &unique)?;
    Ok(final_path)
}
fn scan_dir(
    dir: &Path,
    depth: u8,
    out: &mut Vec<PathBuf>,
    budget: &mut usize,
    deadline: std::time::Instant,
) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten().take(1000) {
        if *budget == 0 || std::time::Instant::now() >= deadline {
            break;
        }
        *budget -= 1;
        let Ok(ty) = entry.file_type() else { continue };
        if ty.is_symlink() {
            continue;
        }
        let p = entry.path();
        if ty.is_file()
            && entry
                .file_name()
                .to_string_lossy()
                .eq_ignore_ascii_case("horizon-launcher.exe")
        {
            if let Ok(p) = canonical(&p) {
                if !out.contains(&p) {
                    out.push(p)
                }
            }
        } else if depth > 0 && ty.is_dir() {
            scan_dir(&p, depth - 1, out, budget, deadline)
        }
    }
}
fn candidates() -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut budget = 15000;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
    for (key, tail, depth) in [
        ("USERPROFILE", "Desktop", 1),
        ("OneDrive", "Desktop", 1),
        ("USERPROFILE", "Downloads", 1),
        ("LOCALAPPDATA", "Programs", 2),
        ("APPDATA", "horizon-launcher", 1),
    ] {
        if let Some(base) = env::var_os(key) {
            scan_dir(
                &PathBuf::from(base).join(tail),
                depth,
                &mut out,
                &mut budget,
                deadline,
            )
        }
    }
    out
}
// A scheduled updater must be a Windows GUI-subsystem executable; otherwise
// Task Scheduler opens a console in interactive sessions every hour.
fn ensure_gui_subsystem(exe: &Path) -> Result<(), String> {
    let mut file = File::open(exe).map_err(|e| e.to_string())?;
    let mut dos = [0u8; 64];
    file.read_exact(&mut dos).map_err(|e| e.to_string())?;
    if &dos[..2] != b"MZ" {
        return Err("Updater is not a Windows executable".into());
    }
    let pe_offset = u32::from_le_bytes(dos[60..64].try_into().unwrap()) as u64;
    file.seek(SeekFrom::Start(pe_offset))
        .map_err(|e| e.to_string())?;
    let mut pe = [0u8; 94];
    file.read_exact(&mut pe).map_err(|e| e.to_string())?;
    let magic = u16::from_le_bytes(pe[24..26].try_into().unwrap());
    let subsystem = u16::from_le_bytes(pe[92..94].try_into().unwrap());
    if &pe[..4] != b"PE\0\0" || ![0x10b, 0x20b].contains(&magic) || subsystem != 2 {
        return Err("Updater must be a Windows GUI-subsystem executable".into());
    }
    Ok(())
}

// Remove only the tasks installed by older versions, never custom actions.
fn remove_legacy_task(target: &Path) -> Result<(), String> {
    let dir = state_dir(target)?;
    let id = dir
        .file_name()
        .ok_or("Invalid task path")?
        .to_string_lossy();
    let name = format!("HorizonPrivacyPatcher-{id}");
    let dir_s = plain_windows_path(&dir);
    let target_s = plain_windows_path(target);
    let out = ps(
        include_str!("remove-task.ps1"),
        &[
            ("PATCH_TASK", &name),
            ("PATCH_DIR", &dir_s),
            ("PATCH_TARGET", &target_s),
        ],
    )?;
    if !out.status.success() {
        return Err(format!(
            "Could not remove old update task {name}: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    Ok(())
}

fn remove_all_legacy_tasks() -> Result<(), String> {
    let root = PathBuf::from(env::var_os("LOCALAPPDATA").ok_or("LOCALAPPDATA not set")?)
        .join("HorizonPrivacyPatcher");
    if !root.exists() {
        return Ok(());
    }
    for entry in fs::read_dir(&root).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        if !entry.file_type().map_err(|e| e.to_string())?.is_dir() {
            continue;
        }
        let Ok(bytes) = fs::read(entry.path().join("state.json")) else {
            continue;
        };
        let Ok(v) = serde_json::from_slice::<serde_json::Value>(&bytes) else {
            continue;
        };
        let Some(path) = v.get("target").and_then(|x| x.as_str()) else {
            continue;
        };
        let target = Path::new(path);
        if state_dir(target)? != entry.path() {
            continue;
        }
        if let Err(e) = remove_legacy_task(target) {
            eprintln!("Warning: {e}");
        }
    }
    Ok(())
}

// Only the interactive launch checks for a newer patcher. Internal --apply and
// --scan invocations do not make network requests or install scheduled tasks.
fn startup_update() -> Result<bool, String> {
    let check = ps(include_str!("check-update.ps1"), &[("PATCH_API", API)])?;
    if !check.status.success() {
        show_startup_error(
            "Не удалось проверить обновление патчера. Будет открыта установленная версия.",
        );
        return Ok(false);
    }
    let result = (|| -> Result<bool, String> {
        let release: serde_json::Value =
            serde_json::from_slice(&check.stdout).map_err(|e| e.to_string())?;
        let tag = release["tag"].as_str().ok_or("Missing release tag")?;
        if tag == BUILD_TAG {
            return Ok(false);
        }
        let url = release["url"].as_str().ok_or("Missing asset URL")?;
        if !url.starts_with(ASSET_PREFIX) {
            return Err("Unexpected update download origin".into());
        }
        let expected = release["digest"]
            .as_str()
            .and_then(|s| s.strip_prefix("sha256:"))
            .ok_or("Missing update checksum")?;
        if expected.len() != 64 || !expected.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("Invalid update checksum".into());
        }
        let original = canonical(&env::current_exe().map_err(|e| e.to_string())?)?;
        let old_hash = hash_file(&original)?;
        let temp = original
            .parent()
            .ok_or("Patcher has no parent directory")?
            .join(format!(
                ".horizon-patcher-update-{}-{}.exe",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map_err(|e| e.to_string())?
                    .as_nanos()
            ));
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp)
            .map_err(|e| format!("Cannot create update beside patcher: {e}"))?;
        let result = (|| -> Result<(), String> {
            let temp_s = plain_windows_path(&temp);
            let download = r#"$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -TimeoutSec 120 -Uri $env:PATCH_URL -OutFile $env:PATCH_FILE"#;
            let out = ps(download, &[("PATCH_URL", url), ("PATCH_FILE", &temp_s)])?;
            if !out.status.success() {
                return Err("Update download failed".into());
            }
            if !hash_file(&temp)?.eq_ignore_ascii_case(expected) {
                return Err("Update checksum mismatch".into());
            }
            ensure_gui_subsystem(&temp)?;
            let dest = plain_windows_path(&original);
            let pid = std::process::id().to_string();
            hidden_command("powershell.exe")
                .env_remove("PSModulePath")
                .args([
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-Command",
                    "& ([ScriptBlock]::Create($env:HP_UPDATE_SCRIPT))",
                ])
                .env("HP_UPDATE_SCRIPT", include_str!("finish-update.ps1"))
                .env("HP_PARENT", pid)
                .env("HP_DEST", dest)
                .env("HP_TEMP", &temp_s)
                .env("HP_OLD_HASH", &old_hash)
                .env("HP_NEW_HASH", expected)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| format!("Could not start update helper: {e}"))?;
            Ok(())
        })();
        if result.is_err() {
            let _ = fs::remove_file(&temp);
        }
        result.map(|_| true)
    })();
    match result {
        Ok(started) => Ok(started),
        Err(e) => {
            show_startup_error(&format!(
                "Не удалось обновить патчер ({e}). Будет открыта установленная версия."
            ));
            Ok(false)
        }
    }
}
fn run() -> Result<(), String> {
    let args: Vec<_> = env::args_os().collect();
    match args.get(1).and_then(|s| s.to_str()) {
        Some("--watch") => {
            remove_legacy_task(&canonical(Path::new(args.get(2).ok_or("Missing target")?))?)
        }
        Some("--apply") | Some("--install") => {
            let target = canonical(Path::new(args.get(2).ok_or("Missing target")?))?;
            remove_legacy_task(&target)?;
            apply(&target)
        }
        Some("--scan") => {
            let paths: Vec<String> = candidates()
                .iter()
                .take(100)
                .map(|p| plain_windows_path(p))
                .collect();
            println!(
                "{}",
                serde_json::to_string(&paths).map_err(|e| e.to_string())?
            );
            Ok(())
        }
        None => {
            remove_all_legacy_tasks()?;
            if startup_update()? {
                Ok(())
            } else {
                run_gui()
            }
        }
        #[cfg(windows)]
        Some("--gui-smoke-test") => gui::run(true),
        Some("--updated") => {
            remove_all_legacy_tasks()?;
            run_gui()
        }
        _ => Err("Unknown option".into()),
    }
}
fn main() {
    if let Err(e) = run() {
        if env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--watch")) {
            if let Some(target) = env::args_os()
                .nth(2)
                .and_then(|p| canonical(Path::new(&p)).ok())
            {
                if let Ok(dir) = state_dir(&target) {
                    let _ = fs::write(dir.join("last-update-error.txt"), &e);
                }
            }
        }
        eprintln!("Error: {e}");
        if env::args_os().len() == 1
            || env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--updated"))
        {
            show_startup_error(&e);
        }
        std::process::exit(1)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn update_requires_gui_executable() {
        let path = env::temp_dir().join(format!("horizon-patcher-pe-test-{}", std::process::id()));
        let mut image = vec![0u8; 256];
        image[..2].copy_from_slice(b"MZ");
        image[60..64].copy_from_slice(&(64u32).to_le_bytes());
        image[64..68].copy_from_slice(b"PE\0\0");
        image[88..90].copy_from_slice(&(0x20bu16).to_le_bytes());
        image[156..158].copy_from_slice(&(3u16).to_le_bytes());
        fs::write(&path, &image).unwrap();
        assert!(
            ensure_gui_subsystem(&path).is_err(),
            "console binaries must be rejected"
        );
        image[156..158].copy_from_slice(&(2u16).to_le_bytes());
        fs::write(&path, &image).unwrap();
        assert!(ensure_gui_subsystem(&path).is_ok());
        image[..2].copy_from_slice(b"NO");
        fs::write(&path, &image).unwrap();
        assert!(
            ensure_gui_subsystem(&path).is_err(),
            "invalid images must be rejected"
        );
        fs::remove_file(path).unwrap();
    }
    #[test]
    fn refuses_unknown_binary() {
        assert!(eligible("abc", "ABC", None));
        assert!(eligible("old", "other", Some("OLD")));
        assert!(!eligible("bad", "good", Some("old")));
    }
    #[test]
    fn strips_windows_verbatim_prefixes() {
        assert_eq!(
            plain_windows_path(Path::new(r"\\?\C:\launcher.exe")),
            r"C:\launcher.exe"
        );
        assert_eq!(
            plain_windows_path(Path::new(r"\\?\UNC\server\share\launcher.exe")),
            r"\\server\share\launcher.exe"
        );
    }
    #[cfg(windows)]
    #[test]
    fn refuses_to_replace_a_running_target() {
        let dir = env::temp_dir().join(format!(
            "horizon-patcher-running-test-{}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).unwrap();
        let target = dir.join("horizon-launcher.exe");
        fs::copy(env::var_os("COMSPEC").expect("Windows COMSPEC"), &target).unwrap();
        let mut child = Command::new(&target)
            .args(["/c", "ping -n 30 127.0.0.1 >nul"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        std::thread::sleep(std::time::Duration::from_millis(800));
        let result = is_not_running(&canonical(&target).unwrap());
        let _ = child.kill();
        let _ = child.wait();
        let _ = fs::remove_dir_all(dir);
        assert!(result.is_err(), "a running launcher must not be replaced");
    }
    #[test]
    fn compatible_release_tag_and_official_setup_url() {
        let version = compatible_version("patcher-0.2.59-7cf218cd").unwrap();
        assert_eq!(version, "0.2.59");
        assert_eq!(official_setup_url(version), "https://github.com/horizon-rust/horizon/releases/download/launcher%400.2.59/horizon-launcher-setup.exe");
        for tag in [
            "",
            "patcher-0.2.59",
            "patcher-0.2-12345678",
            "patcher-0.2.59-xyzxyzxy",
            "patcher-0.2.59/evil-12345678",
            "patcher-0.2.59-12345678-extra",
            "patcher-0..59-12345678",
        ] {
            assert_eq!(compatible_version(tag), None, "{tag}");
        }
    }
    #[test]
    fn embedded_ui_fits_webview_limit() {
        let html = include_str!("gui.html");
        assert!(html.len() < 2 * 1024 * 1024);
        assert!(html.contains("Content-Security-Policy"));
        assert!(!html.contains("cdn.tailwindcss.com"));
    }
    #[test]
    fn install_supported_installs_fresh_and_replaces_other_version() {
        let base = env::temp_dir().join(format!(
            "horizon-patcher-install-supported-{}",
            std::process::id()
        ));
        struct Guard {
            old_local: Option<std::ffi::OsString>,
            base: PathBuf,
        }
        impl Drop for Guard {
            fn drop(&mut self) {
                if let Some(prev) = &self.old_local {
                    env::set_var("LOCALAPPDATA", prev);
                } else {
                    env::remove_var("LOCALAPPDATA");
                }
                let _ = fs::remove_dir_all(&self.base);
            }
        }
        let _guard = Guard {
            old_local: env::var_os("LOCALAPPDATA"),
            base: base.clone(),
        };
        let _ = fs::remove_dir_all(&base);
        let local = base.join("local");
        fs::create_dir_all(&local).unwrap();
        env::set_var("LOCALAPPDATA", &local);

        let target = base.join("Horizon Launcher").join("horizon-launcher.exe");
        let installed = install_supported_to(&target).unwrap();
        assert_eq!(
            hash_file(&installed).unwrap(),
            PAYLOAD_SHA.to_lowercase()
        );
        let saved = state(&installed).expect("state.json must be written");
        assert_eq!(saved["installed_sha256"].as_str(), Some(PAYLOAD_SHA.to_lowercase().as_str()));
        assert_eq!(saved["build_tag"].as_str(), Some(BUILD_TAG));

        // Simulate a newer/different official launcher already installed.
        fs::write(&installed, b"different upstream version").unwrap();
        let replaced = install_supported_to(&target).unwrap();
        assert_eq!(
            hash_file(&replaced).unwrap(),
            PAYLOAD_SHA.to_lowercase()
        );
        let leftovers: Vec<_> = fs::read_dir(replaced.parent().unwrap())
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name())
            .collect();
        assert_eq!(leftovers, [std::ffi::OsString::from("horizon-launcher.exe")]);

        // Re-running when already matching keeps state valid.
        let again = install_supported_to(&target).unwrap();
        assert_eq!(hash_file(&again).unwrap(), PAYLOAD_SHA.to_lowercase());
    }
    #[test]
    fn computes_sha256() {
        assert_eq!(
            hash_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }
}
