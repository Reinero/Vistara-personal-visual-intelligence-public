use crate::{bridge::Project, local_page};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::{AppHandle, Manager, Webview};

#[derive(Default)]
pub struct Lifecycle {
    stopping: AtomicBool,
    stopped: AtomicBool,
}

pub fn exit_in_progress(app: &AppHandle) -> bool {
    let state = app.state::<Lifecycle>();
    state.stopping.load(Ordering::Acquire) || state.stopped.load(Ordering::Acquire)
}

pub fn show(app: &AppHandle, confirm: bool) {
    if let Some(panel) = app.get_webview_window("runtime") {
        let _ = panel.show();
        let _ = panel.set_focus();
        let _ = panel.eval(format!("window.openRuntime?.({confirm})"));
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

fn update_stopped(lifecycle: &Lifecycle, event: &Value) {
    lifecycle
        .stopped
        .store(event["state"] == "STOPPED", Ordering::Release);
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
        "exit" if lifecycle.stopped.load(Ordering::Acquire) => {
            app.exit(0);
            Ok(Value::Null)
        }
        "stop" => {
            if lifecycle.stopping.swap(true, Ordering::AcqRel) {
                return Ok(json!({"state":"STOPPING"}));
            }
            lifecycle.stopped.store(false, Ordering::Release);
            let app_handle = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let lifecycle = app_handle.state::<Lifecycle>();
                let final_event = project.events("watch-stop", None, |event| {
                    update_stopped(&lifecycle, &event);
                    update(&app_handle, event);
                });
                if let Err(message) = final_event {
                    update(&app_handle, json!({"state":"ERROR","message":message}));
                }
                lifecycle.stopping.store(false, Ordering::Release);
            });
            Ok(Value::Null)
        }
        "mcp-status" | "mcp-enable" | "mcp-disable" | "mcp-rotate" | "mcp-revoke"
            if !exit_in_progress(&app) => {
            tauri::async_runtime::spawn_blocking(move || project.activity(&action, None))
                .await
                .map_err(|_| "MCP 控制未完成。".to_owned())?
        }
        "activity" | "retry" if !lifecycle.stopping.load(Ordering::Acquire) => {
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
                    if lifecycle.stopping.load(Ordering::Acquire) {
                        return Ok(json!({"state":"STOPPING"}));
                    }
                    update_stopped(&lifecycle, &result);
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
