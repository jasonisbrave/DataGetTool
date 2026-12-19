use chrono::Local;
use encoding_rs::{Encoding, UTF_16BE, UTF_16LE};
use flate2::read::GzDecoder;
use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashMap;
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
        "instances" => command_instances(&args[1..]),
        "header" | "restore" => proxy_python(&args),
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
           xml | instances | header | restore  (proxied to Python CLI)\n\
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

fn sql_commands(path: &Path) -> Value {
    let disk = format!("DISK = {}", tsql_literal(&path.to_string_lossy()));
    json!({
        "connect_hint": "-- 在 SSMS 中连接兼容的 SQL Server 实例后执行：",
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
        "hints": hints(&signature, None, code, min, &encryption, &instances),
        "sql_commands": sql_commands(&path),
        "logs": all_logs
    }))
}

fn command_tar(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("tar 需要 --path"))?;
    let source = require_file(&value, "TAR 文件")?;
    let output = output_dir(args, &source)?;
    let lower = source.file_name().and_then(|name| name.to_str()).unwrap_or("").to_ascii_lowercase();
    let mut logs = Vec::new();
    if lower.ends_with(".tar.gz") || lower.ends_with(".tgz") {
        let file = File::open(&source).map_err(|error| AppError::input(format!("打开 TAR 失败：{error}")))?;
        let decoder = GzDecoder::new(file);
        unpack_tar(decoder, &output, &mut logs)?;
        logs.insert(0, "已解压 gzip 外层".into());
    } else if lower.ends_with(".tar") {
        let file = File::open(&source).map_err(|error| AppError::input(format!("打开 TAR 失败：{error}")))?;
        unpack_tar(file, &output, &mut logs)?;
    } else {
        return Err(AppError::input("只支持 .tar / .tar.gz / .tgz"));
    }
    let mut dumps = Vec::new();
    collect_files(&output, &mut dumps, &|path| path.extension().and_then(|value| value.to_str()).map(|value| value.eq_ignore_ascii_case("dump")).unwrap_or(false));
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

