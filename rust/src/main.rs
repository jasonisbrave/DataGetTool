use chrono::Local;
use encoding_rs::{Encoding, UTF_16BE, UTF_16LE};
use flate2::read::GzDecoder;
use regex::Regex;
use odbc_api::buffers::TextRowSet;
use odbc_api::{ConnectionOptions, Cursor, Environment, ResultSetMetadata};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};
use winreg::enums::{HKEY_LOCAL_MACHINE, KEY_READ, KEY_WOW64_32KEY, KEY_WOW64_64KEY};
use winreg::RegKey;

const TAPE_MAGIC: &[u8] = b"TAPE";
const MSCI_MAGIC: &[u8] = b"MSCI";
const OFFSET_AFTER_MSCI: i64 = 168;
const BACKUP_TYPE_OFFSET: usize = 3750;
const BACKUP_TYPE_BEFORE_VERSION: i64 = 7;
const MSSQLBAK_MAGIC: &[u8] = b"MSSQLBAK";
const MSSQLBAK_HEADER_SIZE: usize = 512;
const MSSQLBAK_FLAG_COMPRESSED: u32 = 1;
const FORMAT_MTF: &str = "MTF";
const FORMAT_MSSQLBAK: &str = "MSSQLBAK";
const FORMAT_UNKNOWN: &str = "unknown";

#[derive(Debug)]
struct AppError {
    code: &'static str,
    message: String,
    exit_code: u8,
}

impl AppError {
    fn input(message: impl Into<String>) -> Self {
        Self { code: "INVALID_INPUT", message: message.into(), exit_code: 2 }
    }
    fn internal(message: impl Into<String>) -> Self {
        Self { code: "INTERNAL", message: message.into(), exit_code: 5 }
    }
}

type AppResult<T> = Result<T, AppError>;

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || args[0] == "-h" || args[0] == "--help" {
        print_usage();
        return ExitCode::SUCCESS;
    }
    let result = match args[0].as_str() {
        "inspect" => command_inspect(&args[1..]),
        "tar" => command_tar(&args[1..]),
        "ba" => command_ba(&args[1..]),
        "xml" => command_xml(&args[1..]),
        "batch" => match command_batch(&args[1..]) {
            Ok(value) => {
                println!("{}", serde_json::to_string(&value).unwrap_or_else(|_| "{\"ok\":false,\"error\":{\"code\":\"INTERNAL\",\"message\":\"serialize failed\"}}".into()));
                return if value.get("ok").and_then(Value::as_bool) == Some(true) { ExitCode::SUCCESS } else { ExitCode::from(2) };
            }
            Err(error) => Err(error),
        },
        "instances" => command_instances(&args[1..]),
        "header" => command_header(&args[1..]),
        "restore" => command_restore(&args[1..]),
        "pg-info" => command_pg_info(&args[1..]),
        "restored" => command_restored(&args[1..]),
        _ => Err(AppError::input(format!("未知命令：{}", args[0]))),
    };
    match result {
        Ok(value) => {
            println!("{}", serde_json::to_string(&value).unwrap_or_else(|_| "{\"ok\":false,\"error\":{\"code\":\"INTERNAL\",\"message\":\"serialize failed\"}}".into()));
            ExitCode::SUCCESS
        }
        Err(error) => {
            let value = json!({"ok": false, "error": {"code": error.code, "message": error.message}});
            println!("{}", serde_json::to_string(&value).unwrap_or_default());
            ExitCode::from(error.exit_code)
        }
    }
}

fn print_usage() {
    println!(
        "DataGetTool Rust CLI (first slice)\n\
         Commands:\n\
           inspect --path X.bak\n\
           tar --path X.tar|.tar.gz|.tgz [--out DIR]\n\
           ba --path X.ba_ [--out DIR]\n\
           xml | instances | header | restore | pg-info\n\
           batch --type xml|tar|ba --path A [--path B ...] [--out DIR]\n\
         Output is one JSON document; exit code 0=ok, non-zero=error."
    );
}

fn arg_value(args: &[String], name: &str) -> Option<String> {
    let mut index = 0;
    while index < args.len() {
        if args[index] == name {
            return args.get(index + 1).cloned();
        }
        if let Some(value) = args[index].strip_prefix(&format!("{}=", name)) {
            return Some(value.to_string());
        }
        index += 1;
    }
    None
}

fn arg_values(args: &[String], name: &str) -> Vec<String> {
    let prefix = format!("{}=", name);
    let mut values = Vec::new();
    let mut index = 0;
    while index < args.len() {
        if args[index] == name {
            if let Some(value) = args.get(index + 1) {
                values.push(value.clone());
                index += 2;
                continue;
            }
        } else if let Some(value) = args[index].strip_prefix(&prefix) {
            values.push(value.to_string());
        }
        index += 1;
    }
    values
}

fn clean_path(path: PathBuf) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(rest) = text.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{rest}"));
    }
    if let Some(rest) = text.strip_prefix(r"\\?\") {
        return PathBuf::from(rest);
    }
    path
}

fn require_file(value: &str, label: &str) -> AppResult<PathBuf> {
    let path = fs::canonicalize(value).map(|path| clean_path(path)).map_err(|_| AppError::input(format!("{label}不存在：{value}")))?;
    if !path.is_file() {
        return Err(AppError::input(format!("{label}不存在：{path:?}")));
    }
    Ok(path)
}

fn sql_version(path: &Path) -> (Option<String>, Option<i16>) {
    let mut file = match File::open(path) {
        Ok(file) => file,
        Err(_) => return (None, None),
    };
    let mut magic = [0u8; 4];
    if file.read_exact(&mut magic).is_err() || magic != TAPE_MAGIC {
        return (None, None);
    }
    let mut window = Vec::new();
    let mut base: u64 = 4;
    let mut chunk = vec![0u8; 65536];
    loop {
        let read = match file.read(&mut chunk) {
            Ok(0) => return (None, None),
            Ok(read) => read,
            Err(_) => return (None, None),
        };
        window.extend_from_slice(&chunk[..read]);
        if let Some(index) = window.windows(MSCI_MAGIC.len()).position(|item| item == MSCI_MAGIC) {
            let position = base + index as u64 + MSCI_MAGIC.len() as u64;
            let seek_position = position + OFFSET_AFTER_MSCI as u64;
            if file.seek(SeekFrom::Start(seek_position)).is_err() {
                return (None, None);
            }
            let mut raw = [0u8; 2];
            if file.read_exact(&mut raw).is_err() {
                return (None, None);
            }
            let code = i16::from_le_bytes(raw);
            return (Some(version_name(code)), Some(code));
        }
        let keep = MSCI_MAGIC.len() - 1;
        if window.len() > keep {
            let new_base = base + (window.len() - keep) as u64;
            window = window.split_off(window.len() - keep);
            base = new_base;
        }
    }
}

fn version_name(code: i16) -> String {
    match code {
        406 => "SQL Server 6.0",
        408 => "SQL Server 6.5",
        515 => "SQL Server 7.0",
        539 => "SQL Server 2000",
        611 => "SQL Server 2005",
        612 => "SQL Server 2005 SP2+ (VarDecimal)",
        655 => "SQL Server 2008",
        660 | 661 => "SQL Server 2008 R2",
        684 => "SQL Server 2012 CTP1 (Denali)",
        706 => "SQL Server 2012",
        782 => "SQL Server 2014",
        852 => "SQL Server 2016",
        854 => "SQL Server 2016 SP1+",
        868 | 869 => "SQL Server 2017",
        895 | 896 | 897 | 902 | 904 => "SQL Server 2019",
        950 | 957 => "SQL Server 2022",
        997 => "SQL Server 2025 CTP 1.5",
        other => return format!("Unknown (code: {other})"),
    }
    .to_string()
}

fn min_server(code: Option<i16>) -> Option<(u8, u8)> {
    match code? {
        406 | 408 | 515 | 539 => Some((8, 0)),
        611 | 612 => Some((9, 0)),
        655 => Some((10, 0)),
        660 | 661 => Some((10, 50)),
        684 | 706 => Some((11, 0)),
        782 => Some((12, 0)),
        852 | 854 => Some((13, 0)),
        868 | 869 => Some((14, 0)),
        895 | 896 | 897 | 902 | 904 => Some((15, 0)),
        950 | 957 => Some((16, 0)),
        997 => Some((17, 0)),
        _ => None,
    }
}

fn product_name(major: u8, minor: u8) -> &'static str {
    match major {
        8 => "SQL Server 2000",
        9 => "SQL Server 2005",
        10 => if minor >= 50 { "SQL Server 2008 R2" } else { "SQL Server 2008" },
        11 => "SQL Server 2012",
        12 => "SQL Server 2014",
        13 => "SQL Server 2016",
        14 => "SQL Server 2017",
        15 => "SQL Server 2019",
        16 => "SQL Server 2022",
        17 => "SQL Server 2025",
        _ => "未知版本",
    }
}

fn read_signature(path: &Path) -> Value {
    let mut head = vec![0u8; MSSQLBAK_HEADER_SIZE];
    let Ok(mut file) = File::open(path) else {
        return json!({"format": FORMAT_UNKNOWN});
    };
    let read = file.read(&mut head).unwrap_or(0);
    head.truncate(read);
    if head.starts_with(MSSQLBAK_MAGIC) {
        let mut header_version = 0u32;
        let mut flags = 0u32;
        if head.len() >= 16 {
            header_version = u32::from_le_bytes(head[8..12].try_into().unwrap());
            flags = u32::from_le_bytes(head[12..16].try_into().unwrap());
        }
        return json!({
            "format": FORMAT_MSSQLBAK,
            "header_version": header_version,
            "flags": flags,
            "compressed": flags & MSSQLBAK_FLAG_COMPRESSED != 0
        });
    }
    if head.starts_with(TAPE_MAGIC) {
        return json!({"format": FORMAT_MTF});
    }
    for (magic, label, hint) in [
        (b"\x1f\x8b".as_slice(), "gzip", "文件实为 gzip 压缩包：改名为 .ba_ 用本工具解压，或手动解压后再处理。"),
        (b"7z\xbc\xaf\x27\x1c".as_slice(), "7z", "文件实为 7z 压缩包：解压后再处理。"),
        (b"PK\x03\x04".as_slice(), "zip", "文件实为 zip 压缩包：解压后再处理。"),
        (b"Rar!\x1a\x07".as_slice(), "RAR", "文件实为 RAR 压缩包：解压后再处理。"),
        (b"SQLite format 3\0".as_slice(), "SQLite", "文件是 SQLite 数据库文件，不是 SQL Server 备份。"),
        (b"%PDF".as_slice(), "PDF", "文件是 PDF 文档，不是 SQL Server 备份。"),
    ] {
        if head.starts_with(magic) {
            return json!({"format": FORMAT_UNKNOWN, "signature": {"label": label, "hint": hint}});
        }
    }
    json!({"format": FORMAT_UNKNOWN})
}

fn backup_type(path: &Path, signature: &Value) -> String {
    let format = signature.get("format").and_then(Value::as_str).unwrap_or(FORMAT_UNKNOWN);
    if format == FORMAT_MSSQLBAK {
        return format!("压缩备份 (Compressed, MSSQLBAK v{})", signature.get("header_version").and_then(Value::as_u64).unwrap_or(0));
    }
    if format != FORMAT_MTF {
        return "未知类型".into();
    }
    let Ok(mut file) = File::open(path) else { return "未知类型".into(); };
    let mut head = vec![0u8; 8192];
    let read = file.read(&mut head).unwrap_or(0);
    head.truncate(read);
    let mut offsets = vec![BACKUP_TYPE_OFFSET];
    if let Some(index) = head.windows(MSCI_MAGIC.len()).position(|item| item == MSCI_MAGIC) {
        let offset = index as i64 + MSCI_MAGIC.len() as i64 + OFFSET_AFTER_MSCI - BACKUP_TYPE_BEFORE_VERSION;
        if offset >= 0 {
            offsets.push(offset as usize);
        }
    }
    for offset in offsets {
        let label = match head.get(offset).copied() {
            Some(b'D') => "完整备份 (Full)",
            Some(b'L') => "事务日志备份 (Log)",
            Some(b'I') => "差异备份 (Differential)",
            _ => continue,
        };
        return label.into();
    }
    "未知类型".into()
}

fn estimate_encryption(path: &Path) -> Value {
    const SAMPLE: usize = 65536;
    const MIN_SIZE: u64 = 4 * 1024 * 1024;
    let Ok(metadata) = fs::metadata(path) else {
        return json!({"checked": false, "suspected": false, "reason": "读取失败"});
    };
    let size = metadata.len();
    if size < MIN_SIZE {
        return json!({"checked": false, "suspected": false, "reason": "文件太小，未做统计判断"});
    }
    let Ok(mut file) = File::open(path) else {
        return json!({"checked": false, "suspected": false, "reason": "读取失败"});
    };
    let mut values = Vec::new();
    for ratio in 1..=4u64 {
        let start = (size * ratio / 5).min(size.saturating_sub(SAMPLE as u64));
        if file.seek(SeekFrom::Start(start)).is_err() {
            return json!({"checked": false, "suspected": false, "reason": "读取失败"});
        }
        let mut block = vec![0u8; SAMPLE];
        let Ok(read) = file.read(&mut block) else {
            return json!({"checked": false, "suspected": false, "reason": "读取失败"});
        };
        block.truncate(read);
        if block.is_empty() {
            return json!({"checked": false, "suspected": false, "reason": "读取失败"});
        }
        let mut counts: HashMap<u8, usize> = HashMap::new();
        for byte in &block {
            *counts.entry(*byte).or_insert(0) += 1;
        }
        let expected = block.len() as f64 / 256.0;
        let mut chi = 0.0;
        for count in counts.values() {
            chi += (*count as f64 - expected).powi(2) / expected;
        }
        chi += (256 - counts.len()) as f64 * expected;
        values.push((chi * 10.0).round() / 10.0);
    }
    let suspected = values.iter().all(|value| *value < 350.0);
    json!({"checked": true, "suspected": suspected, "chi2": values})
}

fn tsql_literal(value: &str) -> String {
    format!("N'{}'", value.replace('\'', "''"))
}

fn sql_commands(path: &Path, compatible: &[String]) -> Value {
    let disk = format!("DISK = {}", tsql_literal(&path.to_string_lossy()));
    let connect_hint = if let Some(server) = compatible.first() {
        format!("-- 在 SSMS 中连接 {server}（或其它兼容实例）后执行：")
    } else {
        "-- 在 SSMS 中连接兼容的 SQL Server 实例后执行：".to_string()
    };
    json!({
        "connect_hint": connect_hint,
        "headeronly": format!("RESTORE HEADERONLY FROM {disk};"),
        "filelistonly": format!("RESTORE FILELISTONLY FROM {disk};"),
        "restore_template": format!("-- 还原为临时库：把 <数据文件LogicalName> 换成 FILELISTONLY 的 LogicalName，路径为 SQL Server 服务端路径\nRESTORE DATABASE [<数据库名>]\nFROM {disk}\nWITH MOVE N'<数据文件LogicalName>' TO N'<目录>\\<数据库名>.mdf',\n     MOVE N'<日志LogicalName>'     TO N'<目录>\\<数据库名>_log.ldf',\n     REPLACE, STATS = 10;")
    })
}

fn hints(signature: &Value, version: Option<&str>, code: Option<i16>, min: Option<(u8, u8)>, encryption: &Value, instances: &[Value]) -> Vec<String> {
    let mut lines = Vec::new();
    match signature.get("format").and_then(Value::as_str).unwrap_or(FORMAT_UNKNOWN) {
        FORMAT_MSSQLBAK => {
            lines.push(format!(
                "文件格式：MSSQLBAK（头版本 {}，标志位 {}）—— SQL Server 2022 及以上版本用 WITH COMPRESSION / WITH ENCRYPTION 生成的备份，版本号在压缩块内，无法直接读取。",
                signature.get("header_version").and_then(Value::as_u64).unwrap_or(0),
                signature.get("flags").and_then(Value::as_u64).unwrap_or(0)
            ));
            if encryption.get("suspected").and_then(Value::as_bool).unwrap_or(false) {
                lines.push("数据分布接近均匀随机，疑似加密备份：还原需要源服务器上加密所用的证书（含私钥）或非对称密钥，否则无法还原（可通过实例查询备份头确认）。".into());
            }
            lines.push("兼容性：只有 SQL Server 2022 (16.x) 及以上实例能读取。2019 及以下实例会报 Msg 3241「媒体簇格式不正确」，经 ODBC 的第三方采集工具（如鼎信诺）则显示为 SQLSTATE = 37000 —— 这不是文件损坏，而是实例版本过低。".into());
        }
        FORMAT_MTF => {
            if let Some(code) = code {
                lines.push(format!(
                    "兼容性：数据库内部版本 {code} 对应 {}，只能还原到 {} 或更高版本的实例（SQL Server 不支持降级还原）。",
                    version.unwrap_or("未知版本"), version.unwrap_or("该版本")
                ));
            } else {
                lines.push("未能读取数据库内部版本号：可能不是有效的 SQL Server 备份，或文件不完整。".into());
            }
        }
        _ => {
            if let Some(detail) = signature.get("signature") {
                lines.push(format!(
                    "文件不是 SQL Server 备份（TAPE / MSSQLBAK）格式；检测到 {} 文件头。{}",
                    detail.get("label").and_then(Value::as_str).unwrap_or("未知"),
                    detail.get("hint").and_then(Value::as_str).unwrap_or("")
                ));
            } else {
                lines.push("文件头既不是 TAPE 也不是 MSSQLBAK：不是 SQL Server 原生备份（可能是第三方备份工具格式或已损坏）。".into());
            }
        }
    }
    if let Some((major, minor)) = min {
        let need = product_name(major, minor);
        let upgrade = if major >= 16 { "可安装 SQL Server 2022 Express（免费，单库上限 10GB）后还原。" } else { "请安装相应版本的 SQL Server 实例。" };
        if instances.is_empty() {
            lines.push(format!("本机未发现已安装的 SQL Server 实例。{upgrade}"));
        } else {
            lines.push(format!("本机 SQL Server 实例（需 {need} 及以上）："));
            let mut any_compatible = false;
            for instance in instances {
                let compatible = instance_can_read(instance, Some((major, minor)));
                any_compatible |= compatible;
                let server = instance.get("server").and_then(Value::as_str).unwrap_or("");
                let detail = instance.get("product").and_then(Value::as_str).map(|product| {
                    format!("{product} ({})", instance.get("version").and_then(Value::as_str).unwrap_or(""))
                }).unwrap_or_else(|| "版本未知".into());
                let state = instance.get("state").and_then(Value::as_str).unwrap_or("状态未知");
                lines.push(format!("  {} {:<22} {detail}  [{state}]{}", if compatible { '✓' } else { '✗' }, server, if compatible { "" } else { " —— 版本过低" }));
            }
            if !any_compatible {
                lines.push(format!("本机没有能读取该备份的实例。{upgrade}"));
            }
            for instance in instances {
                if instance_can_read(instance, Some((major, minor))) {
                    let state = instance.get("state").and_then(Value::as_str).unwrap_or("");
                    if !state.is_empty() && state != "RUNNING" {
                        let server = instance.get("server").and_then(Value::as_str).unwrap_or("");
                        let service = instance.get("service").and_then(Value::as_str).unwrap_or("");
                        lines.push(format!("实例 {server} 当前未启动（{state}）：可执行 net start \"{service}\"。"));
                    }
                }
            }
        }
    }
    lines.push("提示：备份文件路径按 SQL Server 服务端解析，SQL Server 服务账户需对该文件有读取权限。".into());
    lines
}

fn instance_can_read(instance: &Value, min: Option<(u8, u8)>) -> bool {
    let Some((need_major, need_minor)) = min else { return true; };
    let major = instance.get("major").and_then(Value::as_i64).unwrap_or(0) as u8;
    let minor = instance.get("minor").and_then(Value::as_i64).unwrap_or(0) as u8;
    (major, minor) >= (need_major, need_minor)
}

fn service_state(service: &str) -> Option<String> {
    let output = Command::new("sc").args(["query", service]).output().ok()?;
    let text = String::from_utf8_lossy(&output.stdout);
    let line = text.lines().find(|line| line.trim_start().starts_with("STATE"))?;
    let token = line.split(':').nth(1)?.trim().split_whitespace().nth(1)?;
    Some(match token {
        "1" => "STOPPED",
        "2" => "START_PENDING",
        "3" => "STOP_PENDING",
        "4" => "RUNNING",
        "5" => "CONTINUE_PENDING",
        "6" => "PAUSE_PENDING",
        "7" => "PAUSED",
        other => other,
    }.to_string())
}

fn list_local_sql_instances() -> Vec<Value> {
    let mut found: HashMap<String, (String, Option<String>)> = HashMap::new();
    let base = RegKey::predef(HKEY_LOCAL_MACHINE);
    for view in [KEY_WOW64_64KEY, KEY_WOW64_32KEY] {
        let Ok(key) = base.open_subkey_with_flags(r"SOFTWARE\Microsoft\Microsoft SQL Server\Instance Names\SQL", KEY_READ | view) else {
            continue;
        };
        for (name, _) in key.enum_values().flatten() {
            if found.contains_key(&name) {
                continue;
            }
            let instance_id: String = key.get_value(&name).unwrap_or_default();
            if instance_id.is_empty() {
                continue;
            }
            let version = base
                .open_subkey_with_flags(format!(r"SOFTWARE\Microsoft\Microsoft SQL Server\{instance_id}\Setup"), KEY_READ | view)
                .ok()
                .and_then(|sub| sub.get_value::<String, _>("Version").ok());
            found.insert(name, (instance_id, version));
        }
    }
    let host = env::var("COMPUTERNAME").or_else(|_| env::var("HOSTNAME")).unwrap_or_else(|_| "localhost".into());
    let mut names: Vec<String> = found.keys().cloned().collect();
    names.sort_by_key(|name| name.to_ascii_lowercase());
    let mut result = Vec::new();
    for name in names {
        let (instance_id, version) = &found[&name];
        let parsed = version.as_deref().and_then(|value| {
            let mut parts = value.split('.');
            let major = parts.next()?.parse::<u8>().ok()?;
            let minor = parts.next().and_then(|value| value.parse::<u8>().ok()).unwrap_or(0);
            Some((major, minor))
        });
        let is_default = name.eq_ignore_ascii_case("MSSQLSERVER");
        let service = if is_default { "MSSQLSERVER".to_string() } else { format!("MSSQL${name}") };
        result.push(json!({
            "name": name,
            "server": if is_default { ".".to_string() } else { format!(".\\{name}") },
            "full_server": if is_default { host.clone() } else { format!("{host}\\{name}") },
            "service": service,
            "instance_id": instance_id,
            "version": version,
            "major": parsed.map(|value| value.0),
            "minor": parsed.map(|value| value.1),
            "product": parsed.map(|value| product_name(value.0, value.1)),
            "state": service_state(&service)
        }));
    }
    result
}

fn command_instances(args: &[String]) -> AppResult<Value> {
    let mut instances = list_local_sql_instances();
    let path = arg_value(args, "--path").unwrap_or_default();
    if path.is_empty() {
        for instance in &mut instances {
            instance["compatible"] = Value::Bool(true);
        }
        return Ok(json!({"ok": true, "action": "instances", "instances": instances, "compatible_instances": []}));
    }
    let inspected = command_inspect(&["--path".into(), path])?;
    let min = inspected.get("min_server_major").and_then(Value::as_u64).map(|major| {
        let minor = inspected.get("min_server_version").and_then(Value::as_str).and_then(|value| value.split('.').nth(1)).and_then(|value| value.parse::<u8>().ok()).unwrap_or(0);
        (major as u8, minor)
    });
    let mut compatible = Vec::new();
    for instance in &mut instances {
        let ok = instance_can_read(instance, min);
        instance["compatible"] = Value::Bool(ok);
        if ok {
            if let Some(server) = instance.get("server").and_then(Value::as_str) {
                compatible.push(server.to_string());
            }
        }
    }
    Ok(json!({
        "ok": true,
        "action": "instances",
        "instances": instances,
        "compatible_instances": compatible,
        "min_server_product": inspected.get("min_server_product"),
        "hints": inspected.get("hints")
    }))
}

fn command_inspect(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("inspect 需要 --path"))?;
    let path = require_file(&value, "BAK 文件")?;
    let signature = read_signature(&path);
    let format = signature.get("format").and_then(Value::as_str).unwrap_or(FORMAT_UNKNOWN);
    let (version, code) = sql_version(&path);
    let encryption = if format == FORMAT_MSSQLBAK { estimate_encryption(&path) } else { Value::Null };
    let min = if format == FORMAT_MSSQLBAK { Some((16u8, 0u8)) } else { min_server(code) };
    let backup_type = backup_type(&path, &signature);
    let mut backup_type_text = backup_type.clone();
    if encryption.get("suspected").and_then(Value::as_bool).unwrap_or(false) {
        backup_type_text.push_str("（数据分布疑似加密）");
    }    let logs = vec![
        format!("文件：{}", path.file_name().and_then(|name| name.to_str()).unwrap_or("")),
        format!("SQL Server 版本：{}（内部版本号：{}）", version.as_deref().unwrap_or("未识别"), code.map(|value| value.to_string()).unwrap_or_else(|| "—".into())),
        format!("备份类型：{backup_type_text}"),
    ];
    let mut instances = list_local_sql_instances();
    let mut compatible = Vec::new();
    for instance in &mut instances {
        let ok = instance_can_read(instance, min);
        instance["compatible"] = Value::Bool(ok);
        if ok {
            if let Some(server) = instance.get("server").and_then(Value::as_str) {
                compatible.push(server.to_string());
            }
        }
    }
    let mut all_logs = logs;
    all_logs.extend(hints(&signature, version.as_deref(), code, min, &encryption, &instances));
    Ok(json!({
        "ok": true,
        "action": "inspect",
        "path": path.to_string_lossy(),
        "format": format,
        "header": signature.as_object().map(|object| {
            let mut copy = object.clone();
            copy.remove("format");
            Value::Object(copy)
        }).unwrap_or_else(|| json!({})),
        "version": version,
        "version_code": code,
        "backup_type": backup_type_text,
        "encryption_check": encryption,
        "min_server_major": min.map(|value| value.0),
        "min_server_version": min.map(|value| format!("{}.{:02}", value.0, value.1)),
        "min_server_product": min.map(|value| product_name(value.0, value.1)),
        "local_instances": instances,
        "compatible_instances": compatible,
        "hints": hints(&signature, version.as_deref(), code, min, &encryption, &instances),
        "sql_commands": sql_commands(&path, &compatible),
        "logs": all_logs
    }))
}

fn command_tar(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("tar 需要 --path"))?;
    let source = require_file(&value, "TAR 文件")?;
    let output = output_dir(args, &source)?;
    tar_one(&source, &output)
}

fn tar_one(source: &Path, output: &Path) -> AppResult<Value> {
    fs::create_dir_all(output).map_err(|error| AppError::input(format!("创建输出目录失败：{error}")))?;
    let lower = source.file_name().and_then(|name| name.to_str()).unwrap_or("").to_ascii_lowercase();
    if !lower.ends_with(".tar") && !lower.ends_with(".tar.gz") && !lower.ends_with(".tgz") {
        return Err(AppError::input("只支持 .tar / .tar.gz / .tgz"));
    }
    let mut logs = Vec::new();
    let file = File::open(source).map_err(|error| AppError::input(format!("打开 TAR 失败：{error}")))?;
    // 文件头说了算：叫 .tar 但实际是 gzip 的也按压缩包解（旧版 tarfile.open("r:*") 同样按文件头识别）。
    let gzipped = read_magic(source)?.starts_with(b"\x1f\x8b");
    if gzipped {
        unpack_tar(GzDecoder::new(file), output, &mut logs)?;
        logs.insert(0, if lower.ends_with(".tar") { "文件头是 gzip 压缩包，已按压缩包解开" } else { "已解压 gzip 外层" }.into());
    } else if lower.ends_with(".tar") {
        unpack_tar(file, output, &mut logs)?;
    } else {
        return Err(AppError::input("文件头不是 gzip（1f 8b），扩展名与内容不符：请改成 .tar 后重试"));
    }
    let mut dumps = Vec::new();
    collect_files(output, &mut dumps, &|path| path.extension().and_then(|value| value.to_str()).map(|value| value.eq_ignore_ascii_case("dump")).unwrap_or(false));
    dumps.sort();
    logs.push(format!("找到 {} 个 .dump 文件", dumps.len()));
    Ok(json!({
        "ok": true,
        "action": "tar",
        "output_dir": output.to_string_lossy(),
        "dump_files": dumps,
        "logs": logs
    }))
}

fn resolve_out(raw: &str) -> AppResult<PathBuf> {
    let output = fs::canonicalize(raw).map(|path| clean_path(path)).map_err(|_| AppError::input(format!("输出目录不存在：{raw}")))?;
    if !output.is_dir() {
        return Err(AppError::input(format!("输出目录不存在：{}", output.display())));
    }
    Ok(output)
}

fn output_dir(args: &[String], source: &Path) -> AppResult<PathBuf> {
    let raw = arg_value(args, "--out").unwrap_or_default();
    if raw.is_empty() {
        let output = source.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from("."));
        if !output.is_dir() {
            return Err(AppError::input(format!("输出目录不存在：{}", output.display())));
        }
        Ok(output)
    } else {
        resolve_out(&raw)
    }
}

fn unpack_tar<R: Read>(reader: R, output: &Path, logs: &mut Vec<String>) -> AppResult<()> {
    let mut archive = tar::Archive::new(reader);
    let entries = archive.entries().map_err(|error| AppError::input(format!("读取 TAR 失败：{error}")))?;
    for entry in entries {
        let mut entry = entry.map_err(|error| AppError::input(format!("读取 TAR 条目失败：{error}")))?;
        let name = entry.path().map_err(|error| AppError::input(format!("读取条目名称失败：{error}")))?.to_string_lossy().to_string();
        let kind = entry.header().entry_type();
        if !kind.is_file() && !kind.is_dir() {
            return Err(AppError::input(format!("拒绝解包特殊条目：{name}")));
        }
        let path = entry.path().map_err(|error| AppError::input(error.to_string()))?;
        if path.is_absolute() || path.components().any(|component| matches!(component, std::path::Component::ParentDir)) {
            return Err(AppError::input(format!("拒绝越界路径：{name}")));
        }
        entry.unpack_in(output).map_err(|error| AppError::input(format!("解包失败 {name}：{error}")))?;
        logs.push(format!("已解包：{name}"));
    }
    Ok(())
}

