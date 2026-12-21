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
    fs::write(&path, minimal_mtf_bytes()).unwrap();

    let value = run(&["inspect", "--path", path.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["format"], "MTF");
    assert_eq!(value["version"], "SQL Server 2022");
    assert_eq!(value["version_code"], 957);
    assert_eq!(value["backup_type"], "完整备份 (Full)");
}

/// 只够 `inspect` 识别出格式、版本和备份类型的最小 MTF 文件（没有真实备份集，连不上实例是预期的）。
fn minimal_mtf_bytes() -> Vec<u8> {
    let mut bytes = vec![0u8; 8192];
    bytes[0..4].copy_from_slice(b"TAPE");
    bytes[4..8].copy_from_slice(b"MSCI");
    bytes[176..178].copy_from_slice(&957i16.to_le_bytes());
    bytes[3750] = b'D';
    bytes
}

/// `--positions` 写错时必须在连接实例之前就按输入错误退出：地址故意不可达，若先去连接会等到登录超时并以退出码 6 失败。
#[test]
fn restore_rejects_bad_positions_before_connecting() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("sample.bak");
    fs::write(&path, minimal_mtf_bytes()).unwrap();
    for bad in ["", "0", "a", "-1", "1,,2", "1,"] {
        let started = std::time::Instant::now();
        let (status, value) = run_status_with_env(
            &["restore", "--path", path.to_str().unwrap(), "--server", "192.0.2.1,1", "--auth", "windows", "--timeout", "5", "--positions", bad],
            &[],
        );
        assert_eq!(status.code(), Some(2), "{bad:?}: {value}");
        assert_eq!(value["ok"], false, "{bad:?}: {value}");
        assert_eq!(value["error"]["code"], "INVALID_INPUT", "{bad:?}: {value}");
        assert!(started.elapsed() < std::time::Duration::from_secs(4), "{bad:?}: 不应等待连接超时，耗时 {:?}", started.elapsed());
    }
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

