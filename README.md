# DataGetTool

Windows 数据库备份处理桌面工具（Rust + Tauri 便携版）。当前版本：0.2.5。

## 下载与运行

仅提供免安装便携版，不提供安装包。

- 最新版下载：[GitHub Releases](https://github.com/jasonisbrave/DataGetTool/releases/latest)
- 下载 `DataGetTool-0.2.5-portable.zip`，解压后双击 `DataGetTool.exe` 运行；界面顶部会显示当前版本号。

解压后的目录结构：

```text
DataGetTool.exe
rust\
  datagettool.exe
  DataGetTool-settings.json   # 设置（不含密码），运行后生成
  DataGetTool-restored.json   # 还原记录，还原成功后生成
使用说明.txt
```

设置和还原记录都保存在解压后的 `rust\` 文件夹内，删除整个解压文件夹即可清理程序和运行时数据残留。旧版本放在 `%LOCALAPPDATA%\DataGetTool` 下的记录/设置会在首次读取时自动迁移并删除旧文件。

运行要求：Windows 10/11，系统已安装 WebView2。数据库功能还依赖本机的 SQL Server ODBC Driver 17/18、`sqlcmd.exe` 或 PostgreSQL 客户端工具，见下文。

## 界面与功能

界面分为三个区块：

### 文件处理

- 支持 `.bak`、`.tar`、`.tar.gz`、`.tgz`、`.ba_`、`.xml`、`.dump` 文件；选择文件后点击「执行」。
- 也可以把文件拖到窗口或程序图标上，拖入后自动开始处理。
- 输出目录可选，仅 TAR/`.ba_` 使用；不选时输出到输入文件所在目录。
- **TAR 处理**：`.tar` / `.tar.gz` / `.tgz` 安全解包（拒绝绝对路径和 `..`），并查找解出的 `.dump` 文件。
- **`.ba_` 处理**：自动识别 gzip / 7z，解压到 `<文件名>_extracted` 文件夹并补 `.bak` 后缀；若只解出一个 `.bak`，接着进入 `.bak` 处理流程。
- **XML 处理**：检查所在文件夹内所有 XML 是否 UTF-8，非 UTF-8 文件批量转换到 `UTF8转换_<时间>` 文件夹；超过 100MB 的 XML 自动拆分到 `拆分_<时间>` 文件夹（默认 100 万–250 万行/个，保持一级子元素完整），并把同目录的 `公共档案.xml` 复制进拆分文件夹。
- **`.bak` 处理**：先诊断格式与 SQL Server 版本并给出 SQL 命令，然后依次弹框询问是否读取备份头并生成还原脚本、是否直接还原到数据库服务器。读取备份头时展示数据库、备份时间、文件列表和还原脚本；多年度备份会列出全部年度。直接还原前展示完整方案，确认后才执行。
- **`.dump` 处理**：先只读归档信息（来源库、来源版本、TOC 条目等，不连数据库），再弹框询问是否直接还原到 PostgreSQL，确认方案后执行。
- 结果区显示日志、还原方案和 SQL 脚本。

### SQL Server / PostgreSQL 设置

只保留两项连接设置，修改后自动保存（不含密码）：

- **SQL Server**：实例（留空自动选择兼容实例）、认证方式（Windows 集成认证 / SQL Server 账号）、用户名、密码。
- **PostgreSQL**：主机、端口、用户名、密码、客户端工具目录（留空自动查找 `C:\Program Files\PostgreSQL\<版本>\bin`）。

密码只在本次操作中使用，不写入设置文件。设置保存在 `rust\DataGetTool-settings.json`。

### 还原记录 / 清理

- 直接还原成功的数据库会记录到 `rust\DataGetTool-restored.json`，包含引擎、服务器、库名、还原时间、来源备份和数据库身份标识（不含密码）。
- 记录以复选框列表展示，支持全选后批量处理：
  - **检查所选**：连接服务器核对现状（`ONLINE` / 已不存在、当前连接数、身份是否匹配）。
  - **清理所选数据库**：确认后核对数据库身份，一致才执行 `DROP DATABASE`；正在使用的库会先询问是否断开连接。只能清理本工具还原并记录过的数据库。
  - **仅移除所选记录**：只删除记录，不连接服务器、不删除任何数据库。
- 连接凭据使用设置区块中的配置，用户名留空时沿用记录里的账号。

## SQL Server 还原说明

- 读取备份头需要本机安装 SQL Server ODBC 驱动（优先 ODBC Driver 17，18 也可）；密码不保存。
- `DISK` 路径在 SQL Server 服务端解析：备份文件需对 SQL Server 服务账户可读（远程服务器需使用其可访问的共享路径）。
- 直接还原只接受完整备份；差异 / 日志备份、加密备份、带损坏标记的备份会被拒绝并说明原因。
- 目标库不存在时按备份中的数据库名新建；未指定目录时使用实例默认数据/日志目录，目标文件按数据库名命名为 `<库名>.mdf` / `<库名>_log.ldf`。
- 同名库已存在时会单独弹框确认覆盖，确认后使用 `WITH REPLACE` 覆盖，原有数据无法恢复；执行后核对数据库状态为 `ONLINE` 才报告成功。
- **多年度账套备份**：用友 `.ba_` 解出的 `UFDATA.bak` 等文件可能在一个备份文件内包含多个备份集（每个年度一个，数据库名如 `UFDATA_003_2015`、`UFDATA_003_2016`……）。直接还原会按备份集逐个还原为各自数据库名的年度库，每个年度库分别记录，不会只还原第一个年度；读取备份头也会列出全部备份集并生成对应 `FILE = Position` 的还原脚本。
- 执行账号需要 `sysadmin` 或 `dbcreator` 权限。

## PostgreSQL 还原说明

- 针对 `pg_dump -Fc` 生成的 `.dump`（文件头 `PGDMP`，TAR 解包得到的也是这种文件）。
- 需要本机安装 PostgreSQL 客户端工具 `psql` / `pg_restore`，默认在 `C:\Program Files\PostgreSQL\<版本>\bin` 查找，优先使用与目标服务器同大版本的客户端；找不到时可在设置中填写客户端目录。
- 直接还原时先连接数据库给出方案（服务器版本、同名库是否存在），确认后执行：需要时先删除同名库（`DROP DATABASE ... WITH (FORCE)`），再 `CREATE DATABASE ... TEMPLATE template0`，然后用 `pg_restore --no-owner --no-privileges` 导入。
- 同名库已存在时会单独弹框确认覆盖，原有数据无法恢复。归档中的属主和权限不迁移，所有对象归执行还原的用户所有。
- 还原成功后记录数据库 oid，并在数据库注释写入 `DataGetTool-restore:...` 标记，供清理时核对身份。密码通过环境变量 `PGPASSWORD` 传给子进程，不写配置、不进日志。

## 压缩 / 加密备份（MSSQLBAK）

| 文件头 | 含义 | 能读取的实例 |
| --- | --- | --- |
| `TAPE` | 未压缩的 MTF 备份，可直接读出版本号 | 任何不低于来源版本的实例 |
| `MSSQLBAK` | SQL Server 2022+ 的 `WITH COMPRESSION` / `WITH ENCRYPTION` 备份 | 仅 SQL Server 2022 (16.x) 及以上 |

- SQL Server 2019 及以下实例读到 `MSSQLBAK` 会报 **Msg 3241「媒体簇格式不正确」**；经 ODBC 的第三方工具（如鼎信诺采集工具）可能显示为 **`SQLSTATE = 37000`**。这不是文件损坏，而是实例版本过低。
- 是否加密以实例查到的备份头（`KeyAlgorithm` / `EncryptorType`）为准，工具另会按数据分布给出“疑似加密”提示。

## 命令行（Rust sidecar）

`rust\datagettool.exe` 同时提供 JSON CLI，输出单行 JSON，退出码 `0` 成功、非 `0` 失败：

```text
inspect  --path X.bak
tar      --path X.tar|.tar.gz|.tgz [--out DIR]
ba       --path X.ba_ [--out DIR]
xml      --path X.xml
instances [--path X.bak]
header   --path X.bak [SQL 连接参数] [--script-out FILE]
restore  --path X.bak|X.dump [连接参数] [--replace] [--yes]
pg-info  --path X.dump [--pg-bin DIR]
restored list | check | drop | forget ...
```

详细说明见 [rust/README.md](rust/README.md)。

## 从源码构建

Rust sidecar：

```powershell
cd D:\Code\Projects\DataGetTool\rust
cargo test
cargo build --release
```

Tauri 便携版（仅生成便携 zip，不生成安装包）：

```powershell
cd D:\Code\Projects\DataGetTool\desktop
pwsh -File .\build-portable.ps1
```

产物为 `dist\DataGetTool-<version>-portable.zip`，包含 `DataGetTool.exe`、`rust\datagettool.exe` 和 `使用说明.txt`。桌面端说明见 [desktop/README.md](desktop/README.md)。

## 许可证

[MIT](LICENSE)

## 开发说明

本项目采用 **Vibe Coding** 方式开发，由 AI 编码助手协作完成：功能实现、调试、打包与发布均由自然语言驱动、AI 辅助编码。
