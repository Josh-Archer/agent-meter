use std::fs;
use std::process::Command;
use std::time::{Duration, SystemTime};

#[test]
fn selected_config_controls_document_staleness() {
    let tmp = tempfile::tempdir().unwrap();
    let config_home = tmp.path().join("config");
    fs::create_dir_all(config_home.join("agent-meter")).unwrap();
    let default = config_home.join("agent-meter/sources.json");
    let custom = tmp.path().join("custom.json");
    let state = tmp.path().join("state.json");

    let written = SystemTime::now() - Duration::from_secs(20 * 60);
    let timestamp: chrono::DateTime<chrono::Utc> = written.into();
    fs::write(
        &state,
        serde_json::json!({
            "schema_version": 1,
            "providers": [{
                "provider": "grok",
                "windows": [{"name": "weekly", "remaining_percent": 50}],
                "updated_at": timestamp.to_rfc3339(),
                "available": true,
                "stale": false
            }]
        })
        .to_string(),
    )
    .unwrap();
    fs::File::options()
        .write(true)
        .open(&state)
        .unwrap()
        .set_modified(written)
        .unwrap();

    let stale = |config: Option<&str>, env: Option<&str>| -> bool {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_agent-meter"));
        cmd.arg("--json")
            .arg("--state")
            .arg(&state)
            .env("HOME", tmp.path())
            .env("XDG_CONFIG_HOME", &config_home)
            .env("XDG_RUNTIME_DIR", tmp.path())
            .env("XDG_STATE_HOME", tmp.path())
            .env_remove("AGENT_METER_STATE_MAX_AGE_SECONDS");
        match config {
            Some("separate") => {
                cmd.arg("--config").arg(&custom);
            }
            Some("equals") => {
                cmd.arg(format!("--config={}", custom.display()));
            }
            _ => {}
        }
        if let Some(value) = env {
            cmd.env("AGENT_METER_STATE_MAX_AGE_SECONDS", value);
        }
        let out = cmd.output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        let value: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap();
        value["providers"][0]["stale"].as_bool().unwrap()
    };

    fs::write(&default, r#"{"refresh_seconds":1800}"#).unwrap();
    fs::write(&custom, r#"{"refresh_seconds":60}"#).unwrap();
    assert!(stale(Some("separate"), None));
    assert!(stale(Some("equals"), None));
    assert!(!stale(None, None));
    assert!(!stale(Some("separate"), Some("3600")));
    assert!(!stale(Some("separate"), Some("0")));

    fs::write(&default, r#"{"refresh_seconds":60}"#).unwrap();
    fs::write(&custom, r#"{"refresh_seconds":1800}"#).unwrap();
    assert!(!stale(Some("separate"), None));
    assert!(!stale(Some("equals"), None));
    assert!(stale(None, None));
    assert!(stale(Some("separate"), Some("10")));
}