#[test]
fn tar_named_tar_but_gzip_is_detected_by_magic() {
    let dir = tempfile::tempdir().unwrap();
    let archive_path = dir.path().join("plain.tar");
    make_tar_gz(&archive_path, b"dump");
    let output_dir = dir.path().join("out");
    fs::create_dir_all(&output_dir).unwrap();
    let value = run(&["tar", "--path", archive_path.to_str().unwrap(), "--out", output_dir.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["dump_files"].as_array().unwrap().len(), 1);
    assert!(output_dir.join("nested/x.dump").is_file());
    let logs: Vec<&str> = value["logs"].as_array().unwrap().iter().map(|line| line.as_str().unwrap()).collect();
    assert_eq!(logs[0], "文件头是 gzip 压缩包，已按压缩包解开", "{logs:?}");
}

#[test]
fn tar_gz_name_with_plain_tar_inside_is_rejected_with_a_clear_message() {
    let dir = tempfile::tempdir().unwrap();
    let source_dir = tempfile::tempdir().unwrap();
    fs::write(source_dir.path().join("x.dump"), b"dump").unwrap();
    let archive_path = dir.path().join("fake.tar.gz");
    let mut builder = tar::Builder::new(fs::File::create(&archive_path).unwrap());
    builder.append_dir_all("nested", source_dir.path()).unwrap();
    builder.finish().unwrap();
    let output_dir = dir.path().join("out");
    fs::create_dir_all(&output_dir).unwrap();
    let (status, value) = run_status_with_env(&["tar", "--path", archive_path.to_str().unwrap(), "--out", output_dir.to_str().unwrap()], &[]);
    assert_eq!(status.code(), Some(2), "{value}");
    assert_eq!(value["ok"], false);
    assert!(value["error"]["message"].as_str().unwrap().contains("文件头不是 gzip"), "{value}");
    assert!(!output_dir.join("nested").exists(), "拒绝时不应该解出任何文件");
}

#[test]
fn ba_logs_one_diagnostic_line_per_backup() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("x.ba_");
    write_gzip(&path, b"backup bytes");
    let output_dir = dir.path().join("out");
    fs::create_dir_all(&output_dir).unwrap();
    let value = run(&["ba", "--path", path.to_str().unwrap(), "--out", output_dir.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    let logs: Vec<String> = value["logs"].as_array().unwrap().iter().map(|line| line.as_str().unwrap().to_string()).collect();
    let diagnostic: Vec<&String> = logs.iter().filter(|line| line.starts_with("  x.bak：")).collect();
    assert_eq!(diagnostic.len(), 1, "{logs:?}");
    assert!(diagnostic[0].contains("未识别 SQL Server 版本（—），"), "{diagnostic:?}");
}

/// fixtures/multi_year_set.ba_ 里“账套备份/”下的文件及其内容（`.txt` 解压后按规则补了 `.bak`）；生成方式见 fixtures/README.md。
fn multi_year_fixture_files() -> Vec<(String, Vec<u8>)> {
    let mut files: Vec<(String, Vec<u8>)> = [2015, 2016, 2017]
        .into_iter()
        .map(|year| {
            let text = (0..1500).map(|index| format!("{year} 账套备份数据 {index:06} ABCDEFGH\n")).collect::<String>();
            (format!("{year}/UFDATA_003_{year}.bak"), text.into_bytes())
        })
        .collect();
    files.push((
        "说明.txt.bak".to_string(),
        "用友 U8 多年度账套备份说明\n2015、2016、2017 三个年度各一个 .bak。\n".as_bytes().to_vec(),
    ));
    files
}

fn collect_relative_files(dir: &std::path::Path, prefix: &str, out: &mut Vec<(String, Vec<u8>)>) {
    for entry in fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        let name = format!("{prefix}{}", entry.file_name().to_string_lossy());
        if path.is_dir() {
            collect_relative_files(&path, &format!("{name}/"), out);
        } else {
            out.push((name, fs::read(&path).unwrap()));
        }
    }
}

/// 多年度 7z 备份集的目录条目夹在文件中间；旧解压库会不报错地漏掉最后两个文件，所以逐字节比对。
#[test]
fn ba_7z_multi_year_set_extracts_every_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("多年度账套备份.ba_");
    fs::write(&path, include_bytes!("fixtures/multi_year_set.ba_")).unwrap();
    let value = run(&["ba", "--path", path.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    let mut actual = Vec::new();
    collect_relative_files(&std::path::PathBuf::from(value["output_dir"].as_str().unwrap()).join("账套备份"), "", &mut actual);
    let mut expected = multi_year_fixture_files();
    actual.sort();
    expected.sort();
    assert_eq!(actual, expected);
    let baks: Vec<String> = value["bak_files"].as_array().unwrap().iter().map(|item| item.as_str().unwrap().to_string()).collect();
    assert_eq!(baks.len(), 4, "{baks:?}");
    let logs: Vec<&str> = value["logs"].as_array().unwrap().iter().map(|line| line.as_str().unwrap()).collect();
    assert!(logs.contains(&"检测到 7z，已解压"));
    assert!(logs.contains(&"已按归档清单核对，4 个文件完整"), "{logs:?}");
    // 同一文件重复处理：已有产物被覆盖，结果不变。
    let again = run(&["ba", "--path", path.to_str().unwrap()]);
    assert_eq!(again["bak_files"], value["bak_files"]);
}

fn run_status_with_env(args: &[&str], envs: &[(&str, &str)]) -> (std::process::ExitStatus, Value) {
    let mut command = Command::new(env!("CARGO_BIN_EXE_datagettool"));
    command.args(args);
    for (key, value) in envs {
        command.env(key, value);
    }
    let output = command.output().expect("run datagettool");
    let value = serde_json::from_slice(&output.stdout).expect("json stdout");
    (output.status, value)
}

fn clean_path(path: &std::path::Path) -> std::path::PathBuf {
    let text = path.canonicalize().unwrap().to_string_lossy().to_string();
    std::path::PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text).to_string())
}

fn make_tar_gz(path: &std::path::Path, bytes: &[u8]) {
    let source_dir = tempfile::tempdir().unwrap();
    fs::write(source_dir.path().join("x.dump"), bytes).unwrap();
    let file = fs::File::create(path).unwrap();
    let encoder = GzEncoder::new(file, Compression::default());
    let mut builder = tar::Builder::new(encoder);
    builder.append_dir_all("nested", source_dir.path()).unwrap();
    builder.finish().unwrap();
    let encoder = builder.into_inner().unwrap();
    encoder.finish().unwrap();
}

fn write_gzip(path: &std::path::Path, bytes: &[u8]) {
    let mut encoder = GzEncoder::new(fs::File::create(path).unwrap(), Compression::default());
    encoder.write_all(bytes).unwrap();
    encoder.finish().unwrap();
}

