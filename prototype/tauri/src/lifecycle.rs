use crate::{bridge::Project, local_page};
use serde_json::{json, Value};
use std::{sync::Mutex, time::Duration};
use tauri::{AppHandle, Manager, Webview};

#[derive(Default, Clone, Copy, PartialEq, Debug)]
enum Phase {
    #[default]
    Idle,
    PanelStop,
    TrayExit,
    Stopped,
    Exiting,
}

impl Phase {
    fn watching(self) -> bool {
        matches!(self, Self::PanelStop | Self::TrayExit | Self::Exiting)
    }

    // Return true only to the caller responsible for starting the bridge.
    fn begin(&mut self, tray: bool) -> bool {
        let start = !self.watching();
        if start || (*self == Self::PanelStop && tray) {
            *self = if tray {
                Self::TrayExit
            } else {
                Self::PanelStop
            };
        }
        start
    }

    fn finish(&mut self, stopped: bool) -> bool {
        *self = match (*self, stopped) {
            (Self::TrayExit, true) => Self::Exiting,
            (_, true) => Self::Stopped,
            (_, false) => Self::Idle,
        };
        *self == Self::Exiting
    }
}

#[derive(Default)]
pub struct Lifecycle(Mutex<Phase>);

impl Lifecycle {
    fn phase(&self) -> Phase {
        *self.0.lock().unwrap()
    }
}

pub fn exit_in_progress(app: &AppHandle) -> bool {
    app.state::<Lifecycle>().phase() != Phase::Idle
}

pub fn show(app: &AppHandle) {
    if matches!(
        app.state::<Lifecycle>().phase(),
        Phase::TrayExit | Phase::Exiting
    ) {
        return;
    }
    if let Some(panel) = app.get_webview_window("runtime") {
        let _ = panel.show();
        let _ = panel.set_focus();
        let _ = panel.eval("window.openRuntime?.(false)");
    }
}

pub fn background(app: &AppHandle) {
    if let Some(panel) = app.get_webview_window("runtime") {
        let _ = panel.hide();
    }
    if let Some(desktop) = app.get_window("desktop") {
        let _ = desktop.hide();
    }
}

fn update(app: &AppHandle, event: Value) {
    let app = app.clone();
    let _ = app.clone().run_on_main_thread(move || {
        if let Some(panel) = app.get_webview_window("runtime") {
            let _ = panel.eval(format!("window.renderRuntime?.({event})"));
        }
    });
}

pub fn safe_exit(app: &AppHandle) {
    background(app);
    start_stop(app, true);
}

fn start_stop(app: &AppHandle, tray: bool) {
    if !app.state::<Lifecycle>().0.lock().unwrap().begin(tray) {
        return;
    }
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let lifecycle = app.state::<Lifecycle>();
        let project = app.state::<Project>();
        let mut last = Value::Null;
        let result = project.events("watch-stop", None, |event| {
            if event["state"] == "STOP_REQUESTED" {
                update(&app, event.clone());
            }
            last = event;
        });
        if let Err(message) = result {
            last = json!({"state":"ERROR","message":message});
        }
        // A long drain can outlive the bridge's 45s watch. Only poll the original
        // epoch from here on; never resend stop or rely on a hidden WebView timer.
        loop {
            let mut phase = lifecycle.0.lock().unwrap();
            let silent = *phase == Phase::TrayExit;
            if silent && still_draining(&last) {
                drop(phase);
                std::thread::sleep(Duration::from_secs(1));
                last = project
                    .activity("activity", None)
                    .unwrap_or_else(|message| json!({"state":"ERROR","message":message}));
                continue;
            }
            let exit = phase.finish(last["state"] == "STOPPED");
            drop(phase);
            if exit {
                app.exit(0);
            } else {
                if silent {
                    crate::bridge::show_error(
                        last["message"]
                            .as_str()
                            .unwrap_or("未能确认后台已停止，应用仍在托盘运行。请查看后台状态。"),
                    );
                }
                update(&app, last);
            }
            break;
        }
    });
}

