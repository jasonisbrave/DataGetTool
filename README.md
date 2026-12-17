# DataGetTool

一个 Windows 桌面小工具（Python + Tkinter 图形界面），用于处理数据备份与导出文件的常用前置工作。
**单一版本，不再区分 stable / beta**：业务逻辑全部在 `datagettool_core.py`，`DataGetTool.py` 只是界面。

## 功能

- **SQL Server 备份诊断**：识别 `.bak` 的格式与来源版本（覆盖 SQL Server 6.0 – 2025），列出本机 SQL Server 实例并标出哪些实例能读取该备份，给出可直接执行的 `RESTORE HEADERONLY / FILELISTONLY` 语句和还原模板
- **压缩 / 加密备份（`MSSQLBAK` 头）**：SQL Server 2022 起用 `WITH COMPRESSION` / `WITH ENCRYPTION` 生成的备份，版本号在压缩块内。工具会说明它只能还原到 2022+ 实例，低版本实例报 `Msg 3241`（第三方采集工具显示为 `SQLSTATE = 37000`），并可通过 SQL Server 实例读取备份头
- **读取备份头并生成还原脚本**：连接实例执行 `RESTORE HEADERONLY / FILELISTONLY`，先核对实例版本够不够，把 ODBC 报错翻译成中文提示，按 `FILELISTONLY` 结果生成 `RESTORE DATABASE … WITH MOVE` 脚本（写到备份文件旁边）
- **TAR 解包还原**：`.tar` / `.tar.gz` / `.tgz` 解包还原出 `.dump` 文件
- **.ba_ 文件处理**：自动识别 gzip / 7z，解压后添加 `.bak` 后缀并识别版本
- **XML 编码检查与转换**：检查所在文件夹内所有 XML 是否 UTF-8，非 UTF-8 的批量转换到同级新文件夹；超过 100MB 的 XML 自动拆分为多个子文件（100 万–250 万行/个，保持一级子元素完整），并把同目录的 `公共档案.xml` 复制进拆分文件夹，便于直接取数

把文件拖到 exe 图标上（或命令行传入路径）会自动开始处理。

## 压缩备份（MSSQLBAK）是怎么回事

| 文件头 | 含义 | 能读取的实例 |
| --- | --- | --- |
| `TAPE` | 未压缩的 MTF 备份，可直接读出版本号 | 任何不低于来源版本的实例 |
| `MSSQLBAK` | SQL Server 2022+ 的 `WITH COMPRESSION` / `WITH ENCRYPTION` 备份 | 仅 SQL Server 2022 (16.x) 及以上 |

- 2019 及以下实例读到 `MSSQLBAK` 会报 **Msg 3241「媒体簇格式不正确」**；经 ODBC 的第三方工具（如鼎信诺采集工具）把它显示为 **`SQLSTATE = 37000`**。这不是文件损坏，而是实例版本过低——把采集工具指向 2022+ 实例即可。
- 鼎信诺等采集工具的“帐套 / 账本 / 会计年”下拉按所选软件类型的模板 SQL 填充，年份为空时先确认软件类型选对（例：天心/天思 Sunlike 系的 `VHED` / `SDEP` 结构）。
- `MSSQLBAK` 头内偏移 12 的标志位含义未证实，工具只原样展示；是否加密以实例查到的备份头（`KeyAlgorithm` / `EncryptorType`）为准，工具另会按数据分布给出“疑似加密”提示。

## 通过 SQL Server 实例读取备份头

1. 菜单 **[设置 → SQL Server 连接设置…]** 配置服务器/实例与认证方式。留空则每次自动选用本机能读取该备份的实例（优先正在运行的）。对话框里会列出本机实例及版本。
2. Windows 集成认证失败（`18456`）时会询问是否改用 SQL Server 账号（如 `sa`）重试；密码**不保存**，每次弹窗输入。
3. 机器上需有 SQL Server ODBC 驱动（优先 ODBC Driver 17；18 也可）。
4. `DISK` 路径在 **SQL Server 服务端**解析：备份文件需对 SQL Server 服务账户可读（远程服务器需为其可访问的共享路径）。
5. 读取成功后日志会给出数据库、备份类型、备份时间、来源版本、文件列表，并在备份文件旁生成 `<备份文件名>.restore.sql`；把其中的 `<目录>` 换成实例的数据目录即可执行。

连接配置保存在 exe 同目录的 `DataGetTool-sqlserver.json`（不含密码）。

## 从源码构建

```bash
pip install pyodbc py7zr
python -m PyInstaller DataGetTool.spec      # 产物：dist/DataGetTool.exe（单文件，无需安装 Python）
```

- `pyodbc`：读取备份头功能所需（打包必须；运行时缺 ODBC 驱动会提示）
- `py7zr`：可选，仅处理 7z 格式的 `.ba_` 文件时需要
- 测试：`python -m pytest -q`（不依赖真实 SQL Server，ODBC 用假对象模拟）

## CLI sidecar（工具箱接入）

独立核心：`datagettool_core.py`；JSON 命令行：`datagettool_cli.py`。所有输出都是一行 JSON，退出码 0 = 成功、1 = 失败。

```powershell
python datagettool_cli.py inspect   --path backup.bak              # 格式 / 版本 / 兼容实例 / 可执行 SQL
python datagettool_cli.py instances [--path backup.bak]            # 本机实例，可同时判断谁能读该备份
python datagettool_cli.py header    --path backup.bak --server .\MSSQLSERVER22 `
                                    --auth sql --user sa --password-env SA_PWD `
                                    --script-out restore.sql --data-dir D:\MSSQL\Data
python datagettool_cli.py tar       --path backup.tar --out .\out
python datagettool_cli.py ba        --path backup.ba_ --out .\out
python datagettool_cli.py xml       --path data.xml
```

`header` 不指定 `--server` 时自动选用本机第一个兼容且在运行的实例；失败时返回
`{"ok": false, "error": {"code", "message", "native_code", "sqlstate", ...}}`，`message` 已是中文可操作提示。

## 许可证

[MIT](LICENSE)

## 开发说明

本项目采用 **Vibe Coding** 方式开发，由 AI 编码助手（Kimi Code、OpenCode）协作完成：功能实现、调试、打包与发布均由自然语言驱动、AI 辅助编码。
