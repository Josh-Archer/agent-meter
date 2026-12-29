use agent_meter::usage::{self, GroupBy, UsagePaths, UsageReport};
use agent_meter::{read_state, runtime_state_path, stable_state_path, AgentMeterState, JsonOutput};
use chrono::{DateTime, Utc};
use std::fs;
use std::path::{Path, PathBuf};

fn load_json_output(
    custom_state: Option<&Path>,
    config_path: Option<&Path>,
) -> Result<JsonOutput, String> {
    let config_path = config_path
        .map(Path::to_path_buf)
        .unwrap_or_else(sources_config_path);
    let mut output = load_json_output_inner(custom_state, &config_path)?;
    attach_forecasts(&mut output, &config_path, Utc::now());
    Ok(output)
}

/// Best-effort: attach quota forecasts from the daemon's usage history when
/// forecasting is enabled in `sources.json`. Uses the same `forecast` section
/// the daemon reads: the configured `history_path` and `stale_after_seconds`.
/// A disabled or unreadable config, or a missing or unreadable history,
/// leaves the output unchanged.
fn attach_forecasts(output: &mut JsonOutput, config_path: &Path, now: chrono::DateTime<Utc>) {
    let Ok(config) = agent_meter::forecast::load_forecast_config(config_path) else {
        return;
    };
    if !config.enabled {
        return;
    }
    let Ok(history) = agent_meter::forecast::load_history(&config.resolved_history_path()) else {
        return;
    };
    if history.windows.is_empty() {
        return;
    }
    let forecasts =
        agent_meter::forecast::forecasts_for_json(&history, now, config.stale_after_seconds);
    output.attach_forecasts(&forecasts);
}

fn load_json_output_inner(
    custom_state: Option<&Path>,
    config_path: &Path,
) -> Result<JsonOutput, String> {
    let max_age = state_max_age_seconds_from(
        std::env::var("AGENT_METER_STATE_MAX_AGE_SECONDS").ok(),
        fs::read_to_string(config_path).ok(),
    );
    load_json_output_at(
        custom_state,
        &runtime_state_path(),
        &stable_state_path(),
        Utc::now(),
        max_age,
    )
}

/// Default refresh interval of `agent-meterd` when `sources.json` does not set one.
const DEFAULT_REFRESH_SECONDS: u64 = 60;
/// Lower bound on the document age that marks a state file as left behind.
const MIN_STATE_MAX_AGE_SECONDS: u64 = 600;

fn sources_config_path() -> PathBuf {
    dirs::config_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("agent-meter/sources.json")
}

/// How old a state document may get before its providers are reported stale.
///
/// `AGENT_METER_STATE_MAX_AGE_SECONDS` wins when it is a whole number; `0`
/// disables the check. Otherwise the bound is three daemon refresh intervals
/// (from `sources.json`, default 60s), and never less than 10 minutes.
fn state_max_age_seconds_from(env: Option<String>, config: Option<String>) -> Option<u64> {
    if let Some(raw) = env {
        match raw.trim().parse::<u64>() {
            Ok(0) => return None,
            Ok(secs) => return Some(secs),
            Err(_) => eprintln!(
                "agent-meter: ignoring AGENT_METER_STATE_MAX_AGE_SECONDS={raw:?}; expected whole seconds"
            ),
        }
    }
    let refresh = config
        .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
        .and_then(|value| value.get("refresh_seconds").and_then(|v| v.as_u64()))
        .filter(|secs| *secs > 0)
        .unwrap_or(DEFAULT_REFRESH_SECONDS);
    Some(refresh.saturating_mul(3).max(MIN_STATE_MAX_AGE_SECONDS))
}

/// A parsed state document and the newest evidence of when it was written.
struct LoadedState {
    output: JsonOutput,
    written_at: Option<DateTime<Utc>>,
}

fn file_mtime(path: &Path) -> Option<DateTime<Utc>> {
    fs::metadata(path)
        .and_then(|meta| meta.modified())
        .ok()
        .map(DateTime::<Utc>::from)
}

fn newest(a: Option<DateTime<Utc>>, b: Option<DateTime<Utc>>) -> Option<DateTime<Utc>> {
    match (a, b) {
        (Some(a), Some(b)) => Some(a.max(b)),
        (a, b) => a.or(b),
    }
}

fn from_daemon_state(state: &AgentMeterState, path: &Path) -> LoadedState {
    LoadedState {
        output: JsonOutput::from_state(state),
        written_at: newest(Some(state.generated_at), file_mtime(path)),
    }
}