fn still_draining(event: &Value) -> bool {
    matches!(event["state"].as_str(), Some("STOP_PENDING" | "STOPPING"))
        || matches!(
            event["code"].as_str(),
            Some("RUNTIME_BUSY" | "RUNTIME_REQUEST_FAILED")
        )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_joins_panel_stop_and_exits_only_once() {
        let mut phase = Phase::Idle;
        assert!(phase.begin(false));
        assert!(!phase.begin(true));
        assert!(!phase.begin(true));
        assert!(!phase.begin(false));
        assert!(phase.finish(true));
        assert!(!phase.begin(true));
        assert_eq!(phase, Phase::Exiting);
    }

    #[test]
    fn failed_exit_can_retry_and_manual_stop_remains_manual() {
        let mut phase = Phase::Idle;
        assert!(phase.begin(true));
        assert!(!phase.finish(false));
        assert_eq!(phase, Phase::Idle);
        assert!(phase.begin(false));
        assert!(!phase.finish(true));
        assert_eq!(phase, Phase::Stopped);
        assert!(phase.begin(true));
        assert!(phase.finish(true));
    }

    #[test]
    fn slow_shutdown_keeps_waiting_but_never_follows_a_new_instance() {
        assert!(still_draining(&json!({"state":"STOP_PENDING"})));
        assert!(still_draining(&json!({"state":"STOPPING"})));
        assert!(still_draining(
            &json!({"state":"BUSY","code":"RUNTIME_BUSY"})
        ));
        assert!(!still_draining(
            &json!({"state":"ERROR","code":"RUNTIME_CHANGED"})
        ));
        assert!(!still_draining(&json!({"state":"STOPPED"})));
    }
}

#[tauri::command]
pub async fn runtime_action(
    webview: Webview,
    action: String,
    job: Option<String>,
) -> Result<Value, String> {
    if webview.label() != "runtime"
        || !webview
            .url()
            .is_ok_and(|url| local_page(&url, "/runtime.html"))
    {
        return Err("只有本地后台面板可控制后台。".into());
    }
    let app = webview.app_handle().clone();
    let lifecycle = app.state::<Lifecycle>();
    let project = app.state::<Project>().inner().clone();
    match action.as_str() {
        "background" => {
            background(&app);
            Ok(Value::Null)
        }
        "exit" if lifecycle.phase() == Phase::Stopped => {
            app.exit(0);
            Ok(Value::Null)
        }
        "stop" => {
            start_stop(&app, false);
            Ok(Value::Null)
        }
        "mcp-status" | "mcp-enable" | "mcp-disable" | "mcp-rotate" | "mcp-revoke"
            if !exit_in_progress(&app) =>
        {
            tauri::async_runtime::spawn_blocking(move || project.activity(&action, None))
                .await
                .map_err(|_| "MCP 控制未完成。".to_owned())?
        }
        "activity" | "retry" if !lifecycle.phase().watching() => {
            let app_handle = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                if action == "retry" {
                    let reply = project.activity("retry", job.as_deref())?;
                    if reply["state"] != "RETRY_QUEUED" {
                        return Ok(reply);
                    }
                    let mut activity = project.activity("activity", None)?;
                    activity["notice"] = json!("重试已提交。");
                    Ok(activity)
                } else {
                    let result = project.activity("activity", None)?;
                    let lifecycle = app_handle.state::<Lifecycle>();
                    let mut phase = lifecycle.0.lock().unwrap();
                    if phase.watching() {
                        return Ok(json!({"state":"STOPPING"}));
                    }
                    phase.finish(result["state"] == "STOPPED");
                    Ok(result)
                }
            })
            .await
            .map_err(|_| "后台控制未完成。".to_owned())?
        }
        "activity" | "retry" => Ok(json!({"state":"STOPPING"})),
        _ => Err("后台状态尚未确认。".into()),
    }
}