fn output_dir(args: &[String], source: &Path) -> AppResult<PathBuf> {
    let raw = arg_value(args, "--out").unwrap_or_default();
    let output = if raw.is_empty() {
        source.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from("."))
    } else {
        fs::canonicalize(&raw).map(|path| clean_path(path)).map_err(|_| AppError::input(format!("输出目录不存在：{raw}")))?
    };
    if !output.is_dir() {
        return Err(AppError::input(format!("输出目录不存在：{}", output.display())));
    }
    Ok(output)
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
    let base = base_name(&source);
    let extract_dir = output.join(format!("{base}_extracted"));
    let mut logs = vec![format!("文件：{}", source.file_name().and_then(|value| value.to_str()).unwrap_or("")), format!("输出：{}", extract_dir.display())];
    let magic = fs::read(&source).map_err(|error| AppError::input(format!("读取 BA_ 失败：{error}")))?;
    if magic.starts_with(b"\x1f\x8b") {
        fs::create_dir_all(&extract_dir).map_err(|error| AppError::input(format!("创建输出目录失败：{error}")))?;
        let mut decoder = GzDecoder::new(File::open(&source).map_err(|error| AppError::input(error.to_string()))?);
        let mut target = File::create(extract_dir.join(&base)).map_err(|error| AppError::input(error.to_string()))?;
        std::io::copy(&mut decoder, &mut target).map_err(|error| AppError::input(format!("gzip 解压失败：{error}")))?;
        logs.push("检测到 gzip，已解压".into());
    } else if magic.starts_with(b"7z\xbc\xaf\x27\x1c") {
        fs::create_dir_all(&extract_dir).map_err(|error| AppError::input(format!("创建输出目录失败：{error}")))?;
        sevenz_rust::decompress_file(&source, &extract_dir).map_err(|error| AppError::input(format!("7z 解压失败：{error}")))?;
        logs.push("检测到 7z，已解压".into());
    } else {
        return Err(AppError::input(format!("不支持的 .ba_ 文件头：{:02x?}", &magic[..magic.len().min(6)])));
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
    baks.sort();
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

fn line_count(fragment: &str) -> usize {
    let bytes = fragment.as_bytes();
    let mut count = 1usize;
    let mut index = 0usize;
    while index < bytes.len() {
        if bytes[index] == b'>' {
            let mut look = index + 1;
            while look < bytes.len() && bytes[look].is_ascii_whitespace() {
                look += 1;
            }
            if look < bytes.len() && bytes[look] == b'<' {
                count += 1;
            }
        }
        index += 1;
    }
    count
}

fn xml_tag_name(tag: &str) -> String {
    let trimmed = tag.trim_start_matches('<').trim_start();
    trimmed
        .split(|value: char| value.is_whitespace() || value == '/' || value == '>')
        .next()
        .unwrap_or("")
        .to_string()
}

fn top_level_elements(content: &str, inner_start: usize, inner_end: usize) -> Vec<(usize, usize, usize)> {
    let mut elements = Vec::new();
    let mut stack: Vec<String> = Vec::new();
    let mut current_start: Option<usize> = None;
    let mut pos = inner_start;
    while pos < inner_end {
        let Some(relative) = content[pos..inner_end].find('<') else { break; };
        let lt = pos + relative;
        let rest = &content[lt..inner_end];
        if rest.starts_with("<!--") {
            match rest.find("-->") {
                Some(index) => pos = lt + index + 3,
                None => break,
            }
            continue;
        }
        if rest.starts_with("<![CDATA[") {
            match rest.find("]]>") {
                Some(index) => pos = lt + index + 3,
                None => break,
            }
            continue;
        }
        let tag_end = xml_tag_end(content, lt, inner_end);
        let tag = content[lt..tag_end].trim();
        if tag.starts_with("</") {
            if !stack.is_empty() {
                stack.pop();
                if stack.is_empty() {
                    if let Some(start) = current_start.take() {
                        elements.push((start, tag_end, line_count(&content[start..tag_end])));
                    }
                }
            }
            pos = tag_end;
            continue;
        }
        if tag.ends_with("/>") {
            if stack.is_empty() {
                elements.push((lt, tag_end, line_count(&content[lt..tag_end])));
            }
            pos = tag_end;
            continue;
        }
        if stack.is_empty() {
            current_start = Some(lt);
        }
        stack.push(xml_tag_name(tag));
        pos = tag_end;
    }
    elements
}

fn replace_tag_gaps(fragment: &str) -> String {
    let bytes = fragment.as_bytes();
    let mut result = String::with_capacity(fragment.len());
    let mut index = 0usize;
    while index < bytes.len() {
        if bytes[index] == b'>' {
            let mut look = index + 1;
            while look < bytes.len() && bytes[look].is_ascii_whitespace() {
                look += 1;
            }
            if look < bytes.len() && bytes[look] == b'<' {
                result.push_str(">\n<");
                index = look;
                continue;
            }
        }
        let char_len = fragment[index..].chars().next().map(|value| value.len_utf8()).unwrap_or(1);
        result.push_str(&fragment[index..index + char_len]);
        index += char_len;
    }
    result
}

fn split_large_xml(path: &Path, output_dir: &Path, logs: &mut Vec<String>, max_lines: usize, min_lines: usize) -> (Vec<String>, Option<String>) {
    let mut content = match fs::read_to_string(path) {
        Ok(content) => content,
        Err(error) => return (Vec::new(), Some(format!("读取文件失败：{error}"))),
    };
    if content.starts_with('\u{feff}') {
        content = content.trim_start_matches('\u{feff}').to_string();
    }
    let (declaration, declaration_end) = if content.starts_with("<?xml") {
        match content.find("?>") {
            Some(index) => {
                let original = &content[..index + 2];
                let replaced = Regex::new(r#"(?i)encoding\s*=\s*["'][^"']+["']"#)
                    .unwrap()
                    .replace(original, "encoding=\"utf-8\"")
                    .to_string();
                (replaced, index + 2)
            }
            None => ("<?xml version=\"1.0\" encoding=\"utf-8\"?>".to_string(), 0),
        }
    } else {
        ("<?xml version=\"1.0\" encoding=\"utf-8\"?>".to_string(), 0)
    };
    let mut root_start = declaration_end;
    while root_start < content.len() && content.as_bytes()[root_start].is_ascii_whitespace() {
        root_start += 1;
    }
    if root_start >= content.len() || content.as_bytes()[root_start] != b'<' {
        return (Vec::new(), Some("无法找到根元素".into()));
    }
    let root_open_end = xml_tag_end(&content, root_start, content.len());
    let root_open_tag = &content[root_start..root_open_end];
    let root_name = xml_tag_name(root_open_tag);
    if root_name.is_empty() {
        return (Vec::new(), Some("无法解析根标签名".into()));
    }
    let root_close_tag = format!("</{root_name}>");
    let Some(root_close_pos) = content.rfind(&root_close_tag) else {
        return (Vec::new(), Some("无法找到根闭标签".into()));
    };
    let elements = top_level_elements(&content, root_open_end, root_close_pos);
    if elements.is_empty() {
        return (Vec::new(), Some("未找到一级子元素".into()));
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
        output.push_str(root_open_tag);
        output.push('\n');
        for (start, end) in chunk {
            output.push_str(&replace_tag_gaps(&content[*start..*end]));
            output.push('\n');
        }
        output.push_str(&root_close_tag);
        output.push('\n');
        if let Err(error) = fs::write(&target, output) {
            return (split_files, Some(format!("写入子文件失败：{error}")));
        }
        split_files.push(target.to_string_lossy().to_string());
        logs.push(format!("已生成：{}", target.file_name().and_then(|value| value.to_str()).unwrap_or("")));
    }
    (split_files, None)
}

fn command_xml(args: &[String]) -> AppResult<Value> {
    let value = arg_value(args, "--path").ok_or_else(|| AppError::input("xml 需要 --path"))?;
    let source = require_file(&value, "XML 文件")?;
    let folder = source.parent().map(Path::to_path_buf).ok_or_else(|| AppError::input("无法确定 XML 所在目录"))?;
    let mut xml_files: Vec<PathBuf> = fs::read_dir(&folder)
        .map_err(|error| AppError::input(format!("读取目录失败：{error}")))?
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| path.is_file() && path.extension().and_then(|value| value.to_str()).map(|value| value.eq_ignore_ascii_case("xml")).unwrap_or(false))
        .collect();
    xml_files.sort();
    let mut logs = vec![
        format!("文件：{}", source.file_name().and_then(|value| value.to_str()).unwrap_or("")),
        format!("目录：{}", folder.display()),
        format!("发现 {} 个 XML", xml_files.len()),
    ];
    let mut non_utf8 = Vec::new();
    for path in &xml_files {
        let (is_utf8, has_bom, declared) = check_xml_utf8(path);
        let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("");
        logs.push(format!(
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
    let mut file_to_split = source.clone();
    if !non_utf8.is_empty() {
        let target_folder = folder.join(format!("UTF8转换_{}", Local::now().format("%Y%m%d_%H%M%S")));
        fs::create_dir_all(&target_folder).map_err(|error| AppError::input(format!("创建转换目录失败：{error}")))?;
        for path in &xml_files {
            let target = target_folder.join(path.file_name().unwrap_or_default());
            let name = path.file_name().and_then(|value| value.to_str()).unwrap_or("");
            match convert_xml_to_utf8(path, &target) {
                Ok(encoding) => logs.push(format!("转换 {name}：成功（{encoding}）")),
                Err(error) => logs.push(format!("转换 {name}：失败：{error}")),
            }
        }
        file_to_split = target_folder.join(source.file_name().unwrap_or_default());
        converted_folder = Some(target_folder);
    }
    let size = fs::metadata(&file_to_split).map(|value| value.len()).unwrap_or(0);
    let threshold_mb = env::var("DATAGETTOOL_XML_SPLIT_MB").ok().and_then(|value| value.parse::<u64>().ok()).unwrap_or(100);
    let max_lines = env::var("DATAGETTOOL_XML_MAX_LINES").ok().and_then(|value| value.parse::<usize>().ok()).unwrap_or(2_500_000);
    let min_lines = env::var("DATAGETTOOL_XML_MIN_LINES").ok().and_then(|value| value.parse::<usize>().ok()).unwrap_or(1_000_000);
    let mut split_folder: Option<PathBuf> = None;
    let mut split_files = Vec::new();
    let mut copied_files = Vec::new();
    if size > threshold_mb * 1024 * 1024 {
        let target_folder = converted_folder.clone().unwrap_or_else(|| folder.clone()).join(format!("拆分_{}", Local::now().format("%Y%m%d_%H%M%S")));
        fs::create_dir_all(&target_folder).map_err(|error| AppError::input(format!("创建拆分目录失败：{error}")))?;
        let (files, error) = split_large_xml(&file_to_split, &target_folder, &mut logs, max_lines, min_lines);
        if let Some(error) = error {
            logs.push(format!("拆分失败：{error}"));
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
                            logs.push("已复制 公共档案.xml 到拆分文件夹".into());
                        }
                        Err(error) => logs.push(format!("复制 公共档案.xml 到拆分文件夹失败：{error}")),
                    }
                } else {
                    logs.push("同目录没有 公共档案.xml，拆分文件夹不附带".into());
                }
            }
        }
        split_folder = Some(target_folder);
    } else {
        logs.push(format!("{:.1}MB，未超过 {threshold_mb}MB，无需拆分", size as f64 / 1024.0 / 1024.0));
    }
    Ok(json!({
        "ok": true,
        "action": "xml",
        "folder": folder.to_string_lossy(),
        "converted_folder": converted_folder.map(|path| path.to_string_lossy().to_string()),
        "split_folder": split_folder.map(|path| path.to_string_lossy().to_string()),
        "split_files": split_files,
        "copied_files": copied_files,
        "non_utf8": non_utf8.iter().filter_map(|path| path.file_name().and_then(|value| value.to_str())).collect::<Vec<_>>(),
        "logs": logs
    }))
}

