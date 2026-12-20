# DataGetTool

Windows 数据库备份处理桌面工具（Rust + Tauri 便携版）。当前版本：0.2.7。

## 下载与运行

仅提供免安装便携版，不提供安装包。

- 最新版下载：[GitHub Releases](https://github.com/jasonisbrave/DataGetTool/releases/latest)
- 下载 `DataGetTool-0.2.7-portable.zip`，解压后双击 `DataGetTool.exe` 运行；界面顶部会显示当前版本号。

解压后的目录结构：

```text
DataGetTool.exe
rust\
  datagettool.exe
  DataGetTool-settings.json   # 设置，运行后生成；记住的密码以 DPAPI 密文保存
  DataGetTool-restored.json   # 还原记录，还原成功后生成
使用说明.txt
```

设置和还原记录都保存在解压后的 `rust\` 文件夹内，删除整个解压文件夹即可清理程序和运行时数据残留。旧版本放在 `%LOCALAPPDATA%\DataGetTool` 下的记录/设置会在首次读取时自动迁移并删除旧文件。

运行要求：Windows 10/11，系统已安装 WebView2。数据库功能还依赖本机的 SQL Server ODBC Driver 17/18、`sqlcmd.exe` 或 PostgreSQL 客户端工具，见下文。

## 界面与功能

界面分为三个区块：

### 文件处理

- 支持 `.bak`、`.tar`、`.tar.gz`、`.tgz`、`.ba_`、`.xml`、`.dump` 文件；可一次选择多个文件，或选择文件夹（只取该文件夹第一层，不含子文件夹），选择后点击「执行」。
- 也可以把文件或文件夹拖到窗口或程序图标上：只拖入 1 个文件时立即处理；拖入多个同类文件（或文件夹）时先列出文件清单，点击「执行」后逐个处理并汇总结果。
- 一次只处理同一类文件：同时给出多种类型时，保留数量最多的那一类，其余在提示中列为已忽略。
- 输出目录可选，仅 TAR/`.ba_` 使用；不选时输出到输入文件所在目录。
- **批量处理**（一次 2 个及以上同类文件，按顺序逐个处理）：
  - TAR / `.ba_` / XML：单个文件失败不影响其余文件，结果区按文件列出成功/失败和输出位置。指定输出目录时，每个压缩包解到输出目录下各自以文件名命名的子文件夹；XML 中同目录的 UTF-8 转换仍只做一次，每个需要拆分的文件各有 `拆分_<时间>\<文件名>\` 子文件夹。`.ba_` 全部解压后，会把各压缩包解出的 `.bak` 汇总，询问是否接着批量导入数据库，确认后一并进入下面的 `.bak` 批量流程。
  - `.bak`：先对全部文件做只读诊断并列出备份头，再列出「文件 → 目标数据库（是否已存在）」，**统一确认一次**后依次还原；单个备份失败不影响其余备份，目标数据库重名的备份只处理第一个，其余跳过并提示。含多个备份集（多年度）的文件会弹出备份集复选框，按文件分组列出各年度库，只还原勾选的备份集，未勾选的不处理。
  - `.dump`：先读取全部归档信息并列出「文件 → 目标库」，统一确认后依次还原；目标库名取归档中的库名，批量时不逐个询问。
- **TAR 处理**：`.tar` / `.tar.gz` / `.tgz` 安全解包（拒绝绝对路径和 `..`），并查找解出的 `.dump` 文件。
- **`.ba_` 处理**：自动识别 gzip / 7z，解压到 `<文件名>_extracted` 文件夹并补 `.bak` 后缀；7z 解压后会按归档清单核对文件是否齐全，带密码的 7z 会提示暂不支持。解出一个 `.bak` 时接着进入 `.bak` 处理流程；解出多个 `.bak`（如多年度备份集，每个年度一个文件）时列出全部文件并询问是否批量导入数据库，确认后一并进入 `.bak` 批量流程，取消则只保留解压结果；不是备份的文件（如说明文档）会列出并跳过。
- **XML 处理**：检查所在文件夹内所有 XML 是否 UTF-8，非 UTF-8 文件批量转换到 `UTF8转换_<时间>` 文件夹；超过 100MB 的 XML 自动拆分到 `拆分_<时间>` 文件夹（默认 100 万–250 万行/个，保持一级子元素完整），并把同目录的 `公共档案.xml` 复制进拆分文件夹。
- **`.bak` 处理**：先诊断格式与 SQL Server 版本并给出 SQL 命令，然后依次弹框询问是否读取备份头并生成还原脚本、是否直接还原到数据库服务器。读取备份头时展示数据库、备份时间、文件列表和还原脚本；多年度备份会列出全部年度，并弹出备份集复选框（默认全选），只还原勾选的年度。直接还原前展示完整方案，确认后才执行。
- **`.dump` 处理**：先只读归档信息（来源库、来源版本、TOC 条目等，不连数据库），再弹框询问是否直接还原到 PostgreSQL，确认方案后执行。
- 结果区显示日志、还原方案和 SQL 脚本。

### SQL Server / PostgreSQL 设置

只保留两项连接设置，修改后自动保存；密码默认不保存，需要时勾选「记住密码」：

- **SQL Server**：实例（留空自动选择兼容实例）、认证方式（Windows 集成认证 / SQL Server 账号）、用户名、密码。
- **PostgreSQL**：主机、端口、用户名、密码、客户端工具目录（留空自动查找 `C:\Program Files\PostgreSQL\<版本>\bin`，以及 `PATH` 中同时含 `psql.exe` 和 `pg_restore.exe` 的目录）。

密码默认只在本次运行中使用。勾选密码框旁的「记住密码」后，保存设置时密码用当前 Windows 账号的 DPAPI 加密，写入 `rust\DataGetTool-settings.json`（字段 `password_dpapi` / `pg_password_dpapi`，文件里不出现明文），下次启动自动回填；取消勾选即删除已保存的密文。密文通常只能在同一台电脑的同一 Windows 账号下解开，换电脑或换 Windows 账号后需要重新输入。其余设置保存在同一个文件。

### 还原记录 / 清理

- 直接还原成功的数据库会记录到 `rust\DataGetTool-restored.json`，包含引擎、服务器、库名、还原时间、来源备份和数据库身份标识（不含密码）。
- 记录以复选框列表展示，支持全选后批量处理：
  - **检查所选**：连接服务器核对现状（`ONLINE` / 已不存在、当前连接数、身份是否匹配）。
  - **清理所选数据库**：确认后核对数据库身份，一致才执行 `DROP DATABASE`；正在使用的库会先询问是否断开连接。只能清理本工具还原并记录过的数据库。
  - **仅移除所选记录**：只删除记录，不连接服务器、不删除任何数据库。
- 连接凭据使用设置区块中的配置，用户名留空时沿用记录里的账号。

## SQL Server 还原说明

- 读取备份头需要本机安装 SQL Server ODBC 驱动（优先 ODBC Driver 17，18 也可）；密码是否保存由设置中的「记住密码」决定。
- `DISK` 路径在 SQL Server 服务端解析：备份文件需对 SQL Server 服务账户可读（远程服务器需使用其可访问的共享路径）。
- 直接还原只接受完整备份；差异 / 日志备份、加密备份、带损坏标记的备份会被拒绝并说明原因。
- 目标库不存在时按备份中的数据库名新建；未指定目录时使用实例默认数据/日志目录，目标文件按数据库名命名为 `<库名>.mdf` / `<库名>_log.ldf`。SQL Server 2008 R2 及更早的实例没有默认目录属性，这时取 master 数据库文件所在目录。
- 同名库已存在时会单独弹框确认覆盖，确认后使用 `WITH REPLACE` 覆盖，原有数据无法恢复；执行后核对数据库状态为 `ONLINE` 才报告成功。
- **多年度账套备份**：用友 `.ba_` 解出的 `UFDATA.bak` 等文件可能在一个备份文件内包含多个备份集（每个年度一个，数据库名如 `UFDATA_003_2015`、`UFDATA_003_2016`……）。直接还原会按备份集逐个还原为各自数据库名的年度库，每个年度库分别记录，不会只还原第一个年度；还原前会弹出备份集复选框（默认全选），可只勾选需要导入的年度库，未勾选的备份集不处理（批量导入时按文件分组勾选）；读取备份头也会列出全部备份集并生成对应 `FILE = Position` 的还原脚本。每个年度也可能各是一个 `.bak`（如 `UFDATA_003_2015.bak`、`UFDATA_003_2016.bak`）：`.ba_` 解压后会询问是否批量导入数据库，确认后逐个还原为对应的年度库。
- 执行账号需要 `sysadmin` 或 `dbcreator` 权限。

## PostgreSQL 还原说明

- 针对 `pg_dump -Fc` 生成的 `.dump`（文件头 `PGDMP`，TAR 解包得到的也是这种文件）。
- 需要本机有 PostgreSQL 客户端工具 `psql` / `pg_restore`：用官方安装程序装 PostgreSQL 时保留勾选「Command Line Tools」组件即可（默认勾选；只连远程服务器的话可以只装这一项，不装服务器）。「客户端目录」留空时按以下顺序自动查找：
  - `C:\Program Files\PostgreSQL\<版本>\bin`（官方安装程序的默认位置）；
  - `PATH` 环境变量中同时含 `psql.exe` 和 `pg_restore.exe` 的目录。客户端装在其它盘或用免安装版时，把它的 `bin` 目录加入 `PATH` 即可，改完需要重启 DataGetTool。

  多个候选时优先使用与目标服务器同大版本的客户端，其次大版本高的；同版本时安装目录优先于 `PATH`。也可以在设置中直接填写「客户端目录」。
- 直接还原时先连接数据库给出方案（服务器版本、同名库是否存在），确认后执行：需要时先删除同名库（`DROP DATABASE ... WITH (FORCE)`），再 `CREATE DATABASE ... TEMPLATE template0`，然后用 `pg_restore --no-owner --no-privileges` 导入。
- 同名库已存在时会单独弹框确认覆盖，原有数据无法恢复。归档中的属主和权限不迁移，所有对象归执行还原的用户所有。
- 还原成功后记录数据库 oid，并在数据库注释写入 `DataGetTool-restore:...` 标记，供清理时核对身份。密码通过环境变量 `PGPASSWORD` 传给子进程，不进命令行和日志。
- 清理时的「连接数」只统计客户端连接：刚还原完时 PostgreSQL 在后台对新库做 autovacuum，不算占用，不需要强制删除。

## 压缩 / 加密备份（MSSQLBAK）

| 文件头 | 含义 | 能读取的实例 |
| --- | --- | --- |
| `TAPE` | 未压缩的 MTF 备份，可直接读出版本号 | 任何不低于来源版本的实例 |
| `MSSQLBAK` | SQL Server 2022+ 的 `WITH COMPRESSION` / `WITH ENCRYPTION` 备份 | 仅 SQL Server 2022 (16.x) 及以上 |

- SQL Server 2019 及以下实例读到 `MSSQLBAK` 会报 **Msg 3241「媒体簇格式不正确」**；经 ODBC 的第三方工具（如鼎信诺采集工具）可能显示为 **`SQLSTATE = 37000`**。这不是文件损坏，而是实例版本过低。
- 是否加密以实例查到的备份头（`KeyAlgorithm` / `EncryptorType`）为准，工具另会按数据分布给出“疑似加密”提示。

## 命令行（Rust sidecar）

`rust\datagettool.exe` 同时提供 JSON CLI，输出单行 JSON，退出码 `0` 成功、非 `0` 失败（`batch` 部分失败时仍输出汇总 JSON，退出码 `2`）：

```text
inspect  --path X.bak
tar      --path X.tar|.tar.gz|.tgz [--out DIR]
ba       --path X.ba_ [--out DIR]
xml      --path X.xml
batch    --type xml|tar|ba --path A [--path B ...] [--out DIR]
instances [--path X.bak]
header   --path X.bak [SQL 连接参数] [--script-out FILE]
restore  --path X.bak|X.dump [连接参数] [--replace] [--positions A,B] [--yes]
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
