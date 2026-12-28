//! Privacy-patcher tests for offline names, developer offline mode, and safe account saving.
use super::*;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::Arc;

const UUID: &str = "069a79f444e94726a5befca90e38aaf5";

struct Mock {
    owns_game: bool,
    log: Vec<(String, String)>,
}

fn mock(f: impl FnOnce(&mut Mock)) -> (Arc<Mutex<Mock>>, Endpoints) {
    let mut m = Mock {
        owns_game: true,
        log: Vec::new(),
    };
    f(&mut m);
    let m = Arc::new(Mutex::new(m));
    let shared = m.clone();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let base = format!("http://{}", listener.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { continue };
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            if reader.read_line(&mut line).is_err() {
                continue;
            }
            let mut parts = line.split_whitespace();
            let (method, path) = (
                parts.next().unwrap_or("").to_owned(),
                parts.next().unwrap_or("").to_owned(),
            );
            let mut length = 0usize;
            loop {
                let mut header = String::new();
                if reader.read_line(&mut header).unwrap_or(0) == 0 {
                    break;
                }
                let header = header.trim_end();
                if header.is_empty() {
                    break;
                }
                if let Some((k, v)) = header.split_once(':') {
                    if k.eq_ignore_ascii_case("content-length") {
                        length = v.trim().parse().unwrap_or(0);
                    }
                }
            }
            let mut body = vec![0; length];
            let _ = reader.read_exact(&mut body);
            let (status, text) = {
                let mut m = shared.lock().unwrap();
                if (method.as_str(), path.as_str()) != ("GET", "/") {
                    m.log.push((method.clone(), path.clone()));
                }
                let reply = match (method.as_str(), path.as_str()) {
                    ("POST", "/xbl") => json!({
                        "Token": "xbl-token",
                        "DisplayClaims": {"xui": [{"uhs": "uhs-1"}]}
                    }),
                    ("POST", "/xsts") => json!({
                        "Token": "xsts-token",
                        "DisplayClaims": {"xui": [{"uhs": "uhs-1", "xid": "2535400000000000"}]}
                    }),
                    ("POST", "/mc/launcher/login") => json!({
                        "access_token": "mc-token",
                        "token_type": "Bearer",
                        "expires_in": 86400
                    }),
                    ("GET", "/mc/entitlements/mcstore") => {
                        let items = if m.owns_game {
                            json!([
                                {"name": "product_minecraft", "signature": "x"},
                                {"name": "game_minecraft", "signature": "x"}
                            ])
                        } else {
                            json!([])
                        };
                        json!({"items": items, "signature": "x", "keyId": "1"})
                    }
                    ("GET", "/mc/minecraft/profile") => json!({
                        "id": UUID,
                        "name": "Notch",
                        "skins": [],
                        "capes": []
                    }),
                    _ => return,
                };
                (200u16, reply.to_string())
            };
            let _ = write!(
                stream,
                "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                text.len()
            );
        }
    });
    (
        m,
        Endpoints {
            microsoft: format!("{base}/ms"),
            xbox_user: format!("{base}/xbl"),
            xsts: format!("{base}/xsts"),
            minecraft: format!("{base}/mc"),
        },
    )
}

fn plain_account(uuid: &str, name: &str) -> Account {
    Account {
        uuid: uuid.into(),
        name: name.into(),
        skin: None,
        cape: None,
    }
}

fn secrets(token: &str, owns: bool) -> Secrets {
    Secrets {
        refresh_token: "ms-refresh-1".into(),
        sign_in_required: false,
        minecraft_token: token.into(),
        minecraft_expires_at: now() + 7200,
        xuid: None,
        owns,
        owns_checked_at: 0,
    }
}

fn signed_in(store: &MemoryStore, secrets: &Secrets) -> Accounts {
    let mut accounts = Accounts::default();
    accounts.add(store, plain_account(UUID, "Notch"), secrets).unwrap();
    accounts
}

#[test]
fn offline_names_play_only_beside_an_owner() {
    let store = MemoryStore::default();
    let mut accounts = Accounts::default();
    let refused = accounts.play_as_player(&store, Player::Offline("Builder_1".into()));
    assert_eq!(refused.unwrap_err(), OFFLINE_NEEDS_OWNER);
    assert!(accounts.offline.is_empty());
    let mut accounts = signed_in(&store, &secrets("mc-token", true));
    accounts
        .play_as_player(&store, Player::Offline("Builder_1".into()))
        .unwrap();
    // Signing the last owner out keeps the name, which no longer plays.
    accounts.remove(&store, UUID).unwrap();
    assert_eq!(accounts.offline, ["Builder_1"]);
    assert_eq!(accounts.player(), Player::Offline("Builder_1".into()));
    assert!(!accounts.has_owner(&store));
    let (_, ep) = mock(|_| {});
    assert!(launch(&ep, Some("test-client"), &store, &mut accounts).is_err());
    assert!(accounts
        .play_as_player(&store, Player::Offline("Builder_2".into()))
        .is_err());
}

#[test]
fn the_developer_option_off_is_the_owner_gate() {
    let store = MemoryStore::default();
    let mut accounts = Accounts::default();
    let refused = accounts.play_as_with(&store, Player::Offline("Builder_1".into()), false);
    assert_eq!(refused.unwrap_err(), OFFLINE_NEEDS_OWNER);
    assert_eq!(accounts, Accounts::default());
    let (_, ep) = mock(|m| m.owns_game = false);
    let refused = launch_for_game(&ep, Some("test-client"), &store, &mut accounts, false);
    assert_eq!(refused.unwrap_err(), NoOwner::default());
    let mut accounts = signed_in(&store, &secrets("mc-token", true));
    let refused = launch_for_game(&ep, Some("test-client"), &store, &mut accounts, false);
    assert_eq!(refused.unwrap_err(), NoOwner::default());
}