fn read_magic(path: &Path) -> AppResult<Vec<u8>> {
    let mut magic = Vec::with_capacity(6);
    File::open(path)
        .map_err(|error| AppError::input(format!("读取文件头失败：{error}")))?
        .take(6)
        .read_to_end(&mut magic)
        .map_err(|error| AppError::input(format!("读取文件头失败：{error}")))?;
    Ok(magic)
}

fn sevenz_error(error: sevenz_rust2::Error) -> AppError {
    use sevenz_rust2::Error;
    let message = match &error {
        Error::PasswordRequired => "7z 文件带密码加密，暂不支持".to_string(),
        Error::MaybeBadPassword(_) => "7z 密码错误".to_string(),
        Error::ChecksumVerificationFailed => "7z 数据校验失败，文件可能已损坏".to_string(),
        Error::Io(inner, context) if context.is_empty() => format!("7z 读写失败：{inner}"),
        Error::Io(inner, context) => format!("7z 读写失败：{context}：{inner}"),
        Error::FileOpen(inner, name) => format!("打开 7z 文件失败：{name}：{inner}"),
        Error::UnsupportedCompressionMethod(method) => format!("7z 使用了不支持的压缩算法：{method}"),
        Error::Unsupported(reason) => format!("不支持的 7z 文件：{reason}"),
        Error::Other(reason) => format!("7z 解压失败：{reason}"),
        _ => format!("7z 解压失败：{error:?}"),
    };
    AppError::input(message)
}

/// 只含 `.`、`/`、`\` 的目录条目指的是解压目标目录本身。
fn names_archive_root(name: &str) -> bool {
    name.chars().all(|character| matches!(character, '.' | '/' | '\\'))
}

struct SevenZEntry {
    name: String,
    size: u64,
    has_stream: bool,
    is_directory: bool,
}

/// 解压 7z 归档到 `extract_dir`，返回归档内的文件数。
///
/// 解压后按归档清单逐个核对：每个条目都要落盘，带数据的条目大小必须一致。压缩库历史上会在
/// “目录条目夹在文件中间”的归档上不报错地漏掉末尾文件，所以不能凭解压函数返回成功就认定完整。
fn unpack_7z(source: &Path, extract_dir: &Path) -> AppResult<usize> {
    let mut reader = sevenz_rust2::ArchiveReader::open(source, sevenz_rust2::Password::empty()).map_err(sevenz_error)?;
    let expected: Vec<SevenZEntry> = reader
        .archive()
        .files
        .iter()
        .filter(|entry| !entry.is_anti_item)
        .map(|entry| SevenZEntry { name: entry.name.clone(), size: entry.size, has_stream: entry.has_stream, is_directory: entry.is_directory })
        .collect();
    reader
        .for_each_entries(|entry, data| {
            if entry.is_directory() && names_archive_root(entry.name()) {
                return Ok(true);
            }
            let path = sevenz_rust2::safe_join(extract_dir, entry.name())?;
            sevenz_rust2::default_entry_extract_fn(entry, data, &path)
        })
        .map_err(sevenz_error)?;
    verify_sevenz(&expected, extract_dir)
}

/// 按归档清单核对解压结果，返回文件数：每个条目都要落盘，带数据的条目大小必须一致。
fn verify_sevenz(expected: &[SevenZEntry], extract_dir: &Path) -> AppResult<usize> {
    let mut files = 0usize;
    let mut missing = Vec::new();
    for entry in expected {
        let path = sevenz_rust2::safe_join(extract_dir, &entry.name).map_err(sevenz_error)?;
        let intact = match fs::metadata(&path) {
            Ok(metadata) if entry.is_directory => metadata.is_dir(),
            Ok(metadata) => metadata.is_file() && (!entry.has_stream || metadata.len() == entry.size),
            Err(_) => false,
        };
        if intact {
            files += usize::from(!entry.is_directory);
        } else {
            missing.push(entry.name.as_str());
        }
    }
    if !missing.is_empty() {
        return Err(AppError::input(format!("7z 解压结果与归档清单不符（缺少或大小不一致）：{}", missing.iter().take(5).copied().collect::<Vec<_>>().join("、"))));
    }
    Ok(files)
}

fn base_name(source: &Path) -> String {
    let name = source.file_name().and_then(|value| value.to_str()).unwrap_or("archive");
    if name.to_ascii_lowercase().ends_with(".ba_") {
        name[..name.len() - 4].to_string()
    } else {
        source.file_stem().and_then(|value| value.to_str()).unwrap_or(name).to_string()
    }
}

fn command_ba(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("ba 需要 --path"))?;
    let source = require_file(&value, "BA_ 文件")?;
    let output = output_dir(args, &source)?;
    ba_one(&source, &output)
}

fn ba_one(source: &Path, output: &Path) -> AppResult<Value> {
    let base = base_name(source);
    let extract_dir = output.join(format!("{base}_extracted"));
    let mut logs = vec![format!("文件：{}", source.file_name().and_then(|value| value.to_str()).unwrap_or("")), format!("输出：{}", extract_dir.display())];
    let magic = read_magic(source)?;
    if magic.starts_with(b"\x1f\x8b") {
        fs::create_dir_all(&extract_dir).map_err(|error| AppError::input(format!("创建输出目录失败：{error}")))?;
        let mut decoder = GzDecoder::new(File::open(source).map_err(|error| AppError::input(error.to_string()))?);
        let mut target = File::create(extract_dir.join(&base)).map_err(|error| AppError::input(error.to_string()))?;
        std::io::copy(&mut decoder, &mut target).map_err(|error| AppError::input(format!("gzip 解压失败：{error}")))?;
        logs.push("检测到 gzip，已解压".into());
    } else if magic.starts_with(b"7z\xbc\xaf\x27\x1c") {
        fs::create_dir_all(&extract_dir).map_err(|error| AppError::input(format!("创建输出目录失败：{error}")))?;
        let count = unpack_7z(source, &extract_dir)?;
        logs.push("检测到 7z，已解压".into());
        logs.push(format!("已按归档清单核对，{count} 个文件完整"));
    } else {
        return Err(AppError::input(format!("不支持的 .ba_ 文件头：{:02x?}", magic)));
    }
    let mut baks = Vec::new();
    let mut files = Vec::new();
    collect_files(&extract_dir, &mut files, &|_| true);
    for path in files {
        let target = if path.extension().and_then(|value| value.to_str()).map(|value| value.eq_ignore_ascii_case("bak")).unwrap_or(false) {
            path.clone()
        } else {
            path.with_file_name(format!("{}.bak", path.file_name().and_then(|value| value.to_str()).unwrap_or("")))
        };
        if target != path {
            fs::rename(&path, &target).map_err(|error| AppError::input(format!("重命名失败：{error}")))?;
            logs.push(format!("重命名：{} → {}", path.display(), target.display()));
        }
        baks.push(target.to_string_lossy().to_string());
    }
    // 重复处理同一文件时，上次改名得到的 .bak 和这次新解出再改名的会是同一路径。
    baks.sort();
    baks.dedup();
    // 每个解出的备份各给一行诊断（版本、内部版本号、备份类型），和旧版一致，省得再逐个 inspect。
    for bak in &baks {
        let bak_path = Path::new(bak);
        let signature = read_signature(bak_path);
        let (version, code) = sql_version(bak_path);
        let note = if signature.get("format").and_then(Value::as_str) == Some(FORMAT_MSSQLBAK) { "，需 SQL Server 2022+ 实例读取（低版本报 Msg 3241 / SQLSTATE 37000）" } else { "" };
        logs.push(format!(
            "  {}：{}（{}），{}{note}",
            bak_path.file_name().and_then(|name| name.to_str()).unwrap_or(""),
            version.as_deref().unwrap_or("未识别 SQL Server 版本"),
            code.map(|value| value.to_string()).unwrap_or_else(|| "—".into()),
            backup_type(bak_path, &signature)
        ));
    }
    Ok(json!({
        "ok": true,
        "action": "ba",
        "output_dir": extract_dir.to_string_lossy(),
        "bak_files": baks,
        "logs": logs
    }))
}

fn collect_files(dir: &Path, out: &mut Vec<PathBuf>, predicate: &dyn Fn(&Path) -> bool) {
    let Ok(entries) = fs::read_dir(dir) else { return; };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            collect_files(&path, out, predicate);
        } else if path.is_file() && predicate(&path) {
            out.push(path);
        }
    }
}

fn xml_declared_encoding(head: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(head);
    let re = Regex::new(r#"(?i)encoding\s*=\s*["']([^"']+)["']"#).ok()?;
    re.captures(&text).and_then(|caps| caps.get(1)).map(|value| value.as_str().to_string())
}

fn xml_has_bom(raw: &[u8]) -> bool {
    raw.starts_with(&[0xEF, 0xBB, 0xBF])
}

fn check_xml_utf8(path: &Path) -> (bool, bool, Option<String>) {
    let raw = match fs::read(path) {
        Ok(raw) => raw,
        Err(_) => return (false, false, None),
    };
    let head = &raw[..raw.len().min(512)];
    let declared = xml_declared_encoding(head);
    (std::str::from_utf8(&raw).is_ok(), xml_has_bom(&raw), declared)
}

fn decode_candidate(raw: &[u8], label: &str) -> Option<String> {
    let lower = label.to_ascii_lowercase();
    if lower == "utf-8" || lower == "utf-8-sig" {
        return std::str::from_utf8(raw).ok().map(|text| text.strip_prefix('\u{feff}').unwrap_or(text).to_string());
    }
    let encoding: &'static Encoding = match lower.as_str() {
        "utf-16-le" | "utf-16le" => UTF_16LE,
        "utf-16-be" | "utf-16be" => UTF_16BE,
        _ => Encoding::for_label(label.as_bytes())?,
    };
    let (decoded, _actual, had_errors) = encoding.decode(raw);
    if had_errors {
        return None;
    }
    Some(decoded.strip_prefix('\u{feff}').unwrap_or(decoded.as_ref()).to_string())
}

fn convert_xml_to_utf8(source: &Path, target: &Path) -> Result<String, String> {
    let raw = fs::read(source).map_err(|error| format!("读取失败：{error}"))?;
    let declared = xml_declared_encoding(&raw[..raw.len().min(512)]);
    let mut candidates: Vec<String> = Vec::new();
    if raw.starts_with(&[0xFF, 0xFE]) {
        candidates.push("utf-16-le".into());
    } else if raw.starts_with(&[0xFE, 0xFF]) {
        candidates.push("utf-16-be".into());
    } else {
        candidates.push("utf-8".into());
        if let Some(value) = declared.as_deref() {
            if !value.eq_ignore_ascii_case("utf-8") && !value.eq_ignore_ascii_case("utf-8-sig") {
                candidates.push(value.to_string());
            }
        }
        for value in ["gb18030", "big5"] {
            if !candidates.iter().any(|candidate| candidate.eq_ignore_ascii_case(value)) {
                candidates.push(value.to_string());
            }
        }
    }
    let mut decoded: Option<(String, String)> = None;
    for label in &candidates {
        if let Some(text) = decode_candidate(&raw, label) {
            let upper = label.to_ascii_lowercase();
            let source_label = match upper.as_str() {
                "gb18030" => "gb18030",
                "big5" => "big5",
                other => other,
            };
            decoded = Some((text, source_label.to_string()));
            break;
        }
    }
    let (text, source_encoding) = decoded.ok_or_else(|| format!("无法识别编码（已尝试：{}）", candidates.join(", ")))?;
    let declaration = Regex::new(r#"(?i)(<\?xml[^>]*?encoding\s*=\s*["'])[^"']+(["'])"#).unwrap();
    let new_text = declaration.replace(&text, |caps: &regex::Captures| format!("{}utf-8{}", &caps[1], &caps[2]));
    fs::write(target, new_text.as_bytes()).map_err(|error| format!("写入失败：{error}"))?;
    Ok(source_encoding)
}

fn xml_tag_end(content: &str, lt: usize, limit: usize) -> usize {
    let bytes = content.as_bytes();
    let mut index = lt + 1;
    let mut quote: Option<u8> = None;
    while index < limit {
        let byte = bytes[index];
        if let Some(value) = quote {
            if byte == value {
                quote = None;
            }
        } else if byte == b'\'' || byte == b'"' {
            quote = Some(byte);
        } else if byte == b'>' {
            return index + 1;
        }
        index += 1;
    }
    limit
}

/// 从 start 起跳过空白（含全角空格、不换行空格等 Unicode 空白），返回第一个非空白字符的字节位置；到末尾返回 None。
fn skip_whitespace(text: &str, start: usize) -> Option<usize> {
    let mut look = start;
    for value in text[start..].chars() {
        if !value.is_whitespace() {
            return Some(look);
        }
        look += value.len_utf8();
    }
    None
}

/// 片段按「标签间隙」折行后的行数估计：与旧版 `len(re.findall(r">\s*<")) + 1` 一致（每个 `>` 加空白再加 `<` 算一行）。
fn line_count(fragment: &str) -> usize {
    let mut count = 1usize;
    for (position, _) in fragment.match_indices('>') {
        if let Some(look) = skip_whitespace(fragment, position + 1) {
            if fragment.as_bytes()[look] == b'<' {
                count += 1;
            }
        }
    }
    count
}

fn xml_tag_name(tag: &str) -> String {
    // 闭标签 `</name>` 前面的 `/` 也要去掉，否则取到空名字、永远匹配不上栈里的开标签
    let trimmed = tag.trim_start_matches(['<', '/', ' ', '\t', '\r', '\n']);
    trimmed
        .split(|value: char| value.is_whitespace() || value == '/' || value == '>')
        .next()
        .unwrap_or("")
        .to_string()
}

/// 从 start 处的 `<` 起找到这个标记节点的结束位置（不含）：注释、CDATA、处理指令按各自的结束符，
/// 普通标签按引号感知的 `>`（属性值里的 `>` 不算）。没闭合时返回 None。
fn xml_markup_end(content: &str, start: usize) -> Option<usize> {
    let rest = &content[start..];
    let closer = if rest.starts_with("<!--") {
        Some("-->")
    } else if rest.starts_with("<![CDATA[") {
        Some("]]>")
    } else if rest.starts_with("<?") {
        Some("?>")
    } else {
        None
    };
    if let Some(closer) = closer {
        return rest.find(closer).map(|index| start + index + closer.len());
    }
    let end = xml_tag_end(content, start, content.len());
    (end < content.len()).then_some(end)
}

/// `< !DOCTYPE …>` 这类声明的结束位置：内部子集 `[ … ]` 和引号里的 `>` 都不算结束。没闭合返回 None。
fn xml_declaration_end(content: &str, start: usize) -> Option<usize> {
    let mut depth = 0usize;
    let mut quote: Option<char> = None;
    for (offset, value) in content[start + 2..].char_indices() {
        if let Some(active) = quote {
            if value == active {
                quote = None;
            }
        } else {
            match value {
                '"' | '\'' => quote = Some(value),
                '[' => depth += 1,
                ']' => depth = depth.saturating_sub(1),
                '>' if depth == 0 => return Some(start + 2 + offset + 1),
                _ => {}
            }
        }
    }
    None
}

/// 一级子元素：(起点, 终点, 预计行数)，范围首尾相接、正好覆盖 inner_start..根闭标签；同时返回根闭标签的位置。
/// 夹在一级子元素之间的注释、CDATA、处理指令和文本跟着下一个子元素走；根开标签之后、根闭标签之前
/// 多出来的内容并入首尾元素——这样拼回各部分时不会丢任何节点（旧实现把处理指令当成未闭合的标签，
/// 之后的所有同级元素都不进任何 part）。
/// 根闭标签是"一级子元素全部闭合之后遇到的第一个 `</root_name>`"，和子元素在同一次扫描里确定：不能按
/// "最后一次出现"去找，根元素后面的尾注释、处理指令里只要写了 `</root>`，就会被当成根闭标签，最后一个
/// 子文件跟着损坏。limit 是扫描上限（传 content.len()），找不到根闭标签时返回 None。
fn top_level_elements(content: &str, inner_start: usize, limit: usize, root_name: &str) -> (Vec<(usize, usize, usize)>, Option<(usize, usize)>) {
    let mut elements: Vec<(usize, usize, usize)> = Vec::new();
    let mut stack: Vec<String> = Vec::new();
    let mut current_start: Option<usize> = None;
    let mut pos = inner_start;
    let mut scan = inner_start;
    let mut root_close: Option<(usize, usize)> = None;
    while scan < limit {
        let Some(relative) = content[scan..limit].find('<') else { break; };
        let lt = scan + relative;
        let rest = &content[lt..limit];
        if rest.starts_with("<!--") || rest.starts_with("<![CDATA[") || rest.starts_with("<?") {
            let closer = if rest.starts_with("<!--") { "-->" } else if rest.starts_with("<![CDATA[") { "]]>" } else { "?>" };
            match rest.find(closer) {
                Some(index) => scan = lt + index + closer.len(),
                None => break,
            }
            continue;
        }
        let tag_end = xml_tag_end(content, lt, limit);
        let tag = content[lt..tag_end].trim();
        if tag.starts_with("</") {
            if let Some(depth) = stack.iter().rposition(|name| *name == xml_tag_name(tag)) {
                stack.truncate(depth);
                if stack.is_empty() {
                    if let Some(start) = current_start.take() {
                        elements.push((start, tag_end, line_count(&content[start..tag_end])));
                        pos = tag_end;
                    }
                }
            } else if stack.is_empty() && xml_tag_name(tag) == root_name {
                root_close = Some((lt, tag_end));
                break;
            }
            scan = tag_end;
            continue;
        }
        if tag.ends_with("/>") {
            if stack.is_empty() {
                elements.push((pos, tag_end, line_count(&content[pos..tag_end])));
                pos = tag_end;
            }
            scan = tag_end;
            continue;
        }
        if stack.is_empty() {
            current_start = Some(pos);
        }
        stack.push(xml_tag_name(tag));
        scan = tag_end;
    }
    let inner_end = root_close.map(|(position, _)| position).unwrap_or(limit);
    // 最后一个子元素没闭合（文件损坏）时，剩下的内容也不能丢，整段算作一个元素
    if let Some(start) = current_start.take() {
        if start < inner_end {
            elements.push((start, inner_end, line_count(&content[start..inner_end])));
            pos = inner_end;
        }
    }
    // 根闭标签之前剩下的节点（尾随注释等）并入最后一个元素
    if pos < inner_end {
        if let Some(last) = elements.last_mut() {
            last.1 = inner_end;
            last.2 = line_count(&content[last.0..inner_end]);
        }
    }
    (elements, root_close)
}

/// 把片段里「标签结束 + 空白 + 下一个标签」的间隙规范成一个换行（与旧版 `re.sub(r">\s*<", ">\\n<")` 目的相同），
/// 但按节点扫描：属性值、CDATA、注释、处理指令里的 `>` `<` 原样保留。
/// 旧实现在这里把 `<` 写了两遍（`">\n<"` 之后索引仍停在 `<`），产出 `<<` 让下游解析失败。
fn replace_tag_gaps(fragment: &str) -> String {
    let mut result = String::with_capacity(fragment.len() + 16);
    let mut index = 0usize;
    while index < fragment.len() {
        if fragment[index..].starts_with('<') {
            let Some(end) = xml_markup_end(fragment, index) else {
                result.push_str(&fragment[index..]);
                break;
            };
            result.push_str(&fragment[index..end]);
            index = end;
            if let Some(look) = skip_whitespace(fragment, index) {
                if fragment.as_bytes()[look] == b'<' {
                    result.push('\n');
                    index = look;
                } else if look != index {
                    // 标签后面是非空白文本：原样保留这段空白
                    result.push_str(&fragment[index..look]);
                    index = look;
                }
            } else {
                result.push_str(&fragment[index..]);
                break;
            }
            continue;
        }
        let char_len = fragment[index..].chars().next().map(|value| value.len_utf8()).unwrap_or(1);
        result.push_str(&fragment[index..index + char_len]);
        index += char_len;
    }
    result
}

/// 片段开头若是「纯空白 + 下一个标签」，去掉这段空白：拼装子文件时每个元素之间本来就有一个换行。
/// 开头是非空白文本（根下的混合内容）时原样保留。
fn strip_formatting_gap(fragment: &str) -> &str {
    match fragment.find('<') {
        Some(position) if fragment[..position].trim().is_empty() => &fragment[position..],
        _ => fragment,
    }
}

fn split_large_xml(path: &Path, output_dir: &Path, logs: &mut Vec<String>, max_lines: usize, min_lines: usize) -> (Vec<String>, Option<String>) {
    let mut content = match fs::read_to_string(path) {
        Ok(content) => content,
        Err(error) => return (Vec::new(), Some(format!("读取文件失败：{error}"))),
    };
    if content.starts_with('\u{feff}') {
        content = content.trim_start_matches('\u{feff}').to_string();
    }
    let body_start = content.len() - content.trim_start().len();
    let default_declaration = "<?xml version=\"1.0\" encoding=\"utf-8\"?>".to_string();
    let (declaration, prolog_start) = if content[body_start..].starts_with("<?xml") {
        let Some(close) = content[body_start..].find("?>") else {
            return (Vec::new(), Some("XML 声明没有闭合（缺少 ?>）".into()));
        };
        let declaration_end = body_start + close + 2;
        let replaced = Regex::new(r#"(?i)encoding\s*=\s*["'][^"']+["']"#)
            .unwrap()
            .replace(&content[body_start..declaration_end], "encoding=\"utf-8\"")
            .to_string();
        (replaced, declaration_end)
    } else {
        (default_declaration, body_start)
    };
    // 声明和根元素之间的序言（DOCTYPE、注释、处理指令）原样保留，每个子文件都带上；
    // 旧实现把第一个 `<` 当成根开标签，遇到 <!DOCTYPE> 或 <?xml-stylesheet?> 就整体失败。
    let mut root_start = prolog_start;
    loop {
        let Some(cursor) = skip_whitespace(&content, root_start) else {
            return (Vec::new(), Some("无法找到根元素".into()));
        };
        let rest = &content[cursor..];
        let closer = if rest.starts_with("<!--") {
            Some("-->")
        } else if rest.starts_with("<?") {
            Some("?>")
        } else {
            None
        };
        if let Some(closer) = closer {
            let Some(offset) = rest.find(closer) else {
                let what = if closer == "-->" { "注释" } else { "处理指令" };
                return (Vec::new(), Some(format!("根元素之前的{what}没有闭合")));
            };
            root_start = cursor + offset + closer.len();
            continue;
        }
        if rest.starts_with("<!") {
            let Some(end) = xml_declaration_end(&content, cursor) else {
                return (Vec::new(), Some("根元素之前的 <!…> 声明（DOCTYPE 等）没有闭合".into()));
            };
            root_start = end;
            continue;
        }
        root_start = cursor;
        break;
    }
    let prolog = content[prolog_start..root_start].trim().to_string();
    let root_open_end = xml_tag_end(&content, root_start, content.len());
    let root_open_tag = &content[root_start..root_open_end];
    let root_name = xml_tag_name(root_open_tag);
    if root_name.is_empty() || root_name.starts_with('!') || root_name.starts_with('?') {
        return (Vec::new(), Some("无法解析根标签名".into()));
    }
    // 根闭标签和一级子元素在同一次扫描里确定（见 top_level_elements）
    let (mut elements, root_close) = top_level_elements(&content, root_open_end, content.len(), &root_name);
    let Some((root_close_pos, root_close_end)) = root_close else {
        return (Vec::new(), Some("无法找到根闭标签".into()));
    };
    let root_close_tag = content[root_close_pos..root_close_end].trim().to_string();
    // 根闭标签之后的内容（尾随注释、处理指令）也带到每个子文件
    let epilog = content[root_close_end..].trim().to_string();
    if elements.is_empty() {
        return (Vec::new(), Some("未找到一级子元素".into()));
    }
    // 根闭标签之前的纯空白不属于任何子元素：去掉，最后一个子文件才不会多出一个空行（与旧产物字节一致）
    if let Some(last) = elements.last_mut() {
        let fragment = &content[last.0..last.1];
        last.1 -= fragment.len() - fragment.trim_end().len();
    }
    let total_lines: usize = elements.iter().map(|(_, _, lines)| *lines).sum();
    logs.push(format!("共 {} 个一级子元素，预计约 {} 行", elements.len(), total_lines));
    let mut chunks: Vec<Vec<(usize, usize)>> = Vec::new();
    let mut current: Vec<(usize, usize)> = Vec::new();
    let mut current_lines = 0usize;
    for (start, end, lines) in &elements {
        if !current.is_empty() && current_lines + *lines > max_lines && current_lines >= min_lines {
            chunks.push(std::mem::take(&mut current));
            current_lines = 0;
        }
        current.push((*start, *end));
        current_lines += *lines;
    }
    if !current.is_empty() {
        chunks.push(current);
    }
    if chunks.len() <= 1 {
        logs.push(format!("约 {total_lines} 行，未超过拆分阈值"));
        return (Vec::new(), None);
    }
    let base = path.file_stem().and_then(|value| value.to_str()).unwrap_or("split");
    let mut split_files = Vec::new();
    for (index, chunk) in chunks.iter().enumerate() {
        let target = output_dir.join(format!("{base}_part{}.xml", index + 1));
        let mut output = String::new();
        output.push_str(&declaration);
        output.push('\n');
        if !prolog.is_empty() {
            output.push_str(&prolog);
            output.push('\n');
        }
        output.push_str(root_open_tag);
        output.push('\n');
        for (start, end) in chunk {
            output.push_str(strip_formatting_gap(&replace_tag_gaps(&content[*start..*end])));
            output.push('\n');
        }
        output.push_str(&root_close_tag);
        output.push('\n');
        if !epilog.is_empty() {
            output.push_str(&epilog);
            output.push('\n');
        }
        if let Err(error) = fs::write(&target, &output) {
            let written = split_files.len();
            return (split_files, Some(format!("写入子文件失败：{error}（已生成 {written} 个子文件，在 {}）", output_dir.display())));
        }
        split_files.push(target.to_string_lossy().to_string());
        logs.push(format!("已生成：{}", target.file_name().and_then(|value| value.to_str()).unwrap_or("")));
    }
    (split_files, None)
}

struct XmlRun {
    results: Vec<AppResult<Value>>,
    /// 每个输入文件自己的日志；失败时也保留，批量模式的失败条目要带上
    logs: Vec<Vec<String>>,
    folders: Vec<Value>,
}

/// 目录已存在时在名字后加 _2、_3…：拆分目录按秒级时间戳命名，同一秒重跑不能落进旧目录
/// （旧目录里编号更大的 part 会残留，被下游一起导入）。
fn unique_dir(candidate: PathBuf) -> PathBuf {
    let mut target = candidate.clone();
    let mut suffix = 1usize;
    while target.exists() {
        suffix += 1;
        let name = format!("{}_{suffix}", candidate.file_name().and_then(|value| value.to_str()).unwrap_or("out"));
        target = candidate.with_file_name(name);
    }
    target
}

fn xml_split_error(message: String) -> AppError {
    AppError { code: "XML_SPLIT_FAILED", message, exit_code: 2 }
}

fn xml_convert_error(message: String) -> AppError {
    AppError { code: "XML_CONVERT_FAILED", message, exit_code: 2 }
}

fn xml_many(paths: &[PathBuf]) -> XmlRun {
    let multi = paths.len() > 1;
    let mut slots: Vec<Option<AppResult<Value>>> = paths.iter().map(|_| None).collect();
    let mut slot_logs: Vec<Vec<String>> = vec![Vec::new(); paths.len()];
    let mut folders: Vec<Value> = Vec::new();
    let mut folder_order: Vec<PathBuf> = Vec::new();
    let mut groups: HashMap<PathBuf, Vec<usize>> = HashMap::new();
    for (index, path) in paths.iter().enumerate() {
        match path.parent() {
            Some(parent) => {
                let folder = parent.to_path_buf();
                if !groups.contains_key(&folder) {
                    folder_order.push(folder.clone());
                }
                groups.entry(folder).or_default().push(index);
            }
            None => {
                slots[index] = Some(Err(AppError::input("无法确定 XML 所在目录")));
            }
        }
    }
    let threshold_mb = env::var("DATAGETTOOL_XML_SPLIT_MB").ok().and_then(|value| value.parse::<u64>().ok()).unwrap_or(100);
    let max_lines = env::var("DATAGETTOOL_XML_MAX_LINES").ok().and_then(|value| value.parse::<usize>().ok()).unwrap_or(2_500_000);
    let min_lines = env::var("DATAGETTOOL_XML_MIN_LINES").ok().and_then(|value| value.parse::<usize>().ok()).unwrap_or(1_000_000);
    for folder in &folder_order {
        let indices = &groups[folder];
        let mut xml_files: Vec<PathBuf> = match fs::read_dir(folder) {
            Ok(entries) => entries
                .filter_map(Result::ok)
                .map(|entry| entry.path())
                .filter(|path| path.is_file() && path.extension().and_then(|value| value.to_str()).map(|value| value.eq_ignore_ascii_case("xml")).unwrap_or(false))
                .collect(),
            Err(error) => {
                for index in indices {
                    slots[*index] = Some(Err(AppError::input(format!("读取目录失败：{error}"))));
                }
                continue;
            }
        };
        xml_files.sort();
        let ts = Local::now().format("%Y%m%d_%H%M%S").to_string();
        let mut folder_logs = vec![
            format!("目录：{}", folder.display()),
            format!("发现 {} 个 XML", xml_files.len()),
        ];
        let mut non_utf8: Vec<PathBuf> = Vec::new();
        for path in &xml_files {
            let (is_utf8, has_bom, declared) = check_xml_utf8(path);
            let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("");
            folder_logs.push(format!(
                "{name}：{}{}{}",
                if is_utf8 { "UTF-8" } else { "非 UTF-8" },
                if has_bom { "（BOM）" } else { "" },
                declared.map(|value| format!("，声明 {value}")).unwrap_or_default()
            ));
            if !is_utf8 {
                non_utf8.push(path.clone());
            }
        }
        let mut converted_folder: Option<PathBuf> = None;
        let mut conversion_lines: HashMap<String, String> = HashMap::new();
        let mut converted_paths: HashMap<PathBuf, PathBuf> = HashMap::new();
        let mut conversion_errors: HashMap<PathBuf, String> = HashMap::new();
        let mut converted_error: Option<String> = None;
        if !non_utf8.is_empty() {
            let target_folder = unique_dir(folder.join(format!("UTF8转换_{ts}")));
            match fs::create_dir_all(&target_folder) {
                Ok(_) => {
                    for path in &xml_files {
                        let target = target_folder.join(path.file_name().unwrap_or_default());
                        let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("");
                        let line = match convert_xml_to_utf8(path, &target) {
                            Ok(encoding) => {
                                converted_paths.insert(path.clone(), target.clone());
                                format!("转换 {name}：成功（{encoding}）")
                            }
                            Err(error) => {
                                conversion_errors.insert(path.clone(), error.clone());
                                format!("转换 {name}：失败：{error}")
                            }
                        };
                        folder_logs.push(line.clone());
                        conversion_lines.insert(name.to_string(), line);
                    }
                    converted_folder = Some(target_folder);
                }
                Err(error) => {
                    converted_error = Some(format!("创建转换目录失败：{error}"));
                }
            }
        }
        let non_utf8_names: Vec<String> = non_utf8.iter().filter_map(|path| path.file_name().and_then(|value| value.to_str()).map(|value| value.to_string())).collect();
        folders.push(json!({
            "folder": folder.to_string_lossy(),
            "xml_count": xml_files.len(),
            "non_utf8": non_utf8_names.clone(),
            "converted_folder": converted_folder.as_ref().map(|path| path.to_string_lossy().to_string()),
            "logs": folder_logs
        }));
        let mut split_root: Option<PathBuf> = None;
        for index in indices {
            let source = &paths[*index];
            let file_name = source.file_name().and_then(|value| value.to_str()).unwrap_or("");
            let mut file_logs = vec![format!("文件：{file_name}")];
            if let Some(message) = &converted_error {
                slots[*index] = Some(Err(AppError::input(message.clone())));
                slot_logs[*index] = file_logs;
                continue;
            }
            if converted_folder.is_some() {
                if let Some(line) = conversion_lines.get(file_name) {
                    file_logs.push(line.clone());
                }
                // 转码失败的文件在转换目录里没有副本：必须报错，不能当成「无需拆分」
                if let Some(error) = conversion_errors.get(source) {
                    slots[*index] = Some(Err(xml_convert_error(format!("{file_name} 转码失败：{error}"))));
                    slot_logs[*index] = file_logs;
                    continue;
                }
            }
            let file_to_split = converted_paths.get(source).cloned().unwrap_or_else(|| source.clone());
            let size = match fs::metadata(&file_to_split) {
                Ok(metadata) => metadata.len(),
                Err(error) => {
                    slots[*index] = Some(Err(AppError::input(format!("读取文件 {file_name} 失败：{error}"))));
                    slot_logs[*index] = file_logs;
                    continue;
                }
            };
            let mut split_folder: Option<PathBuf> = None;
            let mut split_files = Vec::new();
            let mut copied_files = Vec::new();
            if size > threshold_mb * 1024 * 1024 {
                let base_folder = converted_folder.clone().unwrap_or_else(|| folder.clone());
                // 同一目录的多个文件共用一个拆分目录：只取一次唯一名字（不能落进上一轮的旧目录），各文件在它下面建子目录
                let root = &*split_root.get_or_insert_with(|| unique_dir(base_folder.join(format!("拆分_{ts}"))));
                let target_folder = if multi {
                    root.join(source.file_stem().and_then(|value| value.to_str()).unwrap_or("split"))
                } else {
                    root.clone()
                };
                if let Err(error) = fs::create_dir_all(&target_folder) {
                    slots[*index] = Some(Err(AppError::input(format!("创建拆分目录失败：{error}"))));
                    slot_logs[*index] = file_logs;
                    continue;
                }
                let (files, error) = split_large_xml(&file_to_split, &target_folder, &mut file_logs, max_lines, min_lines);
                if let Some(error) = error {
                    file_logs.push(format!("拆分失败：{error}"));
                    slots[*index] = Some(Err(xml_split_error(format!("拆分 {file_name} 失败：{error}"))));
                    slot_logs[*index] = file_logs;
                    continue;
                }
                split_files = files;
                if !split_files.is_empty() {
                    let companion = file_to_split.parent().map(|parent| parent.join("公共档案.xml"));
                    if let Some(companion) = companion {
                        if companion.is_file() && companion != file_to_split {
                            let target = target_folder.join("公共档案.xml");
                            match fs::copy(&companion, &target) {
                                Ok(_) => {
                                    copied_files.push(target.to_string_lossy().to_string());
                                    file_logs.push("已复制 公共档案.xml 到拆分文件夹".into());
                                }
                                Err(error) => file_logs.push(format!("复制 公共档案.xml 到拆分文件夹失败：{error}")),
                            }
                        } else {
                            file_logs.push("同目录没有 公共档案.xml，拆分文件夹不附带".into());
                        }
                    }
                }
                if split_files.is_empty() {
                    // 体积过了阈值但行数没到拆分线：不留空目录，按「无需拆分」汇报
                    let _ = fs::remove_dir(&target_folder);
                    if multi {
                        let _ = fs::remove_dir(&root);
                    }
                    file_logs.push("未超过拆分阈值（行数），无需拆分".into());
                } else {
                    split_folder = Some(target_folder);
                }
            } else {
                file_logs.push(format!("{:.1}MB，未超过 {threshold_mb}MB，无需拆分", size as f64 / 1024.0 / 1024.0));
            }
            slot_logs[*index] = file_logs.clone();
            slots[*index] = Some(Ok(json!({
                "ok": true,
                "action": "xml",
                "folder": folder.to_string_lossy(),
                "converted_folder": converted_folder.as_ref().map(|path| path.to_string_lossy().to_string()),
                "split_folder": split_folder.map(|path| path.to_string_lossy().to_string()),
                "split_files": split_files,
                "copied_files": copied_files,
                "non_utf8": non_utf8_names,
                "logs": file_logs
            })));
        }
    }
    XmlRun {
        results: slots.into_iter().map(|slot| slot.unwrap_or_else(|| Err(AppError::internal("XML 未处理")))).collect(),
        logs: slot_logs,
        folders,
    }
}

fn command_xml(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("xml 需要 --path"))?;
    let source = require_file(&value, "XML 文件")?;
    let run = xml_many(&[source]);
    let folder_logs: Vec<Value> = run.folders.first().and_then(|folder| folder.get("logs")).and_then(Value::as_array).cloned().unwrap_or_default();
    let mut results = run.results;
    let mut result = results.pop().unwrap_or_else(|| Err(AppError::input("XML 未处理")))?;
    if let Some(object) = result.as_object_mut() {
        let file_logs = object.get("logs").and_then(Value::as_array).cloned().unwrap_or_default();
        let mut merged: Vec<Value> = Vec::new();
        let mut rest_start = 0usize;
        if let Some(first) = file_logs.first() {
            merged.push(first.clone());
            rest_start = 1;
        }
        if file_logs.len() > 1 {
            if let Some(line) = file_logs[1].as_str() {
                if line.starts_with("转换 ") {
                    rest_start = 2;
                }
            }
        }
        merged.extend(folder_logs);
        merged.extend(file_logs.iter().skip(rest_start).cloned());
        object.insert("logs".into(), Value::Array(merged));
    }
    Ok(result)
}

#[cfg(test)]
mod xml_split_tests {
    use super::*;

    #[test]
    fn tag_gaps_are_normalized_without_duplicating_the_next_tag() {
        // 与旧版 `>\s*<` → `>\n<` 一致：没有空白的 `><` 也算一个间隙
        assert_eq!(replace_tag_gaps("<a><b/></a>"), "<a>\n<b/>\n</a>");
        assert_eq!(replace_tag_gaps("<a>  <b/></a>"), "<a>\n<b/>\n</a>");
        assert_eq!(replace_tag_gaps("<a>\n\t<b> </b>\u{3000}<c/></a>"), "<a>\n<b>\n</b>\n<c/>\n</a>");
        assert_eq!(replace_tag_gaps("<a> x</a>"), "<a> x</a>");
    }

    #[test]
    fn tag_gaps_leave_markup_and_attribute_values_alone() {
        assert_eq!(replace_tag_gaps("<a attr=\" > < \">"), "<a attr=\" > < \">");
        assert_eq!(replace_tag_gaps("<a><![CDATA[ > < ]]></a>"), "<a>\n<![CDATA[ > < ]]>\n</a>");
        assert_eq!(replace_tag_gaps("<a><!-- > < --></a>"), "<a>\n<!-- > < -->\n</a>");
        assert_eq!(replace_tag_gaps("<a><?pi > < ?></a>"), "<a>\n<?pi > < ?>\n</a>");
        assert_eq!(replace_tag_gaps("<a x=\"1\"  y=\"2\"/>"), "<a x=\"1\"  y=\"2\"/>");
        assert_eq!(replace_tag_gaps("<a>x > y</a>"), "<a>x > y</a>");
        // 没闭合的节点：剩下的原样保留
        assert_eq!(replace_tag_gaps("<a><b"), "<a>\n<b");
        assert_eq!(replace_tag_gaps("<a><!-- 没闭合"), "<a>\n<!-- 没闭合");
        assert_eq!(replace_tag_gaps("<a attr=\"x"), "<a attr=\"x");
    }

    #[test]
    fn closing_tag_names_match_their_opening_tags() {
        assert_eq!(xml_tag_name("<c>"), "c");
        assert_eq!(xml_tag_name("</c>"), "c");
        assert_eq!(xml_tag_name("</c >"), "c");
        assert_eq!(xml_tag_name("<ns:c id=\"1\">"), "ns:c");
    }

    #[test]
    fn top_level_ranges_are_contiguous_and_keep_interleaved_nodes() {
        let content = "<root><a/><pi/><?pi x?><!-- c --><b><c></c></b>text<d/></root>";
        let inner_start = "<root>".len();
        let inner_end = content.len() - "</root>".len();
        let (elements, root_close) = top_level_elements(content, inner_start, content.len(), "root");
        assert_eq!(root_close, Some((inner_end, content.len())), "根闭标签应是一级子元素全部闭合后的第一个 </root>");
        assert_eq!(elements.len(), 4, "{elements:?}");
        assert_eq!(elements[0].0, inner_start);
        assert_eq!(elements[3].1, inner_end);
        for pair in elements.windows(2) {
            assert_eq!(pair[0].1, pair[1].0, "范围必须首尾相接");
        }
        let joined: String = elements.iter().map(|(start, end, _)| &content[*start..*end]).collect();
        assert_eq!(joined, &content[inner_start..inner_end]);
        assert!(content[elements[2].0..elements[2].1].contains("<?pi x?>"));
        assert!(content[elements[3].0..elements[3].1].contains("text<d/>"));
    }

    #[test]
    fn root_close_tag_is_found_after_comments_and_prefixed_names() {
        let content = "<root><a/><!-- </root> --><root2/></root >";
        let (_, root_close) = top_level_elements(content, "<root>".len(), content.len(), "root");
        let (position, end) = root_close.unwrap();
        assert_eq!(&content[position..end], "</root >");
        // 内部子集里的 `>`（含引号里的）不算结束；内部子集没闭合时找不到结束位置
        assert_eq!(xml_declaration_end("<!DOCTYPE a [ <!ENTITY e \"x>y\"> ]><a/>", 0), Some(34));
        assert_eq!(xml_declaration_end("<!DOCTYPE a [ <!ENTITY e \"x>y\">", 0), None);
        assert_eq!(xml_declaration_end("<!DOCTYPE a [ <root/>", 0), None);
    }

    #[test]
    fn root_close_ignores_same_text_in_trailing_comment_and_nested_same_name() {
        // 根元素之后的尾注释、处理指令里写了 `</root>`：不能把它当成根闭标签
        let content = "<root><a/></root>\n<!-- </root> -->\n<?x </root> ?>";
        let (elements, root_close) = top_level_elements(content, "<root>".len(), content.len(), "root");
        let (position, end) = root_close.unwrap();
        assert_eq!(&content[position..end], "</root>");
        assert_eq!(elements.len(), 1);
        assert_eq!(elements[0].1, position, "最后一个子元素到真正的根闭标签为止");
        // 同名嵌套：外层的 </root> 才是根闭标签
        let nested = "<root><root>1</root><b/></root>";
        let (elements, root_close) = top_level_elements(nested, "<root>".len(), nested.len(), "root");
        assert_eq!(root_close, Some((nested.len() - "</root>".len(), nested.len())));
        assert_eq!(elements.len(), 2);
        // 根闭标签缺失时返回 None（调用方据此报错，而不是把后面的内容并进子文件）
        let unclosed = "<root><a/></root2>";
        assert_eq!(top_level_elements(unclosed, "<root>".len(), unclosed.len(), "root").1, None);
    }

    #[test]
    fn split_keeps_real_root_close_when_epilog_comment_repeats_it() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("book.xml");
        let content = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<book>\n<a>1</a>\n<b>2</b>\n<c>3</c>\n</book>\n<!-- 导出结束 </book> -->\n";
        fs::write(&path, content).unwrap();
        let mut logs = Vec::new();
        let (files, error) = split_large_xml(&path, dir.path(), &mut logs, 2, 1);
        assert!(error.is_none(), "{error:?} {logs:?}");
        assert!(files.len() >= 2, "{logs:?}");
        let parts: Vec<String> = files.iter().map(|file| fs::read_to_string(file).unwrap()).collect();
        for part in &parts {
            // 真正的根闭标签只有一个，后面紧跟的尾注释里再出现 </book> 不算
            assert_eq!(part.matches("</book>").count(), 2, "应当只有真正的根闭标签和尾注释里各一个：\n{part}");
            assert!(part.ends_with("</book>\n<!-- 导出结束 </book> -->\n"), "{part}");
            assert!(!part.contains("</book>\n<!-- 导出结束 </book> -->\n</book>"), "尾注释被当成了根内容：\n{part}");
        }
        assert!(parts.last().unwrap().contains("<c>3</c>\n</book>"), "{}", parts.last().unwrap());
    }

    #[test]
    fn split_keeps_prolog_epilog_and_interleaved_nodes() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("book.xml");
        let content = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<!DOCTYPE book [ <!ENTITY e \"x>y\"> ]>\n<?xml-stylesheet href=\"a.css\"?>\n<book>\n<a>1</a>\n<?render hint?>\n<b>2</b>\n<!-- mid -->\n<c>3</c>\n</book>\n<!-- end -->\n";
        fs::write(&path, content).unwrap();
        let mut logs = Vec::new();
        let (files, error) = split_large_xml(&path, dir.path(), &mut logs, 3, 1);
        assert!(error.is_none(), "{error:?} {logs:?}");
        assert!(files.len() >= 2, "{logs:?}");
        let parts: Vec<String> = files.iter().map(|file| fs::read_to_string(file).unwrap()).collect();
        for part in &parts {
            assert!(part.starts_with("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<!DOCTYPE book [ <!ENTITY e \"x>y\"> ]>\n<?xml-stylesheet href=\"a.css\"?>\n<book>\n"), "{part}");
            assert!(part.ends_with("</book>\n<!-- end -->\n"), "{part}");
            assert!(!part.contains("<<"), "{part}");
        }
        let joined = parts.concat();
        for needle in ["<a>1</a>", "<?render hint?>", "<b>2</b>", "<!-- mid -->", "<c>3</c>"] {
            assert!(joined.contains(needle), "缺少 {needle}:\n{joined}");
        }
    }

    #[test]
    fn split_reports_failures_instead_of_returning_nothing() {
        let dir = tempfile::tempdir().unwrap();
        for (name, content) in [("a.xml", "<root><a/></root2>"), ("b.xml", "<root>"), ("c.xml", "<?xml version=\"1.0\"?> <root/>"), ("d.xml", "<!DOCTYPE a [ <root/>")] {
            let path = dir.path().join(name);
            fs::write(&path, content).unwrap();
            let mut logs = Vec::new();
            let (files, error) = split_large_xml(&path, dir.path(), &mut logs, 10, 1);
            assert!(files.is_empty(), "{name}");
            assert!(error.is_some(), "{name} 应当报错");
        }
    }

    #[test]
    fn unique_dir_never_reuses_an_existing_folder() {
        let dir = tempfile::tempdir().unwrap();
        let first = unique_dir(dir.path().join("拆分_20261221_105427"));
        fs::create_dir_all(&first).unwrap();
        let second = unique_dir(dir.path().join("拆分_20261221_105427"));
        assert_ne!(first, second);
        assert!(second.to_string_lossy().ends_with("拆分_20261221_105427_2"), "{}", second.display());
    }
}