#[test]
fn batch_xml_shares_one_conversion_folder_and_isolates_splits() {
    let dir = tempfile::tempdir().unwrap();
    let rows: String = (0..12)
        .map(|index| format!("<item><id>{index}</id><nested><a>1</a><b/></nested></item>"))
        .collect();
    let text = format!("<?xml version=\"1.0\" encoding=\"gbk\"?><root><header><name>中文</name></header>{rows}<tail/></root>");
    for name in ["a.xml", "b.xml"] {
        let (bytes, _, _) = encoding_rs::GBK.encode(&text);
        fs::write(dir.path().join(name), &bytes).unwrap();
    }
    let a = dir.path().join("a.xml");
    let b = dir.path().join("b.xml");
    let value = run_with_env(
        &["batch", "--type", "xml", "--path", a.to_str().unwrap(), "--path", b.to_str().unwrap()],
        &[
            ("DATAGETTOOL_XML_SPLIT_MB", "0"),
            ("DATAGETTOOL_XML_MAX_LINES", "30"),
            ("DATAGETTOOL_XML_MIN_LINES", "10"),
        ],
    );
    assert_eq!(value["ok"], true);
    assert_eq!(value["type"], "xml");
    assert_eq!(value["total"], 2);
    assert_eq!(value["succeeded"], 2);
    assert_eq!(value["failed"], 0);
    let entries: Vec<String> = fs::read_dir(dir.path()).unwrap().map(|entry| entry.unwrap().file_name().to_string_lossy().to_string()).collect();
    let converted: Vec<&String> = entries.iter().filter(|name| name.starts_with("UTF8转换_")).collect();
    assert_eq!(converted.len(), 1);
    let split_dirs: Vec<String> = fs::read_dir(dir.path().join(converted[0]))
        .unwrap()
        .map(|entry| entry.unwrap().file_name().to_string_lossy().to_string())
        .filter(|name| name.starts_with("拆分_"))
        .collect();
    assert_eq!(split_dirs.len(), 1);
    let split_root = dir.path().join(converted[0]).join(&split_dirs[0]);
    assert!(split_root.join("a").is_dir());
    assert!(split_root.join("b").is_dir());
    let results = value["results"].as_array().unwrap();
    for (index, stem) in ["a", "b"].iter().enumerate() {
        assert_eq!(results[index]["ok"], true);
        let result = &results[index]["result"];
        let split_folder = result["split_folder"].as_str().unwrap();
        assert_eq!(std::path::Path::new(split_folder).file_name().and_then(|value| value.to_str()), Some(*stem));
        let files = result["split_files"].as_array().unwrap();
        assert!(files.len() > 1);
        for file in files {
            let file_path = std::path::Path::new(file.as_str().unwrap());
            assert_eq!(file_path.parent(), Some(std::path::Path::new(split_folder)));
        }
        let logs = result["logs"].as_array().unwrap();
        assert!(logs.iter().all(|line| !line.as_str().unwrap().starts_with("发现 ")));
    }
    let folders = value["folders"].as_array().unwrap();
    assert_eq!(folders.len(), 1);
    assert_eq!(folders[0]["non_utf8"], serde_json::json!(["a.xml", "b.xml"]));
}

#[test]
fn batch_xml_multi_selection_uses_stem_subfolder_for_the_only_split() {
    let dir = tempfile::tempdir().unwrap();
    let big = dir.path().join("big.xml");
    let small = dir.path().join("small.xml");
    let rows: String = (0..12)
        .map(|index| format!("<item><id>{index}</id><nested><a>1</a><b/></nested></item>"))
        .collect();
    fs::write(&big, format!("<?xml version=\"1.0\" encoding=\"UTF-8\"?><root><header><name>x</name></header>{rows}<tail/></root>")).unwrap();
    fs::write(&small, "").unwrap();
    let value = run_with_env(
        &["batch", "--type", "xml", "--path", big.to_str().unwrap(), "--path", small.to_str().unwrap()],
        &[
            ("DATAGETTOOL_XML_SPLIT_MB", "0"),
            ("DATAGETTOOL_XML_MAX_LINES", "30"),
            ("DATAGETTOOL_XML_MIN_LINES", "10"),
        ],
    );
    assert_eq!(value["ok"], true);
    let results = value["results"].as_array().unwrap();
    let big_result = &results[0]["result"];
    let split_folder = big_result["split_folder"].as_str().unwrap();
    assert_eq!(std::path::Path::new(split_folder).file_name().and_then(|value| value.to_str()), Some("big"));
    let split_files = big_result["split_files"].as_array().unwrap();
    assert!(split_files.len() > 1);
    for file in split_files {
        let path = std::path::Path::new(file.as_str().unwrap());
        assert_eq!(path.parent(), Some(std::path::Path::new(split_folder)));
        assert!(path.file_name().unwrap().to_str().unwrap().starts_with("big_part"));
    }
    let small_result = &results[1]["result"];
    assert!(small_result["split_files"].as_array().unwrap().is_empty());
    assert!(small_result["split_folder"].is_null());
}

