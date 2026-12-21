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
    // 便携版：datagettool.exe 放在主程序同目录的 rust 子目录（也兼容直接放同目录）。
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            for candidate in [dir.join("rust").join("datagettool.exe"), dir.join("datagettool.exe")] {
                if candidate.is_file() {
                    return candidate;
                }
            }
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

const INPUT_FILTER: &[&str] = &["bak", "tar", "gz", "tgz", "ba_", "xml", "dump"];

fn is_supported_input(path: &std::path::Path) -> bool {
    let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("").to_ascii_lowercase();
    name.ends_with(".tar.gz")
        || [".tgz", ".tar", ".bak", ".ba_", ".xml", ".dump"].iter().any(|suffix| name.ends_with(suffix))
}

/// 选择文件（可多选）。
#[tauri::command]
fn pick_files() -> Option<Vec<String>> {
    rfd::FileDialog::new()
        .add_filter("DataGetTool", INPUT_FILTER)
        .pick_files()
        .map(|paths| paths.iter().map(|path| path.to_string_lossy().to_string()).collect())
}

/// 列出文件夹内（不递归）受支持的输入文件，按名称排序。
/// 不递归子文件夹：`.ba_` 解压产物放在同级 `<名称>_extracted` 子文件夹里，递归会把以前解出的 `.bak` 也带进来。
fn supported_files_in(dir: &std::path::Path) -> Vec<String> {
    let Ok(entries) = std::fs::read_dir(dir) else { return Vec::new() };
    let mut files: Vec<String> = entries
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| path.is_file() && is_supported_input(path))
        .map(|path| path.to_string_lossy().to_string())
        .collect();
    files.sort_by_key(|path| path.to_lowercase());
    files
}

/// 选择文件夹并列出其中受支持的输入文件。
#[tauri::command]
fn pick_folder_files() -> Option<Vec<String>> {
    let folder = rfd::FileDialog::new().pick_folder()?;
    Some(supported_files_in(&folder))
}

