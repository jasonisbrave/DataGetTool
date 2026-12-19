use flate2::write::GzEncoder;
use flate2::Compression;
use serde_json::Value;
use std::fs;
use std::io::Write;
use std::process::Command;

fn run_with_env(args: &[&str], envs: &[(&str, &str)]) -> Value {
    let mut command = Command::new(env!("CARGO_BIN_EXE_datagettool"));
    command.args(args);
    for (key, value) in envs {
        command.env(key, value);
    }
    let output = command.output().expect("run datagettool");
    assert!(
        output.status.success(),
        "status={:?} stdout={} stderr={}",
        output.status,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).expect("json stdout")
}

fn run(args: &[&str]) -> Value {
    run_with_env(args, &[])
}

#[test]
fn inspect_unknown_bak_returns_json() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("notbak.bak");
    fs::write(&path, b"hello").unwrap();
    let value = run(&["inspect", "--path", path.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["format"], "unknown");
    assert_eq!(value["backup_type"], "未知类型");
}

#[test]
fn tar_gz_extracts_dump() {
    let dir = tempfile::tempdir().unwrap();
    let source_dir = dir.path().join("src");
    fs::create_dir_all(&source_dir).unwrap();
    fs::write(source_dir.join("x.dump"), b"dump").unwrap();
    let archive_path = dir.path().join("sample.tar.gz");
    let file = fs::File::create(&archive_path).unwrap();
    let encoder = GzEncoder::new(file, Compression::default());
    let mut builder = tar::Builder::new(encoder);
    builder.append_dir_all("nested", &source_dir).unwrap();
    builder.finish().unwrap();
    let encoder = builder.into_inner().unwrap();
    encoder.finish().unwrap();

    let output_dir = dir.path().join("out");
    fs::create_dir_all(&output_dir).unwrap();
    let value = run(&["tar", "--path", archive_path.to_str().unwrap(), "--out", output_dir.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["dump_files"].as_array().unwrap().len(), 1);
    assert!(output_dir.join("nested/x.dump").is_file());
}

#[test]
fn inspect_mtf_reads_sql_version_and_backup_type() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("sample.bak");
    let mut bytes = vec![0u8; 8192];
    bytes[0..4].copy_from_slice(b"TAPE");
    bytes[4..8].copy_from_slice(b"MSCI");
    bytes[176..178].copy_from_slice(&957i16.to_le_bytes());
    bytes[3750] = b'D';
    fs::write(&path, bytes).unwrap();

    let value = run(&["inspect", "--path", path.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["format"], "MTF");
    assert_eq!(value["version"], "SQL Server 2022");
    assert_eq!(value["version_code"], 957);
    assert_eq!(value["backup_type"], "完整备份 (Full)");
}

#[test]
fn xml_gbk_is_converted() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("gbk.xml");
    let text = "<?xml version=\"1.0\" encoding=\"gbk\"?><root>中文</root>";
    let (bytes, _, _) = encoding_rs::GBK.encode(text);
    fs::write(&path, &bytes).unwrap();
    let value = run_with_env(
        &["xml", "--path", path.to_str().unwrap()],
        &[("DATAGETTOOL_XML_SPLIT_MB", "100")],
    );
    assert_eq!(value["ok"], true);
    assert_eq!(value["non_utf8"], serde_json::json!(["gbk.xml"]));
    let converted = value["converted_folder"].as_str().unwrap();
    let converted_text = fs::read_to_string(std::path::Path::new(converted).join("gbk.xml")).unwrap();
    assert!(converted_text.contains("中文"));
    assert!(converted_text.contains("encoding=\"utf-8\""));
}

#[test]
fn xml_large_file_is_split_without_losing_elements() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("big.xml");
    let rows: String = (0..12)
        .map(|index| format!("<item><id>{index}</id><nested><a>1</a><b/></nested></item>"))
        .collect();
    fs::write(&path, format!("<?xml version=\"1.0\" encoding=\"UTF-8\"?><root><header><name>x</name></header>{rows}<tail/></root>")).unwrap();
    let value = run_with_env(
        &["xml", "--path", path.to_str().unwrap()],
        &[
            ("DATAGETTOOL_XML_SPLIT_MB", "0"),
            ("DATAGETTOOL_XML_MAX_LINES", "30"),
            ("DATAGETTOOL_XML_MIN_LINES", "10"),
        ],
    );
    assert_eq!(value["ok"], true);
    let files = value["split_files"].as_array().unwrap();
    assert!(files.len() > 1);
    let mut ids = Vec::new();
    for file in files {
        let text = fs::read_to_string(file.as_str().unwrap()).unwrap();
        assert!(text.contains("<root>"));
        assert!(text.contains("</root>"));
        ids.extend(text.split("<id>").skip(1).map(|part| part.split('<').next().unwrap().to_string()));
    }
    assert_eq!(ids, (0..12).map(|value| value.to_string()).collect::<Vec<_>>());
}

#[test]
fn ba_gzip_creates_bak() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("x.ba_");
    let mut encoder = GzEncoder::new(fs::File::create(&path).unwrap(), Compression::default());
    encoder.write_all(b"backup bytes").unwrap();
    encoder.finish().unwrap();
    let output_dir = dir.path().join("out");
    fs::create_dir_all(&output_dir).unwrap();
    let value = run(&["ba", "--path", path.to_str().unwrap(), "--out", output_dir.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert!(output_dir.join("x_extracted/x.bak").is_file());
}