#[test]
fn batch_tar_gives_each_archive_a_private_folder_with_out() {
    let dir = tempfile::tempdir().unwrap();
    let a = dir.path().join("a.tar.gz");
    let b = dir.path().join("b.tar.gz");
    make_tar_gz(&a, b"dump-a");
    make_tar_gz(&b, b"dump-b");
    let out = dir.path().join("out");
    fs::create_dir_all(&out).unwrap();
    let value = run(&["batch", "--type", "tar", "--path", a.to_str().unwrap(), "--path", b.to_str().unwrap(), "--out", out.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert!(out.join("a").join("nested").join("x.dump").is_file());
    assert!(out.join("b").join("nested").join("x.dump").is_file());
    let results = value["results"].as_array().unwrap();
    for (index, stem) in ["a", "b"].iter().enumerate() {
        let output = results[index]["result"]["output_dir"].as_str().unwrap();
        assert_eq!(std::path::Path::new(output), clean_path(&out.join(stem)).as_path());
    }
}

#[test]
fn batch_ba_same_stem_from_different_folders_gets_suffix() {
    let dir = tempfile::tempdir().unwrap();
    let dir1 = dir.path().join("dir1");
    let dir2 = dir.path().join("dir2");
    fs::create_dir_all(&dir1).unwrap();
    fs::create_dir_all(&dir2).unwrap();
    let first = dir1.join("x.ba_");
    let second = dir2.join("x.ba_");
    write_gzip(&first, b"one");
    write_gzip(&second, b"two");
    let out = dir.path().join("out");
    fs::create_dir_all(&out).unwrap();
    let value = run(&["batch", "--type", "ba", "--path", first.to_str().unwrap(), "--path", second.to_str().unwrap(), "--out", out.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert!(out.join("x").join("x_extracted").join("x.bak").is_file());
    assert!(out.join("x_2").join("x_extracted").join("x.bak").is_file());
}

#[test]
fn batch_continues_after_failure() {
    let dir = tempfile::tempdir().unwrap();
    let good = dir.path().join("good.ba_");
    let bad = dir.path().join("bad.ba_");
    write_gzip(&good, b"backup bytes");
    fs::write(&bad, b"garbage").unwrap();
    let (status, value) = run_status_with_env(
        &["batch", "--type", "ba", "--path", good.to_str().unwrap(), "--path", bad.to_str().unwrap()],
        &[],
    );
    assert_eq!(status.code(), Some(2));
    assert_eq!(value["ok"], false);
    assert_eq!(value["succeeded"], 1);
    assert_eq!(value["failed"], 1);
    let results = value["results"].as_array().unwrap();
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["ok"], false);
    assert_eq!(results[1]["error"]["code"], "INVALID_INPUT");
    assert!(!results[1]["error"]["message"].as_str().unwrap().is_empty());
}

#[test]
fn batch_rejects_mixed_types() {
    let dir = tempfile::tempdir().unwrap();
    let a = dir.path().join("a.xml");
    let b = dir.path().join("b.bak");
    fs::write(&a, "<root/>").unwrap();
    fs::write(&b, "x").unwrap();
    let (status, value) = run_status_with_env(
        &["batch", "--type", "xml", "--path", a.to_str().unwrap(), "--path", b.to_str().unwrap()],
        &[],
    );
    assert_eq!(status.code(), Some(2));
    assert_eq!(value["ok"], false);
    assert_eq!(value["error"]["code"], "INVALID_INPUT");
    assert!(value["error"]["message"].as_str().unwrap().contains("b.bak"));
}

#[test]
fn batch_type_defaults_to_first_path_extension() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("x.ba_");
    write_gzip(&path, b"backup bytes");
    let value = run(&["batch", "--path", path.to_str().unwrap()]);
    assert_eq!(value["ok"], true);
    assert_eq!(value["type"], "ba");
    assert_eq!(value["succeeded"], 1);
    assert!(dir.path().join("x_extracted").join("x.bak").is_file());
}

#[test]
fn xml_single_command_output_unchanged() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("gbk.xml");
    let text = "<?xml version=\"1.0\" encoding=\"gbk\"?><root>中文</root>";
    let (bytes, _, _) = encoding_rs::GBK.encode(text);
    fs::write(&path, &bytes).unwrap();
    let value = run_with_env(&["xml", "--path", path.to_str().unwrap()], &[("DATAGETTOOL_XML_SPLIT_MB", "100")]);
    assert_eq!(value["ok"], true);
    assert!(value["converted_folder"].is_string());
    let logs = value["logs"].as_array().unwrap();
    assert!(logs[0].as_str().unwrap().starts_with("文件："));
    assert!(logs[1].as_str().unwrap().starts_with("目录："));
    assert!(logs[2].as_str().unwrap().starts_with("发现 "));
}
