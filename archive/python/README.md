# 旧版 Python 实现（已归档）

本目录是 DataGetTool 迁移到 Rust + Tauri 之前的 Python 实现，2026-12-19 起停止维护，仅作参考保留。

| 文件 | 说明 |
| --- | --- |
| `DataGetTool.py` | tkinter 图形界面 |
| `datagettool_core.py` | 核心逻辑：`.bak` 诊断、SQL Server 备份头与还原、PostgreSQL 还原、TAR / `.ba_` / XML 处理 |
| `datagettool_cli.py` | JSON CLI sidecar（契约已由 `rust\datagettool.exe` 接管） |
| `DataGetTool.spec` | PyInstaller 打包配方：`python -m PyInstaller DataGetTool.spec` |
| `pyproject.toml` | 包元数据与 pytest 配置 |
| `tests/` | pytest 单元测试 |

- 当前版本（便携版界面、Rust sidecar 及其测试）在仓库的 `desktop\`、`rust\` 目录，不依赖本目录中的任何文件。
- 归档前的「批量处理同类文件」「`.ba_` 解出多个 `.bak` 后接续批量处理」等功能没有回移植到这里。
- 需要查阅或临时运行时：Python 3.12+；SQL Server 功能需要 `pyodbc`，7z 格式的 `.ba_` 需要 `py7zr`。

```powershell
cd D:\Code\Projects\DataGetTool\archive\python
python -m pytest tests -q
python DataGetTool.py
```