fn batch_type_of(path: &str) -> Option<&'static str> {
    let name = Path::new(path).file_name().and_then(|value| value.to_str()).unwrap_or("").to_ascii_lowercase();
    if name.ends_with(".xml") {
        Some("xml")
    } else if name.ends_with(".tar") || name.ends_with(".tar.gz") || name.ends_with(".tgz") {
        Some("tar")
    } else if name.ends_with(".ba_") {
        Some("ba")
    } else {
        None
    }
}

fn archive_stem(path: &Path) -> String {
    let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("archive");
    let lower = name.to_ascii_lowercase();
    for suffix in [".tar.gz", ".tgz", ".tar", ".ba_"] {
        if lower.ends_with(suffix) {
            let stem = &name[..name.len() - suffix.len()];
            return if stem.is_empty() { "archive".to_string() } else { stem.to_string() };
        }
    }
    let stem = path.file_stem().and_then(|value| value.to_str()).unwrap_or("archive").to_string();
    if stem.is_empty() { "archive".to_string() } else { stem }
}

fn batch_entry_error(source: &Path, error: AppError, logs: &mut Vec<String>) -> Value {
    logs.push(format!("失败：{}：{}", source.to_string_lossy(), error.message));
    json!({"path": source.to_string_lossy(), "ok": false, "error": {"code": error.code, "message": error.message}})
}

fn command_batch(args: &[String]) -> AppResult<Value> {
    let raw_paths = arg_values(args, "--path");
    if raw_paths.is_empty() {
        return Err(AppError::input("batch 需要至少一个 --path"));
    }
    let kind = match arg_value(args, "--type") {
        Some(value) => match value.as_str() {
            "xml" | "tar" | "ba" => value,
            _ => return Err(AppError::input("batch 的 --type 只支持 xml / tar / ba")),
        },
        None => batch_type_of(&raw_paths[0]).ok_or_else(|| AppError::input(format!("无法从第一个文件推断批量类型：{}", raw_paths[0])))?.to_string(),
    };
    let mut offending = Vec::new();
    for raw in &raw_paths {
        if batch_type_of(raw) != Some(kind.as_str()) {
            offending.push(Path::new(raw).file_name().and_then(|value| value.to_str()).unwrap_or(raw.as_str()).to_string());
        }
    }
    if !offending.is_empty() {
        return Err(AppError::input(format!("批量类型为 {kind}，但以下文件不是该类型：{}", offending.join("、"))));
    }
    let mut sources: Vec<PathBuf> = Vec::new();
    for raw in &raw_paths {
        let path = require_file(raw, "文件")?;
        if !sources.contains(&path) {
            sources.push(path);
        }
    }
    let out_raw = arg_value(args, "--out").unwrap_or_default();
    let out_dir = if out_raw.is_empty() { None } else { Some(resolve_out(&out_raw)?) };
    let type_name = kind.as_str();
    let mut logs = vec![format!("批量类型：{type_name}，共 {} 个文件", sources.len())];
    let mut results: Vec<Value> = Vec::new();
    let mut folders: Option<Vec<Value>> = None;
    match type_name {
        "xml" => {
            let run = xml_many(&sources);
            folders = Some(run.folders);
            for ((source, outcome), file_logs) in sources.iter().zip(run.results.into_iter()).zip(run.logs.into_iter()) {
                match outcome {
                    Ok(value) => results.push(json!({"path": source.to_string_lossy(), "ok": true, "result": value})),
                    Err(error) => {
                        // 失败条目带上这个文件自己的日志（转码结果、拆分失败原因），桌面端按条目展示
                        let mut entry = batch_entry_error(source, error, &mut logs);
                        entry["logs"] = json!(file_logs);
                        results.push(entry);
                    }
                }
            }
        }
        "tar" | "ba" => {
            let mut used: HashSet<String> = HashSet::new();
            for source in &sources {
                let base_dir = match &out_dir {
                    Some(out) => {
                        let stem = archive_stem(source);
                        let mut candidate = stem.clone();
                        let mut suffix = 1usize;
                        while !used.insert(candidate.to_ascii_lowercase()) {
                            suffix += 1;
                            candidate = format!("{stem}_{suffix}");
                        }
                        out.join(candidate)
                    }
                    None => source.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from(".")),
                };
                let outcome = if type_name == "tar" { tar_one(source, &base_dir) } else { ba_one(source, &base_dir) };
                match outcome {
                    Ok(value) => results.push(json!({"path": source.to_string_lossy(), "ok": true, "result": value})),
                    Err(error) => results.push(batch_entry_error(source, error, &mut logs)),
                }
            }
        }
        _ => return Err(AppError::input("batch 的 --type 只支持 xml / tar / ba")),
    }
    let total = results.len();
    let succeeded = results.iter().filter(|item| item.get("ok").and_then(Value::as_bool) == Some(true)).count();
    let failed = total - succeeded;
    logs.push(format!("完成：成功 {succeeded}，失败 {failed}"));
    let mut value = json!({
        "ok": failed == 0,
        "action": "batch",
        "type": type_name,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "out": out_dir.as_ref().map(|path| path.to_string_lossy().to_string()),
        "results": results,
        "logs": logs
    });
    if let Some(list) = folders {
        value["folders"] = Value::Array(list);
    }
    Ok(value)
}

fn odbc_drivers() -> Vec<String> {
    let mut drivers = Vec::new();
    if let Ok(key) = RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey(r"SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers") {
        for (name, _) in key.enum_values().flatten() {
            drivers.push(name);
        }
    }
    drivers
}

fn pick_odbc_driver(explicit: &str) -> Option<String> {
    if !explicit.trim().is_empty() {
        return Some(explicit.trim().to_string());
    }
    let available = odbc_drivers();
    for candidate in [
        "ODBC Driver 17 for SQL Server",
        "SQL Server Native Client 11.0",
        "SQL Server Native Client 10.0",
        "ODBC Driver 18 for SQL Server",
        "SQL Server",
    ] {
        if available.iter().any(|name| name == candidate) {
            return Some(candidate.to_string());
        }
    }
    None
}

fn sql_connection_string(driver: &str, server: &str, auth: &str, user: &str, password: &str) -> String {
    let mut parts = vec![format!("DRIVER={{{driver}}}"), format!("SERVER={}", if server.is_empty() { "." } else { server })];
    if driver.starts_with("ODBC Driver 1") {
        parts.push("Encrypt=no".into());
        parts.push("TrustServerCertificate=yes".into());
    }
    if auth == "sql" {
        parts.push(format!("UID={user}"));
        parts.push(format!("PWD={password}"));
    } else {
        parts.push("Trusted_Connection=yes".into());
    }
    parts.join(";") + ";"
}

fn pick_sql_server(instances: &[Value], min: Option<(u8, u8)>) -> String {
    let compatible: Vec<&Value> = instances.iter().filter(|instance| instance_can_read(instance, min)).collect();
    for instance in &compatible {
        if instance.get("state").and_then(Value::as_str) == Some("RUNNING") {
            if let Some(server) = instance.get("server").and_then(Value::as_str) {
                return server.to_string();
            }
        }
    }
    compatible.first().and_then(|instance| instance.get("server")).and_then(Value::as_str).unwrap_or(".").to_string()
}

fn odbc_query(connection: &odbc_api::Connection<'_>, sql: &str, timeout: u32) -> Result<Vec<Value>, String> {
    let Some(mut cursor) = connection.execute(sql, (), Some(timeout as usize)).map_err(|error| format!("{error}"))? else {
        return Ok(Vec::new());
    };
    let names: Vec<String> = cursor.column_names().map_err(|error| format!("{error}"))?.filter_map(Result::ok).collect();
    let mut buffers = TextRowSet::for_cursor(100, &mut cursor, Some(4 * 1024 * 1024)).map_err(|error| format!("{error}"))?;
    let mut row_set = cursor.bind_buffer(&mut buffers).map_err(|error| format!("{error}"))?;
    let mut rows = Vec::new();
    while let Some(batch) = row_set.fetch().map_err(|error| format!("{error}"))? {
        for row_index in 0..batch.num_rows() {
            let mut object = serde_json::Map::new();
            for column_index in 0..batch.num_cols() {
                let value = batch.at_as_str(column_index, row_index).ok().flatten().map(|value| Value::String(value.to_string())).unwrap_or(Value::Null);
                let name = names.get(column_index).filter(|name| !name.is_empty()).cloned().unwrap_or_else(|| format!("column_{column_index}"));
                object.insert(name, value);
            }
            rows.push(Value::Object(object));
        }
    }
    Ok(rows)
}

fn row_text(row: &Value, name: &str) -> Option<String> {
    row.get(name).and_then(Value::as_str).map(|value| value.to_string())
}

fn row_bool(row: &Value, name: &str) -> bool {
    match row.get(name) {
        Some(Value::Bool(value)) => *value,
        Some(Value::Number(value)) => value.as_i64().unwrap_or(0) != 0,
        Some(Value::String(value)) => matches!(value.to_ascii_lowercase().as_str(), "1" | "true" | "yes"),
        _ => false,
    }
}

fn header_summary(row: &Value) -> Value {
    let software_major = row_text(row, "SoftwareVersionMajor").and_then(|value| value.parse::<u8>().ok());
    let software_minor = row_text(row, "SoftwareVersionMinor").and_then(|value| value.parse::<u8>().ok()).unwrap_or(0);
    let software_build = row_text(row, "SoftwareVersionBuild").unwrap_or_default();
    let database_version = row_text(row, "DatabaseVersion");
    json!({
        "database": row_text(row, "DatabaseName"),
        "backup_type": row_text(row, "BackupTypeDescription").or_else(|| row_text(row, "BackupType")),
        "server": row_text(row, "ServerName"),
        "backup_start": row_text(row, "BackupStartDate"),
        "backup_finish": row_text(row, "BackupFinishDate"),
        "software": software_major.map(|major| format!("{} ({major}.{software_minor}.{software_build})", product_name(major, software_minor))),
        "database_version": database_version,
        "database_version_name": database_version.as_deref().and_then(|value| value.parse::<i16>().ok()).map(version_name),
        "compressed": row_bool(row, "Compressed"),
        "encrypted": row_bool(row, "KeyAlgorithm") || row_bool(row, "EncryptorType"),
        "has_checksums": row_bool(row, "HasBackupChecksums"),
        "damaged": row_bool(row, "IsDamaged"),
        "position": row_text(row, "Position")
    })
}

fn restore_moves(files: &[Value], db: &str, data_dir: &str, log_dir: &str) -> Vec<Value> {
    let safe_db = db.chars().map(|ch| if "\\/:*?\"<>|".contains(ch) { '_' } else { ch }).collect::<String>();
    let normalize_dir = |value: &str| -> String {
        let text = value.trim().replace('/', "\\");
        if text.chars().count() > 3 { text.trim_end_matches('\\').to_string() } else { text }
    };
    let mut data_folder = normalize_dir(data_dir);
    let mut log_folder = normalize_dir(log_dir);
    if data_folder.is_empty() {
        data_folder = "<目录>".to_string();
    }
    if log_folder.is_empty() {
        log_folder = data_folder.clone();
    }
    let join = |folder: &str, name: &str| -> String {
        if folder.ends_with('\\') { format!("{folder}{name}") } else { format!("{folder}\\{name}") }
    };
    let mut used: HashSet<String> = HashSet::new();
    let mut data_count = 0usize;
    let mut log_count = 0usize;
    let mut moves: Vec<Value> = Vec::new();
    for (index, file) in files.iter().enumerate() {
        let logical = file.get("LogicalName").and_then(Value::as_str).unwrap_or("");
        if logical.is_empty() {
            continue;
        }
        let type_value = file.get("Type").cloned().unwrap_or(Value::Null);
        let raw_type = type_value.as_str().unwrap_or("").trim();
        let physical = file.get("PhysicalName").and_then(Value::as_str).unwrap_or("").replace('/', "\\");
        let base_name = physical.rsplit('\\').next().unwrap_or("");
        enum Kind { Data, Log, Other }
        let kind = if raw_type.eq_ignore_ascii_case("D") {
            Kind::Data
        } else if raw_type.eq_ignore_ascii_case("L") {
            Kind::Log
        } else if raw_type.is_empty() {
            if base_name.to_ascii_lowercase().ends_with(".ldf") { Kind::Log } else { Kind::Data }
        } else {
            Kind::Other
        };
        let (folder, file_name) = match kind {
            Kind::Data => {
                data_count += 1;
                let name = if data_count == 1 { format!("{safe_db}.mdf") } else { format!("{safe_db}_{data_count}.ndf") };
                (data_folder.as_str(), name)
            }
            Kind::Log => {
                log_count += 1;
                let name = if log_count == 1 { format!("{safe_db}_log.ldf") } else { format!("{safe_db}_log_{log_count}.ldf") };
                (log_folder.as_str(), name)
            }
            Kind::Other => {
                let name = if base_name.is_empty() { format!("{safe_db}_file_{}", index + 1) } else { format!("{safe_db}_{base_name}") };
                (data_folder.as_str(), name)
            }
        };
        let mut target = join(folder, &file_name);
        if used.contains(&norm_server_path(&target)) {
            let (stem, ext) = split_file_ext(&file_name);
            let mut serial = 2usize;
            loop {
                let candidate = join(folder, &format!("{stem}_{serial}{ext}"));
                if !used.contains(&norm_server_path(&candidate)) {
                    target = candidate;
                    break;
                }
                serial += 1;
            }
        }
        used.insert(norm_server_path(&target));
        let size_mb = file.get("Size").and_then(|value| match value {
            Value::String(text) => text.trim().parse::<f64>().ok(),
            Value::Number(number) => number.as_f64(),
            _ => None,
        }).filter(|size| size.is_finite()).map(|size| (size / 1048576.0 * 10.0).round() / 10.0).and_then(serde_json::Number::from_f64).map(Value::Number).unwrap_or(Value::Null);
        moves.push(json!({
            "logical": logical,
            "type": type_value,
            "size_mb": size_mb,
            "target": target
        }));
    }
    moves
}

