# DataGetTool Rust sidecar（第一阶段）

目标：保留现有 Python GUI 和 JSON CLI 契约，先迁移 **文件处理类** 命令到 Rust，后续再迁数据库还原。

## 已实现

```text
inspect  --path X.bak
tar      --path X.tar|.tar.gz|.tgz [--out DIR]
ba       --path X.ba_ [--out DIR]   # gzip / 7z
```

- `inspect`：`.bak` 文件头、MTF 内部版本、备份类型、MSSQLBAK 加密统计判断；
- `tar`：安全解包，拒绝绝对路径/`..`，查找 `.dump`；
- `ba`：gzip / 7z 解压，产物自动补 `.bak`；
- `xml`：批量检查/转换 UTF-8（GB18030/Big5/UTF-16），超过 100MB 拆分并复制 `公共档案.xml`；
- `instances`：从 Windows 注册表列出本机 SQL Server 实例、服务状态，并判断 `--path` 备份的兼容实例；
- 输出仍是单行 JSON，退出码 `0` 成功，非 0 失败。

## 暂仍代理 Python

```text
header
restore
```

这些命令通过 `datagettool_cli.py` 代理，保持工具箱现有行为。  
代理查找顺序：

1. `DATAGETTOOL_PY_CLI` 指定的脚本；
2. 从当前可执行文件向上查找 `datagettool_cli.py`；
3. Python 命令用 `DATAGETTOOL_PYTHON` 指定，缺省 `python`。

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

当前 Python sidecar 仍是默认。接入 Rust sidecar 时设置：

```powershell
$env:AUDIT_TOOLBOX_DATAGETTOOL_BIN = "D:\Code\Projects\DataGetTool\rust\target\release\datagettool.exe"
```

`audit-engine.ps1` / toolbox engine 会按既有 JSON CLI 协议调用。

## 下一阶段

- Rust 实现 SQL Server 备份头（`header`）与还原（`restore`）；
- Rust 实现 PostgreSQL 归档还原；
- 确认 CLI 契约完全一致后，再替换工具箱默认 DataGetTool sidecar。
