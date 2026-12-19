#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::path::PathBuf;
use std::process::Command;
use tauri::Manager;

fn cli_exe(app: &tauri::AppHandle) -> PathBuf {
    if let Ok(value) = std::env::var("DATAGETTOOL_CLI") {
        let path = PathBuf::from(value);
        if path.is_file() {
            return path;
        }
    }
    if let Ok(resource_dir) = app.path().resource_dir() {
        let packaged = resource_dir.join("rust").join("datagettool.exe");
        if packaged.is_file() {
            return packaged;
        }
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let data_root = manifest.parent().and_then(|path| path.parent()).unwrap_or(&manifest);
    data_root.join("rust").join("target").join("release").join("datagettool.exe")
}

fn run_cli(app: &tauri::AppHandle, args: &[String]) -> Result<String, String> {
    let cli = cli_exe(app);
    if !cli.is_file() {
        return Err(format!("找不到 datagettool sidecar：{}", cli.display()));
    }
    let output = Command::new(&cli).args(args).output().map_err(|error| format!("启动 sidecar 失败：{error}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let detail = if stdout.is_empty() { stderr } else { stdout };
        return Err(if detail.is_empty() { format!("sidecar 退出码：{:?}", output.status.code()) } else { detail });
    }
    Ok(stdout)
}

#[tauri::command]
fn pick_file() -> Option<String> {
    rfd::FileDialog::new()
        .add_filter("DataGetTool", &["bak", "tar", "gz", "tgz", "ba_", "xml"])
        .pick_file()
        .map(|path| path.to_string_lossy().to_string())
}

#[tauri::command]
fn pick_output() -> Option<String> {
    rfd::FileDialog::new().pick_folder().map(|path| path.to_string_lossy().to_string())
}

#[tauri::command]
fn run_action(app: tauri::AppHandle, action: String, path: String, out: Option<String>) -> Result<String, String> {
    let mut args = vec![action.clone()];
    if action != "instances" {
        args.push("--path".to_string());
        args.push(path);
    }
    if matches!(action.as_str(), "tar" | "ba") {
        if let Some(value) = out {
            if !value.trim().is_empty() {
                args.push("--out".to_string());
                args.push(value);
            }
        }
    }
    run_cli(&app, &args)
}

#[tauri::command]
fn run_instances(app: tauri::AppHandle) -> Result<String, String> {
    run_cli(&app, &["instances".to_string()])
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![pick_file, pick_output, run_action, run_instances])
        .run(tauri::generate_context!())
        .expect("error while running DataGetTool");
}