fn split_file_ext(file_name: &str) -> (&str, &str) {
    match file_name.rfind('.') {
        Some(index) if index > 0 && index + 1 < file_name.len() => (&file_name[..index], &file_name[index..]),
        _ => (file_name, ""),
    }
}

fn norm_server_path(value: &str) -> String {
    let text = value.replace('/', "\\");
    let mut prefix = String::new();
    let mut root = false;
    let mut rest: &str = text.as_str();
    if let Some(unc) = text.strip_prefix("\\\\") {
        let mut parts = unc.splitn(3, '\\');
        let server = parts.next().unwrap_or("");
        let share = parts.next().unwrap_or("");
        prefix = format!("\\\\{server}");
        if !share.is_empty() {
            prefix.push('\\');
            prefix.push_str(share);
        }
        rest = parts.next().unwrap_or("");
        root = true;
    } else if text.len() >= 2 && text.as_bytes()[1] == b':' {
        prefix = text[..2].to_string();
        rest = &text[2..];
        root = rest.starts_with('\\');
        rest = rest.trim_start_matches('\\');
    } else if let Some(after) = text.strip_prefix('\\') {
        root = true;
        rest = after.trim_start_matches('\\');
    }
    let mut stack: Vec<&str> = Vec::new();
    for part in rest.split('\\') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            if let Some(last) = stack.last() {
                if *last != ".." {
                    stack.pop();
                    continue;
                }
            }
            if !root {
                stack.push("..");
            }
            continue;
        }
        stack.push(part);
    }
    let mut result = prefix;
    if root && result.is_empty() {
        result.push('\\');
    } else if root && result.ends_with(':') {
        result.push('\\');
    }
    for part in stack {
        if !result.is_empty() && !result.ends_with('\\') {
            result.push('\\');
        }
        result.push_str(part);
    }
    if result.is_empty() {
        result.push('.');
    }
    result.to_lowercase().trim_end_matches('\\').to_string()
}

/// 备份的落点和旧库现有的文件一一对应（不多不少）才允许原地覆盖。只要求"旧库的文件都在备份里"不够：
/// 旧库多出一个辅助文件时，原地 REPLACE 不会动它，却照样跳过了"先还原成临时库、成功后再替换"的保护，
/// 原地还原中途失败，旧库就停在 RESTORING。多出来的情形一律走 staged。
fn covers(files: &HashSet<String>, targets: &[String]) -> bool {
    if files.is_empty() {
        return false;
    }
    let wanted: HashSet<String> = targets.iter().map(|target| norm_server_path(target)).collect();
    wanted == *files
}

fn split_server_path(target: &str) -> (String, String) {
    let text = target.replace('/', "\\");
    let Some(index) = text.rfind('\\') else { return (String::new(), text); };
    let file = text[index + 1..].to_string();
    let folder = if index == 0 { "\\".to_string() } else { text[..index].to_string() };
    (folder, file)
}

fn move_aside(moves: &[Value], db: &str, avoid: &HashSet<String>) -> Vec<Value> {
    let safe_db = db.chars().map(|ch| if "\\/:*?\"<>|".contains(ch) { '_' } else { ch }).collect::<String>();
    let join = |folder: &str, name: &str| -> String {
        if folder.is_empty() {
            name.to_string()
        } else if folder.ends_with('\\') {
            format!("{folder}{name}")
        } else {
            format!("{folder}\\{name}")
        }
    };
    let mut taken: HashSet<String> = avoid.clone();
    for item in moves {
        if let Some(target) = item.get("target").and_then(Value::as_str) {
            taken.insert(norm_server_path(target));
        }
    }
    let mut result = Vec::new();
    for item in moves {
        let target = item.get("target").and_then(Value::as_str).unwrap_or("");
        let mut updated = item.clone();
        if avoid.contains(&norm_server_path(target)) {
            let (folder, file_name) = split_server_path(target);
            let (stem, ext) = split_file_ext(&file_name);
            let mut candidate = join(&folder, &format!("{safe_db}_{file_name}"));
            let mut serial = 2usize;
            while taken.contains(&norm_server_path(&candidate)) {
                candidate = join(&folder, &format!("{safe_db}_{stem}_{serial}{ext}"));
                serial += 1;
            }
            taken.insert(norm_server_path(&candidate));
            updated["target"] = Value::String(candidate);
        }
        result.push(updated);
    }
    result
}

fn move_pairs(moves: &[Value]) -> Vec<(String, String)> {
    moves.iter().map(|item| {
        (
            item.get("logical").and_then(Value::as_str).unwrap_or("").to_string(),
            item.get("target").and_then(Value::as_str).unwrap_or("").to_string(),
        )
    }).collect()
}

fn restore_script(path: &Path, files: &[Value], database: &str, data_dir: &str, log_dir: &str, file_position: Option<i64>) -> String {
    let disk = format!("DISK = {}", tsql_literal(&path.to_string_lossy()));
    let moves = restore_moves(files, database, data_dir, log_dir);
    let mut options: Vec<String> = Vec::new();
    if let Some(position) = file_position {
        options.push(format!("FILE = {position}"));
    }
    for (logical, target) in move_pairs(&moves) {
        options.push(format!("MOVE N'{}' TO N'{}'", logical.replace('\'', "''"), target.replace('\'', "''")));
    }
    options.push("REPLACE, STATS = 10;".to_string());
    let mut lines = vec![
        format!("-- 还原脚本（路径按 SQL Server 服务端解析）：{database}"),
        "-- 注意：这是人工执行用的原地覆盖脚本（WITH REPLACE 直接改写现有文件）。工具自己执行同名库覆盖时，".to_string(),
        "-- 默认先还原成临时库、成功后再替换旧库，中途失败旧库完好；照此脚本手工执行没有这层保护。".to_string(),
        format!("RESTORE DATABASE [{}]", database.replace(']', "]]")),
        format!("FROM {disk}"),
        "WITH".to_string(),
    ];
    for (index, line) in options.iter().enumerate() {
        let suffix = if index + 1 < options.len() { "," } else { "" };
        lines.push(format!("     {}{}", line, suffix));
    }
    lines.join("\n")
}

fn command_header(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("header 需要 --path"))?;
    let path = require_file(&value, "BAK 文件")?;
    let signature = read_signature(&path);
    let format = signature.get("format").and_then(Value::as_str).unwrap_or(FORMAT_UNKNOWN).to_string();
    let (version, code) = sql_version(&path);
    let min = if format == FORMAT_MSSQLBAK { Some((16u8, 0u8)) } else { min_server(code) };
    let instances = list_local_sql_instances();
    let server = arg_value(args, "--server").unwrap_or_else(|| pick_sql_server(&instances, min));
    let auth = arg_value(args, "--auth").unwrap_or_else(|| "windows".into());
    let user = arg_value(args, "--user").unwrap_or_default();
    let password = env::var(arg_value(args, "--password-env").unwrap_or_default()).unwrap_or_else(|_| arg_value(args, "--password").unwrap_or_default());
    let timeout = arg_value(args, "--timeout").and_then(|value| value.parse::<u32>().ok()).unwrap_or(10);
    let driver = pick_odbc_driver(&arg_value(args, "--driver").unwrap_or_default()).ok_or_else(|| AppError { code: "NO_ODBC_DRIVER", message: "未找到可用的 SQL Server ODBC 驱动，请安装「ODBC Driver 17/18 for SQL Server」。".into(), exit_code: 7 })?;
    let connection_string = sql_connection_string(&driver, &server, &auth, &user, &password);
    let environment = Environment::new().map_err(|error| AppError::internal(format!("初始化 ODBC 失败：{error}")))?;
    let connection = environment.connect_with_connection_string(&connection_string, ConnectionOptions { login_timeout_sec: Some(timeout.max(1)), ..Default::default() }).map_err(|error| AppError { code: "SQL_CONNECT_FAILED", message: format!("无法连接 {server}：{error}"), exit_code: 6 })?;
    let server_rows = odbc_query(&connection, "SELECT CONVERT(varchar(30), SERVERPROPERTY('ProductVersion')) AS ProductVersion, CONVERT(varchar(100), SERVERPROPERTY('Edition')) AS Edition, CONVERT(varchar(128), SERVERPROPERTY('ServerName')) AS ServerName", timeout).map_err(|error| AppError { code: "SQL_CONNECT_FAILED", message: format!("无法读取 {server} 的版本信息：{error}"), exit_code: 6 })?;
    let server_row = server_rows.first().cloned().unwrap_or(Value::Null);
    let product_version = row_text(&server_row, "ProductVersion").unwrap_or_default();
    let server_major = product_version.split('.').next().and_then(|value| value.parse::<u8>().ok()).unwrap_or(0);
    let server_minor = product_version.split('.').nth(1).and_then(|value| value.parse::<u8>().ok()).unwrap_or(0);
    if let Some((need_major, need_minor)) = min {
        if (server_major, server_minor) < (need_major, need_minor) {
            return Err(AppError { code: "SERVER_TOO_OLD", message: format!("{server} 是 {}，无法读取该备份：需要 {} 及以上实例。", product_name(server_major, server_minor), product_name(need_major, need_minor)), exit_code: 6 });
        }
    }
    let disk = format!("DISK = {}", tsql_literal(&path.to_string_lossy()));
    odbc_query(&connection, "SET NOCOUNT ON", timeout).ok();
    let header_rows = odbc_query(&connection, &format!("RESTORE HEADERONLY FROM {disk}"), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("RESTORE HEADERONLY 失败：{error}"), exit_code: 6 })?;
    if header_rows.is_empty() {
        return Err(AppError { code: "NO_BACKUPSET", message: "备份文件中没有可识别的备份集（文件可能不完整）。".into(), exit_code: 6 });
    }
    let include_files = !args.iter().any(|arg| arg == "--no-files");
    let multiple = header_rows.len() > 1;
    let explicit_db = arg_value(args, "--db-name").filter(|value| !value.trim().is_empty());
    if multiple && explicit_db.is_some() {
        return Err(AppError::input("备份文件包含多个备份集（多年度），不能指定单一目标库名。"));
    }
    let files = if include_files {
        odbc_query(&connection, &format!("RESTORE FILELISTONLY FROM {disk}"), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("RESTORE FILELISTONLY 失败：{error}"), exit_code: 6 })?
    } else {
        Vec::new()
    };
    let summary = header_summary(&header_rows[0]);
    let data_dir = arg_value(args, "--data-dir").unwrap_or_default();
    let log_dir = arg_value(args, "--log-dir").unwrap_or_default();
    let mut backup_sets = Vec::new();
    let mut script_parts = Vec::new();
    for (index, row) in header_rows.iter().enumerate() {
        let position = row_text(row, "Position").and_then(|value| value.parse::<i64>().ok()).unwrap_or((index + 1) as i64);
        let set_summary = header_summary(row);
        let set_files = if !include_files {
            Vec::new()
        } else if multiple {
            odbc_query(&connection, &format!("RESTORE FILELISTONLY FROM {disk} WITH FILE = {position}"), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("RESTORE FILELISTONLY（Position {position}）失败：{error}"), exit_code: 6 })?
        } else {
            files.clone()
        };
        let db_name = set_summary.get("database").and_then(Value::as_str).unwrap_or("").to_string();
        let script_db = if multiple { db_name.clone() } else { explicit_db.clone().unwrap_or(db_name.clone()) };
        if !set_files.is_empty() && !script_db.is_empty() {
            script_parts.push(restore_script(&path, &set_files, &script_db, &data_dir, &log_dir, if multiple { Some(position) } else { None }));
        }
        backup_sets.push(json!({"position": position, "summary": set_summary, "files": set_files}));
    }
    let mut result = json!({
        "ok": true,
        "action": "header",
        "path": path.to_string_lossy(),
        "server": {
            "version": product_version,
            "major": server_major,
            "minor": server_minor,
            "product": product_name(server_major, server_minor),
            "edition": row_text(&server_row, "Edition"),
            "server_name": row_text(&server_row, "ServerName")
        },
        "server_requested": server,
        "format": format,
        "version": version,
        "version_code": code,
        "backup_count": header_rows.len(),
        "backup_sets": backup_sets,
        "summary": summary,
        "header": header_rows,
        "files": files
    });
    if !script_parts.is_empty() {
        let script = script_parts.join("\nGO\n\n");
        result["script_text"] = Value::String(script.clone());
        if let Some(target) = arg_value(args, "--script-out") {
            if !target.trim().is_empty() {
                let target = PathBuf::from(&target);
                let written = (|| -> Result<(), String> {
                    if let Some(parent) = target.parent() {
                        fs::create_dir_all(parent).map_err(|error| format!("创建脚本目录失败：{error}"))?;
                    }
                    fs::write(&target, format!("\u{feff}{script}")).map_err(|error| format!("写入脚本失败：{error}"))?;
                    Ok(())
                })();
                match written {
                    Ok(()) => result["script"] = Value::String(target.to_string_lossy().to_string()),
                    Err(reason) => result["script_error"] = Value::String(reason),
                }
            }
        }
    }
    Ok(result)
}

fn is_pg_archive(path: &Path) -> bool {
    let Ok(mut file) = File::open(path) else { return false; };
    let mut magic = [0u8; 5];
    file.read_exact(&mut magic).is_ok() && &magic == b"PGDMP"
}

fn pg_tools_usable(folder: &Path) -> bool {
    folder.join("psql.exe").is_file() && folder.join("pg_restore.exe").is_file()
}

const PG_TOOLS_MISSING_HINT: &str = "找不到 PostgreSQL 客户端工具 psql / pg_restore：请安装 PostgreSQL 客户端工具（官方安装程序需勾选 Command Line Tools），把其 bin 目录加入 PATH，或在设置中填写客户端目录。";

/// 从「18」「16.4」「9.6」这类文本取主版本号。
fn pg_major_from_text(text: &str) -> Option<u8> {
    let digits: String = text.trim().trim_start_matches(|ch: char| !ch.is_ascii_digit()).chars().take_while(|ch| ch.is_ascii_digit()).collect();
    if digits.is_empty() { None } else { digits.parse::<u8>().ok() }
}

/// 解析 `psql --version` 的输出，如 `psql (PostgreSQL) 18.4`、`psql (PostgreSQL) 9.6.24`、`psql (PostgreSQL) 16.1 (x86_64-w64-mingw64)`。
fn pg_major_from_version_output(text: &str) -> Option<u8> {
    let after_name = text.trim().strip_prefix("psql")?.trim_start();
    let in_parens = after_name.strip_prefix('(')?;
    let close = in_parens.find(')')?;
    pg_major_from_text(in_parens[close + 1..].trim_start())
}

/// 运行 `psql --version` 取主版本号；运行不了就视为不可用。
fn pg_major_from_psql(bin: &Path) -> Option<u8> {
    let output = Command::new(bin.join("psql.exe"))
        .arg("--version")
        .stdin(std::process::Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let text = format!("{}{}", String::from_utf8_lossy(&output.stdout), String::from_utf8_lossy(&output.stderr));
    pg_major_from_version_output(&text)
}

fn same_folder(a: &Path, b: &Path) -> bool {
    let norm = |path: &Path| path.to_string_lossy().trim_end_matches(['\\', '/']).replace('/', "\\").to_lowercase();
    norm(a) == norm(b)
}

fn pg_install_roots() -> Vec<PathBuf> {
    let mut roots = Vec::new();
    if let Ok(entries) = fs::read_dir(r"C:\Program Files\PostgreSQL") {
        roots.extend(entries.flatten().map(|entry| entry.path()));
    }
    roots
}

/// 自动查找客户端工具：显式目录 → `C:\Program Files\PostgreSQL\<版本>\bin` → `PATH` 中同时有 psql.exe 和 pg_restore.exe 的目录。
fn find_pg_bin(explicit: &str, prefer_major: u8) -> Option<PathBuf> {
    if !explicit.trim().is_empty() {
        let folder = PathBuf::from(explicit);
        return pg_tools_usable(&folder).then_some(folder);
    }
    let path_dirs: Vec<PathBuf> = env::var_os("PATH").map(|value| env::split_paths(&value).collect()).unwrap_or_default();
    find_pg_bin_in(&pg_install_roots(), &path_dirs, prefer_major, pg_major_from_psql)
}

/// 候选排序：与目标服务器同大版本的优先，其次大版本高的；同版本时安装目录优先于 PATH，PATH 内按先后顺序。
/// PATH 目录的版本由 `probe_major` 给出（给不出版本的跳过），已在安装目录中出现过的不再探测。
fn find_pg_bin_in(install_roots: &[PathBuf], path_dirs: &[PathBuf], prefer_major: u8, probe_major: impl Fn(&Path) -> Option<u8>) -> Option<PathBuf> {
    // (与目标同大版本, 大版本, 是否安装目录, 先后顺序)
    let mut candidates: Vec<(u8, u8, bool, usize, PathBuf)> = Vec::new();
    for root in install_roots {
        let bin = root.join("bin");
        if !pg_tools_usable(&bin) {
            continue;
        }
        let major = root.file_name().and_then(|name| name.to_str()).and_then(pg_major_from_text).unwrap_or(0);
        let order = candidates.len();
        candidates.push((u8::from(prefer_major != 0 && major == prefer_major), major, true, order, bin));
    }
    for dir in path_dirs {
        if !dir.is_absolute() || !pg_tools_usable(dir) || candidates.iter().any(|(_, _, _, _, bin)| same_folder(bin, dir)) {
            continue;
        }
        let Some(major) = probe_major(dir) else { continue };
        let order = candidates.len();
        candidates.push((u8::from(prefer_major != 0 && major == prefer_major), major, false, order, dir.to_path_buf()));
    }
    candidates.sort_by_key(|(preferred, major, install, order, _)| (*preferred, *major, *install, *order));
    candidates.pop().map(|(_, _, _, _, bin)| bin)
}

fn pg_env(password: &str, base: &[(String, String)]) -> Vec<(String, String)> {
    let mut env: Vec<(String, String)> = env::vars().collect();
    env.retain(|(key, _)| !matches!(key.as_str(), "PGPASSWORD" | "PGCLIENTENCODING" | "LC_ALL" | "LC_MESSAGES" | "PGOPTIONS" | "PGCONNECT_TIMEOUT"));
    env.extend([
        ("PGCLIENTENCODING".into(), "UTF8".into()),
        ("LC_ALL".into(), "C".into()),
        ("LC_MESSAGES".into(), "C".into()),
        ("PGOPTIONS".into(), "-c standard_conforming_strings=on".into()),
        ("PGCONNECT_TIMEOUT".into(), "15".into()),
    ]);
    if !password.is_empty() {
        env.push(("PGPASSWORD".into(), password.to_string()));
    }
    env.extend(base.iter().cloned());
    env
}

fn run_tool(program: &Path, args: &[String], password: &str) -> Result<(i32, String, String), String> {
    let output = Command::new(program)
        .args(args)
        .envs(pg_env(password, &[]))
        .stdin(std::process::Stdio::null())
        .output()
        .map_err(|error| format!("无法启动 {}：{error}", program.display()))?;
    let decode = |raw: &[u8]| {
        // 先严格按 UTF-8 解码，失败再严格按 GBK（中文 Windows 上 psql 的本地化消息是 GBK），都不行按 UTF-8 有损解码。
        if let Ok(text) = std::str::from_utf8(raw) {
            return text.to_string();
        }
        if let Some(text) = encoding_rs::GBK.decode_without_bom_handling_and_without_replacement(raw) {
            return text.into_owned();
        }
        String::from_utf8_lossy(raw).into_owned()
    };
    Ok((output.status.code().unwrap_or(1), decode(&output.stdout), decode(&output.stderr)))
}

fn psql_args(bin: &Path, host: &str, port: u16, user: &str, database: &str, sql: &str) -> Vec<String> {
    vec![
        bin.join("psql.exe").to_string_lossy().to_string(),
        "--no-psqlrc".into(), "-w".into(), "-X".into(),
        "-h".into(), host.into(), "-p".into(), port.to_string(), "-U".into(), user.into(), "-d".into(), database.into(),
        "-v".into(), "ON_ERROR_STOP=1".into(), "-tA".into(), "-c".into(), sql.into(),
    ]
}

fn pg_scalar(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str, sql: &str) -> Result<String, String> {
    let args = psql_args(bin, host, port, user, database, sql);
    let (code, out, err) = run_tool(Path::new(&args[0]), &args[1..], password)?;
    if code != 0 {
        return Err(if err.trim().is_empty() { out } else { err });
    }
    Ok(out.trim().to_string())
}

fn pg_quote_ident(value: &str) -> String {
    format!("\"{}\"", value.replace('"', "\"\""))
}

fn pg_quote_literal(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

fn pg_database_name(value: &str) -> Result<String, String> {
    let name = value.trim_end_matches('\0');
    if name.is_empty() || name != name.trim() {
        return Err("数据库名为空或首尾含空白".into());
    }
    if name.len() > 63 || name.as_bytes().iter().any(|byte| *byte == 0) {
        return Err("数据库名超过 63 字节或含 NUL 字符".into());
    }
    if name.contains('=') || name.to_ascii_lowercase().starts_with("postgresql://") || name.to_ascii_lowercase().starts_with("postgres://") {
        return Err("数据库名含 = 或看起来像连接串".into());
    }
    Ok(name.to_string())
}

/// 把 psql / pg_restore 的报错翻译成中文可操作提示（移植旧版 Python `_pg_failure`）。
/// 认证阶段的报错由服务器按自身语言给出（中文 Windows 上是中文），中英文关键字都认；
/// 都没命中时按 psql 退出码归类（2 = 连不上，3 = SQL 出错）。
fn pg_failure(text: &str, host: &str, port: u16, user: &str, exit_code: u8) -> AppError {
    let text = {
        let joined = text.split_whitespace().collect::<Vec<_>>().join(" ");
        if joined.is_empty() { "（没有错误输出）".to_string() } else { joined }
    };
    let low = text.to_lowercase();
    let target = format!("{host}:{port}");
    let fail = |code: &'static str, message: String| AppError { code, message, exit_code: 2 };
    if text.contains("no password supplied") || text.contains("没有提供口令") {
        return fail("PG_PASSWORD_REQUIRED", format!("连接 {target} 需要密码，但没有提供：命令行用 --password-env（或环境变量 PGPASSWORD），图形界面会弹窗询问。"));
    }
    if text.contains("pg_hba.conf") {
        return fail("PG_CONNECT_DENIED", format!("{target} 的 pg_hba.conf 不允许用户 {user} 从本机连接：\n{text}"));
    }
    if ["password authentication failed", "authentication failed", "认证失败", "验证失败"].iter().any(|key| text.contains(key)) {
        return fail("PG_AUTH_FAILED", format!("用户 {user} 连接 {target} 失败：密码错误，或该用户不存在。\n{text}"));
    }
    if exit_code == 2 || ["could not connect", "connection refused", "connection timed out", "timeout expired", "无法连接", "拒绝连接"].iter().any(|key| low.contains(key)) {
        return fail("PG_CONNECT_FAILED", format!("无法连接 {target}：请确认 PostgreSQL 服务已启动、端口正确。\n{text}"));
    }
    if ["permission denied", "权限被拒绝", "权限不够"].iter().any(|key| text.contains(key)) {
        return fail("PG_PERMISSION_DENIED", format!("用户 {user} 权限不足（建库需要 CREATEDB 权限）：\n{text}"));
    }
    if (text.contains("does not exist") && text.contains("database")) || (text.contains("数据库") && text.contains("不存在")) {
        return fail("PG_DB_NOT_FOUND", format!("数据库不存在：{text}"));
    }
    AppError { code: "PG_QUERY_FAILED", message: format!("PostgreSQL 命令执行失败：{text}"), exit_code: 2 }
}

fn pg_archive_info(bin: &Path, path: &Path) -> Result<Value, String> {
    let args = vec!["-l".to_string(), path.to_string_lossy().to_string()];
    let (code, out, err) = run_tool(&bin.join("pg_restore.exe"), &args, "")?;
    if code != 0 {
        return Err(format!("pg_restore 读不了归档：{}", if err.trim().is_empty() { out } else { err }));
    }
    let mut info = serde_json::Map::new();
    info.insert("ok".into(), Value::Bool(true));
    info.insert("action".into(), "pg_describe".into());
    info.insert("path".into(), path.to_string_lossy().to_string().into());
    info.insert("size_mb".into(), json!((fs::metadata(path).map(|value| value.len()).unwrap_or(0) as f64 / 1048576.0 * 10.0).round() / 10.0));
    info.insert("pg_bin".into(), bin.to_string_lossy().to_string().into());
    for (key, name, numeric) in [
        ("archive created at", "created_at", false),
        ("dbname:", "source_db", false),
        ("toc entries:", "toc_entries", true),
        ("compression:", "compression", false),
        ("dump version:", "dump_version", false),
        ("format:", "format", false),
        ("dumped from database version:", "source_version", false),
        ("dumped by pg_dump version:", "pg_dump_version", false),
    ] {
        info.insert(name.into(), Value::String(String::new()));
        if numeric {
            info.insert(name.into(), Value::Null);
        }
        let line = out.lines().find(|line| line.trim_start_matches(';').trim_start().to_ascii_lowercase().starts_with(key));
        if let Some(line) = line {
            let text = line.trim_start_matches(';').trim_start();
            let value = text[key.len()..].trim_start_matches(' ');
            info.insert(name.into(), if numeric { value.trim().parse::<u64>().ok().map(Value::from).unwrap_or(Value::Null) } else { Value::String(value.to_string()) });
        }
    }
    Ok(Value::Object(info))
}

fn pg_database_state_sql(database: &str, client_only: bool) -> String {
    // 只数客户端连接：刚还原完 autovacuum 会进新库做 VACUUM ANALYZE，它不挡 DROP DATABASE（服务端会让它自行退出），不算「正在使用」。
    let filter = if client_only { " AND a.backend_type = 'client backend'" } else { "" };
    format!("SELECT d.oid, pg_catalog.pg_get_userbyid(d.datdba), pg_catalog.pg_size_pretty(pg_catalog.pg_database_size(d.datname)), (SELECT count(*) FROM pg_catalog.pg_stat_activity a WHERE a.datname = d.datname{filter}) FROM pg_catalog.pg_database d WHERE d.datname = {};", pg_quote_literal(database))
}

fn pg_missing_backend_type(error: &str) -> bool {
    // pg_stat_activity.backend_type 自 PostgreSQL 9.6 起才有；报错文本随服务器语言变化，但列名一定在里面。
    error.contains("backend_type")
}

fn pg_database_state(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str) -> Result<Option<Value>, String> {
    let row = match pg_scalar(bin, host, port, user, password, "postgres", &pg_database_state_sql(database, true)) {
        Ok(row) => row,
        Err(error) if pg_missing_backend_type(&error) => pg_scalar(bin, host, port, user, password, "postgres", &pg_database_state_sql(database, false))?,
        Err(error) => return Err(error),
    };
    if row.is_empty() {
        return Ok(None);
    }
    let mut parts = row.split('|');
    Ok(Some(json!({
        "oid": parts.next().and_then(|value| value.trim().parse::<u64>().ok()),
        "database": database,
        "owner": parts.next().unwrap_or("").trim(),
        "size": parts.next().unwrap_or("").trim(),
        "active_connections": parts.next().and_then(|value| value.trim().parse::<u64>().ok()).unwrap_or(0)
    })))
}

fn pg_restore_command(_bin: &Path, host: &str, port: u16, user: &str, database: &str, jobs: u32, path: &Path) -> Vec<String> {
    let mut args = vec![
        "-h".into(), host.into(), "-p".into(), port.to_string(), "-U".into(), user.into(), "-d".into(), database.into(),
        "--no-owner".into(), "--no-privileges".into(), "--verbose".into(),
    ];
    if jobs > 1 {
        args.push("--jobs".into());
        args.push(jobs.to_string());
    }
    args.push(path.to_string_lossy().to_string());
    args
}

/// 解析 `--port`：必须是 1–65535 的整数（0、超范围、非数字都是输入错误）。
fn parse_port(raw: &str) -> Result<u16, AppError> {
    match raw.trim().parse::<u16>() {
        Ok(port) if port > 0 => Ok(port),
        _ => Err(AppError::input(format!("PostgreSQL 端口不是数字：{raw}"))),
    }
}

/// 解析 `--jobs`：必须是整数；≤1 按 1 处理（与旧版 Python `max(1, int(jobs or 1))` 一致）。
fn parse_jobs(raw: &str) -> Result<u32, AppError> {
    match raw.trim().parse::<i64>() {
        Ok(value) => Ok(value.max(1).min(u32::MAX as i64) as u32),
        Err(_) => Err(AppError::input(format!("并行数不是整数：{raw}"))),
    }
}

/// 运行 psql 执行一条 SQL（不分类失败，返回退出码与输出）。
fn pg_run_psql(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str, sql: &str) -> AppResult<(i32, String, String)> {
    let args = psql_args(bin, host, port, user, database, sql);
    run_tool(Path::new(&args[0]), &args[1..], password).map_err(|error| AppError { code: "PG_TOOLS_MISSING", message: error, exit_code: 2 })
}

/// 运行 psql 执行一条只返回值的 SQL；失败按 `pg_failure` 分类后返回错误。
fn pg_sql(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str, sql: &str) -> AppResult<String> {
    let (code, out, err) = pg_run_psql(bin, host, port, user, password, database, sql)?;
    if code != 0 {
        let text = if err.trim().is_empty() { out.as_str() } else { err.as_str() };
        return Err(pg_failure(text, host, port, user, code.clamp(0, 255) as u8));
    }
    Ok(out.trim().to_string())
}

/// 失败后重新查一次同名库还在不在；查不到返回 `None`（没收到响应不等于没执行）。
fn pg_database_present(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str) -> Option<bool> {
    match pg_database_state(bin, host, port, user, password, database) {
        Ok(state) => Some(state.is_some()),
        Err(_) => None,
    }
}

/// 临时库名：目标库名（UTF-8 按字节截到 63 - 后缀长度，不切坏汉字）+ `__restoring_` + 6 位十六进制随机数。
fn pg_staging_name_with_suffix(database: &str, suffix: &str) -> String {
    let suffix = format!("__restoring_{suffix}");
    let max_bytes = 63usize.saturating_sub(suffix.len());
    let mut end = database.len().min(max_bytes);
    while end > 0 && !database.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}{}", &database[..end], suffix)
}

fn pg_random_suffix() -> String {
    use std::hash::{BuildHasher, Hasher};
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|value| value.as_nanos()).unwrap_or(0);
    hasher.write_u128(now);
    hasher.write_u32(std::process::id());
    hasher.write_u64(COUNTER.fetch_add(1, Ordering::Relaxed));
    format!("{:06x}", hasher.finish() & 0xffffff)
}