/// Parse a public `JsonOutput` or an internal daemon state document.
/// `JsonOutput` has no `generated_at`, so its file mtime dates it.
fn parse_document(content: &str, path: &Path) -> Option<LoadedState> {
    if let Ok(output) = serde_json::from_str::<JsonOutput>(content) {
        return Some(LoadedState {
            output,
            written_at: file_mtime(path),
        });
    }
    serde_json::from_str::<AgentMeterState>(content)
        .ok()
        .map(|state| from_daemon_state(&state, path))
}

fn read_document_at(
    custom_state: Option<&Path>,
    runtime: &Path,
    stable: &Path,
) -> Result<LoadedState, String> {
    if let Some(path) = custom_state {
        if let Ok(state) = read_state(path) {
            return Ok(from_daemon_state(&state, path));
        }
        let content = fs::read_to_string(path)
            .map_err(|e| format!("reading state from {}: {e}", path.display()))?;
        return parse_document(&content, path)
            .ok_or_else(|| format!("failed to parse state document from {}", path.display()));
    }

    if runtime.exists() {
        if let Ok(state) = read_state(runtime) {
            return Ok(from_daemon_state(&state, runtime));
        }
    }

    if stable.exists() {
        if let Ok(content) = fs::read_to_string(stable) {
            if let Some(loaded) = parse_document(&content, stable) {
                return Ok(loaded);
            }
        }
    }

    Err(format!("reading state from {}", runtime.display()))
}

/// The daemon rewrites its state on every refresh. A document older than
/// `max_age_secs` means agent-meterd stopped, so every provider that still
/// looks available is reported stale. Its numbers and `updated_at` are kept.
fn mark_left_behind_state_stale(
    loaded: &mut LoadedState,
    now: DateTime<Utc>,
    max_age_secs: Option<u64>,
) {
    let (Some(max_age), Some(written_at)) = (max_age_secs, loaded.written_at) else {
        return;
    };
    let age = now.signed_duration_since(written_at).num_seconds();
    if age <= i64::try_from(max_age).unwrap_or(i64::MAX) {
        return;
    }
    for provider in &mut loaded.output.providers {
        if provider.available {
            provider.stale = true;
        }
    }
}

fn load_json_output_at(
    custom_state: Option<&Path>,
    runtime: &Path,
    stable: &Path,
    now: DateTime<Utc>,
    max_age_secs: Option<u64>,
) -> Result<JsonOutput, String> {
    let mut loaded = read_document_at(custom_state, runtime, stable)?;
    mark_left_behind_state_stale(&mut loaded, now, max_age_secs);
    Ok(loaded.output)
}

#[derive(Debug, PartialEq, Eq)]
enum CliAction {
    Help,
    Json {
        state: Option<PathBuf>,
        config: Option<PathBuf>,
    },
    Gui,
}

fn parse_cli_args(args: &[String]) -> Result<CliAction, String> {
    let mut json = false;
    let mut help = false;
    let mut custom_state = None;
    let mut config_path = None;
    let mut index = 0;

    while index < args.len() {
        let arg = &args[index];
        match arg.as_str() {
            "--json" => {
                json = true;
            }
            "--help" | "-h" => {
                help = true;
            }
            "--state" => {
                index += 1;
                let value = args
                    .get(index)
                    .filter(|v| !v.is_empty())
                    .ok_or_else(|| "--state needs a value".to_string())?;
                custom_state = Some(PathBuf::from(value));
            }
            "--config" => {
                index += 1;
                let value = args
                    .get(index)
                    .filter(|v| !v.is_empty())
                    .ok_or_else(|| "--config needs a value".to_string())?;
                config_path = Some(PathBuf::from(value));
            }
            other => {
                if let Some(value) = other.strip_prefix("--state=") {
                    if value.is_empty() {
                        return Err("--state needs a value".to_string());
                    }
                    custom_state = Some(PathBuf::from(value));
                } else if let Some(value) = other.strip_prefix("--config=") {
                    if value.is_empty() {
                        return Err("--config needs a value".to_string());
                    }
                    config_path = Some(PathBuf::from(value));
                } else {
                    return Err(format!("unknown argument {other}"));
                }
            }
        }
        index += 1;
    }

    if help {
        return Ok(CliAction::Help);
    }
    if json {
        return Ok(CliAction::Json {
            state: custom_state,
            config: config_path,
        });
    }
    Ok(CliAction::Gui)
}

