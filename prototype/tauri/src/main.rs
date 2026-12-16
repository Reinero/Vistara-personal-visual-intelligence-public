#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bridge;
mod lifecycle;

use std::{env, path::PathBuf};
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    webview::{NewWindowResponse, WebviewBuilder},
    Manager, PhysicalPosition, PhysicalSize, Rect, Url, Webview, WebviewUrl, WebviewWindowBuilder,
    Window, WindowBuilder, WindowEvent,
};

const CAPTION_HEIGHT: f64 = 29.0;

fn set_taskbar_icon(window: &Window) -> tauri::Result<()> {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, LoadImageW, SendMessageW, GWLP_HINSTANCE, ICON_BIG, IDI_APPLICATION,
        IMAGE_ICON, LR_DEFAULTSIZE, LR_SHARED, WM_SETICON,
    };
    let hwnd = window.hwnd()?.0;
    // Tauri owns ICON_SMALL. Its Windows build embeds our .ico at resource 32512.
    // Use the executable's instance (never the system default icon). LR_SHARED
    // keeps the resource alive across hide/show without transferring ownership.
    unsafe {
        let module = GetWindowLongPtrW(hwnd, GWLP_HINSTANCE);
        if module != 0 {
            let icon = LoadImageW(module as _, IDI_APPLICATION, IMAGE_ICON, 0, 0, LR_DEFAULTSIZE | LR_SHARED);
            if !icon.is_null() {
                SendMessageW(hwnd, WM_SETICON, ICON_BIG as usize, icon as isize);
            }
        }
    }
    Ok(())
}

fn local_page(url: &Url, path: &str) -> bool {
    matches!(
        (url.scheme(), url.host_str()),
        ("http", Some("tauri.localhost")) | ("tauri", Some("localhost"))
    ) && url.port().is_none()
        && url.path() == path
}

fn local_chrome(url: &Url) -> bool {
    local_page(url, "/") || local_page(url, "/index.html")
}

fn focus_window(window: &Window) {
    let _ = window.show();
    if window.is_minimized().unwrap_or(false) {
        let _ = window.unminimize();
    }
    let _ = window.set_focus();
}

fn show_desktop(app: &tauri::AppHandle) {
    if lifecycle::exit_in_progress(app) {
        lifecycle::show(app);
    } else if let Some(window) = app.get_window("desktop") {
        focus_window(&window);
    }
}

#[tauri::command]
fn caption_action(webview: Webview, action: &str) -> Result<(), String> {
    if webview.label() != "caption" || !webview.url().is_ok_and(|url| local_chrome(&url)) {
        return Err("Window controls are available only from the local title bar".into());
    }
    let window = webview.window();
    let result = match action {
        "drag" => window.start_dragging(),
        "minimize" => window.minimize(),
        "maximize" if window.is_maximized().unwrap_or(false) => window.unmaximize(),
        "maximize" => window.maximize(),
        "close" => window.close(),
        _ => return Err("Unknown title bar action".into()),
    };
    result.map_err(|error| error.to_string())
}

fn layout(window: &Window, fullscreen: bool) -> tauri::Result<()> {
    let size = window.inner_size()?;
    let bar = if fullscreen {
        0
    } else {
        (CAPTION_HEIGHT * window.scale_factor()?).round() as u32
    };
    if let Some(caption) = window.get_webview("caption") {
        if fullscreen {
            caption.hide()?;
        } else {
            caption.set_size(PhysicalSize::new(size.width, bar))?;
            caption.show()?;
        }
    }
    if let Some(library) = window.get_webview("library") {
        library.set_bounds(Rect {
            position: PhysicalPosition::new(0, bar as i32).into(),
            size: PhysicalSize::new(size.width, size.height.saturating_sub(bar)).into(),
        })?;
    }
    Ok(())
}

#[derive(Default)]
struct CaptionState(std::sync::Mutex<(bool, String, String)>);

fn paint(window: &Window) {
    let state = window.state::<CaptionState>();
    let Ok(palette) = state.0.lock() else { return };
    if let (Some(caption), Ok(max)) = (window.get_webview("caption"), window.is_maximized()) {
        let _ = caption.eval(format!(
            "window.setCaptionState?.('{}','{}',{})",
            palette.1, palette.2, max
        ));
    }
}