/// 在服务器上找一个不存在的临时库名（最多试 50 次；查询失败或都用不了就报错）。
fn pg_staging_name(bin: &Path, host: &str, port: u16, user: &str, password: &str, database: &str) -> AppResult<String> {
    for _ in 0..50 {
        let name = pg_staging_name_with_suffix(database, &pg_random_suffix());
        match pg_database_state(bin, host, port, user, password, &name) {
            Ok(None) => return Ok(name),
            Ok(Some(_)) => continue,
            Err(error) => return Err(pg_failure(&error, host, port, user, 0)),
        }
    }
    Err(AppError::internal("找不到可用的临时数据库名，已中止，没有改动任何数据库。"))
}

/// 服务器大版本号和版本串，如 (13, "13.4")。`WITH (FORCE)` 从 13 开始才有，删库前要先知道版本。
fn pg_server_version(bin: &Path, host: &str, port: u16, user: &str, password: &str) -> AppResult<(u8, String)> {
    let version_row = pg_sql(bin, host, port, user, password, "postgres", "SELECT current_setting('server_version'), current_setting('server_version_num')::int / 10000;")?;
    let mut parts = version_row.splitn(2, '|');
    let server_version = parts.next().unwrap_or("").trim().to_string();
    let server_major = parts.next().and_then(|value| value.trim().parse::<u8>().ok()).unwrap_or_else(|| server_version.split('.').next().and_then(|value| value.trim().parse::<u8>().ok()).unwrap_or(0));
    Ok((server_major, server_version))
}

fn pg_drop_line(database: &str, server_major: u8) -> String {
    let quoted = pg_quote_ident(database);
    if server_major >= 13 { format!("DROP DATABASE {quoted} WITH (FORCE);") } else { format!("DROP DATABASE {quoted};") }
}

/// 收掉半成品临时库；收不掉也不影响结论（旧库没动），所以不抛。
fn pg_drop_staged(bin: &Path, host: &str, port: u16, user: &str, password: &str, staged: &str, server_major: u8) {
    let _ = pg_run_psql(bin, host, port, user, password, "postgres", &pg_drop_line(staged, server_major));
}

/// 启动 pg_restore 之前的失败：空库已经建了，还原还没开始，什么都没导入。
fn pg_launch_note(database: &str, target: &str, staged: bool) -> String {
    if staged {
        format!("原来的同名库 {database} 没有被改动；临时库 {target} 已经建好但还是空的，还原没有开始，确认后可以删除。解决下面的问题后重试即可。\n")
    } else {
        format!("空数据库 {database} 已经建好，但还原还没有开始（库里没有数据）：解决下面的问题后重试即可。\n")
    }
}

/// 建库阶段失败时说明服务器现在的状态；`present` 是失败后重新查到的结果（查不到是 `None`）。
fn pg_stage_note(stage: &str, database: &str, dropped: bool, present: Option<bool>) -> String {
    if stage == "launch" {
        let gone = if dropped { "原来的同名库已被删除，原数据已不在；" } else { "" };
        return format!("{gone}空数据库 {database} 已经建好，但还原还没有开始（库里没有数据）：解决下面的问题后重试即可。\n");
    }
    let what = if stage == "drop" { "删除同名库" } else { "创建数据库" };
    let gone = if stage == "drop" || !dropped { "" } else { "；原来的同名库已被删除，原数据已不在，请立即重试（或换库名重新出方案）" };
    match present {
        None => format!("{what} {database} 的命令失败，且连接已不可用，无法确认服务器上的实际结果（{database} 可能已被删除或可能已建了一个空库）{gone}：请重新连接后确认这个库是否还在，再决定是否重试。\n"),
        Some(true) if stage == "drop" => format!("删除同名库 {database} 失败，原库仍在，数据未受影响。\n"),
        Some(false) if stage == "drop" => format!("删除同名库 {database} 的命令报错，但数据库 {database} 已经不在了：原数据已丢失，请立即重试（或换库名重新出方案）。\n"),
        Some(true) => format!("创建数据库 {database} 的命令报错，但服务器上已经有名为 {database} 的库：请先确认它是不是刚建的空库再重试。{gone}\n"),
        Some(false) => format!("创建数据库 {database} 失败；目标库尚未创建，服务器上没有新增的库。{gone}\n"),
    }
}

fn pg_restore_log_path(path: &Path) -> PathBuf {
    let mut name = path.as_os_str().to_os_string();
    name.push(".restore.log");
    PathBuf::from(name)
}

fn pg_cmdline(argv: &[String]) -> String {
    argv.iter().map(|item| if item.chars().any(char::is_whitespace) { format!("\"{item}\"") } else { item.clone() }).collect::<Vec<_>>().join(" ")
}

fn pg_write_log_header(path: &Path, argv: &[String]) -> std::io::Result<File> {
    use std::io::Write;
    let mut file = File::create(path)?;
    file.write_all(format!("{}\n\n", pg_cmdline(argv)).as_bytes())?;
    Ok(file)
}

/// 新库已经完整还原成 `staged` 并核对过：再核对一次同名库还是不是方案里的那一个，确认后才删除旧库、再把新库改成目标名。
fn pg_swap_staged(
    bin: &Path,
    host: &str,
    port: u16,
    user: &str,
    password: &str,
    database: &str,
    staged: &str,
    server_major: u8,
    planned_oid: Option<u64>,
) -> AppResult<()> {
    let drop_line = pg_drop_line(database, server_major);
    let finish = format!(
        "通常是还有程序连着旧库：关闭那些连接后在 psql 里执行下面两行即可完成，不必重新还原：\n{drop_line}\nALTER DATABASE {} RENAME TO {};\n",
        pg_quote_ident(staged), pg_quote_ident(database)
    );
    let current = match pg_database_state(bin, host, port, user, password, database) {
        Ok(state) => state,
        Err(error) => {
            let failure = pg_failure(&error, host, port, user, 0);
            let first_line: String = failure.message.lines().next().unwrap_or("").chars().take(200).collect();
            let detail = if first_line.is_empty() { failure.code.to_string() } else { first_line };
            return Err(AppError {
                code: failure.code,
                message: format!(
                    "备份已完整还原并通过核对（临时库 {staged}），但删除旧库 {database} 之前没能确认同名库现在是不是方案里的那一个（{detail}）：旧库和新库都没有被改动，没有数据丢失。\n重新连接后确认这个库可以覆盖，再执行下面两行完成，不必重新还原：\n{finish}{}",
                    failure.message
                ),
                exit_code: failure.exit_code,
            });
        }
    };
    let current_oid = current.as_ref().and_then(|value| value.get("oid")).and_then(Value::as_u64);
    if current.is_some() && !(planned_oid.is_some() && planned_oid == current_oid) {
        return Err(AppError {
            code: "TARGET_CHANGED",
            message: format!(
                "备份已完整还原并通过核对（临时库 {staged}），但服务器上名为 {database} 的数据库在还原期间被删除重建过：它不是方案里确认要覆盖的那个库，没有动它；新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n确认要覆盖现在这个库，可在 psql 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n{finish}"
            ),
            exit_code: 2,
        });
    }
    if current.is_some() {
        let drop_result = if server_major >= 13 {
            pg_sql(bin, host, port, user, password, "postgres", &drop_line).map(|_| ())
        } else {
            let terminate_sql = format!(
                "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity WHERE datname = {} AND pid <> pg_catalog.pg_backend_pid();",
                pg_quote_literal(database)
            );
            pg_sql(bin, host, port, user, password, "postgres", &terminate_sql).and_then(|_| pg_sql(bin, host, port, user, password, "postgres", &drop_line).map(|_| ()))
        };
        if let Err(failure) = drop_result {
            match pg_database_present(bin, host, port, user, password, database) {
                Some(true) => {
                    return Err(AppError {
                        code: failure.code,
                        message: format!("备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {database} 失败：旧库原样保留，没有数据丢失。\n{finish}{}", failure.message),
                        exit_code: failure.exit_code,
                    });
                }
                None => {
                    return Err(AppError {
                        code: failure.code,
                        message: format!(
                            "备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {database} 的命令失败，而且连接已不可用，无法确认旧库还在不在：新数据在 {staged} 里，没有丢失。\n请重新连接后确认：旧库还在就执行下面两行，已经不在就只执行第二行：\n{finish}{}",
                            failure.message
                        ),
                        exit_code: failure.exit_code,
                    });
                }
                Some(false) => {}
            }
        }
    }
    let rename_sql = format!("ALTER DATABASE {} RENAME TO {};", pg_quote_ident(staged), pg_quote_ident(database));
    if let Err(failure) = pg_sql(bin, host, port, user, password, "postgres", &rename_sql) {
        return Err(AppError {
            code: failure.code,
            message: format!(
                "备份已完整还原并通过核对，旧库 {database} 已删除，但把临时库改名为 {database} 失败：还原结果没有丢，目前完整的库是 {staged}。\n在 psql 里执行 {rename_sql} 即可。\n{}",
                failure.message
            ),
            exit_code: failure.exit_code,
        });
    }
    Ok(())
}

#[cfg(test)]
mod pg_restore_tests {
    use super::*;

    #[test]
    fn parse_port_accepts_valid_ports() {
        assert_eq!(parse_port("5432").unwrap(), 5432);
        assert_eq!(parse_port(" 1 ").unwrap(), 1);
        assert_eq!(parse_port("65535").unwrap(), 65535);
    }

    #[test]
    fn parse_port_rejects_invalid_ports() {
        for raw in ["5433x", "0", "70000", "", " ", "-1", "abc"] {
            let error = parse_port(raw).expect_err(raw);
            assert_eq!(error.code, "INVALID_INPUT", "{raw}");
            assert_eq!(error.exit_code, 2, "{raw}");
            assert!(error.message.starts_with("PostgreSQL 端口不是数字："), "{raw}: {}", error.message);
        }
    }

    #[test]
    fn parse_jobs_rejects_non_integers_and_clamps_small_values() {
        let error = parse_jobs("4x").expect_err("4x");
        assert_eq!(error.code, "INVALID_INPUT");
        assert_eq!(error.exit_code, 2);
        assert!(error.message.contains("并行数不是整数"));
        assert_eq!(parse_jobs("4").unwrap(), 4);
        assert_eq!(parse_jobs("0").unwrap(), 1);
        assert_eq!(parse_jobs("-2").unwrap(), 1);
        assert!(parse_jobs("").is_err());
    }

    #[test]
    fn pg_failure_classifies_password_missing_in_english_and_chinese() {
        for text in ["psql: error: fe_sendauth: no password supplied", "psql: error: 没有提供口令"] {
            let error = pg_failure(text, "db.example", 5432, "postgres", 2);
            assert_eq!(error.code, "PG_PASSWORD_REQUIRED");
            assert_eq!(error.exit_code, 2);
            assert!(error.message.contains("db.example:5432"), "{}", error.message);
            assert!(error.message.contains("PGPASSWORD"), "{}", error.message);
        }
    }

    #[test]
    fn pg_failure_classifies_every_failure_kind() {
        let cases: [(&str, &str, u8, &str); 12] = [
            ("psql: error: FATAL: no pg_hba.conf entry for host \"127.0.0.1\"", "PG_CONNECT_DENIED", 2, "pg_hba.conf"),
            ("psql: error: FATAL: password authentication failed for user \"postgres\"", "PG_AUTH_FAILED", 2, "password authentication failed"),
            ("psql: error: 致命错误: 用户 \"postgres\" 口令认证失败", "PG_AUTH_FAILED", 2, "口令认证失败"),
            ("psql: error: 致命错误: 用户 \"postgres\" 认证失败", "PG_AUTH_FAILED", 2, "认证失败"),
            ("psql: error: could not connect to server: Connection refused", "PG_CONNECT_FAILED", 1, "Connection refused"),
            ("psql: error: 连接失败: 拒绝连接", "PG_CONNECT_FAILED", 1, "拒绝连接"),
            ("某条本地化且没有关键字的报错", "PG_CONNECT_FAILED", 2, "某条本地化且没有关键字的报错"),
            ("ERROR: permission denied for database postgres", "PG_PERMISSION_DENIED", 3, "permission denied"),
            ("错误: 权限不够", "PG_PERMISSION_DENIED", 3, "权限不够"),
            ("ERROR: database \"foo\" does not exist", "PG_DB_NOT_FOUND", 3, "database \"foo\" does not exist"),
            ("错误: 数据库 \"foo\" 不存在", "PG_DB_NOT_FOUND", 3, "数据库 \"foo\" 不存在"),
            ("ERROR: syntax error at or near \"SELCT\"", "PG_QUERY_FAILED", 3, "syntax error"),
        ];
        for (text, code, psql_code, needle) in cases {
            let error = pg_failure(text, "localhost", 5432, "postgres", psql_code);
            assert_eq!(error.code, code, "{text}: {}", error.message);
            assert_eq!(error.exit_code, 2, "{text}");
            assert!(error.message.contains(needle), "{text}: {}", error.message);
        }
        let connect = pg_failure("某条本地化且没有关键字的报错", "localhost", 5432, "postgres", 2);
        assert!(connect.message.starts_with("无法连接 localhost:5432：请确认 PostgreSQL 服务已启动、端口正确。"), "{}", connect.message);
        let auth = pg_failure("psql: error: FATAL: password authentication failed for user \"postgres\"", "localhost", 5432, "postgres", 2);
        assert!(auth.message.starts_with("用户 postgres 连接 localhost:5432 失败：密码错误，或该用户不存在。"), "{}", auth.message);
        let query = pg_failure("", "localhost", 5432, "postgres", 3);
        assert_eq!(query.code, "PG_QUERY_FAILED");
        assert!(query.message.contains("（没有错误输出）"), "{}", query.message);
    }

    #[test]
    fn staging_name_has_suffix_and_fits_63_bytes() {
        assert_eq!(pg_staging_name_with_suffix("mydb", "a1b2c3"), "mydb__restoring_a1b2c3");
        let long_ascii = "a".repeat(80);
        let name = pg_staging_name_with_suffix(&long_ascii, "0f0f0f");
        assert_eq!(name.len(), 63);
        assert!(name.ends_with("__restoring_0f0f0f"));
        assert!(name.starts_with(&"a".repeat(45)));
    }

    #[test]
    fn staging_name_truncates_chinese_without_splitting_characters() {
        let chinese = "中文库".repeat(20); // 180 字节
        let name = pg_staging_name_with_suffix(&chinese, "abcdef");
        assert!(name.len() <= 63, "{}", name.len());
        assert!(name.ends_with("__restoring_abcdef"));
        assert!(!name.contains('\u{fffd}'));
        let stem = name.strip_suffix("__restoring_abcdef").unwrap();
        assert_eq!(stem.len(), 45);
        assert_eq!(stem.chars().count(), 15);
        assert!(chinese.starts_with(stem));
        // 汉字与 ASCII 混排：45 字节落在汉字中间时往前退到字符边界
        let mixed = format!("a{}", "中".repeat(40));
        let name = pg_staging_name_with_suffix(&mixed, "123456");
        let stem = name.strip_suffix("__restoring_123456").unwrap();
        assert_eq!(stem.len(), 43);
        assert!(mixed.starts_with(stem));
        assert!(name.len() <= 63);
    }

    #[test]
    fn drop_line_uses_force_only_from_pg13() {
        assert_eq!(pg_drop_line("db\"x", 13), "DROP DATABASE \"db\"\"x\" WITH (FORCE);");
        assert_eq!(pg_drop_line("db", 12), "DROP DATABASE \"db\";");
    }

    #[test]
    fn restore_log_path_is_beside_dump_and_cmdline_quotes_whitespace() {
        let path = Path::new(r"C:\backup\我的 dump.dump");
        assert_eq!(pg_restore_log_path(path), PathBuf::from(r"C:\backup\我的 dump.dump.restore.log"));
        let argv = vec!["C:\\Program Files\\pg\\pg_restore.exe".to_string(), "-d".into(), "mydb".into()];
        assert_eq!(pg_cmdline(&argv), "\"C:\\Program Files\\pg\\pg_restore.exe\" -d mydb");
    }
}

