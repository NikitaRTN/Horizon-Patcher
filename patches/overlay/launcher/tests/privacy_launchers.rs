use horizon_launcher::other_launchers::{in_folder, scan};
use horizon_launcher::sources::{known_folders, Folders, Os};
use serde_json::json;
use std::fs;
use std::path::{Path, PathBuf};

fn scratch(name: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "horizon-privacy-launchers-{name}-{}",
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&root);
    fs::create_dir_all(&root).unwrap();
    root
}

fn write(path: &Path, text: &str) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, text).unwrap();
}

#[test]
fn freesm_windows_instances_are_discovered() {
    let root = scratch("freesm-windows");
    let instance = root.join("FreesmLauncher/instances/example");
    write(&instance.join("instance.cfg"), "[General]\nname=Example\n");
    write(
        &instance.join("mmc-pack.json"),
        &json!({"components": [{"uid": "net.minecraft", "version": "26.4.1"}]}).to_string(),
    );
    fs::create_dir_all(instance.join("minecraft")).unwrap();
    let folders = Folders {
        home: root.clone(),
        data: root.clone(),
        config: root.clone(),
    };
    let found = scan(Os::Windows, &folders);
    assert!(found
        .iter()
        .any(|i| i.launcher == "Freesm Launcher" && i.name == "Example"));
    assert_eq!(in_folder(&instance, None)[0].launcher, "Freesm Launcher");
    let _ = fs::remove_dir_all(root);
}

#[test]
fn elyprism_windows_instances_are_discovered() {
    let root = scratch("elyprism-windows");
    let instance = root.join("ElyPrismLauncher/instances/example");
    write(&instance.join("instance.cfg"), "[General]\nname=Example\n");
    write(
        &instance.join("mmc-pack.json"),
        &json!({"components": [{"uid": "net.minecraft", "version": "26.3"}]}).to_string(),
    );
    fs::create_dir_all(instance.join("minecraft")).unwrap();
    let folders = Folders {
        home: root.clone(),
        data: root.clone(),
        config: root.clone(),
    };
    let found = scan(Os::Windows, &folders);
    assert!(found
        .iter()
        .any(|i| i.launcher == "ElyPrism" && i.name == "Example"));
    assert_eq!(in_folder(&instance, None)[0].launcher, "ElyPrism");
    let _ = fs::remove_dir_all(root);
}

#[test]
fn elyprism_and_freesm_windows_folders_are_known() {
    let folders = Folders {
        home: PathBuf::from("C:/Users/r"),
        data: PathBuf::from("C:/Users/r/AppData/Roaming"),
        config: PathBuf::from("C:/Users/r/AppData/Roaming"),
    };
    let got: Vec<String> = known_folders(Os::Windows, &folders)
        .into_iter()
        .map(|(name, path)| format!("{name}: {}", path.display().to_string().replace('\\', "/")))
        .collect();
    assert!(got.contains(&"ElyPrism: C:/Users/r/AppData/Roaming/ElyPrismLauncher".into()));
    assert!(got.contains(&"Freesm Launcher: C:/Users/r/AppData/Roaming/FreesmLauncher".into()));
}