fn main() {
    // `usage` is a separate document from quota state. Handle it before the
    // quota --json path and before GTK, including `agent-meter usage --json`.
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(String::as_str) == Some("usage") {
        match usage_main(&args[2..]) {
            Ok(report) => {
                println!("{}", serde_json::to_string_pretty(&report).unwrap());
            }
            Err(err) => {
                eprintln!("agent-meter: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    match parse_cli_args(&args[1..]) {
        Ok(CliAction::Json { state, config }) => {
            match load_json_output(state.as_deref(), config.as_deref()) {
                Ok(output) => {
                    println!("{}", serde_json::to_string_pretty(&output).unwrap());
                }
                Err(err) => {
                    eprintln!("agent-meter: {err}");
                    std::process::exit(1);
                }
            }
        }
        Ok(CliAction::Help) => {
            println!(
                "Usage: agent-meter [OPTIONS]\n       agent-meter usage --json [--since 24h] [--by harness|model|host]\n\nOptions:\n  --json          Output provider state as JSON to stdout\n  --state <PATH>  Read quota state from a custom path\n  --config <PATH> Daemon config for forecasts and staleness (default $XDG_CONFIG_HOME/agent-meter/sources.json)\n  -h, --help      Print help\n\nUsage events are not part of state.json. `agent-meter usage --json` reads the\nlocal usage store. --since accepts 24h, 7d, 30m, or an RFC3339 timestamp.\n--usage-dir overrides $XDG_STATE_HOME/agent-meter."
            );
        }
        Ok(CliAction::Gui) => {
            gui_main();
        }
        Err(err) => {
            eprintln!("agent-meter: {err}");
            std::process::exit(1);
        }
    }
}

#[cfg(feature = "desktop")]
fn gui_main() {
    gui::run();
}

#[cfg(not(feature = "desktop"))]
fn gui_main() {
    eprintln!(
        "agent-meter: built without desktop feature; use --json or rebuild with --features desktop"
    );
    std::process::exit(1);
}

#[cfg(feature = "desktop")]
mod gui {
    use agent_meter::{read_state, runtime_state_path, AgentMeterState, ProviderState};
    use gtk::prelude::*;
    use gtk::{gdk, glib};

    fn style_for(percent: f32, status: &str) -> &'static str {
        if status != "fresh" {
            "dim"
        } else if percent <= 15.0 {
            "critical"
        } else if percent <= 35.0 {
            "warning"
        } else {
            "good"
        }
    }

    fn provider_card(provider: &ProviderState) -> gtk::Box {
        let card = gtk::Box::builder()
            .orientation(gtk::Orientation::Vertical)
            .spacing(8)
            .css_classes(["provider-card"])
            .build();
        let heading = gtk::Box::builder()
            .orientation(gtk::Orientation::Horizontal)
            .spacing(8)
            .build();
        let name = gtk::Label::builder()
            .label(&provider.label)
            .xalign(0.0)
            .hexpand(true)
            .css_classes(["provider-name"])
            .build();
        heading.append(&name);
        let availability = gtk::Label::builder()
            .label(&provider.status)
            .css_classes([style_for(
                provider.most_constrained_percent(),
                &provider.status,
            )])
            .build();
        heading.append(&availability);
        card.append(&heading);
        for window in &provider.windows {
            let row = gtk::Box::builder()
                .orientation(gtk::Orientation::Horizontal)
                .spacing(8)
                .build();
            row.append(
                &gtk::Label::builder()
                    .label(&window.label)
                    .width_chars(8)
                    .xalign(0.0)
                    .build(),
            );
            let Some(percent) = window.remaining_percent else {
                row.append(
                    &gtk::Label::builder()
                        .label("—")
                        .hexpand(true)
                        .xalign(0.0)
                        .build(),
                );
                card.append(&row);
                continue;
            };
            let bar = gtk::ProgressBar::builder()
                .fraction((percent / 100.0).into())
                .hexpand(true)
                .css_classes([style_for(percent, &provider.status)])
                .build();
            row.append(&bar);
            let reset = window.reset_label.as_deref().unwrap_or("no reset time");
            row.append(
                &gtk::Label::builder()
                    .label(format!("{:>3.0}%  {reset}", percent))
                    .xalign(1.0)
                    .build(),
            );
            card.append(&row);
        }
        if let Some(detail) = &provider.detail {
            card.append(
                &gtk::Label::builder()
                    .label(detail)
                    .xalign(0.0)
                    .wrap(true)
                    .css_classes(["detail"])
                    .build(),
            );
        }
        card
    }

    fn render(content: &gtk::Box, state: Result<AgentMeterState, anyhow::Error>) {
        while let Some(child) = content.first_child() {
            content.remove(&child);
        }
        if let Some(today) = agent_meter::usage::current_today_label() {
            content.append(
                &gtk::Label::builder()
                    .label(&today)
                    .xalign(0.0)
                    .css_classes(["detail"])
                    .build(),
            );
        }
        match state {
            Ok(state) => {
                for provider in &state.providers {
                    content.append(&provider_card(provider));
                }
                content.append(
                    &gtk::Label::builder()
                        .label(format!(
                            "Updated {}",
                            state.generated_at.format("%H:%M UTC")
                        ))
                        .xalign(0.0)
                        .css_classes(["detail"])
                        .build(),
                );
            }
            Err(error) => content.append(
                &gtk::Label::builder()
                    .label(format!("Waiting for Agent Meter daemon: {error}"))
                    .wrap(true)
                    .build(),
            ),
        }
    }

    pub fn run() {
        let app = gtk::Application::builder()
            .application_id("org.agentmeter.Widget")
            .build();
        app.connect_startup(|_| {
        let provider = gtk::CssProvider::new();
        provider.load_from_data(".provider-card { background: #24252b; border-radius: 12px; padding: 14px; } .provider-name { font-weight: 700; } .detail, .dim { color: #a8adb9; } .good { color: #3ddc97; } .warning { color: #ffbe55; } .critical { color: #ff6978; } window { background: #17181d; color: #f2f2f5; }");
        gtk::style_context_add_provider_for_display(&gdk::Display::default().expect("display"), &provider, gtk::STYLE_PROVIDER_PRIORITY_APPLICATION);
    });
        app.connect_activate(|app| {
            let window = gtk::ApplicationWindow::builder()
                .application(app)
                .title("Agent Meter")
                .default_width(500)
                .default_height(430)
                .decorated(false)
                .resizable(false)
                .build();
            let root = gtk::Box::builder()
                .orientation(gtk::Orientation::Vertical)
                .spacing(12)
                .margin_top(16)
                .margin_bottom(16)
                .margin_start(16)
                .margin_end(16)
                .build();
            root.append(
                &gtk::Label::builder()
                    .label("Agent capacity")
                    .xalign(0.0)
                    .css_classes(["title-2"])
                    .build(),
            );
            let content = gtk::Box::builder()
                .orientation(gtk::Orientation::Vertical)
                .spacing(10)
                .build();
            root.append(&content);
            window.set_child(Some(&root));
            let state_path = runtime_state_path();
            render(&content, read_state(&state_path));
            glib::timeout_add_seconds_local(20, move || {
                render(&content, read_state(&state_path));
                glib::ControlFlow::Continue
            });
            window.present();
        });
        app.run();
    }
} // mod gui

fn usage_main(args: &[String]) -> Result<UsageReport, String> {
    if args.iter().any(|arg| arg == "--help" || arg == "-h") {
        println!(
            "Usage: agent-meter usage --json [--since 24h] [--by harness|model|host] [--usage-dir PATH]\n\nReads cumulative session snapshots from the local usage store.\n--json is accepted and is the only output format.\n--since is a duration (30s, 15m, 24h, 7d, 2w) or an RFC3339 timestamp.\n--by groups totals by harness, model, or host."
        );
        std::process::exit(0);
    }
    let mut since_spec = None;
    let mut by_spec = None;
    let mut usage_dir = None;
    let mut index = 0;
    while index < args.len() {
        let arg = &args[index];
        if arg == "--json" {
            index += 1;
            continue;
        }
        let (flag, inline) = arg
            .split_once('=')
            .map(|(flag, value)| (flag, Some(value.to_owned())))
            .unwrap_or((arg.as_str(), None));
        let value = match flag {
            "--since" | "--by" | "--usage-dir" => {
                if let Some(value) = inline {
                    value
                } else {
                    index += 1;
                    args.get(index)
                        .cloned()
                        .ok_or_else(|| format!("{flag} needs a value"))?
                }
            }
            other => return Err(format!("unknown argument {other}")),
        };
        match flag {
            "--since" => since_spec = Some(value),
            "--by" => by_spec = Some(value),
            "--usage-dir" => usage_dir = Some(PathBuf::from(value)),
            _ => unreachable!(),
        }
        index += 1;
    }
    let paths = match usage_dir {
        Some(dir) => UsagePaths::from_root(dir),
        None => UsagePaths::from_env(),
    };
    let store = usage::UsageStore::open(paths).map_err(|err| err.to_string())?;
    let since = match since_spec {
        Some(spec) => Some(usage::parse_since(&spec, Utc::now()).map_err(|err| err)?),
        None => None,
    };
    let group_by = match by_spec {
        Some(spec) => Some(GroupBy::parse(&spec)?),
        None => None,
    };
    Ok(store.query(since, group_by))
}

#[cfg(test)]
mod tests {
    use super::*;
    use agent_meter::{write_json_output, write_state, ProviderState, UsageWindow, STATE_VERSION};
    use chrono::Utc;

    #[test]
    fn load_json_output_from_custom_path() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("state.json");
        let state = AgentMeterState {
            version: STATE_VERSION,
            generated_at: Utc::now(),
            providers: vec![ProviderState {
                id: "codex".into(),
                label: "Codex".into(),
                icon: "codex".into(),
                windows: vec![UsageWindow {
                    id: "five_hour".into(),
                    label: "5 hours".into(),
                    remaining_percent: Some(80.0),
                    resets_at: None,
                    reset_label: None,
                }],
                status: "fresh".into(),
                detail: None,
                usage_url: None,
                reason: None,
                updated_at: None,
            }],
        };
        write_state(&path, &state).unwrap();
        let missing_config = tmp.path().join("no-sources.json");
        let loaded = load_json_output(Some(&path), Some(&missing_config)).unwrap();
        assert_eq!(loaded.schema_version, 1);
        assert_eq!(loaded.providers[0].provider, "codex");
        assert_eq!(loaded.providers[0].windows[0].remaining_percent, Some(80.0));
    }

    #[test]
    fn load_json_output_falls_back_to_stable_state() {
        let tmp = tempfile::tempdir().unwrap();
        let runtime = tmp.path().join("runtime").join("state.json");
        let stable = tmp
            .path()
            .join("state")
            .join("agent-meter")
            .join("state.json");

        let state = AgentMeterState {
            version: STATE_VERSION,
            generated_at: Utc::now(),
            providers: vec![ProviderState {
                id: "muse".into(),
                label: "Muse".into(),
                icon: "generic".into(),
                windows: vec![UsageWindow {
                    id: "weekly".into(),
                    label: "Weekly".into(),
                    remaining_percent: Some(92.0),
                    resets_at: None,
                    reset_label: None,
                }],
                status: "fresh".into(),
                detail: None,
                usage_url: None,
                reason: None,
                updated_at: None,
            }],
        };
        // Write only stable state, leaving runtime absent.
        write_json_output(&stable, &state).unwrap();

        let loaded = load_json_output_at(None, &runtime, &stable, Utc::now(), Some(600)).unwrap();
        assert_eq!(loaded.providers[0].provider, "muse");
        assert_eq!(loaded.providers[0].windows[0].remaining_percent, Some(92.0));
        assert!(loaded.providers[0].available);
        assert!(!loaded.providers[0].stale);
    }

    fn forecast_fixture(root: &Path, now: chrono::DateTime<Utc>, age_secs: i64) -> PathBuf {
        use agent_meter::forecast::{UsageHistory, UsageObservation, HISTORY_VERSION};
        let mut history = UsageHistory {
            version: HISTORY_VERSION,
            windows: Vec::new(),
        };
        let newest = now - chrono::Duration::seconds(age_secs);
        for (i, remaining) in [80.0f32, 75.0, 70.0, 65.0].into_iter().enumerate() {
            agent_meter::forecast::record_observation(
                &mut history,
                "codex",
                "five_hour",
                UsageObservation {
                    observed_at: newest - chrono::Duration::seconds(600 * (3 - i as i64)),
                    remaining_percent: remaining,
                    resets_at: Some(now + chrono::Duration::hours(10)),
                },
                288,
            );
        }
        let path = root.join("custom").join("usage-history.json");
        agent_meter::forecast::save_history(&path, &history).unwrap();
        path
    }

    fn codex_output() -> JsonOutput {
        JsonOutput::from_state(&AgentMeterState {
            version: STATE_VERSION,
            generated_at: Utc::now(),
            providers: vec![ProviderState {
                id: "codex".into(),
                label: "Codex".into(),
                icon: "codex".into(),
                windows: vec![UsageWindow {
                    id: "five_hour".into(),
                    label: "5 hours".into(),
                    remaining_percent: Some(65.0),
                    resets_at: None,
                    reset_label: None,
                }],
                status: "fresh".into(),
                detail: None,
                usage_url: None,
                reason: None,
                updated_at: None,
            }],
        })
    }

    fn write_config(root: &Path, forecast: serde_json::Value) -> PathBuf {
        let path = root.join("sources.json");
        let doc = serde_json::json!({"refresh_seconds": 900, "forecast": forecast, "sources": []});
        fs::write(&path, serde_json::to_vec(&doc).unwrap()).unwrap();
        path
    }

    #[test]
    fn forecasts_follow_configured_history_path_and_staleness() {
        let tmp = tempfile::tempdir().unwrap();
        let now = Utc::now();
        // Newest observation is 20 minutes old: stale at the 600 s default,
        // fresh under a configured 3600 s bound.
        let history = forecast_fixture(tmp.path(), now, 1200);
        let config = write_config(
            tmp.path(),
            serde_json::json!({
                "enabled": true,
                "stale_after_seconds": 3600,
                "history_path": history,
            }),
        );
        let mut output = codex_output();
        attach_forecasts(&mut output, &config, now);
        let forecast = output.providers[0].windows[0]
            .forecast
            .as_ref()
            .expect("forecast from the configured history_path");
        let value = serde_json::to_value(forecast).unwrap();
        assert_eq!(value["status"], "ok");
        assert_eq!(value["depleting"], true);
        assert_eq!(value["observation_count"], 4);
    }

    #[test]
    fn forecasts_use_default_staleness_when_unset() {
        let tmp = tempfile::tempdir().unwrap();
        let now = Utc::now();
        let history = forecast_fixture(tmp.path(), now, 1200);
        let config = write_config(
            tmp.path(),
            serde_json::json!({"enabled": true, "history_path": history}),
        );
        let mut output = codex_output();
        attach_forecasts(&mut output, &config, now);
        let value = serde_json::to_value(output.providers[0].windows[0].forecast.as_ref().unwrap())
            .unwrap();
        assert_eq!(value["status"], "stale");
    }

    #[test]
    fn no_forecasts_when_forecasting_is_disabled_or_unconfigured() {
        let tmp = tempfile::tempdir().unwrap();
        let now = Utc::now();
        let history = forecast_fixture(tmp.path(), now, 0);

        // Explicitly disabled, even though history exists.
        let config = write_config(
            tmp.path(),
            serde_json::json!({"enabled": false, "history_path": history}),
        );
        let mut output = codex_output();
        attach_forecasts(&mut output, &config, now);
        assert!(output.providers[0].windows[0].forecast.is_none());

        // No sources.json: the daemon defaults to disabled.
        let mut output = codex_output();
        attach_forecasts(&mut output, &tmp.path().join("missing.json"), now);
        assert!(output.providers[0].windows[0].forecast.is_none());

        // Malformed forecast section: best-effort, no forecasts, no error.
        let bad = tmp.path().join("bad.json");
        fs::write(&bad, br#"{"forecast": {"enabled": "yes"}}"#).unwrap();
        let mut output = codex_output();
        attach_forecasts(&mut output, &bad, now);
        assert!(output.providers[0].windows[0].forecast.is_none());
    }

    fn provider(id: &str, status: &str, percent: Option<f32>) -> ProviderState {
        ProviderState {
            id: id.into(),
            label: id.into(),
            icon: id.into(),
            windows: vec![UsageWindow {
                id: "weekly".into(),
                label: "Weekly".into(),
                remaining_percent: percent,
                resets_at: None,
                reset_label: None,
            }],
            status: status.into(),
            detail: None,
            usage_url: None,
            reason: None,
            updated_at: None,
        }
    }

    fn set_mtime(path: &Path, when: DateTime<Utc>) {
        let file = fs::File::options().write(true).open(path).unwrap();
        file.set_modified(std::time::SystemTime::from(when))
            .unwrap();
    }

    #[test]
    fn runtime_state_left_by_a_stopped_daemon_is_reported_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let runtime = tmp.path().join("runtime").join("state.json");
        let stable = tmp.path().join("state").join("state.json");
        let written = Utc::now() - chrono::Duration::days(2);
        let state = AgentMeterState {
            version: STATE_VERSION,
            generated_at: written,
            providers: vec![
                provider("codex", "fresh", Some(72.0)),
                provider("grok", "unavailable", None),
            ],
        };
        write_state(&runtime, &state).unwrap();
        set_mtime(&runtime, written);

        let loaded = load_json_output_at(None, &runtime, &stable, Utc::now(), Some(600)).unwrap();
        let codex = &loaded.providers[0];
        assert!(codex.available);
        assert!(codex.stale, "a 2-day-old fresh reading must come out stale");
        assert_eq!(codex.windows[0].remaining_percent, Some(72.0));
        // Unavailable providers are never stale, per the documented schema.
        assert!(!loaded.providers[1].available);
        assert!(!loaded.providers[1].stale);

        // Disabling the check (max age 0 -> None) keeps the daemon's status.
        let unchecked = load_json_output_at(None, &runtime, &stable, Utc::now(), None).unwrap();
        assert!(!unchecked.providers[0].stale);
    }

    #[test]
    fn recent_runtime_state_is_not_marked_stale() {
        let tmp = tempfile::tempdir().unwrap();
        let runtime = tmp.path().join("runtime").join("state.json");
        let stable = tmp.path().join("state").join("state.json");
        let now = Utc::now();
        let state = AgentMeterState {
            version: STATE_VERSION,
            generated_at: now - chrono::Duration::seconds(90),
            providers: vec![provider("codex", "fresh", Some(72.0))],
        };
        write_state(&runtime, &state).unwrap();
        set_mtime(&runtime, now - chrono::Duration::seconds(90));
        let loaded = load_json_output_at(None, &runtime, &stable, now, Some(600)).unwrap();
        assert!(!loaded.providers[0].stale);
    }

    #[test]
    fn aged_stable_json_output_is_dated_by_file_mtime() {
        let tmp = tempfile::tempdir().unwrap();
        let runtime = tmp.path().join("runtime").join("state.json");
        let stable = tmp
            .path()
            .join("state")
            .join("agent-meter")
            .join("state.json");
        let state = AgentMeterState {
            version: STATE_VERSION,
            generated_at: Utc::now(),
            providers: vec![provider("muse", "fresh", Some(92.0))],
        };
        write_json_output(&stable, &state).unwrap();
        set_mtime(&stable, Utc::now() - chrono::Duration::hours(3));

        let loaded = load_json_output_at(None, &runtime, &stable, Utc::now(), Some(600)).unwrap();
        assert!(loaded.providers[0].available);
        assert!(loaded.providers[0].stale);

        // The same file passed with --state is checked the same way.
        let custom =
            load_json_output_at(Some(&stable), &runtime, &stable, Utc::now(), Some(600)).unwrap();
        assert!(custom.providers[0].stale);
    }

    #[test]
    fn state_max_age_follows_env_then_refresh_interval() {
        assert_eq!(state_max_age_seconds_from(None, None), Some(600));
        assert_eq!(
            state_max_age_seconds_from(None, Some(r#"{"refresh_seconds": 900}"#.into())),
            Some(2700)
        );
        assert_eq!(
            state_max_age_seconds_from(None, Some(r#"{"refresh_seconds": 30}"#.into())),
            Some(600)
        );
        assert_eq!(
            state_max_age_seconds_from(None, Some("not json".into())),
            Some(600)
        );
        assert_eq!(
            state_max_age_seconds_from(Some("120".into()), None),
            Some(120)
        );
        assert_eq!(state_max_age_seconds_from(Some("0".into()), None), None);
        assert_eq!(
            state_max_age_seconds_from(
                Some("soon".into()),
                Some(r#"{"refresh_seconds": 900}"#.into())
            ),
            Some(2700)
        );
    }

    #[test]
    fn usage_command_reads_the_store_without_touching_quota_state() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("agent-meter");
        let mut store = usage::UsageStore::open(UsagePaths::from_root(&root)).unwrap();
        let host = "homelabdesktop";
        let harness = "claude";
        let session = "session-1";
        let seq = 2u64;
        let observed_at = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let event = serde_json::json!({
            "schema": "agent-meter.usage-event/v1",
            "idempotency_key": usage::canonical_idempotency_key(host, harness, session, seq),
            "kind": "session_snapshot",
            "host": host,
            "harness": harness,
            "harness_version": "2.1.321",
            "session_id": session,
            "seq": seq,
            "observed_at": observed_at,
            "started_at": null,
            "ended_at": null,
            "duration_ms": 45000,
            "models": [{
                "model": "claude-opus-5-5",
                "input_tokens": 1200,
                "output_tokens": 340,
                "cache_read_tokens": 80,
                "cache_write_tokens": 0,
                "reasoning_tokens": null,
                "requests": 2,
                "cost_usd": null,
                "cost_source": "none"
            }],
            "source": "hook:Stop+transcript",
            "dispatch_run_id": null,
            "repo": null
        });
        store
            .accept_payload(&serde_json::to_vec(&event).unwrap(), None)
            .unwrap();
        drop(store);

        let report = usage_main(&[
            "--json".into(),
            "--usage-dir".into(),
            root.display().to_string(),
            "--since".into(),
            "24h".into(),
            "--by".into(),
            "harness".into(),
        ])
        .unwrap();
        assert_eq!(report.schema, "agent-meter.usage-report/v1");
        assert_eq!(report.sessions, 1);
        assert_eq!(report.group_by.as_deref(), Some("harness"));
        assert_eq!(report.totals.input_tokens, Some(1200));
        assert_eq!(report.groups[0].key, "claude");
        assert!(!root.join("state.json").exists());
    }

    fn s(items: &[&str]) -> Vec<String> {
        items.iter().map(|item| (*item).to_string()).collect()
    }

    #[test]
    fn parse_cli_args_supports_json_state_and_config_forms() {
        assert_eq!(
            parse_cli_args(&s(&["--json"])),
            Ok(CliAction::Json {
                state: None,
                config: None,
            })
        );
        assert_eq!(
            parse_cli_args(&s(&["--json", "--state", "/tmp/state.json"])),
            Ok(CliAction::Json {
                state: Some(PathBuf::from("/tmp/state.json")),
                config: None,
            })
        );
        assert_eq!(
            parse_cli_args(&s(&["--json", "--state=/tmp/state.json"])),
            Ok(CliAction::Json {
                state: Some(PathBuf::from("/tmp/state.json")),
                config: None,
            })
        );
        assert_eq!(
            parse_cli_args(&s(&["--state=/tmp/state.json", "--json"])),
            Ok(CliAction::Json {
                state: Some(PathBuf::from("/tmp/state.json")),
                config: None,
            })
        );
        assert_eq!(
            parse_cli_args(&s(&["--json", "--config", "/tmp/sources.json"])),
            Ok(CliAction::Json {
                state: None,
                config: Some(PathBuf::from("/tmp/sources.json")),
            })
        );
        assert_eq!(
            parse_cli_args(&s(&[
                "--json",
                "--state=/tmp/state.json",
                "--config=/tmp/sources.json"
            ])),
            Ok(CliAction::Json {
                state: Some(PathBuf::from("/tmp/state.json")),
                config: Some(PathBuf::from("/tmp/sources.json")),
            })
        );
    }

    #[test]
    fn parse_cli_args_supports_help_and_default_gui() {
        assert_eq!(parse_cli_args(&s(&[])), Ok(CliAction::Gui));
        assert_eq!(parse_cli_args(&s(&["--help"])), Ok(CliAction::Help));
        assert_eq!(parse_cli_args(&s(&["-h"])), Ok(CliAction::Help));
    }

    #[test]
    fn parse_cli_args_rejects_missing_or_empty_values_and_unknown_flags() {
        let missing = parse_cli_args(&s(&["--json", "--state"])).unwrap_err();
        assert!(missing.contains("--state"), "got: {missing}");

        let empty_eq = parse_cli_args(&s(&["--json", "--state="])).unwrap_err();
        assert!(empty_eq.contains("--state"), "got: {empty_eq}");

        let empty_arg = parse_cli_args(&s(&["--json", "--state", ""])).unwrap_err();
        assert!(empty_arg.contains("--state"), "got: {empty_arg}");

        let missing_cfg = parse_cli_args(&s(&["--json", "--config"])).unwrap_err();
        assert!(missing_cfg.contains("--config"), "got: {missing_cfg}");

        let empty_cfg_eq = parse_cli_args(&s(&["--json", "--config="])).unwrap_err();
        assert!(empty_cfg_eq.contains("--config"), "got: {empty_cfg_eq}");

        let empty_cfg_arg = parse_cli_args(&s(&["--json", "--config", ""])).unwrap_err();
        assert!(empty_cfg_arg.contains("--config"), "got: {empty_cfg_arg}");

        let unknown = parse_cli_args(&s(&["--json", "--bogus"])).unwrap_err();
        assert!(
            unknown.contains("unknown argument --bogus"),
            "got: {unknown}"
        );

        let unknown_top = parse_cli_args(&s(&["--bogus"])).unwrap_err();
        assert!(
            unknown_top.contains("unknown argument --bogus"),
            "got: {unknown_top}"
        );
    }
}