fn find_sqlcmd() -> Option<PathBuf> {
    if let Ok(value) = env::var("DATAGETTOOL_SQLCMD") {
        let path = PathBuf::from(value);
        if path.is_file() {
            return Some(path);
        }
    }
    if let Ok(path) = env::var("PATH") {
        for folder in path.split(';') {
            let candidate = Path::new(folder).join("sqlcmd.exe");
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    let legacy = PathBuf::from(r"C:\Program Files\Microsoft SQL Server\100\Tools\Binn\SQLCMD.EXE");
    if legacy.is_file() {
        return Some(legacy);
    }
    if let Ok(entries) = fs::read_dir(r"C:\Program Files\Microsoft SQL Server") {
        for entry in entries.flatten() {
            let candidate = entry.path().join(r"Tools\Binn\SQLCMD.EXE");
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn run_sqlcmd(server: &str, auth: &str, user: &str, password: &str, statement: &str, timeout: u32) -> Result<(i32, String, String), String> {
    let sqlcmd = find_sqlcmd().ok_or_else(|| "找不到 sqlcmd.exe（SQL Server 客户端工具）。安装 SQL Server 客户端工具，或设置 DATAGETTOOL_SQLCMD。".to_string())?;
    let mut command = Command::new(&sqlcmd);
    command.arg("-S").arg(if server.trim().is_empty() { "." } else { server.trim() });
    command.arg("-b").arg("-h").arg("-1").arg("-W").arg("-l").arg(timeout.max(1).to_string());
    if auth == "sql" {
        command.arg("-U").arg(user);
        command.env("SQLCMDPASSWORD", password);
        command.env("SQLCMDUSER", user);
    } else {
        command.arg("-E");
    }
    command.arg("-Q").arg(statement);
    command.stdin(std::process::Stdio::null());
    let output = command.output().map_err(|error| format!("无法启动 sqlcmd：{error}"))?;
    let decode = |raw: &[u8]| {
        let text = String::from_utf8_lossy(raw).to_string();
        if text.contains('\u{fffd}') { encoding_rs::GBK.decode(raw).0.into_owned() } else { text }
    };
    Ok((output.status.code().unwrap_or(1), decode(&output.stdout), decode(&output.stderr)))
}

fn state_dir() -> PathBuf {
    if let Ok(value) = env::var("DATAGETTOOL_STATE_DIR") {
        if !value.trim().is_empty() {
            return PathBuf::from(value);
        }
    }
    // 默认与 datagettool.exe 同目录：便携版即解压后的 rust 文件夹，删除该文件夹即可清理残留。
    env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."))
}

fn migrate_legacy_state_file(name: &str) -> PathBuf {
    let target = state_dir().join(name);
    if target.exists() {
        return target;
    }
    let Some(legacy_dir) = env::var("LOCALAPPDATA")
        .ok()
        .filter(|value| !value.trim().is_empty())
        .map(|value| PathBuf::from(value).join("DataGetTool"))
    else {
        return target;
    };
    let source = legacy_dir.join(name);
    if !source.is_file() {
        return target;
    }
    if let Some(parent) = target.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if fs::copy(&source, &target).is_ok() {
        let _ = fs::remove_file(&source);
        let _ = fs::remove_dir(&legacy_dir);
    }
    target
}

fn restored_journal_path() -> PathBuf {
    migrate_legacy_state_file("DataGetTool-restored.json")
}

fn journal_key(engine: &str, server: &str, database: &str) -> (String, String, String) {
    (engine.to_string(), server.to_lowercase(), database.to_string())
}

fn load_restored_journal() -> Vec<Value> {
    let raw = match fs::read_to_string(restored_journal_path()) {
        Ok(raw) => raw,
        Err(_) => return Vec::new(),
    };
    let Ok(Value::Array(items)) = serde_json::from_str::<Value>(&raw) else { return Vec::new(); };
    items.into_iter().filter(|item| {
        let engine = item.get("engine").and_then(Value::as_str).unwrap_or("");
        let server = item.get("server").and_then(Value::as_str).unwrap_or("");
        let database = item.get("database").and_then(Value::as_str).unwrap_or("");
        matches!(engine, "sqlserver" | "postgresql") && !server.is_empty() && !database.is_empty()
    }).collect()
}

fn save_restored_journal(entries: &[Value]) -> Result<(), String> {
    let path = restored_journal_path();
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|error| format!("{error}"))?;
    }
    let text = serde_json::to_string_pretty(entries).map_err(|error| format!("{error}"))?;
    fs::write(&path, text).map_err(|error| format!("{error}"))
}

fn record_restored(engine: &str, server: &str, database: &str, source: &str, user: &str, auth: &str, replaced: bool, extra: Value) -> bool {
    let mut entries: Vec<Value> = load_restored_journal().into_iter().filter(|item| {
        journal_key(item.get("engine").and_then(Value::as_str).unwrap_or(""), item.get("server").and_then(Value::as_str).unwrap_or(""), item.get("database").and_then(Value::as_str).unwrap_or("")) != journal_key(engine, server, database)
    }).collect();
    let mut record = serde_json::Map::new();
    record.insert("engine".into(), Value::String(engine.into()));
    record.insert("server".into(), Value::String(server.into()));
    record.insert("database".into(), Value::String(database.into()));
    record.insert("user".into(), Value::String(user.into()));
    record.insert("auth".into(), Value::String(auth.into()));
    record.insert("source".into(), Value::String(source.into()));
    record.insert("replaced".into(), Value::Bool(replaced));
    record.insert("restored_at".into(), Value::String(Local::now().format("%Y-%m-%d %H:%M:%S").to_string()));
    if let Value::Object(extra) = extra {
        for (key, value) in extra {
            if matches!(key.as_str(), "host" | "port" | "identity") {
                record.insert(key, value);
            }
        }
    }
    entries.push(Value::Object(record));
    if entries.len() > 300 {
        entries.drain(0..entries.len() - 300);
    }
    save_restored_journal(&entries).is_ok()
}

fn forget_restored(engine: &str, server: &str, database: &str) -> Result<(), String> {
    let entries: Vec<Value> = load_restored_journal().into_iter().filter(|item| {
        journal_key(item.get("engine").and_then(Value::as_str).unwrap_or(""), item.get("server").and_then(Value::as_str).unwrap_or(""), item.get("database").and_then(Value::as_str).unwrap_or("")) != journal_key(engine, server, database)
    }).collect();
    save_restored_journal(&entries)
}

fn find_restored(engine: &str, server: &str, database: &str) -> Option<Value> {
    load_restored_journal().into_iter().find(|item| journal_key(item.get("engine").and_then(Value::as_str).unwrap_or(""), item.get("server").and_then(Value::as_str).unwrap_or(""), item.get("database").and_then(Value::as_str).unwrap_or("")) == journal_key(engine, server, database))
}

fn record_extra(host: Option<&str>, port: Option<u16>, identity: Value) -> Value {
    json!({"host": host, "port": port, "identity": identity})
}

fn identity_ok(record: &Value, current: &Value) -> Option<bool> {
    let planned = record.get("identity").and_then(Value::as_object)?;
    if planned.is_empty() {
        return None;
    }
    if planned.contains_key("oid") || planned.contains_key("marker") {
        if let (Some(planned_oid), Some(current_oid)) = (planned.get("oid").and_then(Value::as_str), current.get("oid").and_then(Value::as_str)) {
            return Some(planned_oid == current_oid);
        }
        if let (Some(planned_marker), Some(current_marker)) = (planned.get("marker").and_then(Value::as_str), current.get("marker").and_then(Value::as_str)) {
            return Some(!planned_marker.is_empty() && planned_marker == current_marker);
        }
        return None;
    }
    let id = planned.get("id").and_then(Value::as_str);
    let created = planned.get("created").and_then(Value::as_str);
    let current_id = current.get("id").and_then(Value::as_str);
    let current_created = current.get("created").and_then(Value::as_str);
    match (id, created, current_id, current_created) {
        (Some(id), Some(created), Some(current_id), Some(current_created)) => Some(id == current_id && created.get(..19) == current_created.get(..19)),
        _ => None,
    }
}

/// 目标库状态查询（编号、创建时间、状态、占用它的用户会话数）。
/// SQL Server 2008 / 2008 R2 的 sys.dm_exec_sessions 没有 database_id 列（2012 才加入），
/// 旧实例改用 sys.sysprocesses.dbid 判断会话所在的库；是否为用户会话仍看 is_user_process。
fn sqlserver_database_state_sql(database: &str, legacy_sessions: bool) -> String {
    let sessions = if legacy_sessions {
        "(SELECT count(*) FROM sys.sysprocesses p JOIN sys.dm_exec_sessions s ON s.session_id = p.spid WHERE p.dbid = d.database_id AND p.ecid = 0 AND s.is_user_process = 1 AND s.session_id <> @@SPID)"
    } else {
        "(SELECT count(*) FROM sys.dm_exec_sessions s WHERE s.database_id = d.database_id AND s.is_user_process = 1 AND s.session_id <> @@SPID)"
    };
    format!("SELECT CONVERT(varchar(20), database_id) AS id, CONVERT(varchar(19), create_date, 120) AS created, state_desc, {sessions} AS connections FROM sys.databases d WHERE name = {}", tsql_literal(database))
}

/// 新旧实例的报错（中文「列名 'database_id' 无效」、英文 Invalid column name）都带着这一列名。
fn missing_session_database_column(error: &str) -> bool {
    error.contains("database_id")
}

fn query_sqlserver_database_state(connection: &odbc_api::Connection<'_>, database: &str, timeout: u32) -> Result<Vec<Value>, String> {
    match odbc_query(connection, &sqlserver_database_state_sql(database, false), timeout) {
        Err(error) if missing_session_database_column(&error) => odbc_query(connection, &sqlserver_database_state_sql(database, true), timeout),
        other => other,
    }
}

fn command_restored(args: &[String]) -> AppResult<Value> {
    let subcommand = args.first().map(String::as_str).unwrap_or("list");
    if subcommand == "list" {
        let records = load_restored_journal();
        return Ok(json!({"ok": true, "action": "restored_list", "records": records}));
    }
    let engine = arg_value(args, "--engine").unwrap_or_default();
    let server = arg_value(args, "--server").unwrap_or_default();
    let database = arg_value(args, "--database").unwrap_or_default();
    let Some(record) = find_restored(&engine, &server, &database) else {
        return Err(AppError { code: "NOT_RECORDED", message: format!("数据库 {database} 不在已还原记录里。"), exit_code: 2 });
    };
    if subcommand == "forget" {
        forget_restored(&engine, &server, &database).map_err(|error| AppError::internal(format!("更新记录文件失败：{error}")))?;
        return Ok(json!({"ok": true, "action": "restored_forget", "database": database, "message": format!("已移除数据库 {database} 的还原记录（没有删除任何数据库）。")}));
    }
    if subcommand != "check" && subcommand != "drop" {
        return Err(AppError::input("restored 支持 list / check / drop / forget"));
    }
    let password = env::var(arg_value(args, "--password-env").unwrap_or_default()).unwrap_or_else(|_| arg_value(args, "--password").unwrap_or_default());
    let user = arg_value(args, "--user").filter(|value| !value.is_empty()).unwrap_or_else(|| record.get("user").and_then(Value::as_str).unwrap_or("").to_string());
    let auth = arg_value(args, "--auth").filter(|value| !value.is_empty()).unwrap_or_else(|| record.get("auth").and_then(Value::as_str).unwrap_or("windows").to_string());
    let timeout = arg_value(args, "--timeout").and_then(|value| value.parse::<u32>().ok()).unwrap_or(10);
    if engine == "sqlserver" {
        let driver = pick_odbc_driver(&arg_value(args, "--driver").unwrap_or_default()).ok_or_else(|| AppError { code: "NO_ODBC_DRIVER", message: "未找到 SQL Server ODBC 驱动。".into(), exit_code: 7 })?;
        let connection_string = sql_connection_string(&driver, &server, &auth, &user, &password);
        let environment = Environment::new().map_err(|error| AppError::internal(format!("初始化 ODBC 失败：{error}")))?;
        let connection = environment.connect_with_connection_string(&connection_string, ConnectionOptions { login_timeout_sec: Some(timeout), ..Default::default() }).map_err(|error| AppError { code: "SQL_CONNECT_FAILED", message: format!("无法连接 {server}：{error}"), exit_code: 6 })?;
        let state_rows = query_sqlserver_database_state(&connection, &database, timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("查询数据库失败：{error}"), exit_code: 6 })?;
        let existing = state_rows.first().cloned();
        let identity_current = existing.as_ref().map(|row| json!({"id": row.get("id"), "created": row.get("created")})).unwrap_or(Value::Null);
        let verified = identity_ok(&record, &identity_current);
        let mut checked = record.clone();
        checked["exists"] = Value::Bool(existing.is_some());
        checked["state"] = existing.as_ref().and_then(|row| row.get("state_desc")).cloned().unwrap_or(Value::Null);
        checked["connections"] = existing.as_ref().and_then(|row| row.get("connections")).cloned().unwrap_or(Value::Null);
        checked["identity_ok"] = verified.map(Value::Bool).unwrap_or(Value::Null);
        if subcommand == "check" {
            return Ok(json!({"ok": true, "action": "restored_check", "record": checked}));
        }
        if existing.is_none() {
            forget_restored(&engine, &server, &database).ok();
            return Ok(json!({"ok": true, "action": "restored_drop", "dropped": false, "existed": false, "database": database}));
        }
        if verified != Some(true) {
            return Err(AppError { code: "DB_IDENTITY_MISMATCH", message: format!("数据库 {database} 不是记录里当时还原的那一个，没有删除。"), exit_code: 2 });
        }
        let connections = existing.as_ref().and_then(|row| row.get("connections")).and_then(Value::as_str).and_then(|value| value.parse::<u64>().ok()).unwrap_or(0);
        if connections > 0 && !args.iter().any(|arg| arg == "--force") {
            return Ok(json!({"ok": false, "code": "DB_IN_USE", "database": database, "connections": connections, "message": format!("数据库 {database} 正被 {connections} 个连接使用，未删除。确认断开请加 --force。")}));
        }
        if !args.iter().any(|arg| arg == "--yes") {
            return Err(AppError { code: "NEED_CONFIRM", message: "删除数据库需要 --yes。".into(), exit_code: 2 });
        }
        let planned = record.get("identity").cloned().unwrap_or_else(|| json!({}));
        let id = planned.get("id").and_then(Value::as_str).unwrap_or("").replace('\'', "''");
        let created = planned.get("created").and_then(Value::as_str).unwrap_or("").replace('\'', "''");
        let mut steps = Vec::new();
        if args.iter().any(|arg| arg == "--force") {
            steps.push(format!("ALTER DATABASE [{}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE", database.replace(']', "]]")));
        }
        steps.push(format!("DROP DATABASE [{}]", database.replace(']', "]]")));
        let statement = format!("IF NOT EXISTS (SELECT 1 FROM sys.databases WHERE name = {} AND database_id = {} AND CONVERT(varchar(19), create_date, 120) = N'{}') BEGIN RAISERROR(N'DataGetTool: identity changed', 16, 1); END ELSE BEGIN {}; END", tsql_literal(&database), if id.is_empty() { "0".into() } else { id }, created, steps.join(";"));
        let (code, out, err) = run_sqlcmd(&server, &auth, &user, &password, &statement, timeout).map_err(|error| AppError { code: "DROP_FAILED", message: error, exit_code: 6 })?;
        if code != 0 {
            return Err(AppError { code: "DROP_FAILED", message: if err.trim().is_empty() { out } else { err }, exit_code: 6 });
        }
        let journal_error = forget_restored(&engine, &server, &database).err();
        return Ok(json!({"ok": true, "action": "restored_drop", "dropped": true, "existed": true, "database": database, "forced": args.iter().any(|arg| arg == "--force"), "journal_error": journal_error}));
    }
    // PostgreSQL
    let (host, port) = match server.rsplit_once(':') {
        Some((host, port)) if port.parse::<u16>().is_ok() => (host.to_string(), port.parse::<u16>().unwrap_or(5432)),
        _ => return Err(AppError { code: "NOT_RECORDED", message: format!("无法解析 PostgreSQL 地址：{server}"), exit_code: 2 }),
    };
    let pg_bin = find_pg_bin(&arg_value(args, "--pg-bin").unwrap_or_default(), 0).ok_or_else(|| AppError { code: "PG_TOOLS_MISSING", message: PG_TOOLS_MISSING_HINT.into(), exit_code: 2 })?;
    let state = pg_database_state(&pg_bin, &host, port, &user, &password, &database).map_err(|error| AppError { code: "PG_QUERY_FAILED", message: error, exit_code: 2 })?;
    let current_identity = if let Some(state) = &state {
        let marker_sql = format!("SELECT COALESCE(pg_catalog.shobj_description(d.oid, 'pg_database'), '') FROM pg_catalog.pg_database d WHERE d.datname = {};", pg_quote_literal(&database));
        let marker = pg_scalar(&pg_bin, &host, port, &user, &password, "postgres", &marker_sql).map_err(|error| AppError { code: "PG_QUERY_FAILED", message: error, exit_code: 2 })?;
        let marker = marker.lines().find(|line| line.trim().starts_with("DataGetTool-restore:")).unwrap_or("").trim().to_string();
        json!({"oid": state.get("oid").and_then(Value::as_u64).map(|value| value.to_string()), "marker": marker})
    } else {
        Value::Null
    };
    let verified = identity_ok(&record, &current_identity);
    let mut checked = record.clone();
    checked["exists"] = Value::Bool(state.is_some());
    checked["state"] = state.as_ref().map(|value| Value::String(format!("正常（属主 {}，{}）", value.get("owner").and_then(Value::as_str).unwrap_or(""), value.get("size").and_then(Value::as_str).unwrap_or("")))).unwrap_or(Value::Null);
    checked["connections"] = state.as_ref().and_then(|value| value.get("active_connections")).cloned().unwrap_or(Value::Null);
    checked["identity_ok"] = verified.map(Value::Bool).unwrap_or(Value::Null);
    if subcommand == "check" {
        return Ok(json!({"ok": true, "action": "restored_check", "record": checked}));
    }
    if state.is_none() {
        forget_restored(&engine, &server, &database).ok();
        return Ok(json!({"ok": true, "action": "restored_drop", "dropped": false, "existed": false, "database": database}));
    }
    if verified != Some(true) {
        return Err(AppError { code: "DB_IDENTITY_MISMATCH", message: format!("数据库 {database} 不是记录里当时还原的那一个，没有删除。"), exit_code: 2 });
    }
    let connections = state.as_ref().and_then(|value| value.get("active_connections")).and_then(Value::as_u64).unwrap_or(0);
    if connections > 0 && !args.iter().any(|arg| arg == "--force") {
        return Ok(json!({"ok": false, "code": "DB_IN_USE", "database": database, "connections": connections, "message": format!("数据库 {database} 正被 {connections} 个连接使用，未删除。确认断开请加 --force。")}));
    }
    if !args.iter().any(|arg| arg == "--yes") {
        return Err(AppError { code: "NEED_CONFIRM", message: "删除数据库需要 --yes。".into(), exit_code: 2 });
    }
    let force = args.iter().any(|arg| arg == "--force");
    // `DROP ... WITH (FORCE)` 只有 13 及以上才认；更早的服务器按 pg_drop_line 的写法，先断开这个库的连接再删
    let (server_major, _) = pg_server_version(&pg_bin, &host, port, &user, &password).map_err(|error| AppError { code: "PG_QUERY_FAILED", message: error.message, exit_code: 2 })?;
    if force && server_major < 13 {
        let terminate = format!("SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity WHERE datname = {} AND pid <> pg_catalog.pg_backend_pid();", pg_quote_literal(&database));
        pg_scalar(&pg_bin, &host, port, &user, &password, "postgres", &terminate).map_err(|error| AppError { code: "DROP_FAILED", message: error, exit_code: 6 })?;
    }
    let drop_sql = pg_drop_line(&database, server_major);
    pg_scalar(&pg_bin, &host, port, &user, &password, "postgres", &drop_sql).map_err(|error| AppError { code: "DROP_FAILED", message: error, exit_code: 6 })?;
    let journal_error = forget_restored(&engine, &server, &database).err();
    Ok(json!({"ok": true, "action": "restored_drop", "dropped": true, "existed": true, "database": database, "forced": force, "journal_error": journal_error}))
}

fn sql_restore_statement(disk: &str, database: &str, position: i64, moves: &[(String, String)], replace: bool) -> String {
    let mut options = vec![format!("FILE = {position}")];
    for (logical, target) in moves {
        options.push(format!("MOVE {} TO {}", tsql_literal(logical), tsql_literal(target)));
    }
    if replace {
        options.push("REPLACE".to_string());
    }
    options.push("STATS = 10".to_string());
    format!("RESTORE DATABASE [{}]\nFROM {disk}\nWITH\n     {};", database.replace(']', "]]"), options.join(",\n     "))
}

/// 备份头某一行对应的备份集序号（`RESTORE … FILE = n`）；实例没有返回 Position 时按行号推算。
fn header_position(row: &Value, index: usize) -> i64 {
    row_text(row, "Position").and_then(|value| value.parse::<i64>().ok()).unwrap_or((index + 1) as i64)
}

/// 解析 `--positions`（逗号分隔的备份集序号，从 1 开始，重复的只保留一个）。
/// 返回 `None` 表示未指定，即处理文件内全部备份集；空值、非数字、0 或负数都是输入错误。
fn parse_positions(raw: Option<&str>) -> Result<Option<Vec<i64>>, AppError> {
    let Some(raw) = raw else { return Ok(None); };
    let invalid = || AppError::input(format!("--positions 格式不正确：「{raw}」（应为逗号分隔的正整数备份集序号，如 1,3）"));
    let mut positions = Vec::new();
    for part in raw.split(',') {
        let position = part.trim().parse::<i64>().map_err(|_| invalid())?;
        if position < 1 {
            return Err(invalid());
        }
        if !positions.contains(&position) {
            positions.push(position);
        }
    }
    if positions.is_empty() {
        return Err(invalid());
    }
    Ok(Some(positions))
}

/// 从备份头行里挑出 `--positions` 选定的备份集（保持指定顺序）；未指定时原样返回，序号在文件里不存在则报输入错误。
fn select_header_rows(header_rows: &[Value], positions: &Option<Vec<i64>>) -> Result<Vec<Value>, AppError> {
    let Some(positions) = positions else { return Ok(header_rows.to_vec()); };
    let total = header_rows.len();
    let mut chosen = Vec::new();
    for position in positions {
        let Some(row) = header_rows.iter().enumerate().find(|(index, row)| header_position(row, *index) == *position).map(|(_, row)| row.clone()) else {
            return Err(AppError::input(format!("--positions 指定了备份文件里不存在的备份集序号 {position}：文件内共 {total} 个备份集（序号 1–{total}）。")));
        };
        chosen.push(row);
    }
    Ok(chosen)
}

/// 实例的默认数据目录、日志目录（SQL Server 服务端路径），取不到的位置是空串。
/// `SERVERPROPERTY('InstanceDefaultDataPath' / 'InstanceDefaultLogPath')` 在 SQL Server 2008 R2 及更早的实例上返回 NULL
///（不支持的属性名返回 NULL，2012 起才有）；这时回退到 master 数据库文件所在的目录——实例没有单独配置默认目录时，
/// 新建数据库的文件就落在这里。
fn instance_default_dirs(connection: &odbc_api::Connection<'_>, timeout: u32) -> Result<(String, String), AppError> {
    let rows = odbc_query(
        connection,
        "SELECT CONVERT(varchar(260), SERVERPROPERTY('InstanceDefaultDataPath')) AS DataPath, CONVERT(varchar(260), SERVERPROPERTY('InstanceDefaultLogPath')) AS LogPath",
        timeout,
    )
    .map_err(|error| AppError { code: "SQL_ERROR", message: format!("读取实例默认目录失败：{error}"), exit_code: 6 })?;
    let from_properties = dirs_from_properties(rows.first());
    if !from_properties.0.trim().is_empty() && !from_properties.1.trim().is_empty() {
        return Ok(from_properties);
    }
    let rows = odbc_query(
        connection,
        "SELECT CONVERT(varchar(10), type) AS FileType, physical_name AS PhysicalName FROM master.sys.database_files ORDER BY file_id",
        timeout,
    )
    .map_err(|error| AppError { code: "SQL_ERROR", message: format!("读取 master 数据库文件位置失败：{error}"), exit_code: 6 })?;
    Ok(merge_default_dirs(from_properties, dirs_from_master_files(&rows)))
}

/// `SERVERPROPERTY` 那一行给出的默认数据目录、日志目录；没有这一行或值为 NULL 时对应位置是空串。
fn dirs_from_properties(row: Option<&Value>) -> (String, String) {
    (
        row.and_then(|row| row_text(row, "DataPath")).unwrap_or_default(),
        row.and_then(|row| row_text(row, "LogPath")).unwrap_or_default(),
    )
}

/// `master.sys.database_files` 的行（`FileType`：0 = 数据文件，1 = 日志文件）→ master 数据文件、日志文件所在的目录。
fn dirs_from_master_files(rows: &[Value]) -> (String, String) {
    let directory_of = |file_type: &str| {
        rows.iter()
            .find(|row| row_text(row, "FileType").as_deref().map(|value| value.trim()) == Some(file_type))
            .and_then(|row| row_text(row, "PhysicalName"))
            .map(|path| parent_directory(&path))
            .unwrap_or_default()
    };
    (directory_of("0"), directory_of("1"))
}

/// 默认数据目录、日志目录里缺的那一个，用 master 所在目录补上。
fn merge_default_dirs(from_properties: (String, String), from_master: (String, String)) -> (String, String) {
    (
        if from_properties.0.trim().is_empty() { from_master.0 } else { from_properties.0 },
        if from_properties.1.trim().is_empty() { from_master.1 } else { from_properties.1 },
    )
}

/// 文件所在目录：去掉文件名；盘符根下保留 `C:\`，路径里没有目录分隔符时返回空串。
fn parent_directory(path: &str) -> String {
    let trimmed = path.trim().trim_end_matches(['\\', '/']);
    let Some(index) = trimmed.rfind(['\\', '/']) else { return String::new(); };
    if index == 0 {
        return trimmed[..1].to_string();
    }
    if index == 2 && trimmed.as_bytes().get(1) == Some(&b':') {
        return format!("{}\\", &trimmed[..2]);
    }
    trimmed[..index].to_string()
}

fn query_database_identity(connection: &odbc_api::Connection<'_>, db: &str, timeout: u32) -> Result<Option<Value>, String> {
    let rows = odbc_query(
        connection,
        &format!(
            "SELECT CONVERT(varchar(20), database_id) AS id, CONVERT(varchar(23), create_date, 121) AS created, LOWER(CONVERT(varchar(36), service_broker_guid)) AS broker_guid, state_desc AS state FROM sys.databases WHERE name = {}",
            tsql_literal(db)
        ),
        timeout,
    )?;
    let Some(row) = rows.first() else { return Ok(None); };
    let Some(id) = row_text(row, "id").and_then(|value| value.trim().parse::<i64>().ok()) else { return Ok(None); };
    Ok(Some(json!({
        "id": id,
        "created": row_text(row, "created").unwrap_or_default().trim().to_string(),
        "broker_guid": row_text(row, "broker_guid").unwrap_or_default().trim().to_ascii_lowercase(),
        "state": row.get("state").cloned().unwrap_or(Value::Null)
    })))
}

fn database_state(connection: &odbc_api::Connection<'_>, db: &str, timeout: u32) -> Result<Option<String>, String> {
    let rows = odbc_query(connection, &format!("SELECT state_desc FROM sys.databases WHERE name = {}", tsql_literal(db)), timeout)?;
    Ok(rows.first().and_then(|row| row_text(row, "state_desc")))
}

fn same_database_identity(planned: &Value, current: &Value) -> bool {
    if !planned.is_object() || !current.is_object() {
        return false;
    }
    ["id", "created", "broker_guid"].iter().all(|key| planned.get(*key) == current.get(*key))
}

fn target_changed_error(planned: &Value, current: &Value, db: &str, address: &str) -> AppError {
    let _ = current;
    let what = if planned.is_object() { "在出方案之后被删除重建过" } else { "是在出方案之后才出现的" };
    AppError {
        code: "TARGET_CHANGED",
        message: format!(
            "实例 {address} 上名为 {db} 的数据库{what}：它不是方案里确认要覆盖的那个库，已中止，没有改动任何数据库。\n确认要覆盖现在这个库，请重新执行一次（重新出方案、重新确认）。"
        ),
        exit_code: 2,
    }
}

fn database_file_keys(connection: &odbc_api::Connection<'_>, db: &str, timeout: u32) -> Result<HashSet<String>, String> {
    let rows = odbc_query(connection, &format!("SELECT physical_name FROM sys.master_files WHERE database_id = DB_ID({})", tsql_literal(db)), timeout)?;
    Ok(rows.iter().filter_map(|row| row_text(row, "physical_name")).map(|path| norm_server_path(&path)).collect())
}

fn can_create_database(connection: &odbc_api::Connection<'_>, timeout: u32) -> Result<bool, String> {
    let rows = odbc_query(
        connection,
        "SELECT IS_SRVROLEMEMBER('sysadmin') AS sysadmin, IS_SRVROLEMEMBER('dbcreator') AS dbcreator, HAS_PERMS_BY_NAME(NULL, NULL, 'CREATE ANY DATABASE') AS can_create",
        timeout,
    )?;
    let Some(row) = rows.first() else { return Ok(false); };
    let truthy = |name: &str| -> bool {
        match row.get(name) {
            Some(Value::String(text)) => text.trim().parse::<i64>().map(|value| value != 0).unwrap_or(false),
            Some(Value::Number(number)) => number.as_i64().map(|value| value != 0).unwrap_or(false),
            Some(Value::Bool(flag)) => *flag,
            _ => false,
        }
    };
    Ok(truthy("sysadmin") || truthy("dbcreator") || truthy("can_create"))
}

fn staging_name(db: &str, random_hex: &str) -> String {
    let prefix: String = db.chars().take(100).collect();
    format!("{prefix}__restoring_{random_hex}")
}

fn random_hex6() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|duration| duration.as_nanos() as u64).unwrap_or(0);
    let count = COUNTER.fetch_add(1, Ordering::Relaxed);
    let mut x = nanos ^ ((std::process::id() as u64) << 32) ^ count.wrapping_mul(0x9e3779b97f4a7c15);
    x = x.wrapping_add(0x9e3779b97f4a7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d049bb133111eb);
    x ^= x >> 31;
    format!("{:06x}", x & 0xff_ffff)
}

fn staging_name_for(connection: &odbc_api::Connection<'_>, db: &str, timeout: u32) -> AppResult<String> {
    for _ in 0..50 {
        let candidate = staging_name(db, &random_hex6());
        match database_state(connection, &candidate, timeout) {
            Ok(None) => return Ok(candidate),
            Ok(Some(_)) => continue,
            Err(error) => return Err(AppError { code: "SQL_ERROR", message: format!("检查临时数据库名是否可用失败：{error}"), exit_code: 6 }),
        }
    }
    Err(AppError::internal("找不到可用的临时数据库名，已中止，没有改动任何数据库。"))
}

/// 服务端磁盘上是否存在 path。xp_fileexist 的三列不能按列名取：中文版 SQL Server 经 ODBC 返回的前两个列名
/// 相同（都被截成"文件?"），按名字建表时"是否存在"会被"是否目录"覆盖，于是任何文件都像不存在。
/// 所以先把结果灌进表变量，再按自己起的列名取第一列。
fn server_file_exists(connection: &odbc_api::Connection<'_>, path: &str, timeout: u32) -> Result<bool, String> {
    let sql = format!(
        "DECLARE @dgt_fileexist TABLE (file_exists int, is_directory int, parent_exists int); INSERT INTO @dgt_fileexist EXEC master.dbo.xp_fileexist {}; SELECT file_exists FROM @dgt_fileexist;",
        tsql_literal(path)
    );
    let rows = odbc_query(connection, &sql, timeout)?;
    Ok(rows.first().map(|row| row_bool(row, "file_exists")).unwrap_or(false))
}

fn existing_server_files(connection: &odbc_api::Connection<'_>, targets: &[String], timeout: u32) -> (HashSet<String>, String) {
    let mut found = HashSet::new();
    if targets.is_empty() {
        return (found, String::new());
    }
    let probe = match odbc_query(connection, "SELECT TOP (1) physical_name FROM sys.master_files WHERE database_id = 1 AND type = 0", timeout) {
        Ok(rows) => rows.into_iter().next(),
        Err(error) => return (found, format!("xp_fileexist 执行失败：{error}")),
    };
    if let Some(probe) = probe {
        let Some(path) = row_text(&probe, "physical_name") else {
            return (found, "当前登录探测不到服务端磁盘（xp_fileexist 对已知存在的文件也返回不存在，常见于非 sysadmin 的 SQL 账号）".to_string());
        };
        match server_file_exists(connection, &path, timeout) {
            Ok(true) => {}
            Ok(false) => {
                return (found, "当前登录探测不到服务端磁盘（xp_fileexist 对已知存在的文件也返回不存在，常见于非 sysadmin 的 SQL 账号）".to_string());
            }
            Err(error) => return (found, format!("xp_fileexist 执行失败：{error}")),
        }
    }
    let mut error = String::new();
    for target in targets {
        match server_file_exists(connection, target, timeout) {
            Ok(true) => {
                found.insert(norm_server_path(target));
            }
            Ok(false) => {}
            Err(exc) => {
                if error.is_empty() {
                    error = format!("xp_fileexist 执行失败：{exc}");
                }
            }
        }
    }
    (found, error)
}

fn restore_file_conflicts(connection: &odbc_api::Connection<'_>, targets: &[String], db: &str, timeout: u32) -> Result<(Vec<Value>, String), String> {
    let original: HashMap<String, String> = targets.iter().map(|target| (norm_server_path(target), target.clone())).collect();
    let sql = format!(
        "SELECT DB_NAME(database_id) AS owner, physical_name, CASE WHEN database_id = DB_ID({}) THEN 1 ELSE 0 END AS same_db FROM sys.master_files",
        tsql_literal(db)
    );
    let rows = odbc_query(connection, &sql, timeout)?;
    let mut conflicts: Vec<Value> = Vec::new();
    let mut unregistered: HashSet<String> = original.keys().cloned().collect();
    for row in &rows {
        let Some(physical) = row_text(row, "physical_name") else { continue; };
        let key = norm_server_path(&physical);
        let Some(original_target) = original.get(&key) else { continue; };
        unregistered.remove(&key);
        if !row_bool(row, "same_db") {
            conflicts.push(json!({"target": original_target, "database": row_text(row, "owner").unwrap_or_default()}));
        }
    }
    let remaining: Vec<String> = unregistered.iter().filter_map(|key| original.get(key).cloned()).collect();
    let (found, error) = existing_server_files(connection, &remaining, timeout);
    let mut found_sorted: Vec<String> = found.into_iter().collect();
    found_sorted.sort();
    for key in found_sorted {
        if let Some(target) = original.get(&key) {
            conflicts.push(json!({"target": target, "database": ""}));
        }
    }
    Ok((conflicts, error))
}

fn refuse_file_conflicts(conflicts: &[Value], address: &str) -> AppResult<()> {
    if conflicts.is_empty() {
        return Ok(());
    }
    let lines = conflicts.iter().map(|item| {
        let target = item.get("target").and_then(Value::as_str).unwrap_or("");
        let database = item.get("database").and_then(Value::as_str).unwrap_or("");
        if database.is_empty() {
            format!("  {target}（磁盘上已存在，不属于任何数据库）")
        } else {
            format!("  {target} → 数据库 {database}")
        }
    }).collect::<Vec<_>>().join("\n");
    Err(AppError {
        code: "RESTORE_FILE_CONFLICT",
        message: format!(
            "还原目标文件在实例 {address} 上已经存在、又不属于要还原的库，已中止（继续执行会把它们直接覆盖掉）：\n{lines}\n请更换目标库名，或用 --data-dir / --log-dir 指定其它目录；确认那些文件没用也可以先手动删除。"
        ),
        exit_code: 2,
    })
}

fn bracket_ident(name: &str) -> String {
    format!("[{}]", name.replace(']', "]]"))
}

struct SqlcmdLogin<'a> {
    server: &'a str,
    auth: &'a str,
    user: &'a str,
    password: &'a str,
    timeout: u32,
}

fn sqlcmd_exec(login: &SqlcmdLogin<'_>, statement: &str) -> Result<(), String> {
    let (code, out, err) = run_sqlcmd(login.server, login.auth, login.user, login.password, statement, login.timeout)?;
    if code == 0 {
        Ok(())
    } else {
        let detail = if err.trim().is_empty() { out.trim() } else { err.trim() };
        Err(if detail.is_empty() { format!("sqlcmd 退出码 {code}") } else { format!("sqlcmd 退出码 {code}：{detail}") })
    }
}

fn staging_failed_note(connection: &odbc_api::Connection<'_>, db: &str, staged: &str, login: &SqlcmdLogin<'_>) -> String {
    let mut note = format!("这次是先把备份还原成临时库 {staged}，所以旧库 {db} 没有被改动");
    match database_state(connection, db, login.timeout) {
        Ok(Some(state)) => note.push_str(&format!("（仍在实例上，状态 {state}）。\n")),
        Ok(None) => note.push_str("。\n"),
        Err(_) => note.push_str("（连接已不可用，未能复查它的状态）。\n"),
    }
    let first_line = |error: &str| -> String { error.lines().next().unwrap_or("").chars().take(200).collect() };
    match database_state(connection, staged, login.timeout) {
        Ok(Some(_)) => {
            let drop_sql = format!("DROP DATABASE {}", bracket_ident(staged));
            let cleanup = match sqlcmd_exec(login, &drop_sql) {
                Ok(()) => Ok(()),
                Err(_) => sqlcmd_exec(login, &format!("ALTER DATABASE {} SET SINGLE_USER WITH ROLLBACK IMMEDIATE", bracket_ident(staged))).and_then(|()| sqlcmd_exec(login, &drop_sql)),
            };
            match cleanup {
                Ok(()) => note.push_str(&format!("还原到一半的临时库 {staged} 已删除。\n")),
                Err(error) => note.push_str(&format!("还原到一半的临时库 {staged} 未能自动删除（{}）：它只是这次还原的半成品，确认后可以手动删除。\n", first_line(&error))),
            }
        }
        Ok(None) => {}
        Err(error) => note.push_str(&format!("还原到一半的临时库 {staged} 未能自动删除（{}）：它只是这次还原的半成品，确认后可以手动删除。\n", first_line(&error))),
    }
    note
}

fn swap_staged_database(
    connection: &odbc_api::Connection<'_>,
    db: &str,
    staged: &str,
    planned: &Value,
    address: &str,
    login: &SqlcmdLogin<'_>,
) -> AppResult<()> {
    let finish = format!(
        "通常是还有程序连着旧库：关闭那些连接后，在 SSMS 里执行下面两行即可完成，不必重新还原：\nDROP DATABASE {};\nALTER DATABASE {} MODIFY NAME = {};\n",
        bracket_ident(db),
        bracket_ident(staged),
        bracket_ident(db)
    );
    let finish_tail = format!(
        "DROP DATABASE {};\nALTER DATABASE {} MODIFY NAME = {};",
        bracket_ident(db),
        bracket_ident(staged),
        bracket_ident(db)
    );
    let current = match query_database_identity(connection, db, login.timeout) {
        Ok(identity) => identity.unwrap_or(Value::Null),
        Err(error) => {
            return Err(AppError {
                code: "SQL_RESTORE_FAILED",
                message: format!(
                    "备份已完整还原并通过核对（临时库 {staged}），但删除旧库 {db} 之前没能确认同名库现在是不是方案里的那一个（连接失败）：旧库和新库都没有被改动，没有数据丢失。\n到 SSMS 里确认实例 {address} 上的 {db} 可以覆盖后，执行下面两行即可完成，不必重新还原：\n{finish_tail}\n原始错误：{error}"
                ),
                exit_code: 6,
            });
        }
    };
    // 旧库已经不在：没有任何东西会被覆盖，直接把临时库改成目标名（与 Python `_swap_staged_database` 一致）。
    if !current.is_null() && !same_database_identity(planned, &current) {
        return Err(AppError {
            code: "TARGET_CHANGED",
            message: format!(
                "备份已完整还原并通过核对（临时库 {staged}），但实例 {address} 上名为 {db} 的数据库在还原期间被删除重建过：它不是方案里确认要覆盖的那个库，没有动它；新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n确认要覆盖现在这个库，可在 SSMS 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n{finish_tail}"
            ),
            exit_code: 2,
        });
    }
    if !current.is_null() {
        let drop_sql = format!("DROP DATABASE {}", bracket_ident(db));
        if let Err(error) = sqlcmd_exec(login, &drop_sql) {
            match query_database_identity(connection, db, login.timeout) {
                Err(query_error) => {
                    return Err(AppError {
                        code: "SQL_RESTORE_FAILED",
                        message: format!(
                            "备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {db} 时连接中断，旧库是否已被删除无法确认：新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n到 SSMS 里确认实例上的情况：旧库还在，关闭占用它的连接后执行下面两行；旧库已经不在，只执行第二行。都不必重新还原：\n{finish_tail}\n原始错误：{error}\n查询错误：{query_error}"
                        ),
                        exit_code: 6,
                    });
                }
                Ok(Some(after)) => {
                    if same_database_identity(planned, &after) {
                        return Err(AppError {
                            code: "SQL_RESTORE_FAILED",
                            message: format!(
                                "备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {db} 失败：旧库原样保留，没有数据丢失。\n{finish}原始错误：{error}"
                            ),
                            exit_code: 6,
                        });
                    }
                    return Err(AppError {
                        code: "SQL_RESTORE_FAILED",
                        message: format!(
                            "备份已完整还原并通过核对（临时库 {staged}），删除同名库 {db} 的命令报错，而实例 {address} 上现在名为 {db} 的数据库已经不是方案里的那一个（被删除重建过），没有动它：新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n确认要覆盖现在这个库，可在 SSMS 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n{finish_tail}\n原始错误：{error}"
                        ),
                        exit_code: 6,
                    });
                }
                Ok(None) => {}
            }
        }
    }
    if let Err(error) = sqlcmd_exec(login, &format!("ALTER DATABASE {} MODIFY NAME = {}", bracket_ident(staged), bracket_ident(db))) {
        return Err(AppError {
            code: "SQL_RESTORE_FAILED",
            message: format!(
                "备份已完整还原并通过核对，旧库 {db} 已删除，但把临时库 {staged} 改名为 {db} 失败：还原结果没有丢，目前完整的库是 {staged}。\n在 SSMS 里执行 ALTER DATABASE {} MODIFY NAME = {}; 即可。\n原始错误：{error}",
                bracket_ident(staged),
                bracket_ident(db)
            ),
            exit_code: 6,
        });
    }
    Ok(())
}

