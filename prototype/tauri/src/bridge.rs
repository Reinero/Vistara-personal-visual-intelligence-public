use serde_json::Value;
use std::{
    io::{BufRead, BufReader, Write},
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
};
use tauri::Url;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    MessageBoxW, IDYES, MB_ICONERROR, MB_ICONQUESTION, MB_YESNO,
};

pub fn message(text: &str, flags: u32) -> i32 {
    let text: Vec<_> = text.encode_utf16().chain(Some(0)).collect();
    let title: Vec<_> = "Vistara-pvi".encode_utf16().chain(Some(0)).collect();
    unsafe { MessageBoxW(std::ptr::null_mut(), text.as_ptr(), title.as_ptr(), flags) }
}

#[derive(Clone)]
pub struct Project {
    pub install: PathBuf,
    pub config: PathBuf,
    pub epoch: String,
}

pub struct Launch {
    pub url: Url,
    pub project: Project,
}

fn command(install: &Path, config: Option<&Path>, action: &str) -> Command {
    let mut command = Command::new(install.join(".venv/Scripts/python.exe"));
    command.current_dir(install).args(["-I", "-c",
        "import runpy,sys; sys.path.insert(0,'.'); runpy.run_module('services.desktop.bridge', run_name='__main__')",
        action]);
    if let Some(config) = config {
        command.arg("--config").arg(config);
    }
    command.stderr(Stdio::null()).creation_flags(0x08000000);
    command
}

pub struct Selected {
    pub identity: String,
    install: PathBuf,
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

pub fn select(install: &Path, config: Option<&Path>) -> Result<Option<Selected>, String> {
    let mut command = command(install, config, "select");
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .creation_flags(0x08000000)
        .spawn()
        .map_err(|_| "找不到已安装的 PVI Python 环境。".to_owned())?;
    let input = child.stdin.take().ok_or("无法连接启动桥。")?;
    let mut output = BufReader::new(child.stdout.take().ok_or("无法连接启动桥。")?);
    let mut line = String::new();
    output
        .read_line(&mut line)
        .map_err(|_| "无法读取图库标识。")?;
    let event: Value = serde_json::from_str(&line).map_err(|_| "启动桥未返回图库标识。")?;
    match event["state"].as_str() {
        Some("CANCELLED") => Ok(None),
        Some("SELECTED") => {
            let identity = event["identity"]
                .as_str()
                .filter(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
                .ok_or("图库标识无效。")?
                .to_owned();
            Ok(Some(Selected {
                identity,
                install: install.to_owned(),
                child,
                input,
                output,
            }))
        }
        _ => Err(event["message"]
            .as_str()
            .unwrap_or("无法选择图库。")
            .to_owned()),
    }
}

pub fn prepare(selected: Selected) -> Result<Option<Launch>, String> {
    let Selected {
        install,
        mut child,
        mut input,
        mut output,
        ..
    } = selected;
    writeln!(input, "open").map_err(|_| "启动桥已关闭。")?;
    let result = loop {
        let mut line = String::new();
        output
            .read_line(&mut line)
            .map_err(|_| "读取启动状态失败。")?;
        let event: Value = serde_json::from_str(&line).map_err(|_| "启动桥未返回有效状态。")?;
        match event["state"].as_str() {
            Some("UPGRADE_REQUIRED") => {
                let approved = message(
                    "打开前需要备份并升级当前图库。现在继续？",
                    MB_YESNO | MB_ICONQUESTION,
                ) == IDYES;
                let response = if approved {
                    "{\"confirm\":true}"
                } else {
                    "{\"confirm\":false}"
                };
                writeln!(input, "{response}").map_err(|_| "发送升级确认失败。")?;
            }
            Some("READY") => {
                let url = Url::parse(event["url"].as_str().ok_or("缺少启动地址。")?)
                    .map_err(|_| "本机启动地址无效。")?;
                if url.scheme() != "http"
                    || url.host_str() != Some("127.0.0.1")
                    || url.port().is_none()
                    || !url.username().is_empty()
                    || url.password().is_some()
                    || url.path() != "/session"
                    || url.query().is_some()
                    || !url
                        .fragment()
                        .is_some_and(|f| f.starts_with("ticket=") && f.len() == 50)
                {
                    break Err("本机启动地址无效。".to_owned());
                }
                let config = PathBuf::from(event["config"].as_str().ok_or("缺少运行配置。")?);
                let epoch = event["epoch"].as_str().ok_or("缺少运行实例。")?.to_owned();
                if !config.is_absolute() || epoch.is_empty() {
                    break Err("启动参数无效。".to_owned());
                }
                break Ok(Some(Launch {
                    url,
                    project: Project {
                        install: install.to_owned(),
                        config,
                        epoch,
                    },
                }));
            }
            Some("CANCELLED") => break Ok(None),
            _ => {
                break Err(event["message"]
                    .as_str()
                    .unwrap_or("无法打开图库。")
                    .to_owned())
            }
        }
    };
    drop(input);
    let _ = child.wait();
    result
}

pub fn show_error(text: &str) {
    message(text, MB_ICONERROR);
}

impl Project {
    pub fn events(
        &self,
        action: &str,
        job: Option<&str>,
        mut receive: impl FnMut(Value),
    ) -> Result<(), String> {
        let mut command = command(&self.install, Some(&self.config), action);
        command.arg("--epoch").arg(&self.epoch);
        if let Some(job) = job {
            command.arg("--job").arg(job);
        }
        let mut child = command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|_| "无法启动后台控制桥。")?;
        let mut seen = false;
        let output = BufReader::new(child.stdout.take().ok_or("无法读取后台状态。")?);
        for line in output.lines() {
            let line = line.map_err(|_| "无法读取后台状态。")?;
            let value = serde_json::from_str(&line).map_err(|_| "后台状态格式无效。")?;
            seen = true;
            receive(value);
        }
        let status = child.wait().map_err(|_| "无法确认后台状态。")?;
        if status.success() && seen {
            Ok(())
        } else {
            Err("后台控制桥未确认操作。".into())
        }
    }

    pub fn activity(&self, action: &str, job: Option<&str>) -> Result<Value, String> {
        let mut reply = Value::Null;
        self.events(action, job, |event| reply = event)?;
        Ok(reply)
    }
}
