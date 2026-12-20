# DataGetTool Rust sidecar

目标：沿用原 Python GUI 和 JSON CLI 的契约，把 CLI sidecar 迁移到 Rust；数据库还原依赖本机客户端工具，不再代理 Python。Python 实现已停止维护，源码归档在仓库的 `archive\python\`。

## 已实现

```text
inspect  --path X.bak
tar      --path X.tar|.tar.gz|.tgz [--out DIR]
ba       --path X.ba_ [--out DIR]   # gzip / 7z
xml      --path X.xml
batch    --type xml|tar|ba --path A [--path B ...] [--out DIR]
instances [--path X.bak]
header   --path X.bak [SQL 连接参数]
restore  --path X.bak|X.dump [连接参数] [--replace] [--positions A,B] [--yes]
pg-info  --path X.dump [--pg-bin DIR]
```

- `inspect`：`.bak` 文件头、MTF 内部版本、备份类型、MSSQLBAK 加密统计判断；
- `tar`：安全解包，拒绝绝对路径/`..`，查找 `.dump`；
- `ba`：gzip / 7z 解压（7z 用 `sevenz-rust2`，解压后按归档清单逐项核对文件数与大小，有缺失即报错而不是静默漏文件；带密码的 7z 不支持，会明确提示），产物自动补 `.bak`；
- `xml`：批量检查/转换 UTF-8（GB18030/Big5/UTF-16），超过 100MB 拆分并复制 `公共档案.xml`；
- `batch`：同类文件批量处理（`--type xml|tar|ba`，可省略并按首个 `--path` 的扩展名推断），按顺序逐个处理，单个文件失败不影响其余文件；输出 `{ ok, action: "batch", type, total, succeeded, failed, out, results: [{ path, ok, result | error }], logs, folders }`，全部成功退出码 `0`，有失败时仍输出汇总 JSON 并以退出码 `2` 结束。指定 `--out` 时每个压缩包解到 `<out>\<压缩包文件名>\`，重名依次加 `_2`、`_3`；XML 一次给出多个文件时，同目录共用一次 UTF-8 转换，每个需要拆分的文件各有 `拆分_<时间>\<文件名>\`，`folders` 给出各目录的转换汇总；
- `instances`：从 Windows 注册表列出本机 SQL Server 实例、服务状态，并判断 `--path` 备份的兼容实例；
- `header`：通过 ODBC 连接 SQL Server，执行 `RESTORE HEADERONLY` / `FILELISTONLY`，输出备份摘要、文件列表并生成还原脚本；
- `restore`：SQL Server `.bak` 通过 `sqlcmd.exe` 执行还原，多个备份集（多年度账套备份）按 `Position` 逐个还原为各自数据库名的库，`--positions A,B` 只还原指定序号（从 1 开始、逗号分隔）的备份集并忽略其余备份集，方案 JSON 带 `backup_count_in_file` 和 `positions`；PostgreSQL `.dump` 通过 `psql.exe` / `pg_restore.exe` 建库并还原；
- `pg-info`：只读取 `.dump` 归档头信息（来源库/版本/TOC 条目等），不连接数据库；
- 输出仍是单行 JSON，退出码 `0` 成功，非 0 失败。

## 运行时依赖

- SQL Server `header`：本机 ODBC Driver 17/18；
- SQL Server `restore`：本机 `sqlcmd.exe`（可通过 `DATAGETTOOL_SQLCMD` 指定）；
- PostgreSQL `restore`：本机 `psql.exe` / `pg_restore.exe`，依次在 `--pg-bin` 指定目录、`C:\Program Files\PostgreSQL\<版本>\bin`、`PATH` 中查找，优先使用与目标服务器同大版本的客户端。

不再需要 `datagettool_cli.py` 作为代理（Python 实现已归档到仓库的 `archive\python\`）。

还原记录默认写在 `datagettool.exe` 同目录的 `DataGetTool-restored.json`（便携版即解压后的 `rust\` 文件夹）；可用环境变量 `DATAGETTOOL_STATE_DIR` 覆盖。旧版本留在 `%LOCALAPPDATA%\DataGetTool` 的记录会在首次读取时自动迁移并删除旧文件。

## 构建与测试

```powershell
$env:Path = "$env:USERPROFILE\.cargo\bin;$env:Path"
cd D:\Code\Projects\DataGetTool\rust
cargo test
cargo build --release
```

产物：

```text
rust\target\release\datagettool.exe
```

## 工具箱接入

Python sidecar 已归档，接入时指定 Rust sidecar：

```powershell
$env:AUDIT_TOOLBOX_DATAGETTOOL_BIN = "D:\Code\Projects\DataGetTool\rust\target\release\datagettool.exe"
```

`audit-engine.ps1` / toolbox engine 会按既有 JSON CLI 协议调用。

## 下一阶段

- 确认 CLI 契约完全一致后，替换工具箱默认 DataGetTool sidecar；
- Tauri 桌面版继续补齐还原记录管理、覆盖策略与异常清理；
- 最终移除 Python GUI 与 Python 运行依赖。