#[test]
fn the_developer_option_plays_offline_names_without_an_owner() {
    let store = MemoryStore::default();
    let mut accounts = Accounts::default();
    accounts
        .play_as_with(&store, Player::Offline("Builder_1".into()), true)
        .unwrap();
    assert_eq!(accounts.player(), Player::Offline("Builder_1".into()));
    assert_eq!(accounts.name_arg(), Some("Builder_1"));
    // The game starts offline: no request, no session, and no owner to download the game for.
    let (m, ep) = mock(|_| {});
    let pass = launch_for_game(&ep, Some("test-client"), &store, &mut accounts, true).unwrap();
    assert!(pass.session.is_none() && pass.owner.is_none() && pass.offline.is_none());
    assert!(m.lock().unwrap().log.is_empty());
    // Beside an account the services say doesn't own the game: the same, still no owner.
    let (_, ep) = mock(|m| m.owns_game = false);
    let mut accounts = signed_in(&store, &secrets("mc-token", true));
    accounts
        .play_as_with(&store, Player::Offline("Builder_1".into()), true)
        .unwrap();
    let pass = launch_for_game(&ep, Some("test-client"), &store, &mut accounts, true).unwrap();
    assert!(pass.session.is_none() && pass.owner.is_none());
    assert!(!accounts.has_owner(&store));
    // A real owner is still found and brings what it brings without the option.
    let (_, ep) = mock(|_| {});
    let mut accounts = signed_in(&store, &secrets("mc-token", true));
    let pass = launch_for_game(&ep, Some("test-client"), &store, &mut accounts, true).unwrap();
    assert_eq!(pass.owner.unwrap().0.name, "Notch");
}

#[test]
fn offline_names_switch_with_accounts() {
    let store = MemoryStore::default();
    store
        .set("abc", &serde_json::to_string(&secrets("t", true)).unwrap())
        .unwrap();
    let mut a = Accounts {
        accounts: vec![plain_account("abc", "Ludo")],
        selected: Some("abc".into()),
        ..Accounts::default()
    };
    assert_eq!(a.player(), Player::Microsoft("abc".into()));
    assert_eq!(a.name_arg(), None);
    a.play_as_player(&store, Player::Offline("Builder_1".into()))
        .unwrap();
    assert_eq!(a.player(), Player::Offline("Builder_1".into()));
    assert_eq!(a.name_arg(), Some("Builder_1"));
    // Kept once, as first written, whatever the case.
    a.play_as_player(&store, Player::Offline("builder_1".into()))
        .unwrap();
    assert_eq!(a.offline, ["Builder_1"]);
    assert_eq!(a.name_arg(), Some("Builder_1"));
    assert!(a.add_offline("no spaces").is_err());
    assert!(a.add_offline("ab").is_err());
    assert!(a.add_offline("seventeen_letters").is_err());
    a.play_as_player(&store, Player::Microsoft("abc".into())).unwrap();
    assert_eq!(a.name_arg(), None, "an account plays with its own name");
    assert!(a.play_as_player(&store, Player::Microsoft("zzz".into())).is_err());
    a.play_as_player(&store, Player::Offline("Builder_1".into()))
        .unwrap();
    // Forgetting drops the look and the name's skin and cape files too.
    let dir = std::env::temp_dir().join(format!("horizon-accounts-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let (skin, cape) = crate::skins::files(&dir, "builder_1");
    std::fs::write(&skin, b"skin").unwrap();
    std::fs::write(&cape, b"cape").unwrap();
    a.looks.insert(
        "builder_1".into(),
        crate::skins::Look {
            skin: true,
            cape: true,
            ..crate::skins::Look::default()
        },
    );
    a.remove_offline("BUILDER_1", &dir).unwrap();
    assert_eq!(a.player(), Player::GameName);
    assert!(a.looks.is_empty() && !skin.exists() && !cape.exists());
    let _ = std::fs::remove_dir_all(&dir);
    assert!(a.remove_offline("Builder_1", &dir).is_err());
    // An accounts.json from before offline names reads as it was, and writes nothing new.
    let old: Accounts = serde_json::from_str(r#"{"accounts":[],"selected":null}"#).unwrap();
    assert_eq!(old.player(), Player::GameName);
    assert_eq!(
        serde_json::to_string(&old).unwrap(),
        r#"{"accounts":[],"selected":null}"#
    );
}

#[test]
fn saving_keeps_offline_selection_and_skins_during_late_renewal() {
    let store = MemoryStore::default();
    let dir = std::env::temp_dir().join(format!("horizon-offline-safe-save-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let skins = dir.join("skins");
    std::fs::create_dir_all(&skins).unwrap();
    let (skin, cape) = crate::skins::files(&skins, "builder_1");
    std::fs::write(&skin, b"skin").unwrap();
    std::fs::write(&cape, b"cape").unwrap();
    let file = dir.join("accounts.json");
    let before = signed_in(&store, &secrets("mc-token", true));
    before.save_to(&file).unwrap();
    let renewed = Accounts::load_from(&file);
    let mut now = Accounts::load_from(&file);
    now.play_as_player(&store, Player::Offline("Builder_1".into())).unwrap();
    now.save_to(&file).unwrap();
    renewed.save_renewed_to(&store, &file).unwrap();
    let saved = Accounts::load_from(&file);
    assert_eq!(saved.player(), Player::Offline("Builder_1".into()));
    assert_eq!(std::fs::read(&skin).unwrap(), b"skin");
    assert_eq!(std::fs::read(&cape).unwrap(), b"cape");
    assert!(!file.with_extension(format!("json.{}.tmp", std::process::id())).exists());
    let _ = std::fs::remove_dir_all(&dir);
}