/// 把拖入或启动参数里的路径展开成输入文件列表：文件原样保留，文件夹取其中（不递归）受支持的文件。
#[tauri::command]
fn expand_input_paths(paths: Vec<String>) -> Vec<String> {
    let mut result: Vec<String> = Vec::new();
    for raw in paths {
        let path = PathBuf::from(&raw);
        if path.is_dir() {
            result.extend(supported_files_in(&path));
        } else if path.is_file() {
            result.push(raw);
        }
    }
    result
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

/// 拼装 `header` 子命令参数；`password` 非空时通过环境变量 `DATAGETTOOL_HEADER_PASSWORD` 传递，不放进命令行。
#[allow(clippy::too_many_arguments)]
fn header_args(
    path: &str,
    server: &str,
    auth: &str,
    user: &str,
    password: &str,
    db_name: &str,
    data_dir: &str,
    log_dir: &str,
    script_out: &str,
) -> Vec<String> {
    let mut args = vec!["header".to_string(), "--path".to_string(), path.to_string()];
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
    if !script_out.trim().is_empty() {
        args.push("--script-out".to_string());
        args.push(script_out.trim().to_string());
    }
    if !password.is_empty() {
        args.push("--password-env".to_string());
        args.push("DATAGETTOOL_HEADER_PASSWORD".to_string());
    }
    args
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
    script_out: String,
) -> Result<String, String> {
    let args = header_args(&path, &server, &auth, &user, &password, &db_name, &data_dir, &log_dir, &script_out);
    if !password.is_empty() {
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
    positions: Option<Vec<i64>>,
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
        // 多备份集文件只还原勾选的备份集（Position 序号）；未传或为空表示全部还原。
        let selected: Vec<String> = positions.unwrap_or_default().into_iter().filter(|position| *position >= 1).map(|position| position.to_string()).collect();
        if !selected.is_empty() {
            args.push("--positions".to_string());
            args.push(selected.join(","));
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
    args.push("--auth".to_string());
    args.push(if auth == "sql" { "sql".to_string() } else { "windows".to_string() });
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

#[tauri::command]
fn run_pg_info(app: tauri::AppHandle, path: String, pg_bin: String) -> Result<String, String> {
    let mut args = vec!["pg-info".to_string(), "--path".to_string(), path];
    if !pg_bin.trim().is_empty() {
        args.push("--pg-bin".to_string());
        args.push(pg_bin.trim().to_string());
    }
    run_cli(&app, &args)
}

/// 批量文件级处理（xml / tar / ba_）：sidecar 逐个处理，单个失败不影响其余。
/// 只要 stdout 是 JSON 就原样返回（含部分失败的 `ok:false`），由界面按结果汇总；退出码非 0 但没有 JSON 时才报错。
#[tauri::command]
fn run_batch(app: tauri::AppHandle, batch_type: String, paths: Vec<String>, out: Option<String>) -> Result<String, String> {
    let cli = cli_exe(&app);
    if !cli.is_file() {
        return Err(format!("找不到 datagettool sidecar：{}", cli.display()));
    }
    let mut args = vec!["batch".to_string(), "--type".to_string(), batch_type];
    for path in &paths {
        args.push("--path".to_string());
        args.push(path.clone());
    }
    if let Some(value) = out.filter(|value| !value.trim().is_empty()) {
        args.push("--out".to_string());
        args.push(value);
    }
    let output = Command::new(&cli).args(&args).output().map_err(|error| format!("启动 sidecar 失败：{error}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if serde_json::from_str::<serde_json::Value>(&stdout).is_ok() {
        return Ok(stdout);
    }
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    Err(match (stdout.is_empty(), stderr.is_empty()) {
        (false, _) => stdout,
        (true, false) => stderr,
        (true, true) => format!("sidecar 退出码：{:?}", output.status.code()),
    })
}

#[tauri::command]
fn app_version() -> String {
    env!("CARGO_PKG_VERSION").to_string()
}

/// 启动时传入的文件或文件夹（拖到程序图标上可能一次传入多个），按传入顺序返回其中存在的路径；文件夹由界面端展开。
#[tauri::command]
fn initial_files() -> Vec<String> {
    let mut paths: Vec<String> = std::env::args().skip(1).filter(|arg| PathBuf::from(arg).exists()).collect();
    if let Some(path) = std::env::var("DATAGETTOOL_INITIAL_FILE").ok().filter(|arg| PathBuf::from(arg).is_file()) {
        if !paths.contains(&path) {
            paths.push(path);
        }
    }
    paths
}

fn settings_path(app: &tauri::AppHandle) -> PathBuf {
    // 与 sidecar 同目录：便携版即解压后的 rust 文件夹，删除该文件夹即可清理残留。
    let folder = cli_exe(app)
        .parent()
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::current_exe().ok().and_then(|path| path.parent().map(PathBuf::from)).unwrap_or_else(|| PathBuf::from(".")));
    let target = folder.join("DataGetTool-settings.json");
    if !target.exists() {
        if let Ok(local) = std::env::var("LOCALAPPDATA") {
            let legacy_dir = PathBuf::from(&local).join("DataGetTool");
            let source = legacy_dir.join("settings.json");
            if source.is_file() {
                let _ = std::fs::create_dir_all(&folder);
                if std::fs::copy(&source, &target).is_ok() {
                    let _ = std::fs::remove_file(&source);
                    let _ = std::fs::remove_dir(&legacy_dir);
                }
            }
        }
    }
    target
}

// ---- 记住密码 ----
// 明文密码永不写入设置文件：勾选「记住密码」后用 Windows DPAPI（当前用户范围）加密，
// 密文绑定当前电脑上的 Windows 账号，换电脑或换账号后解不开，需要重新输入。

#[repr(C)]
struct DataBlob {
    size: u32,
    data: *mut u8,
}

#[link(name = "crypt32")]
extern "system" {
    fn CryptProtectData(data_in: *const DataBlob, description: *const u16, entropy: *const DataBlob, reserved: *const std::ffi::c_void, prompt: *const std::ffi::c_void, flags: u32, data_out: *mut DataBlob) -> i32;
    fn CryptUnprotectData(data_in: *const DataBlob, description: *mut *mut u16, entropy: *const DataBlob, reserved: *const std::ffi::c_void, prompt: *const std::ffi::c_void, flags: u32, data_out: *mut DataBlob) -> i32;
}

#[link(name = "kernel32")]
extern "system" {
    fn LocalFree(memory: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
}

/// CRYPTPROTECT_UI_FORBIDDEN：不弹系统对话框，失败直接返回错误。
const CRYPTPROTECT_UI_FORBIDDEN: u32 = 0x1;

fn dpapi(data: &[u8], protect: bool) -> Result<Vec<u8>, String> {
    let input = DataBlob { size: data.len() as u32, data: data.as_ptr() as *mut u8 };
    let mut output = DataBlob { size: 0, data: std::ptr::null_mut() };
    // SAFETY: input 指向 data 的有效内存，其余空指针参数是系统允许的「无」；output 由系统分配。
    let succeeded = unsafe {
        if protect {
            CryptProtectData(&input, std::ptr::null(), std::ptr::null(), std::ptr::null(), std::ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        } else {
            CryptUnprotectData(&input, std::ptr::null_mut(), std::ptr::null(), std::ptr::null(), std::ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        }
    } != 0;
    if !succeeded {
        return Err(std::io::Error::last_os_error().to_string());
    }
    // SAFETY: 调用成功时 output.data 指向 output.size 字节的系统内存；拷贝后用 LocalFree 释放。
    let bytes = unsafe { std::slice::from_raw_parts(output.data, output.size as usize).to_vec() };
    unsafe { LocalFree(output.data.cast()) };
    Ok(bytes)
}

/// 设置文件里密文的格式：`dpapi:` + 十六进制。
const SECRET_SCHEME: &str = "dpapi:";

/// （记住开关字段, 界面明文字段, 设置文件密文字段），SQL Server 与 PostgreSQL 各一组。
const SECRET_FIELDS: [(&str, &str, &str); 2] = [("remember_password", "password", "password_dpapi"), ("remember_pg_password", "pg_password", "pg_password_dpapi")];

/// 明文密码字段名：无论从哪里来都不落盘。
const PLAINTEXT_SECRET_KEYS: [&str; 3] = ["password", "pg_password", "pgPassword"];

fn protect_secret(plain: &str) -> Result<String, String> {
    Ok(format!("{SECRET_SCHEME}{}", hex_encode(&dpapi(plain.as_bytes(), true)?)))
}

fn unprotect_secret(sealed: &str) -> Result<String, String> {
    let encoded = sealed.strip_prefix(SECRET_SCHEME).ok_or_else(|| "不是本工具保存的密码密文".to_string())?;
    let plain = dpapi(&hex_decode(encoded)?, false)?;
    String::from_utf8(plain).map_err(|error| format!("解密结果不是有效文本：{error}"))
}

fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn hex_decode(text: &str) -> Result<Vec<u8>, String> {
    if !text.is_ascii() || text.len() % 2 != 0 {
        return Err("密文格式无效".to_string());
    }
    (0..text.len() / 2).map(|index| u8::from_str_radix(&text[index * 2..index * 2 + 2], 16).map_err(|_| "密文格式无效".to_string())).collect()
}

/// 计算落盘内容：明文密码永不写入文件；勾选「记住密码」且密码框非空时保存密文，否则清除已保存的密文。
fn stored_settings(incoming: &serde_json::Map<String, serde_json::Value>) -> Result<serde_json::Map<String, serde_json::Value>, String> {
    let mut stored = incoming.clone();
    for key in PLAINTEXT_SECRET_KEYS {
        stored.remove(key);
    }
    for (remember_key, plain_key, sealed_key) in SECRET_FIELDS {
        stored.remove(sealed_key);
        let remember = incoming.get(remember_key).and_then(serde_json::Value::as_bool).unwrap_or(false);
        let plain = incoming.get(plain_key).and_then(serde_json::Value::as_str).unwrap_or("");
        if remember && !plain.is_empty() {
            stored.insert(sealed_key.to_string(), serde_json::Value::String(protect_secret(plain)?));
        }
    }
    Ok(stored)
}

/// 计算读入内容：把密文还原成明文交给界面回填；解不开的密文（换了电脑或 Windows 账号）直接丢弃，用户重新输入即可。
fn loaded_settings(raw: &str) -> String {
    let Ok(mut value) = serde_json::from_str::<serde_json::Value>(raw) else { return "{}".to_string(); };
    let Some(object) = value.as_object_mut() else { return "{}".to_string(); };
    for (_, plain_key, sealed_key) in SECRET_FIELDS {
        if let Some(sealed) = object.remove(sealed_key) {
            if let Some(plain) = sealed.as_str().and_then(|text| unprotect_secret(text).ok()) {
                object.insert(plain_key.to_string(), serde_json::Value::String(plain));
            }
        }
    }
    value.to_string()
}

fn read_settings_file(path: &std::path::Path) -> String {
    loaded_settings(&std::fs::read_to_string(path).unwrap_or_else(|_| "{}".to_string()))
}

/// 先写临时文件再改名替换，避免写一半中断把设置文件写坏。
fn write_settings_file(path: &std::path::Path, incoming: &serde_json::Map<String, serde_json::Value>) -> Result<(), String> {
    let stored = stored_settings(incoming)?;
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|error| format!("创建设置目录失败：{error}"))?;
    }
    let text = serde_json::to_string_pretty(&serde_json::Value::Object(stored)).map_err(|error| error.to_string())?;
    let temp = path.with_extension("json.tmp");
    std::fs::write(&temp, text).map_err(|error| format!("保存设置失败：{error}"))?;
    std::fs::rename(&temp, path).map_err(|error| format!("保存设置失败：{error}"))
}

#[tauri::command]
fn load_settings(app: tauri::AppHandle) -> String {
    read_settings_file(&settings_path(&app))
}

#[tauri::command]
fn save_settings(app: tauri::AppHandle, settings: String) -> Result<(), String> {
    let value: serde_json::Value = serde_json::from_str(&settings).map_err(|error| format!("设置格式无效：{error}"))?;
    let object = value.as_object().ok_or_else(|| "设置格式无效".to_string())?;
    write_settings_file(&settings_path(&app), object)
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![pick_files, pick_folder_files, expand_input_paths, pick_output, run_action, run_instances, run_header, run_restore, run_pg_info, run_batch, app_version, initial_files, restored_list, restored_action, load_settings, save_settings])
        .run(tauri::generate_context!())
        .expect("error while running DataGetTool");
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    fn settings_with(entries: &[(&str, Value)]) -> serde_json::Map<String, Value> {
        entries.iter().map(|(key, value)| (key.to_string(), value.clone())).collect()
    }

    fn test_settings_path(name: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!("datagettool-settings-{name}-{}.json", std::process::id()))
    }

    #[test]
    fn secrets_round_trip_through_dpapi_and_reject_foreign_input() {
        let plain = "密码 P@ss\"'\\";
        let sealed = protect_secret(plain).unwrap();
        assert!(sealed.starts_with("dpapi:"), "{sealed}");
        assert!(!sealed.contains("P@ss"), "{sealed}");
        assert_eq!(unprotect_secret(&sealed).unwrap(), plain);
        assert!(unprotect_secret("dpapi:00").is_err());
        assert!(unprotect_secret("plain-text").is_err());
        let mut tampered = sealed.clone();
        tampered.pop();
        // 原末位恰为 0 时换成 1，保证密文确实被改动。
        tampered.push(if sealed.ends_with('0') { '1' } else { '0' });
        assert!(unprotect_secret(&tampered).is_err(), "{tampered}");
    }

    #[test]
    fn settings_file_never_stores_plaintext_and_reloads_only_remembered_secrets() {
        let path = test_settings_path("round-trip");
        let incoming = settings_with(&[
            ("server", json!("")),
            ("auth", json!("sql")),
            ("user", json!("sa")),
            ("remember_password", json!(true)),
            ("password", json!("Sql#secret-1")),
            ("remember_pg_password", json!(false)),
            ("pg_password", json!("Pg#secret-2")),
            ("pgPassword", json!("legacy-secret-3")),
        ]);
        write_settings_file(&path, &incoming).unwrap();
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.contains("secret"), "{raw}");
        let stored: Value = serde_json::from_str(&raw).unwrap();
        for key in PLAINTEXT_SECRET_KEYS {
            assert!(stored.get(key).is_none(), "{raw}");
        }
        assert!(stored["password_dpapi"].as_str().is_some_and(|text| text.starts_with("dpapi:")), "{raw}");
        assert!(stored.get("pg_password_dpapi").is_none(), "{raw}");
        assert_eq!(stored["user"], json!("sa"));
        let loaded: Value = serde_json::from_str(&read_settings_file(&path)).unwrap();
        assert_eq!(loaded["password"], json!("Sql#secret-1"));
        assert_eq!(loaded["remember_password"], json!(true));
        assert!(loaded.get("pg_password").is_none());

        // 取消「记住密码」：已保存的密文被清除，其余设置保留。
        let mut updated = incoming.clone();
        updated.insert("remember_password".into(), json!(false));
        write_settings_file(&path, &updated).unwrap();
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.contains("dpapi:"), "{raw}");
        let loaded: Value = serde_json::from_str(&read_settings_file(&path)).unwrap();
        assert!(loaded.get("password").is_none());
        assert_eq!(loaded["user"], json!("sa"));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn empty_password_box_clears_the_saved_secret() {
        let path = test_settings_path("empty");
        let mut incoming = settings_with(&[("remember_password", json!(true)), ("password", json!("Sql#secret-1"))]);
        write_settings_file(&path, &incoming).unwrap();
        incoming.insert("password".into(), json!(""));
        write_settings_file(&path, &incoming).unwrap();
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.contains("dpapi:"), "{raw}");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn load_drops_sealed_secret_it_cannot_decrypt() {
        let sealed = protect_secret("Sql#secret-1").unwrap();
        // 只留下 DPAPI 头部、没有密文本身的残缺密文：等同于另一台电脑或另一个 Windows 账号保存后解不开的情形，按「没有保存过密码」处理。
        let foreign = format!("{SECRET_SCHEME}{}", &sealed[SECRET_SCHEME.len()..SECRET_SCHEME.len() + 48]);
        let raw = json!({ "server": ".", "remember_password": true, "password_dpapi": foreign }).to_string();
        let loaded: Value = serde_json::from_str(&loaded_settings(&raw)).unwrap();
        assert!(loaded.get("password").is_none());
        assert_eq!(loaded["remember_password"], json!(true));
        assert_eq!(loaded["server"], json!("."));
        assert_eq!(loaded_settings("not json"), "{}");
    }

    #[test]
    fn header_args_includes_script_out_and_all_optional_fields() {
        let args = header_args(
            "C:\\data\\a.bak",
            "SRV\\INST",
            "sql",
            " sa ",
            "p@ss",
            " DB ",
            "C:\\data",
            "C:\\log",
            "C:\\data\\a.bak.restore.sql",
        );
        assert_eq!(
            args,
            vec![
                "header", "--path", "C:\\data\\a.bak",
                "--server", "SRV\\INST",
                "--auth", "sql",
                "--user", "sa",
                "--db-name", "DB",
                "--data-dir", "C:\\data",
                "--log-dir", "C:\\log",
                "--script-out", "C:\\data\\a.bak.restore.sql",
                "--password-env", "DATAGETTOOL_HEADER_PASSWORD",
            ]
        );
    }

    #[test]
    fn header_args_omits_empty_fields_and_blank_script_out() {
        let minimal = header_args("C:\\data\\a.bak", "", "windows", "", "", "", "", "", "  ");
        assert_eq!(minimal, vec!["header", "--path", "C:\\data\\a.bak", "--auth", "windows"]);
        // 非 sql 的 auth 一律按 windows 传；script_out 两端空白被去除
        let trimmed = header_args("C:\\data\\a.bak", " SRV ", "other", "", "", "", "", "", " C:\\out\\x.restore.sql ");
        assert_eq!(
            trimmed,
            vec![
                "header", "--path", "C:\\data\\a.bak",
                "--server", "SRV",
                "--auth", "windows",
                "--script-out", "C:\\out\\x.restore.sql",
            ]
        );
    }
}