fn main() {
    if let Err(error) = run() {
        bridge::show_error(&error);
        std::process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    let mut install = env::current_exe().map_err(|_| "找不到宿主路径。")?;
    install.pop();
    let mut config = None;
    let mut data = None;
    while let Some(option) = args.next() {
        let value = PathBuf::from(args.next().ok_or("启动参数缺少路径。")?);
        if !value.is_absolute() {
            return Err("请提供绝对路径。".into());
        }
        match option.to_str() {
            Some("--install-dir") if cfg!(debug_assertions) => install = value,
            Some("--webview-dir") if cfg!(debug_assertions) => data = Some(value),
            Some("--config") => config = Some(value),
            _ => return Err("启动参数不受支持。".into()),
        }
    }
    // Keep this release directory leased until all its windows and tray state have closed.
    let lease = install.join(".pvi-in-use");
    let _installed = if install.join(".pvi-release").is_file() && lease.is_file() {
        Some(std::fs::File::open(lease).map_err(|_| "此版本正在维护，请稍后打开。")?)
    } else {
        None
    };
    let selected = match bridge::select(&install, config.as_deref())? {
        Some(selected) => selected,
        None => return Ok(()),
    };
    let mut context = tauri::generate_context!();
    context
        .config_mut()
        .identifier
        .push_str(&format!(".{}", selected.identity));
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show_desktop(app)))
        .manage(CaptionState(std::sync::Mutex::new((false, "darkroom".into(), "dark".into()))))
        .manage(lifecycle::Lifecycle::default())
        .invoke_handler(tauri::generate_handler![caption_action, lifecycle::runtime_action])
        .setup(move |app| {
            let launch = match bridge::prepare(selected) {
                Ok(Some(launch)) => launch,
                Ok(None) => { app.handle().exit(0); return Ok(()); }
                Err(message) => { bridge::show_error(&message); app.handle().exit(1); return Ok(()); }
            };
            app.manage(launch.project);
            let url = launch.url;
            let origin = url.origin();
            let window = WindowBuilder::new(app, "desktop")
                .title("Vistara-pvi")
                .visible(false)
                .icon(app.default_window_icon().ok_or("Missing desktop icon")?.clone())?
                .decorations(false)
                .inner_size(1280.0, 850.0)
                .min_inner_size(400.0, 300.0)
                .build()?;
            set_taskbar_icon(&window)?;
            let data = data.unwrap_or(app.path().local_data_dir()?.join("local.pvi.desktop").join("webview"));
            let caption = WebviewBuilder::new("caption", WebviewUrl::App("index.html".into()))
                .data_directory(data.clone())
                .on_navigation(local_chrome)
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .on_page_load(|view, _| paint(&view.window()));
            let library = WebviewBuilder::new("library", WebviewUrl::External(url))
                .data_directory(data.clone())
                .on_navigation(move |next| next.origin() == origin)
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .initialization_script(include_str!("palette.js"))
                .on_document_title_changed(|view, title| {
                    let fields = title.split('/').collect::<Vec<_>>();
                    if let ["pvi-caption", palette @ ("darkroom" | "linear" | "glass"),
                            mode @ ("dark" | "light"), fullscreen @ ("full" | "normal")] = fields.as_slice() {
                        let state = view.state::<CaptionState>();
                        if let Ok(mut current) = state.0.lock() {
                            *current = (*fullscreen == "full", (*palette).into(), (*mode).into());
                        }
                        let window = view.window();
                        let full = *fullscreen == "full";
                        if window.is_fullscreen().is_ok_and(|current| current != full) {
                            let _ = window.set_fullscreen(full);
                        }
                        let _ = layout(&window, full);
                        paint(&window);
                    }
                });
            let size = window.inner_size()?;
            window.add_child(caption, PhysicalPosition::new(0, 0), PhysicalSize::new(size.width, 29))?;
            window.add_child(library, PhysicalPosition::new(0, 29), size)?;
            layout(&window, false)?;
            window.show()?;

            let runtime = WebviewWindowBuilder::new(app, "runtime", WebviewUrl::App("runtime.html".into()))
                .title("Vistara-pvi · 后台")
                .inner_size(460.0, 470.0)
                .min_inner_size(400.0, 380.0)
                .visible(false)
                .data_directory(data)
                .on_navigation(|url| local_page(url, "/runtime.html"))
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .build()?;
            let runtime_panel = runtime.clone();
            runtime.on_window_event(move |event| {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = runtime_panel.hide();
                }
            });

            let show = MenuItem::with_id(app, "show", "打开图库窗口", true, None::<&str>)?;
            let background = MenuItem::with_id(app, "background", "继续后台运行", true, None::<&str>)?;
            let status = MenuItem::with_id(app, "status", "后台状态与任务", true, None::<&str>)?;
            let exit = MenuItem::with_id(app, "exit", "安全退出", true, None::<&str>)?;
            TrayIconBuilder::new()
                .icon(app.default_window_icon().ok_or("Missing prototype icon")?.clone())
                .tooltip("Vistara-pvi")
                .menu(&Menu::with_items(app, &[&show, &background, &status, &exit])?)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "show" => show_desktop(app),
                    "background" => lifecycle::background(app),
                    "status" => lifecycle::show(app),
                    "exit" => lifecycle::safe_exit(app),
                    _ => {}
                })
                .build(app)?;
            let desktop = window.clone();
            window.on_window_event(move |event| match event {
                WindowEvent::CloseRequested { api, .. } => {
                    api.prevent_close();
                    let _ = desktop.hide();
                }
                WindowEvent::Resized(_) | WindowEvent::ScaleFactorChanged { .. } => {
                    let state = desktop.state::<CaptionState>();
                    let fullscreen = state.0.lock().is_ok_and(|value| value.0);
                    let _ = layout(&desktop, fullscreen);
                    paint(&desktop);
                }
                _ => {}
            });
            Ok(())
        })
        .run(context)
        .map_err(|error| error.to_string())
}
