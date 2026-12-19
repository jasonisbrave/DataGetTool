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
        .add_filter("DataGetTool", &["bak", "tar", "gz", "tgz", "ba_", "xml", "dump"])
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

fn run_cli_with_env(app: &tauri::AppHandle, args: &[String], envs: &[(&str, &str)]) -> Result<String, String> {
    let cli = cli_exe(app);
    if !cli.is_file() {
        return Err(format!("找不到 datagettool sidecar：{}", cli.display()));
    }
    let mut command = Command::new(&cli);
    command.args(args);
    for (key, value) in envs {
        command.env(key, value);
    }
    let output = command.output().map_err(|error| format!("启动 sidecar 失败：{error}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let detail = if stdout.is_empty() { stderr } else { stdout };
        return Err(if detail.is_empty() { format!("sidecar 退出码：{:?}", output.status.code()) } else { detail });
    }
    Ok(stdout)
}

#[tauri::command]
fn run_header(
    app: tauri::AppHandle,
    path: String,
    server: String,
    auth: String,
    user: String,
    password: String,
    db_name: String,
    data_dir: String,
    log_dir: String,
) -> Result<String, String> {
    let mut args = vec!["header".to_string(), "--path".to_string(), path];
    if !server.trim().is_empty() {
        args.push("--server".to_string());
        args.push(server.trim().to_string());
    }
    args.push("--auth".to_string());
    args.push(if auth == "sql" { "sql".to_string() } else { "windows".to_string() });
    if !user.trim().is_empty() {
        args.push("--user".to_string());
        args.push(user.trim().to_string());
    }
    if !db_name.trim().is_empty() {
        args.push("--db-name".to_string());
        args.push(db_name.trim().to_string());
    }
    if !data_dir.trim().is_empty() {
        args.push("--data-dir".to_string());
        args.push(data_dir.trim().to_string());
    }
    if !log_dir.trim().is_empty() {
        args.push("--log-dir".to_string());
        args.push(log_dir.trim().to_string());
    }
    if !password.is_empty() {
        args.push("--password-env".to_string());
        args.push("DATAGETTOOL_HEADER_PASSWORD".to_string());
        return run_cli_with_env(&app, &args, &[("DATAGETTOOL_HEADER_PASSWORD", &password)]);
    }
    run_cli(&app, &args)
}

#[tauri::command]
fn run_restore(
    app: tauri::AppHandle,
    path: String,
    server: String,
    auth: String,
    user: String,
    password: String,
    host: String,
    port: String,
    db_name: String,
    data_dir: String,
    log_dir: String,
    pg_bin: String,
    replace: bool,
    yes: bool,
) -> Result<String, String> {
    let is_pg = std::fs::read(&path).map(|bytes| bytes.starts_with(b"PGDMP")).unwrap_or(false);
    let mut args = vec!["restore".to_string(), "--path".to_string(), path];
    if is_pg {
        args.push("--host".to_string());
        args.push(if host.trim().is_empty() { "localhost".to_string() } else { host.trim().to_string() });
        if !port.trim().is_empty() {
            args.push("--port".to_string());
            args.push(port.trim().to_string());
        }
        if !pg_bin.trim().is_empty() {
            args.push("--pg-bin".to_string());
            args.push(pg_bin.trim().to_string());
        }
    } else {
        if !server.trim().is_empty() {
            args.push("--server".to_string());
            args.push(server.trim().to_string());
        }
        args.push("--auth".to_string());
        args.push(if auth == "sql" { "sql".to_string() } else { "windows".to_string() });
        if !data_dir.trim().is_empty() {
            args.push("--data-dir".to_string());
            args.push(data_dir.trim().to_string());
        }
        if !log_dir.trim().is_empty() {
            args.push("--log-dir".to_string());
            args.push(log_dir.trim().to_string());
        }
    }
    if !user.trim().is_empty() {
        args.push("--user".to_string());
        args.push(user.trim().to_string());
    }
    if !db_name.trim().is_empty() {
        args.push("--db-name".to_string());
        args.push(db_name.trim().to_string());
    }
    if replace {
        args.push("--replace".to_string());
    }
    if yes {
        args.push("--yes".to_string());
    }
    if !password.is_empty() {
        args.push("--password-env".to_string());
        args.push("DATAGETTOOL_RESTORE_PASSWORD".to_string());
        return run_cli_with_env(&app, &args, &[("DATAGETTOOL_RESTORE_PASSWORD", &password)]);
    }
    run_cli(&app, &args)
}

#[tauri::command]
fn restored_list(app: tauri::AppHandle) -> Result<String, String> {
    run_cli(&app, &["restored".to_string(), "list".to_string()])
}

#[tauri::command]
fn restored_action(
    app: tauri::AppHandle,
    action: String,
    engine: String,
    server: String,
    database: String,
    auth: String,
    user: String,
    password: String,
    pg_bin: String,
    force: bool,
    yes: bool,
) -> Result<String, String> {
    let mut args = vec![
        "restored".to_string(), action, "--engine".to_string(), engine,
        "--server".to_string(), server, "--database".to_string(), database,
    ];
    if !user.trim().is_empty() {
        args.push("--user".to_string());
        args.push(user.trim().to_string());
    }
    if auth == "sql" {
        args.push("--auth".to_string());
        args.push("sql".to_string());
    }
    if !pg_bin.trim().is_empty() {
        args.push("--pg-bin".to_string());
        args.push(pg_bin.trim().to_string());
    }
    if force {
        args.push("--force".to_string());
    }
    if yes {
        args.push("--yes".to_string());
    }
    if !password.is_empty() {
        args.push("--password-env".to_string());
        args.push("DATAGETTOOL_RESTORED_PASSWORD".to_string());
        return run_cli_with_env(&app, &args, &[("DATAGETTOOL_RESTORED_PASSWORD", &password)]);
    }
    run_cli(&app, &args)
}

#[tauri::command]
fn run_instances(app: tauri::AppHandle) -> Result<String, String> {
    run_cli(&app, &["instances".to_string()])
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![pick_file, pick_output, run_action, run_instances, run_header, run_restore, restored_list, restored_action])
        .run(tauri::generate_context!())
        .expect("error while running DataGetTool");
}