fn command_sqlserver_restore(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("restore 需要 --path"))?;
    let path = require_file(&value, "BAK 文件")?;
    // 只还原选定的备份集（如多年度备份里勾选的几个年度）；先校验格式，非法值在探测实例和连接之前就报出。
    let positions = parse_positions(arg_value(args, "--positions").as_deref())?;
    let signature = read_signature(&path);
    let format = signature.get("format").and_then(Value::as_str).unwrap_or(FORMAT_UNKNOWN).to_string();
    let (version, code) = sql_version(&path);
    let min = if format == FORMAT_MSSQLBAK { Some((16u8, 0u8)) } else { min_server(code) };
    let instances = list_local_sql_instances();
    let server = arg_value(args, "--server").unwrap_or_else(|| pick_sql_server(&instances, min));
    let auth = arg_value(args, "--auth").unwrap_or_else(|| "windows".into());
    let user = arg_value(args, "--user").unwrap_or_default();
    let password = env::var(arg_value(args, "--password-env").unwrap_or_default()).unwrap_or_else(|_| arg_value(args, "--password").unwrap_or_default());
    let timeout = arg_value(args, "--timeout").and_then(|value| value.parse::<u32>().ok()).unwrap_or(10);
    let replace = args.iter().any(|arg| arg == "--replace");
    let yes = args.iter().any(|arg| arg == "--yes");
    let driver = pick_odbc_driver(&arg_value(args, "--driver").unwrap_or_default()).ok_or_else(|| AppError { code: "NO_ODBC_DRIVER", message: "未找到可用的 SQL Server ODBC 驱动，请安装「ODBC Driver 17/18 for SQL Server」。".into(), exit_code: 7 })?;
    let connection_string = sql_connection_string(&driver, &server, &auth, &user, &password);
    let environment = Environment::new().map_err(|error| AppError::internal(format!("初始化 ODBC 失败：{error}")))?;
    let connection = environment.connect_with_connection_string(&connection_string, ConnectionOptions { login_timeout_sec: Some(timeout.max(1)), ..Default::default() }).map_err(|error| AppError { code: "SQL_CONNECT_FAILED", message: format!("无法连接 {server}：{error}"), exit_code: 6 })?;
    let disk = format!("DISK = {}", tsql_literal(&path.to_string_lossy()));
    let header_rows = odbc_query(&connection, &format!("RESTORE HEADERONLY FROM {disk}"), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("RESTORE HEADERONLY 失败：{error}"), exit_code: 6 })?;
    if header_rows.is_empty() {
        return Err(AppError { code: "NO_BACKUPSET", message: "备份文件中没有可识别的备份集。".into(), exit_code: 6 });
    }
    let backup_count_in_file = header_rows.len();
    let header_rows = select_header_rows(&header_rows, &positions)?;
    let multiple = header_rows.len() > 1;
    let explicit_db = arg_value(args, "--db-name").filter(|value| !value.trim().is_empty());
    if multiple && explicit_db.is_some() {
        return Err(AppError::input("备份文件包含多个备份集（多年度），不能指定单一目标库名；请留空按各备份集中的数据库名还原。"));
    }
    let mut data_dir = arg_value(args, "--data-dir").unwrap_or_default();
    let mut log_dir = arg_value(args, "--log-dir").unwrap_or_default();
    if data_dir.is_empty() {
        // 没给 --data-dir：取实例默认目录（旧实例没有 InstanceDefaultDataPath 时回退到 master 所在目录）
        let defaults = instance_default_dirs(&connection, timeout)?;
        data_dir = defaults.0;
        if log_dir.is_empty() {
            log_dir = defaults.1;
        }
    }
    if data_dir.trim().is_empty() {
        return Err(AppError::input("无法确定实例默认数据目录，请指定 --data-dir（SQL Server 服务端路径）。"));
    }
    if log_dir.trim().is_empty() {
        log_dir = data_dir.clone();
    }
    let mut sets: Vec<Value> = Vec::new();
    let mut seen_names = std::collections::HashSet::new();
    for (index, header) in header_rows.iter().enumerate() {
        let position = header_position(header, index);
        let source_db = row_text(header, "DatabaseName").unwrap_or_else(|| format!("RestoredDB_{position}"));
        let backup_type_text = row_text(header, "BackupTypeDescription").unwrap_or_else(|| row_text(header, "BackupType").unwrap_or_default());
        let backup_type = row_text(header, "BackupType").unwrap_or_default();
        if backup_type != "1" && !backup_type_text.eq_ignore_ascii_case("Database") {
            return Err(AppError { code: "NOT_FULL_BACKUP", message: format!("数据库 {source_db}（Position {position}）的备份类型是「{backup_type_text}」：工具只直接还原完整备份。"), exit_code: 2 });
        }
        if row_bool(header, "IsDamaged") {
            return Err(AppError { code: "DAMAGED_BACKUP", message: format!("数据库 {source_db}（Position {position}）的备份头带有 IsDamaged 标志，拒绝直接还原。"), exit_code: 2 });
        }
        if header.get("KeyAlgorithm").and_then(Value::as_str).map(|value| !value.is_empty()).unwrap_or(false) || header.get("EncryptorType").and_then(Value::as_str).map(|value| !value.is_empty()).unwrap_or(false) {
            return Err(AppError { code: "ENCRYPTED_BACKUP", message: format!("数据库 {source_db}（Position {position}）是加密备份，需要先还原证书，工具不处理证书。"), exit_code: 2 });
        }
        // FamilyCount 读不到就不还原：默认当成 1 会把条带备份当成单文件备份放过去
        let family_count = match header.get("FamilyCount") {
            Some(Value::Number(number)) => number.as_u64().map(|number| number as usize),
            Some(Value::String(text)) => text.trim().parse::<usize>().ok(),
            _ => None,
        }.ok_or_else(|| AppError { code: "SQL_ERROR", message: format!("读取数据库 {source_db}（Position {position}）备份头的 FamilyCount 失败，无法确认是不是条带备份，已中止。"), exit_code: 6 })?;
        if family_count > 1 {
            return Err(AppError { code: "STRIPED_BACKUP", message: format!("该媒体集由 {family_count} 个 .bak 文件组成（条带备份）：需要同一媒体集的全部文件，工具只直接还原单文件备份。"), exit_code: 2 });
        }
        let db = explicit_db.clone().unwrap_or(source_db.clone());
        if db.chars().count() > 128 || db.contains(']') {
            return Err(AppError::input(format!("目标数据库名不合法：{db}")));
        }
        if !seen_names.insert(db.to_lowercase()) {
            return Err(AppError::input(format!("备份文件包含重复的目标库名：{db}")));
        }
        let files = odbc_query(&connection, &format!("RESTORE FILELISTONLY FROM {disk} WITH FILE = {position}"), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("RESTORE FILELISTONLY（{db}，Position {position}）失败：{error}"), exit_code: 6 })?;
        if files.is_empty() {
            return Err(AppError::input(format!("备份集 Position {position}（{db}）没有返回文件列表，无法确定落点。")));
        }
        let existing_rows = odbc_query(&connection, &format!("SELECT name, state_desc FROM sys.databases WHERE name = {}", tsql_literal(&db)), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("查询目标库 {db} 失败：{error}"), exit_code: 6 })?;
        let exists = !existing_rows.is_empty();
        let mut moves = restore_moves(&files, &db, &data_dir, &log_dir);
        if moves.is_empty() {
            return Err(AppError::input(format!("数据库 {db} 无法从备份文件生成 MOVE 目标。")));
        }
        let targets: Vec<String> = moves.iter().filter_map(|item| item.get("target").and_then(Value::as_str).map(str::to_string)).collect();
        let mut warnings: Vec<String> = Vec::new();
        if exists && !replace {
            warnings.push(format!("目标库 {db} 已存在；如确认覆盖请加 --replace。"));
        }
        let target: Value = if exists {
            match query_database_identity(&connection, &db, timeout) {
                Ok(identity) => identity.unwrap_or(Value::Null),
                Err(error) => return Err(AppError { code: "SQL_ERROR", message: format!("查询目标库 {db} 的身份失败：{error}"), exit_code: 6 }),
            }
        } else {
            Value::Null
        };
        let owned: HashSet<String> = if exists {
            match database_file_keys(&connection, &db, timeout) {
                Ok(keys) => keys,
                Err(error) => {
                    if replace {
                        return Err(AppError { code: "SQL_ERROR", message: format!("查询目标库 {db} 的文件失败：{error}"), exit_code: 6 });
                    }
                    warnings.push(format!("没能查询目标库 {db} 现有的文件：{error}"));
                    HashSet::new()
                }
            }
        } else {
            HashSet::new()
        };
        let in_place = exists && replace && covers(&owned, &targets);
        let replace_mode_value = if in_place {
            Value::String("in-place".into())
        } else if exists && replace {
            Value::String("staged".into())
        } else {
            Value::Null
        };
        if exists && replace && !in_place {
            let before: HashMap<String, String> = moves.iter().filter_map(|item| {
                let logical = item.get("logical").and_then(Value::as_str)?;
                let target = item.get("target").and_then(Value::as_str)?;
                Some((logical.to_string(), target.to_string()))
            }).collect();
            moves = move_aside(&moves, &db, &owned);
            for item in &moves {
                let logical = item.get("logical").and_then(Value::as_str).unwrap_or("");
                let target = item.get("target").and_then(Value::as_str).unwrap_or("");
                if let Some(old) = before.get(logical) {
                    if old != target {
                        warnings.push(format!("落点 {old} 是同名库现有的文件：新库会写到同目录的 {target}，旧文件随后随同名库一起删除。"));
                    }
                }
            }
        }
        let final_targets: Vec<String> = moves.iter().filter_map(|item| item.get("target").and_then(Value::as_str).map(str::to_string)).collect();
        let (conflicts, files_check_error) = restore_file_conflicts(&connection, &final_targets, &db, timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("检查还原目标文件冲突失败：{error}"), exit_code: 6 })?;
        refuse_file_conflicts(&conflicts, &server)?;
        if !files_check_error.is_empty() && !in_place {
            warnings.push(format!("没能检查目标目录里是否已有不属于任何数据库的文件（{files_check_error}）：执行时语句不带 REPLACE，落到这种文件上 SQL Server 会拒绝还原（Msg 3142）而不是覆盖；届时换目录，或先手动清理。"));
        }
        let statement = sql_restore_statement(&disk, &db, position, &move_pairs(&moves), in_place);
        sets.push(json!({
            "position": position,
            "database": db,
            "source_database": source_db,
            "backup_type": backup_type_text,
            "backup_start": row_text(header, "BackupStartDate"),
            "exists": exists,
            "existing": existing_rows,
            "replace": replace && exists,
            "target": target,
            "replace_mode": replace_mode_value,
            "has_checksums": row_bool(header, "HasBackupChecksums"),
            "files_check_error": files_check_error,
            "files": moves,
            "statement": statement,
            "warnings": warnings
        }));
    }
    let any_exists = sets.iter().any(|set| set.get("exists").and_then(Value::as_bool).unwrap_or(false));
    let first = sets[0].clone();
    let combined_statement = sets.iter().filter_map(|set| set.get("statement").and_then(Value::as_str)).collect::<Vec<_>>().join("\nGO\n\n");
    let warnings: Vec<String> = sets
        .iter()
        .filter_map(|set| set.get("warnings").and_then(Value::as_array))
        .flatten()
        .filter_map(|item| item.as_str().map(str::to_string))
        .collect();
    let plan = json!({
        "ok": true,
        "action": "restore_plan",
        "executed": false,
        "path": path.to_string_lossy(),
        "server": server,
        "database": first["database"],
        "source_database": first["source_database"],
        "backup_type": first["backup_type"],
        "backup_start": first["backup_start"],
        "backup_count": sets.len(),
        "backup_count_in_file": backup_count_in_file,
        "positions": positions,
        "databases": sets,
        "version": version,
        "version_code": code,
        "data_dir": data_dir,
        "log_dir": log_dir,
        "exists": any_exists,
        "existing": first["existing"],
        "replace": replace && any_exists,
        "target": first["target"],
        "replace_mode": first["replace_mode"],
        "files_check_error": first["files_check_error"],
        "files": first["files"],
        "statement": combined_statement,
        "warnings": warnings
    });
    if !yes {
        return Ok(plan);
    }
    if any_exists && !replace {
        let names: Vec<String> = sets.iter().filter(|set| set.get("exists").and_then(Value::as_bool).unwrap_or(false)).filter_map(|set| set.get("database").and_then(Value::as_str).map(str::to_string)).collect();
        return Err(AppError { code: "DB_EXISTS", message: format!("目标库 {} 已存在；如确认覆盖请加 --replace。", names.join("、")), exit_code: 2 });
    }
    let login = SqlcmdLogin { server: &server, auth: &auth, user: &user, password: &password, timeout };
    // 原地覆盖直接改写在线旧库的文件：备份要是还原到中途才坏掉，旧库会停在 RESTORING，原数据救不回来。
    // 所以先把每个要原地覆盖的备份集完整读一遍（VERIFYONLY），任何一个通不过就不碰任何数据库。
    for set in sets.iter().filter(|set| set.get("replace_mode").and_then(Value::as_str) == Some("in-place")) {
        let position = set.get("position").and_then(Value::as_i64).unwrap_or(1);
        let checksums = if set.get("has_checksums").and_then(Value::as_bool).unwrap_or(false) { ", CHECKSUM" } else { "" };
        let verify = format!("RESTORE VERIFYONLY FROM {disk} WITH FILE = {position}{checksums};");
        let (code, out, err) = run_sqlcmd(&server, &auth, &user, &password, &verify, timeout).map_err(|error| AppError { code: "SQL_RESTORE_FAILED", message: error, exit_code: 6 })?;
        if code != 0 {
            return Err(AppError {
                code: "BACKUP_VERIFY_FAILED",
                message: format!("第 {position} 个备份集没有通过 RESTORE VERIFYONLY 校验，没有改动任何数据库（sqlcmd 退出码 {code}）：{}", if err.trim().is_empty() { out } else { err }),
                exit_code: 6,
            });
        }
    }
    let mut outcomes = Vec::new();
    for set in &sets {
        let db = set.get("database").and_then(Value::as_str).unwrap_or_default().to_string();
        let replace_mode_value = set.get("replace_mode").and_then(Value::as_str).unwrap_or("").to_string();
        let mut staged_handle: Option<String> = None;
        let mut dropped = false;
        let replaced: bool;
        if replace_mode_value == "staged" {
            let planned_target = set.get("target").cloned().unwrap_or(Value::Null);
            let current = match query_database_identity(&connection, &db, timeout) {
                Ok(identity) => identity.unwrap_or(Value::Null),
                Err(error) => return Err(AppError { code: "SQL_ERROR", message: format!("查询数据库 {db} 的身份失败：{error}"), exit_code: 6 }),
            };
            if current.is_null() || !same_database_identity(&planned_target, &current) {
                return Err(target_changed_error(&planned_target, &current, &db, &server));
            }
            let allowed = can_create_database(&connection, timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("检查建库权限失败：{error}"), exit_code: 6 })?;
            if !allowed {
                return Err(AppError {
                    code: "PERMISSION_DENIED",
                    message: format!(
                        "还原的目标文件不是旧库现有的文件（换了目录，或文件布局不同），要先把备份还原成一个临时库、再删除旧库 {db} 并给新库改名；而当前登录没有创建数据库的权限。已中止，没有改动任何数据库。\n请改用有 dbcreator / sysadmin 权限的账号，或不指定目录、按旧库原来的文件位置覆盖。"
                    ),
                    exit_code: 6,
                });
            }
            let staged = staging_name_for(&connection, &db, timeout)?;
            let plan_moves: Vec<Value> = set.get("files").and_then(Value::as_array).cloned().unwrap_or_default();
            let owned_now = database_file_keys(&connection, &db, timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("查询目标库 {db} 的文件失败：{error}"), exit_code: 6 })?;
            let staged_moves = move_aside(&plan_moves, &db, &owned_now);
            let position = set.get("position").and_then(Value::as_i64).unwrap_or(1);
            let staged_statement = sql_restore_statement(&disk, &staged, position, &move_pairs(&staged_moves), false);
            match run_sqlcmd(&server, &auth, &user, &password, &staged_statement, timeout) {
                Ok((0, _, _)) => {}
                Ok((code, out, err)) => {
                    let note = staging_failed_note(&connection, &db, &staged, &login);
                    let detail = if err.trim().is_empty() { out.trim().to_string() } else { err.trim().to_string() };
                    return Err(AppError { code: "SQL_RESTORE_FAILED", message: format!("还原失败（sqlcmd 退出码 {code}）：{detail}\n{note}"), exit_code: 6 });
                }
                Err(error) => {
                    let note = staging_failed_note(&connection, &db, &staged, &login);
                    return Err(AppError { code: "SQL_RESTORE_FAILED", message: format!("还原失败：{error}\n{note}"), exit_code: 6 });
                }
            }
            match database_state(&connection, &staged, timeout) {
                Ok(Some(state)) if state == "ONLINE" => {}
                other => {
                    let state_text = match other {
                        Ok(Some(state)) => state,
                        Ok(None) => "不存在".to_string(),
                        Err(error) => format!("查询失败：{error}"),
                    };
                    return Err(AppError {
                        code: "SQL_RESTORE_INCOMPLETE",
                        message: format!("临时库 {staged} 的 RESTORE 已执行但未 ONLINE（当前：{state_text}）；旧库 {db} 没有被改动。请到 SSMS 检查临时库，确认不要了就删除。"),
                        exit_code: 6,
                    });
                }
            }
            swap_staged_database(&connection, &db, &staged, &planned_target, &server, &login)?;
            dropped = true;
            replaced = true;
            staged_handle = Some(staged);
        } else {
            if replace_mode_value == "in-place" {
                // 原地覆盖直接改写现有库的文件：执行前复核它还是方案里那一个（出了方案之后被删掉重建过的，不覆盖），
                // 和 staged 分支一样。全新还原（replace_mode 为空）不涉及现有库，不用查。
                let planned_target = set.get("target").cloned().unwrap_or(Value::Null);
                let current = match query_database_identity(&connection, &db, timeout) {
                    Ok(identity) => identity.unwrap_or(Value::Null),
                    Err(error) => return Err(AppError { code: "SQL_ERROR", message: format!("查询数据库 {db} 的身份失败：{error}"), exit_code: 6 }),
                };
                if current.is_null() || !same_database_identity(&planned_target, &current) {
                    return Err(target_changed_error(&planned_target, &current, &db, &server));
                }
            }
            let statement = set.get("statement").and_then(Value::as_str).unwrap_or_default();
            let (code, out, err) = run_sqlcmd(&server, &auth, &user, &password, statement, timeout).map_err(|error| AppError { code: "SQL_RESTORE_FAILED", message: error, exit_code: 6 })?;
            if code != 0 {
                // 原地覆盖失败后旧库是什么样，如实告诉用户：RESTORING 表示已经开始改写它的文件，原数据不能用了。
                let state_note = if replace_mode_value == "in-place" {
                    match database_state(&connection, &db, timeout) {
                        Ok(Some(state)) if state.eq_ignore_ascii_case("RESTORING") => format!(" 原地覆盖已经开始改写数据库 {db} 的文件，它现在处于 RESTORING 状态，原数据已不能使用：请换一份完好的备份重新还原（--replace），或确认不要后手动删除这个库。"),
                        Ok(Some(state)) => format!(" 数据库 {db} 当前状态：{state}。"),
                        _ => String::new(),
                    }
                } else {
                    String::new()
                };
                return Err(AppError { code: "SQL_RESTORE_FAILED", message: format!("还原数据库 {db} 失败（sqlcmd 退出码 {code}）：{}{}", if err.trim().is_empty() { out } else { err }, state_note), exit_code: 6 });
            }
            replaced = replace_mode_value == "in-place";
        }
        let state = odbc_query(&connection, &format!("SELECT state_desc FROM sys.databases WHERE name = {}", tsql_literal(&db)), timeout).map_err(|error| AppError { code: "SQL_ERROR", message: format!("核对数据库 {db} 状态失败：{error}"), exit_code: 6 })?;
        let final_state = state.first().and_then(|row| row.get("state_desc")).cloned().unwrap_or(Value::Null);
        if final_state.as_str() != Some("ONLINE") {
            let detail = if replace_mode_value == "staged" {
                format!("旧库 {db} 已删除、新库已从临时库改名，但数据库 {db} 未 ONLINE（当前：{final_state}）。")
            } else {
                format!("数据库 {db} 的 RESTORE 已执行但未 ONLINE（当前：{final_state}）。")
            };
            return Err(AppError { code: "SQL_RESTORE_INCOMPLETE", message: detail, exit_code: 6 });
        }
        let identity_rows = odbc_query(&connection, &format!("SELECT CONVERT(varchar(20), database_id) AS id, CONVERT(varchar(19), create_date, 120) AS created FROM sys.databases WHERE name = {}", tsql_literal(&db)), timeout).unwrap_or_default();
        let identity = identity_rows.first().map(|row| json!({"id": row.get("id"), "created": row.get("created")})).unwrap_or_else(|| json!({}));
        let recorded = record_restored("sqlserver", &server, &db, &path.to_string_lossy(), &user, &auth, replaced, record_extra(None, None, identity.clone()));
        let mut outcome = set.clone();
        outcome["state"] = final_state;
        outcome["identity"] = identity;
        outcome["recorded"] = Value::Bool(recorded);
        outcome["replace_mode"] = if replace_mode_value.is_empty() { Value::Null } else { Value::String(replace_mode_value.clone()) };
        outcome["staged"] = staged_handle.map(Value::String).unwrap_or(Value::Null);
        outcome["dropped"] = Value::Bool(dropped);
        outcome["replaced"] = Value::Bool(replaced);
        outcomes.push(outcome);
    }
    let restored_names: Vec<String> = outcomes.iter().filter_map(|outcome| outcome.get("database").and_then(Value::as_str).map(str::to_string)).collect();
    let all_recorded = outcomes.iter().all(|outcome| outcome.get("recorded").and_then(Value::as_bool).unwrap_or(false));
    let first_outcome = outcomes[0].clone();
    let mut result = plan;
    result["executed"] = Value::Bool(true);
    result["action"] = Value::String("restore".into());
    result["database"] = first_outcome["database"].clone();
    result["state"] = first_outcome["state"].clone();
    result["identity"] = first_outcome["identity"].clone();
    result["recorded"] = Value::Bool(all_recorded);
    result["replace_mode"] = first_outcome["replace_mode"].clone();
    result["staged"] = first_outcome["staged"].clone();
    result["dropped"] = first_outcome["dropped"].clone();
    result["replaced"] = first_outcome["replaced"].clone();
    result["restored_databases"] = json!(restored_names);
    result["databases"] = Value::Array(outcomes);
    Ok(result)
}

#[cfg(test)]
mod sql_restore_tests {
    use super::*;

    fn file(logical: &str, kind: Option<&str>, physical: &str) -> Value {
        let mut item = json!({"LogicalName": logical, "PhysicalName": physical});
        if let Some(kind) = kind {
            item["Type"] = Value::String(kind.into());
        }
        item
    }

    fn targets(moves: &[Value]) -> Vec<String> {
        moves.iter().map(|item| item.get("target").and_then(Value::as_str).unwrap_or("").to_string()).collect()
    }

    #[test]
    fn restore_moves_names_single_data_and_log_files() {
        let files = vec![
            json!({"LogicalName": "UFDATA", "Type": "D", "Size": 10_485_760i64, "PhysicalName": "D:\\old\\UFDATA.MDF"}),
            json!({"LogicalName": "UFDATA_Log", "Type": "L", "PhysicalName": "D:\\old\\UFDATA.LDF"}),
        ];
        let moves = restore_moves(&files, "UFDATA_001_2024", "D:\\Data\\", "E:/Log");
        assert_eq!(moves.len(), 2);
        assert_eq!(moves[0]["logical"], "UFDATA");
        assert_eq!(moves[0]["type"], "D");
        assert_eq!(moves[0]["size_mb"], 10.0);
        assert_eq!(moves[0]["target"], "D:\\Data\\UFDATA_001_2024.mdf");
        assert_eq!(moves[1]["logical"], "UFDATA_Log");
        assert_eq!(moves[1]["target"], "E:\\Log\\UFDATA_001_2024_log.ldf");
    }

    #[test]
    fn restore_moves_numbers_multiple_data_files() {
        let files = vec![
            file("d1", Some("D"), "C:\\old\\a.mdf"),
            file("d2", Some("D"), "C:\\old\\b.ndf"),
            file("d3", Some("D"), "C:\\old\\c.ndf"),
        ];
        let moves = restore_moves(&files, "App", "C:\\data\\", "C:\\logs");
        assert_eq!(targets(&moves), vec!["C:\\data\\App.mdf", "C:\\data\\App_2.ndf", "C:\\data\\App_3.ndf"]);
    }

    #[test]
    fn restore_moves_numbers_multiple_log_files() {
        let files = vec![
            file("l1", Some("L"), "C:\\old\\a.ldf"),
            file("l2", Some("L"), "C:\\old\\b.ldf"),
        ];
        let moves = restore_moves(&files, "App", "C:\\data", "F:\\log\\");
        assert_eq!(targets(&moves), vec!["F:\\log\\App_log.ldf", "F:\\log\\App_log_2.ldf"]);
    }

    #[test]
    fn restore_moves_uses_extension_when_type_missing_or_empty() {
        let files = vec![
            file("log1", None, "C:\\old\\x.LDF"),
            file("data1", Some(""), "C:\\old\\x.MDF"),
            file("data2", Some(""), "C:\\old\\y.dat"),
            file("stream", Some("S"), "C:\\old\\fs.bin"),
            file("orphan", Some("S"), ""),
        ];
        let moves = restore_moves(&files, "App", "D:\\data\\", "D:\\data\\");
        assert_eq!(targets(&moves), vec![
            "D:\\data\\App_log.ldf",
            "D:\\data\\App.mdf",
            "D:\\data\\App_2.ndf",
            "D:\\data\\App_fs.bin",
            "D:\\data\\App_file_5",
        ]);
        assert_eq!(moves[0]["type"], Value::Null);
        assert_eq!(moves[1]["type"], "");
        assert_eq!(moves[3]["type"], "S");
    }

    #[test]
    fn restore_moves_replaces_illegal_database_name_characters() {
        let files = vec![file("data", Some("D"), "C:\\old\\a.mdf")];
        let moves = restore_moves(&files, "a\\b/c:d*e?f\"g<h>i|j", "D:\\data\\", "");
        assert_eq!(targets(&moves), vec!["D:\\data\\a_b_c_d_e_f_g_h_i_j.mdf"]);
    }

    #[test]
    fn restore_moves_dedupes_targets_case_insensitively() {
        let files = vec![
            file("d1", Some("D"), "C:\\old\\a.mdf"),
            file("d2", Some("D"), "C:\\old\\b.ndf"),
            file("s1", Some("S"), "C:\\old\\2.NDF"),
        ];
        let moves = restore_moves(&files, "App", "D:\\data\\", "D:\\data\\");
        assert_eq!(targets(&moves), vec!["D:\\data\\App.mdf", "D:\\data\\App_2.ndf", "D:\\data\\App_2_2.NDF"]);
    }

    #[test]
    fn norm_server_path_canonicalizes_windows_paths_for_comparison() {
        assert_eq!(norm_server_path("C:\\Data\\Foo\\\\DB.MDF"), "c:\\data\\foo\\db.mdf");
        assert_eq!(norm_server_path("C:\\Data\\Foo\\\\DB.MDF"), norm_server_path("c:/data/./foo/../foo/db.mdf"));
        assert_eq!(norm_server_path("\\\\Server\\Share\\Dir\\File.MDF"), "\\\\server\\share\\dir\\file.mdf");
        assert_eq!(norm_server_path("relative/Path\\File.mdf"), "relative\\path\\file.mdf");
        assert_eq!(norm_server_path("C:\\"), "c:");
    }

    #[test]
    fn covers_requires_exact_file_match() {
        let owned: HashSet<String> = ["C:\\data\\App.mdf", "C:\\data\\App_log.ldf"].iter().map(|value| norm_server_path(value)).collect();
        assert!(covers(&owned, &["c:\\DATA\\app.mdf".to_string(), "C:\\data\\App_log.ldf".to_string()]));
        assert!(!covers(&owned, &["C:\\data\\App.mdf".to_string(), "C:\\other\\App_2.ndf".to_string()]));
        assert!(!covers(&HashSet::new(), &["C:\\data\\App.mdf".to_string()]));
        // 旧库多一个辅助文件：备份虽覆盖了旧库的两个文件，也不能原地覆盖
        assert!(!covers(&owned, &["C:\\data\\App.mdf".to_string()]));
        // 重复的落点按去重后的集合比较
        let single: HashSet<String> = ["C:\\data\\App.mdf"].iter().map(|value| norm_server_path(value)).collect();
        assert!(covers(&single, &["C:\\data\\App.mdf".to_string(), "c:\\data\\app.MDF".to_string()]));
    }

    #[test]
    fn move_aside_renames_owned_targets_and_keeps_other_fields() {
        let moves = vec![
            json!({"logical": "data", "type": "D", "size_mb": 1.0, "target": "C:\\data\\App.mdf"}),
            json!({"logical": "log", "type": "L", "size_mb": 0.5, "target": "C:\\data\\App_log.ldf"}),
        ];
        let owned: HashSet<String> = [norm_server_path("c:\\DATA\\app.mdf")].into_iter().collect();
        let aside = move_aside(&moves, "App", &owned);
        assert_eq!(targets(&aside), vec!["C:\\data\\App_App.mdf", "C:\\data\\App_log.ldf"]);
        assert_eq!(aside[0]["logical"], "data");
        assert_eq!(aside[0]["type"], "D");
        assert_eq!(aside[0]["size_mb"], 1.0);
    }

    #[test]
    fn move_aside_avoids_names_taken_by_other_targets() {
        let moves = vec![
            json!({"logical": "data", "target": "C:\\data\\App.mdf"}),
            json!({"logical": "data2", "target": "C:\\data\\App_App.mdf"}),
        ];
        let owned: HashSet<String> = [norm_server_path("C:\\data\\App.mdf")].into_iter().collect();
        let aside = move_aside(&moves, "App", &owned);
        assert_eq!(targets(&aside), vec!["C:\\data\\App_App_2.mdf", "C:\\data\\App_App.mdf"]);
    }

