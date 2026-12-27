use horizon_launcher::instances::new_player_name_in;
use horizon_launcher::java_launch::{command, Launch};
use horizon_launcher::offline_java;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};

fn scratch(name: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "horizon-privacy-offline-{name}-{}",
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    root
}

fn put(path: &Path, text: &str) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, text).unwrap();
}

fn modern() -> Value {
    json!({
        "id": "1.21.4",
        "type": "release",
        "mainClass": "net.minecraft.client.main.Main",
        "assetIndex": {"id": "19"},
        "arguments": {
            "game": [
                "--username", "${auth_player_name}",
                "--version", "${version_name}",
                "--gameDir", "${game_directory}",
                "--assetsDir", "${assets_root}",
                "--assetIndex", "${assets_index_name}",
                "--uuid", "${auth_uuid}",
                "--accessToken", "${auth_access_token}",
                "--xuid", "${auth_xuid}",
                "--userType", "${user_type}"
            ],
            "jvm": [
                "-Djava.library.path=${natives_directory}",
                "-Dminecraft.launcher.brand=${launcher_name}",
                "-cp", "${classpath}"
            ]
        },
        "libraries": []
    })
}

#[test]
fn offline_java_uses_legacy_user_type() {
    let dir = scratch("offline-user-type");
    let p = offline_java::player("Notch").unwrap();
    let launch = Launch {
        minecraft: &dir.join("mc"),
        game_dir: &dir.join("game"),
        natives: &dir.join("natives"),
        java: &dir.join("java"),
        memory_mb: 1024,
        jvm_args: &[],
        player: &p,
        os: "windows",
        window: None,
        server: None,
    };
    let cmd = command(&modern(), &launch).unwrap();
    let args: Vec<String> = cmd
        .get_args()
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    let i = args.iter().position(|arg| arg == "--userType").unwrap();
    assert_eq!(args[i + 1], "legacy");
    let i = args.iter().position(|arg| arg == "--accessToken").unwrap();
    assert_eq!(args[i + 1], "0");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn a_new_player_name_replaces_the_kept_one_everywhere() {
    let root = scratch("newname");
    let (home, data) = (root.join("horizon"), root.join("launcher"));
    put(&home.join("saves/World/level.dat"), "world");
    put(&home.join("horizon-player.txt"), "name:Player123\n");
    let pack = horizon_port_pack::import::Pack {
        name: "Small Pack".into(),
        ..Default::default()
    };
    put(
        &home.join("ports/small-pack/pack.json"),
        &serde_json::to_string(&pack).unwrap(),
    );
    put(
        &home.join("ports/small-pack/home/saves/Modded/level.dat"),
        "modded",
    );
    put(
        &home.join("horizon-packs/cozy/pack.json"),
        r#"{"id":"cozy","name":"Cozy","version":"1.0.0","sha256":"00","mods":[]}"#,
    );
    put(
        &home.join("horizon-packs/cozy/home/saves/Cozy/level.dat"),
        "cozy",
    );
    // An own instance that has the old name, and one with no file yet.
    put(
        &home.join("instances/one/horizon-player.txt"),
        "name:Player123\n",
    );
    fs::create_dir_all(home.join("instances/two")).unwrap();
    let name = new_player_name_in(&home, &data).unwrap();
    assert_ne!(name, "Player123");
    assert!(name.starts_with("Player") && name.len() == 11);
    let kept = |home: &Path| fs::read_to_string(home.join("horizon-player.txt")).unwrap();
    for h in [
        &home,
        &home.join("instances/one"),
        &home.join("instances/two"),
        &home.join("ports/small-pack/home"),
        &home.join("horizon-packs/cozy/home"),
    ] {
        assert_eq!(kept(h), format!("name:{name}\n"), "{}", h.display());
    }
    let _ = fs::remove_dir_all(&root);
}