fn proxy_python(args: &[String]) -> AppResult<Value> {
    let script = env::var("DATAGETTOOL_PY_CLI").ok().map(PathBuf::from).or_else(|| {
        let exe = env::current_exe().ok()?;
        for parent in exe.ancestors().skip(1) {
            let candidate = parent.join("datagettool_cli.py");
            if candidate.is_file() {
                return Some(candidate);
            }
        }
        None
    });
    let script = script.ok_or_else(|| AppError::internal("xml/instances/header/restore 暂需 Python 代理：找不到 datagettool_cli.py，请设置 DATAGETTOOL_PY_CLI"))?;
    let python = env::var("DATAGETTOOL_PYTHON").unwrap_or_else(|_| {
        ["C:\\Python314\\python.exe", "C:\\Python313\\python.exe", "C:\\Python312\\python.exe"]
            .iter()
            .find(|candidate| Path::new(candidate).is_file())
            .map(|candidate| candidate.to_string())
            .unwrap_or_else(|| "python".into())
    });
    let output = Command::new(&python)
        .arg(&script)
        .args(args)
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .output()
        .map_err(|error| AppError::internal(format!("启动 Python 代理失败：{error}")))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        let message = if stderr.is_empty() { format!("Python 代理退出码：{:?}", output.status.code().unwrap_or_default()) } else { stderr };
        return Err(AppError { code: "INTERNAL", message, exit_code: output.status.code().unwrap_or(5) as u8 });
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let line = stdout.lines().rev().find(|line| !line.trim().is_empty()).unwrap_or("").trim();
    serde_json::from_str::<Value>(line).map_err(|error| AppError::internal(format!("Python 代理输出不是 JSON：{error}")))
}