    #[test]
    fn sql_restore_statement_adds_replace_only_when_requested() {
        let disk = "DISK = N'C:\\backup\\a.bak'";
        let moves = vec![
            ("Data".to_string(), "C:\\data\\App.mdf".to_string()),
            ("Log".to_string(), "C:\\data\\App_log.ldf".to_string()),
        ];
        let plain = sql_restore_statement(disk, "App", 2, &moves, false);
        assert!(plain.contains("RESTORE DATABASE [App]"));
        assert!(plain.contains("FROM DISK = N'C:\\backup\\a.bak'"));
        assert!(plain.contains("FILE = 2"));
        assert!(plain.contains("MOVE N'Data' TO N'C:\\data\\App.mdf'"));
        assert!(plain.contains("MOVE N'Log' TO N'C:\\data\\App_log.ldf'"));
        assert!(plain.contains("STATS = 10"));
        assert!(!plain.contains("REPLACE"));

        let overwrite = sql_restore_statement(disk, "App", 2, &moves, true);
        assert_eq!(overwrite.matches("REPLACE").count(), 1);
        assert!(overwrite.contains(",\n     REPLACE,\n     STATS = 10;"));

        let staged = sql_restore_statement(disk, "App__restoring_0a1b2c", 1, &moves, false);
        assert!(staged.contains("RESTORE DATABASE [App__restoring_0a1b2c]"));
        assert!(!staged.contains("REPLACE"));
    }

    #[test]
    fn staging_name_matches_format_and_length_cap() {
        assert_eq!(staging_name("App", "0a1b2c"), "App__restoring_0a1b2c");
        let long = "库".repeat(130);
        let staged = staging_name(&long, "abcdef");
        assert_eq!(staged.chars().count(), 100 + "__restoring_".len() + 6);
        assert!(staged.chars().take(100).all(|ch| ch == '库'));
        assert!(staged.ends_with("__restoring_abcdef"));
        assert_eq!(staged, format!("{}__restoring_abcdef", "库".repeat(100)));
        for _ in 0..32 {
            let hex = random_hex6();
            assert_eq!(hex.len(), 6);
            assert!(hex.chars().all(|ch| ch.is_ascii_hexdigit() && !ch.is_ascii_uppercase()));
        }
    }
}

fn command_pg_info(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("pg-info 需要 --path"))?;
    let path = require_file(&value, "PostgreSQL 归档文件")?;
    if !is_pg_archive(&path) {
        return Err(AppError::input("不是 PostgreSQL 归档文件（文件头应为 PGDMP）"));
    }
    let explicit_bin = arg_value(args, "--pg-bin").unwrap_or_default();
    let bin = find_pg_bin(&explicit_bin, 0).ok_or_else(|| AppError { code: "PG_TOOLS_MISSING", message: PG_TOOLS_MISSING_HINT.into(), exit_code: 2 })?;
    let archive = pg_archive_info(&bin, &path).map_err(|error| AppError { code: "PG_ARCHIVE_UNREADABLE", message: error, exit_code: 2 })?;
    Ok(json!({
        "ok": true,
        "action": "pg_info",
        "path": path.to_string_lossy(),
        "pg_bin": bin.to_string_lossy(),
        "archive": archive
    }))
}

fn command_restore(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("restore 需要 --path"))?;
    let path = require_file(&value, "备份文件")?;
    if !is_pg_archive(&path) {
        return command_sqlserver_restore(args);
    }
    let host = arg_value(args, "--host").unwrap_or_else(|| "localhost".into());
    let port = match arg_value(args, "--port") {
        Some(raw) => parse_port(&raw)?,
        None => 5432,
    };
    let user = arg_value(args, "--user").unwrap_or_else(|| "postgres".into());
    let password = env::var(arg_value(args, "--password-env").unwrap_or_default()).unwrap_or_else(|_| arg_value(args, "--password").unwrap_or_default());
    let jobs = match arg_value(args, "--jobs") {
        Some(raw) => parse_jobs(&raw)?,
        None => 1,
    };
    let replace = args.iter().any(|arg| arg == "--replace");
    let yes = args.iter().any(|arg| arg == "--yes");
    let explicit_bin = arg_value(args, "--pg-bin").unwrap_or_default();
    let probe_bin = find_pg_bin(&explicit_bin, 0).ok_or_else(|| AppError { code: "PG_TOOLS_MISSING", message: PG_TOOLS_MISSING_HINT.into(), exit_code: 2 })?;
    let (server_major, server_version) = pg_server_version(&probe_bin, &host, port, &user, &password)?;
    let bin = find_pg_bin(&explicit_bin, server_major).ok_or_else(|| AppError { code: "PG_TOOLS_MISSING", message: PG_TOOLS_MISSING_HINT.into(), exit_code: 2 })?;
    let archive = pg_archive_info(&bin, &path).map_err(|error| AppError { code: "PG_ARCHIVE_UNREADABLE", message: error, exit_code: 2 })?;
    let archive_db = archive.get("source_db").and_then(Value::as_str).unwrap_or("");
    let db_name = arg_value(args, "--db-name").filter(|value| !value.trim().is_empty()).unwrap_or_else(|| if archive_db.is_empty() { path.file_stem().and_then(|value| value.to_str()).unwrap_or("restored").to_string() } else { archive_db.to_string() });
    let database = pg_database_name(&db_name).map_err(|error| AppError::input(format!("数据库名不合法：{error}")))?;
    let existing = pg_database_state(&bin, &host, port, &user, &password, &database).map_err(|error| pg_failure(&error, &host, port, &user, 0))?;
    let command = pg_restore_command(&bin, &host, port, &user, &database, jobs, &path);
    let mut warnings = Vec::new();
    if let Some(version) = archive.get("source_version").and_then(Value::as_str).filter(|value| !value.is_empty()) {
        if version.split('.').next().and_then(|value| value.parse::<u8>().ok()).map(|value| value != server_major).unwrap_or(false) {
            warnings.push(format!("跨版本还原：来源 PostgreSQL {version} → 目标 {server_version}，个别对象若报错见日志。"));
        }
    }
    warnings.push("归档里的属主和权限不迁移（--no-owner --no-privileges）：所有对象归执行还原的用户所有。".into());
    if existing.is_some() && !replace {
        warnings.push(format!("目标库 {database} 已存在：未授权覆盖，执行时会中止。"));
    }
    let plan = json!({
        "ok": true,
        "action": "pg_restore_plan",
        "executed": false,
        "path": path.to_string_lossy(),
        "database": database,
        "host": host,
        "port": port,
        "user": user,
        "server_version": server_version,
        "server_major": server_major,
        "exists": existing.is_some(),
        "existing": existing.clone(),
        "replace": replace && existing.is_some(),
        // 覆盖一律走 staged：先还原到临时库，核对成功后才替换旧库
        "replace_mode": if replace && existing.is_some() { Value::String("staged".into()) } else { Value::Null },
        "jobs": jobs,
        "pg_bin": bin.to_string_lossy(),
        "archive": archive,
        "backup": {
            "size": fs::metadata(&path).map(|value| value.len()).unwrap_or(0),
            "source_db": archive_db,
            "created_at": archive.get("created_at").cloned().unwrap_or(Value::Null),
            "toc_entries": archive.get("toc_entries").cloned().unwrap_or(Value::Null),
            "dump_version": archive.get("dump_version").cloned().unwrap_or(Value::Null)
        },
        "warnings": warnings,
        "command": std::iter::once(bin.join("pg_restore.exe").to_string_lossy().to_string()).chain(command.iter().cloned()).collect::<Vec<_>>(),
        "statement": format!("{} {}", bin.join("pg_restore.exe").display(), command.join(" "))
    });
    if !yes {
        return Ok(plan);
    }
    if existing.is_some() && !replace {
        return Err(AppError { code: "PG_DATABASE_EXISTS", message: format!("目标库 {database} 已存在；如确认覆盖请加 --replace。"), exit_code: 2 });
    }
    let started = std::time::Instant::now();
    let planned_oid = existing.as_ref().and_then(|value| value.get("oid")).and_then(Value::as_u64);
    let old_untouched_note = if existing.is_some() { format!("原来的同名库 {database} 没有被改动。") } else { String::new() };
    // 目标库已存在且授权覆盖：先还原到临时库，核对成功后才删除旧库并改名，中途失败旧库原样保留。
    let staged = if existing.is_some() {
        match pg_staging_name(&bin, &host, port, &user, &password, &database) {
            Ok(name) => Some(name),
            Err(error) => {
                return Err(AppError {
                    code: error.code,
                    message: format!("{old_untouched_note}还没来得及建任何库。\n{}", error.message),
                    exit_code: error.exit_code,
                });
            }
        }
    } else {
        None
    };
    let target = staged.clone().unwrap_or_else(|| database.clone());
    let create_sql = format!("CREATE DATABASE {} TEMPLATE template0;", pg_quote_ident(&target));
    if let Err(error) = pg_sql(&bin, &host, port, &user, &password, "postgres", &create_sql) {
        let present = pg_database_present(&bin, &host, port, &user, &password, &target);
        let note = pg_stage_note("create", &target, false, present);
        return Err(AppError { code: error.code, message: format!("{old_untouched_note}{note}{}", error.message), exit_code: error.exit_code });
    }
    let mut restore_argv = vec![bin.join("pg_restore.exe").to_string_lossy().to_string()];
    restore_argv.extend(pg_restore_command(&bin, &host, port, &user, &target, jobs, &path));
    let launching_note = pg_launch_note(&database, &target, staged.is_some());
    let log_path = pg_restore_log_path(&path);
    let mut log_file = match pg_write_log_header(&log_path, &restore_argv) {
        Ok(file) => file,
        Err(error) => {
            return Err(AppError {
                code: "PG_LOG_UNWRITABLE",
                message: format!("{launching_note}无法写还原日志 {}：{error}", log_path.display()),
                exit_code: 2,
            });
        }
    };
    let restore_program = bin.join("pg_restore.exe");
    let (code, out, err) = match run_tool(&restore_program, &restore_argv[1..], &password) {
        Ok(value) => value,
        Err(error) => {
            return Err(AppError { code: "PG_TOOLS_MISSING", message: format!("{launching_note}{error}"), exit_code: 2 });
        }
    };
    let log_write = (|| -> std::io::Result<()> {
        use std::io::Write;
        log_file.write_all(out.as_bytes())?;
        if !out.is_empty() && !out.ends_with('\n') && !err.is_empty() {
            log_file.write_all(b"\n")?;
        }
        log_file.write_all(err.as_bytes())?;
        log_file.flush()
    })();
    if let Err(error) = log_write {
        return Err(AppError {
            code: "PG_LOG_UNWRITABLE",
            message: format!("{old_untouched_note}无法写还原日志 {}：{error}", log_path.display()),
            exit_code: 2,
        });
    }
    let mut error_samples: Vec<String> = Vec::new();
    let mut error_count: u32 = 0;
    let mut warning_count: u32 = 0;
    for line in out.lines().chain(err.lines()) {
        if line.contains("pg_restore: error:") {
            error_count += 1;
            if error_samples.len() < 10 {
                error_samples.push(line.trim().to_string());
            }
        } else if line.contains("pg_restore: warning:") {
            warning_count += 1;
        }
    }
    let duration_sec = (started.elapsed().as_secs_f64() * 10.0).round() / 10.0;
    let mut tables: Option<u64> = None;
    let mut size = String::new();
    let mut verified = false;
    let mut verify_error = String::new();
    let tables_sql = "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema');";
    let size_sql = format!("SELECT pg_catalog.pg_size_pretty(pg_catalog.pg_database_size({}));", pg_quote_literal(&target));
    let verify = (|| -> Result<(u64, String), String> {
        let tables_text = pg_sql(&bin, &host, port, &user, &password, &target, tables_sql).map_err(|error| error.message)?;
        let tables = tables_text.trim().parse::<u64>().map_err(|_| format!("表数不是整数：{tables_text}"))?;
        let size = pg_sql(&bin, &host, port, &user, &password, &target, &size_sql).map_err(|error| error.message)?;
        Ok((tables, size))
    })();
    match verify {
        Ok((count, pretty_size)) => {
            tables = Some(count);
            size = pretty_size;
            verified = true;
        }
        Err(error) => {
            let first_line = error.lines().next().unwrap_or("").chars().take(200).collect::<String>();
            verify_error = if first_line.is_empty() { "核对查询失败".to_string() } else { first_line };
        }
    }
    if !verify_error.is_empty() && staged.is_some() && code == 0 {
        let staged_name = staged.clone().unwrap_or_default();
        return Err(AppError {
            code: "RESTORE_VERIFY_FAILED",
            message: format!(
                "pg_restore 已正常结束，但没能核对临时库 {staged_name} 里的还原结果（{verify_error}）。\n原来的同名库 {database} 没有被改动，没有数据丢失；新还原的数据在临时库 {staged_name} 里。\n连接恢复后确认临时库无误，再执行下面两行完成，不必重新还原（旧库不需要覆盖时，把临时库改成别的名字即可）：\n{}\nALTER DATABASE {} RENAME TO {};\n",
                pg_drop_line(&database, server_major), pg_quote_ident(&staged_name), pg_quote_ident(&database)
            ),
            exit_code: 6,
        });
    }
    if code != 0 {
        if let Some(staged_name) = &staged {
            pg_drop_staged(&bin, &host, port, &user, &password, staged_name, server_major);
        }
        let mut message = format!("pg_restore 返回 {code}：{error_count} 个错误、{warning_count} 个警告。");
        if let Some(staged_name) = &staged {
            message.push_str(&format!("这次是先还原到临时库 {staged_name}：原来的同名库 {database} 没有被改动，没有数据丢失（半成品临时库已尝试删除）。"));
        } else {
            message.push_str(&format!("数据库 {database} 已创建但可能不完整，请先检查再用。"));
        }
        message.push_str(&format!("\n日志：{}", log_path.display()));
        if !error_samples.is_empty() {
            message.push('\n');
            message.push_str(&error_samples.iter().take(3).cloned().collect::<Vec<_>>().join("\n"));
        }
        return Err(AppError { code: "PG_RESTORE_FAILED", message, exit_code: 2 });
    }
    let mut dropped = false;
    if let Some(staged_name) = &staged {
        pg_swap_staged(&bin, &host, port, &user, &password, &database, staged_name, server_major, planned_oid)?;
        dropped = true;
    }
    let oid_sql = format!("SELECT oid FROM pg_catalog.pg_database WHERE datname = {};", pg_quote_literal(&database));
    let oid = pg_scalar(&bin, &host, port, &user, &password, "postgres", &oid_sql).unwrap_or_default().trim().to_string();
    let marker = format!("DataGetTool-restore:{}", chrono::Utc::now().timestamp_nanos_opt().unwrap_or(0));
    let comment_sql = format!("COMMENT ON DATABASE {} IS {};", pg_quote_ident(&database), pg_quote_literal(&marker));
    let marked = pg_scalar(&bin, &host, port, &user, &password, "postgres", &comment_sql).is_ok();
    let identity = json!({"oid": if oid.is_empty() { Value::Null } else { Value::String(oid) }, "marker": if marked { Value::String(marker) } else { Value::Null }});
    let recorded = record_restored("postgresql", &format!("{host}:{port}"), &database, &path.to_string_lossy(), &user, "", dropped, record_extra(Some(&host), Some(port), identity.clone()));
    let mut result = plan;
    result["executed"] = Value::Bool(true);
    result["action"] = Value::String("pg_restore".into());
    result["ok"] = Value::Bool(true);
    result["identity"] = identity;
    result["recorded"] = Value::Bool(recorded);
    result["log"] = Value::String(log_path.to_string_lossy().to_string());
    result["error_count"] = json!(error_count);
    result["warning_count"] = json!(warning_count);
    result["errors"] = json!(error_samples.iter().take(5).cloned().collect::<Vec<_>>());
    result["tables"] = tables.map(Value::from).unwrap_or(Value::Null);
    result["size"] = Value::String(size);
    result["verified"] = Value::Bool(verified);
    result["duration_sec"] = json!(duration_sec);
    result["staged"] = staged.clone().map(Value::String).unwrap_or(Value::Null);
    result["dropped"] = Value::Bool(dropped);
    if !verify_error.is_empty() {
        result["verify_error"] = Value::String(verify_error);
    }
    if !out.trim().is_empty() {
        result["output"] = Value::String(out.trim().chars().take(4000).collect::<String>());
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn restore_statement_uses_backup_set_position_and_moves() {
        let moves = vec![
            ("Ufmodel".to_string(), "D:\\data\\UFDATA_003_2016.mdf".to_string()),
            ("Ufmodel_LOG".to_string(), "D:\\data\\UFDATA_003_2016_log.ldf".to_string()),
        ];
        let statement = sql_restore_statement("DISK = N'C:\\backup\\UFDATA.bak'", "UFDATA_003_2016", 2, &moves, false);
        assert!(statement.contains("RESTORE DATABASE [UFDATA_003_2016]"));
        assert!(statement.contains("FROM DISK = N'C:\\backup\\UFDATA.bak'"));
        assert!(statement.contains("WITH\n     FILE = 2,"));
        assert!(statement.contains("MOVE N'Ufmodel' TO N'D:\\data\\UFDATA_003_2016.mdf'"));
        assert!(statement.contains("MOVE N'Ufmodel_LOG' TO N'D:\\data\\UFDATA_003_2016_log.ldf'"));
        assert!(statement.ends_with("STATS = 10;"));
        assert!(!statement.contains("REPLACE"));
    }

    #[test]
    fn restore_statement_supports_replace() {
        let moves = vec![("Ufmodel".to_string(), "D:\\data\\UFDATA_003_2017.mdf".to_string())];
        let statement = sql_restore_statement("DISK = N'C:\\backup\\UFDATA.bak'", "UFDATA_003_2017", 3, &moves, true);
        assert!(statement.contains("FILE = 3,"));
        assert!(statement.contains("REPLACE,"));
    }

    #[test]
    fn database_state_query_falls_back_to_sysprocesses_on_old_sql_server() {
        let modern = sqlserver_database_state_sql("UFDATA_003_2021", false);
        assert!(modern.contains("s.database_id = d.database_id AND s.is_user_process = 1"), "{modern}");
        assert!(!modern.contains("sysprocesses"), "{modern}");
        let legacy = sqlserver_database_state_sql("UFDATA_003_2021", true);
        assert!(legacy.contains("p.dbid = d.database_id AND p.ecid = 0 AND s.is_user_process = 1"), "{legacy}");
        assert!(!legacy.contains("s.database_id"), "{legacy}");
        assert!(legacy.contains("state_desc, ") && legacy.ends_with("WHERE name = N'UFDATA_003_2021'"), "{legacy}");
        // 新旧实例的报错都应触发回退；其它错误不能误判。
        assert!(missing_session_database_column("State: 42S22, Native error: 207, Message: [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]列名 'database_id' 无效。"));
        assert!(missing_session_database_column("Invalid column name 'database_id'."));
        assert!(!missing_session_database_column("ODBC emitted an error calling 'SQLConnect': 登录失败。"));
    }

    #[test]
    fn parse_positions_accepts_list_and_rejects_bad_values() {
        assert_eq!(parse_positions(None).unwrap(), None);
        assert_eq!(parse_positions(Some("3,1")).unwrap(), Some(vec![3, 1]));
        assert_eq!(parse_positions(Some(" 2 ,2")).unwrap(), Some(vec![2]));
        for bad in ["", "0", "a", "-1", "1,,2", "1,"] {
            let error = parse_positions(Some(bad)).unwrap_err();
            assert_eq!(error.code, "INVALID_INPUT", "{bad:?}");
            assert!(error.message.contains("--positions"), "{}", error.message);
        }
    }

    #[test]
    fn select_header_rows_keeps_requested_order_and_reports_unknown_position() {
        let rows = vec![
            json!({"Position": "1", "DatabaseName": "UFDATA_003_2015"}),
            json!({"Position": "2", "DatabaseName": "UFDATA_003_2016"}),
            json!({"Position": "3", "DatabaseName": "UFDATA_003_2017"}),
        ];
        assert_eq!(select_header_rows(&rows, &None).unwrap().len(), 3);
        let chosen = select_header_rows(&rows, &Some(vec![3, 1])).unwrap();
        let names: Vec<&str> = chosen.iter().map(|row| row["DatabaseName"].as_str().unwrap()).collect();
        assert_eq!(names, ["UFDATA_003_2017", "UFDATA_003_2015"]);
        let error = select_header_rows(&rows, &Some(vec![4])).unwrap_err();
        assert_eq!(error.code, "INVALID_INPUT");
        assert!(error.message.contains("序号 4") && error.message.contains("共 3 个"), "{}", error.message);
    }

    #[test]
    fn parent_directory_keeps_drive_root_and_drops_file_name() {
        assert_eq!(parent_directory(r"C:\SQL\Data\master.mdf"), r"C:\SQL\Data");
        assert_eq!(parent_directory(r"C:\master.mdf"), r"C:\");
        assert_eq!(parent_directory(r"\\nas\sql\backups\master.mdf"), r"\\nas\sql\backups");
        assert_eq!(parent_directory("/var/opt/mssql/data/master.mdf"), "/var/opt/mssql/data");
        assert_eq!(parent_directory("/master.mdf"), "/");
        assert_eq!(parent_directory("master.mdf"), "");
    }

    #[test]
    fn default_dirs_fall_back_to_master_files_on_old_instances() {
        // SQL Server 2008 R2：SERVERPROPERTY 不支持 InstanceDefaultDataPath，返回 NULL
        let old_instance = json!({"DataPath": null, "LogPath": null});
        let master_rows = vec![
            json!({"FileType": "0", "PhysicalName": r"C:\Program Files\Microsoft SQL Server\MSSQL10_50.MSSQLSERVER08\MSSQL\DATA\master.mdf"}),
            json!({"FileType": "1", "PhysicalName": r"C:\Program Files\Microsoft SQL Server\MSSQL10_50.MSSQLSERVER08\MSSQL\DATA\mastlog.ldf"}),
            json!({"FileType": "2", "PhysicalName": r"C:\Program Files\Microsoft SQL Server\MSSQL10_50.MSSQLSERVER08\MSSQL\DATA\filestream"}),
        ];
        let dirs = merge_default_dirs(dirs_from_properties(Some(&old_instance)), dirs_from_master_files(&master_rows));
        assert_eq!(dirs.0, r"C:\Program Files\Microsoft SQL Server\MSSQL10_50.MSSQLSERVER08\MSSQL\DATA");
        assert_eq!(dirs.1, r"C:\Program Files\Microsoft SQL Server\MSSQL10_50.MSSQLSERVER08\MSSQL\DATA");
        // 实例什么都没给（没有返回行）时保持空串，由调用方报「无法确定实例默认数据目录」
        assert_eq!(dirs_from_properties(None), (String::new(), String::new()));
        assert_eq!(dirs_from_master_files(&[]), (String::new(), String::new()));
        assert_eq!(merge_default_dirs(dirs_from_properties(None), dirs_from_master_files(&[])), (String::new(), String::new()));
    }

    #[test]
    fn default_dirs_prefer_instance_properties_and_fill_only_what_is_missing() {
        let master_rows = vec![
            json!({"FileType": "0", "PhysicalName": r"C:\SQLDATA\master.mdf"}),
            json!({"FileType": "1", "PhysicalName": r"C:\SQLLOGS\mastlog.ldf"}),
        ];
        let both = json!({"DataPath": r"D:\SQL\Data\", "LogPath": r"D:\SQL/Logs/"});
        assert_eq!(merge_default_dirs(dirs_from_properties(Some(&both)), dirs_from_master_files(&master_rows)), (String::from("D:\\SQL\\Data\\"), String::from("D:\\SQL/Logs/")));
        // 只缺日志目录时只补日志目录
        let half = json!({"DataPath": r"E:\Data", "LogPath": null});
        assert_eq!(merge_default_dirs(dirs_from_properties(Some(&half)), dirs_from_master_files(&master_rows)), (r"E:\Data".to_string(), r"C:\SQLLOGS".to_string()));
    }

    fn sevenz_entry(name: &str, size: u64, is_directory: bool) -> SevenZEntry {
        SevenZEntry { name: name.to_string(), size, has_stream: size > 0, is_directory }
    }

    #[test]
    fn verify_sevenz_accepts_complete_output() {
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(dir.path().join("账套备份").join("2015")).unwrap();
        fs::write(dir.path().join("账套备份").join("2015").join("UFDATA_003_2015.bak"), vec![0u8; 60000]).unwrap();
        fs::write(dir.path().join("账套备份").join("空文件.txt"), b"").unwrap();
        let expected = [
            sevenz_entry("账套备份", 0, true),
            sevenz_entry("账套备份/2015", 0, true),
            sevenz_entry("账套备份/2015/UFDATA_003_2015.bak", 60000, false),
            sevenz_entry("账套备份/空文件.txt", 0, false),
        ];
        assert_eq!(verify_sevenz(&expected, dir.path()).unwrap(), 2);
    }

    #[test]
    fn verify_sevenz_reports_missing_and_truncated_files() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("UFDATA_003_2015.bak"), vec![0u8; 60000]).unwrap();
        fs::write(dir.path().join("UFDATA_003_2016.bak"), vec![0u8; 59999]).unwrap();
        let expected = [
            sevenz_entry("UFDATA_003_2015.bak", 60000, false),
            sevenz_entry("UFDATA_003_2016.bak", 60000, false),
            sevenz_entry("说明.txt", 87, false),
        ];
        let error = verify_sevenz(&expected, dir.path()).unwrap_err();
        assert_eq!(error.code, "INVALID_INPUT");
        assert!(error.message.contains("UFDATA_003_2016.bak"), "{}", error.message);
        assert!(error.message.contains("说明.txt"), "{}", error.message);
        assert!(!error.message.contains("2015"), "{}", error.message);
    }

    #[test]
    fn pg_database_state_counts_only_client_connections() {
        // autovacuum 后台进程不算占用：只数 backend_type = 'client backend'
        let client_only = pg_database_state_sql("dgt_probe", true);
        assert!(client_only.contains("a.datname = d.datname AND a.backend_type = 'client backend'"), "{client_only}");
        // PostgreSQL 9.6 以前没有 backend_type 列，退回原来的全量计数
        let legacy = pg_database_state_sql("dgt_probe", false);
        assert!(legacy.contains("a.datname = d.datname)"), "{legacy}");
        assert!(!legacy.contains("backend_type"), "{legacy}");
        // 库名按字面量转义
        let quoted = pg_database_state_sql("it's", true);
        assert!(quoted.ends_with("WHERE d.datname = 'it''s';"), "{quoted}");
        // 只有「列不存在」才退回；连接失败等其它错误原样上抛
        assert!(pg_missing_backend_type("ERROR:  column a.backend_type does not exist"));
        assert!(pg_missing_backend_type("错误:  字段 a.backend_type 不存在"));
        assert!(!pg_missing_backend_type("ERROR:  connection refused"));
        assert!(!pg_missing_backend_type("ERROR:  permission denied for database postgres"));
    }

    #[test]
    fn pg_major_from_version_output_reads_major_version() {
        assert_eq!(pg_major_from_version_output("psql (PostgreSQL) 18.4"), Some(18));
        assert_eq!(pg_major_from_version_output("psql (PostgreSQL) 9.6.24\r\n"), Some(9));
        assert_eq!(pg_major_from_version_output("psql (PostgreSQL) 16.1 (x86_64-w64-mingw64)"), Some(16));
        assert_eq!(pg_major_from_version_output(""), None);
        assert_eq!(pg_major_from_version_output("无法启动此程序"), None);
        assert_eq!(pg_major_from_version_output("pg_restore (PostgreSQL) 18.4"), None);
        assert_eq!(pg_major_from_text("18"), Some(18));
        assert_eq!(pg_major_from_text("16.4"), Some(16));
        assert_eq!(pg_major_from_text("9.6"), Some(9));
        assert_eq!(pg_major_from_text("bin"), None);
    }

    #[test]
    fn find_pg_bin_in_prefers_matching_major_then_install_dir_then_path() {
        let root = std::env::temp_dir().join(format!("dgt-pgbin-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let tools = |dir: &Path| {
            fs::create_dir_all(dir).unwrap();
            for name in ["psql.exe", "pg_restore.exe"] {
                fs::write(dir.join(name), b"").unwrap();
            }
        };
        tools(&root.join("17").join("bin"));
        tools(&root.join("18").join("bin"));
        tools(&root.join("path-pg16"));
        tools(&root.join("path-dup17"));
        tools(&root.join("path-broken"));
        fs::create_dir_all(root.join("path-psql-only")).unwrap();
        fs::write(root.join("path-psql-only").join("psql.exe"), b"").unwrap();
        let installs = vec![root.join("17"), root.join("18")];
        // 最后一项与安装目录 18 的 bin 相同：应当直接复用，不再探测
        let path_dirs = vec![root.join("path-psql-only"), root.join("path-broken"), root.join("path-pg16"), root.join("path-dup17"), root.join("18").join("bin")];
        let probe = |dir: &Path| match dir.file_name().and_then(|name| name.to_str()) {
            Some("path-broken") => None,
            Some("path-pg16") => Some(16),
            Some("path-dup17") => Some(17),
            other => panic!("不应探测这个目录：{other:?}"),
        };
        // 与目标同大版本优先：服务器是 16 时，PATH 里的 16 胜过安装目录里的 18
        assert_eq!(find_pg_bin_in(&installs, &path_dirs, 16, probe).as_deref(), Some(root.join("path-pg16").as_path()));
        // 同为 17：安装目录优先于 PATH
        assert_eq!(find_pg_bin_in(&installs, &path_dirs, 17, probe).as_deref(), Some(root.join("17").join("bin").as_path()));
        // 不知道服务器版本：取大版本最高的安装目录
        assert_eq!(find_pg_bin_in(&installs, &path_dirs, 0, probe).as_deref(), Some(root.join("18").join("bin").as_path()));
        // 没有安装目录：用 PATH 里能探测出版本、版本最高的目录
        assert_eq!(find_pg_bin_in(&[], &path_dirs[..4], 0, probe).as_deref(), Some(root.join("path-dup17").as_path()));
        // PATH 里只有缺文件或跑不起来的目录：视为找不到
        assert_eq!(find_pg_bin_in(&[], &[root.join("path-psql-only"), root.join("path-broken")], 0, probe), None);
        assert_eq!(find_pg_bin_in(&[], &[], 0, probe), None);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn names_archive_root_matches_dots_and_separators_only() {
        assert!(names_archive_root("."));
        assert!(names_archive_root("./"));
        assert!(names_archive_root(".\\."));
        assert!(!names_archive_root("账套备份"));
        assert!(!names_archive_root("./账套备份"));
    }
}
