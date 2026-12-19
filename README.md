# DataGetTool

一个 Windows 桌面小工具（Python + Tkinter 图形界面），用于处理数据备份与导出文件的常用前置工作。
**单一版本，不再区分 stable / beta**：业务逻辑全部在 `datagettool_core.py`，`DataGetTool.py` 只是界面。

## Rust sidecar（迁移进行中）

工具箱正在按 Tauri/Rust 路线迁移，DataGetTool 先提供一个 Rust CLI 子项目：

```text
rust/
  Cargo.toml
  src/main.rs
  tests/cli.rs
```

已用 Rust 实现：

- `.bak` 诊断：MTF/MSSQLBAK 文件头、SQL Server 内部版本、备份类型、疑似加密统计；
- TAR 安全解包（.tar/.tar.gz/.tgz）并查找 `.dump`；
- `.ba_` 解压（gzip/7z）并补 `.bak` 后缀；
- XML 编码检查/转换、超大 XML 拆分与配套文件复制；
- SQL Server 本机实例发现与备份兼容性判断。

`header`、`restore` 暂时代理原 Python CLI，保持现有 JSON 契约。说明见 [rust/README.md](rust/README.md)。

构建：

```powershell
cd D:\Code\Projects\DataGetTool\rust
cargo test
cargo build --release
```

桌面版迁移壳（Tauri）在 [`desktop/`](desktop/README.md)：已能选择 `.bak`/`.tar`/`.ba_`/`.xml` 文件并调用 Rust sidecar，安装包约 2.5MB；`header` / `restore` 仍需 Python 代理。完整 SQL Server/PostgreSQL 还原界面下一阶段补齐。


## 功能

- **SQL Server 备份诊断**：识别 `.bak` 的格式与来源版本（覆盖 SQL Server 6.0 – 2025），列出本机 SQL Server 实例并标出哪些实例能读取该备份，给出可直接执行的 `RESTORE HEADERONLY / FILELISTONLY` 语句和还原模板
- **压缩 / 加密备份（`MSSQLBAK` 头）**：SQL Server 2022 起用 `WITH COMPRESSION` / `WITH ENCRYPTION` 生成的备份，版本号在压缩块内。工具会说明它只能还原到 2022+ 实例，低版本实例报 `Msg 3241`（第三方采集工具显示为 `SQLSTATE = 37000`），并可通过 SQL Server 实例读取备份头
- **读取备份头并生成还原脚本**：连接实例执行 `RESTORE HEADERONLY / FILELISTONLY`，先核对实例版本够不够，把 ODBC 报错翻译成中文提示，按 `FILELISTONLY` 结果生成 `RESTORE DATABASE … WITH MOVE` 脚本（写到备份文件旁边）
- **直接还原到实例（可选）**：界面勾选后（或 CLI `restore` 子命令）把完整备份 `.bak` 直接连实例还原（`.ba_` 解出的 `.bak` 也一样，勾选后会自动接着处理）：自动落到实例默认数据 / 日志目录，执行前给出方案让你确认，同名库已存在时单独再确认一次覆盖。差异 / 日志备份、加密备份、条带备份和带损坏标记的备份一律拒绝并说明原因
- **直接还原到 PostgreSQL（可选）**：输入 `pg_dump -Fc` 生成的 `.dump`（TAR 解包得到的就是这种文件），勾选后（或 CLI `restore --path X.dump`）自动调用本机 PostgreSQL 的 `psql` / `pg_restore` 建库导入；默认不覆盖同名库
- **清理已还原数据库**：[设置] 菜单里列出本工具直接还原过的库及其现状，选中后删除；删除前弹框确认，正在使用的库先问是否断开连接
- **TAR 解包还原**：`.tar` / `.tar.gz` / `.tgz` 解包还原出 `.dump` 文件
- **.ba_ 文件处理**：自动识别 gzip / 7z，解压后添加 `.bak` 后缀并识别版本；勾选「直接还原」且解出的 `.bak` 只有一个时，接着走 `.bak` 的直接还原
- **XML 编码检查与转换**：检查所在文件夹内所有 XML 是否 UTF-8，非 UTF-8 的批量转换到同级新文件夹；超过 100MB 的 XML 自动拆分为多个子文件（100 万–250 万行/个，保持一级子元素完整），并把同目录的 `公共档案.xml` 复制进拆分文件夹，便于直接取数

把文件拖到 exe 图标上（或命令行传入路径）会自动开始处理。输出目录是可选项：不选时结果输出到输入文件所在目录。

## 压缩备份（MSSQLBAK）是怎么回事

| 文件头 | 含义 | 能读取的实例 |
| --- | --- | --- |
| `TAPE` | 未压缩的 MTF 备份，可直接读出版本号 | 任何不低于来源版本的实例 |
| `MSSQLBAK` | SQL Server 2022+ 的 `WITH COMPRESSION` / `WITH ENCRYPTION` 备份 | 仅 SQL Server 2022 (16.x) 及以上 |

- 2019 及以下实例读到 `MSSQLBAK` 会报 **Msg 3241「媒体簇格式不正确」**；经 ODBC 的第三方工具（如鼎信诺采集工具）把它显示为 **`SQLSTATE = 37000`**。这不是文件损坏，而是实例版本过低——把采集工具指向 2022+ 实例即可。
- 鼎信诺等采集工具的“帐套 / 账本 / 会计年”下拉按所选软件类型的模板 SQL 填充，年份为空时先确认软件类型选对（例：天心/天思 Sunlike 系的 `VHED` / `SDEP` 结构）。
- `MSSQLBAK` 头内偏移 12 的标志位含义未证实，工具只原样展示；是否加密以实例查到的备份头（`KeyAlgorithm` / `EncryptorType`）为准，工具另会按数据分布给出“疑似加密”提示。

## 通过 SQL Server 实例读取备份头

1. 菜单 **[设置 → SQL Server 连接设置…]** 配置服务器/实例与认证方式。留空则每次自动选用本机能读取该备份的实例（优先正在运行的）。对话框里会列出本机实例及版本；带 `*` 的为必填项（认证方式、SQL Server 登录时的用户名）。
2. Windows 集成认证失败（`18456`）时会询问是否改用 SQL Server 账号（如 `sa`）重试；密码**不保存**，每次弹窗输入。
3. 机器上需有 SQL Server ODBC 驱动（优先 ODBC Driver 17；18 也可）。
4. `DISK` 路径在 **SQL Server 服务端**解析：备份文件需对 SQL Server 服务账户可读（远程服务器需为其可访问的共享路径）。
5. 读取成功后日志会给出数据库、备份类型、备份时间、来源版本、文件列表，并在备份文件旁生成 `<备份文件名>.restore.sql`；把其中的 `<目录>` 换成实例的数据目录即可执行。

连接配置保存在 exe 同目录的 `DataGetTool-sqlserver.json`（不含密码）。

## 直接还原到 SQL Server 实例（可选）

默认只生成脚本，不动数据库。想一步到位时：

1. 界面勾选 **「直接还原到数据库服务器」** 再点执行（或 CLI 用 `restore` 子命令）。连接沿用 [设置 → SQL Server 连接设置]，留空则自动选用本机能读取该备份的实例。
2. 工具先读备份头并给出方案：目标库、数据 / 日志落点（都没指定时用实例默认目录；只指定数据目录时日志也放在数据目录，和生成的脚本一致）、每个文件的 `MOVE`。确认后才执行；**同名库已存在时会单独再问一次是否覆盖**，不确认就中止。覆盖时分两种情况，两种情况下目标文件都不会落到别的数据库或别的文件上：
   - 落点就是同名库现有的文件：用一条带 `REPLACE` 的语句原地覆盖。备份读不了时服务器在改写文件之前就中止，旧库不受影响。
   - 换了目录或文件布局不同：先把备份完整还原成一个临时库，确认它 `ONLINE` 后才删除同名库并把新库改成目标名。删除之前会再核对一次同名库仍是方案里的那一个；删除失败或结果无法确认时会说明现状，新还原的数据始终完整地留在临时库里。
   - 工具会在执行前和删除旧库前各核对一次，但核对与删除之间不是原子操作：覆盖期间不要让其它会话删除重建同名库。
3. 只还原**完整备份**。差异 / 日志备份、加密备份、条带备份（一个媒体集多个 `.bak`）、带损坏标记的备份会被拒绝并说明原因——这些请手动执行生成的脚本。
4. 还原后核对数据库状态为 `ONLINE` 才报告成功。执行账号需要 `sysadmin` 或 `dbcreator` 权限；`DISK` 路径同样在服务端解析。

## 直接还原到 PostgreSQL（可选）

针对 `pg_dump -Fc` 生成的 `.dump`（文件头 `PGDMP`，TAR 解包得到的也是这种文件）：

1. 需要本机装有 PostgreSQL 客户端工具（`psql` / `pg_restore`），默认到 `C:\Program Files\PostgreSQL\<版本>\bin` 找，并优先用与目标服务器同大版本的那套；找不到时用 `--pg-bin` 指定。
2. 不勾选 **「直接还原到数据库服务器」** 时只读归档头（来源库、来源版本、TOC 条目数）并给出手动还原命令，不连数据库。
3. 勾选后弹出连接窗口（主机 / 端口 / 用户 / 密码 / 目标库名，带 `*` 的为必填项；默认库名取归档里的库名）。工具先连库给出方案（服务器版本、同名库是否存在），确认后才执行：`CREATE DATABASE … TEMPLATE template0` → `pg_restore --no-owner --no-privileges`。
4. **同名库已存在时单独再问一次是否覆盖**。覆盖时先把备份完整还原成一个临时名字的库，导入成功且核对无误后才 `DROP DATABASE … WITH (FORCE)` 删除旧库、把新库改成目标名。导入中途失败、或导入后核对不成时旧库都不受影响；删除前会再核对一次同名库仍是方案里的那一个，但核对与删除之间不是原子操作——还原期间不要让其它会话删除重建同名库。密码只在本次任务中使用，通过环境变量 `PGPASSWORD` 传给子进程，不写配置、不进日志（主机 / 端口 / 用户保存在 exe 同目录的 `DataGetTool-postgresql.json`）。
5. 还原日志写到归档旁边的 `<归档名>.restore.log`；pg_restore 有报错时报告为失败并给出错误数与日志位置：新建目标库时已建的库保留以便检查；覆盖同名库时半成品临时库会自动删除，导入后核对没做成时新旧两个库都保留并给出收尾命令。
6. 归档里的属主和权限不迁移，所有对象归执行还原的用户所有；从低版本升到高版本（如 12 → 18）属于正常用法，个别对象报错时看日志。还原成功后会记下库的 oid，并在数据库上写一条注释（`DataGetTool-restore:…`）作为标记，供「清理已还原数据库」核对身份；注释写不上（不是库属主）或后来被改动都没关系，按 oid 仍然认得出这个库。

## 清理已还原数据库

直接还原成功的库会记到 exe 同目录的 `DataGetTool-restored.json`（引擎、服务器、库名、还原时间、来源备份、库的身份标识；不含密码）。

1. 菜单 **[设置 → 清理已还原数据库…]**：选服务器后列出这台服务器上本工具还原过的库，并连接服务器显示现状（`ONLINE` / 已不存在、当前连接数）。需要密码时弹窗询问，只在本次窗口中使用。
2. 选中要删的库，点 **「清理所选数据库」**：先弹框列出要删的库和所在服务器并确认（默认选「否」）。确认后先核对服务器上的同名库仍是本工具当时还原的那一个（SQL Server 比对 database_id 和创建时间，PostgreSQL 比对库的 oid 和写在数据库注释里的标记），核对一致才执行 `DROP DATABASE`，数据文件一并删除、无法恢复。核对和删除之间做不到绝对原子（SQL Server 已把两者放进同一条批处理，PostgreSQL 的 `DROP DATABASE` 不能带条件）：清理期间不要让其它程序删除并重建同名库。
3. 库正被其它连接使用时不会删除，会再问一次是否断开这些连接；同意之后才断开（PostgreSQL 只在此时用 `WITH (FORCE)`；SQL Server 先切单用户模式再删，删除失败会恢复多用户）。删除语句报错时会先复核服务器上的实际结果再如实说明；关闭窗口会停止处理剩下的库。
4. 库已经不存在时只清除记录。记录文件写不进去（目录只读、文件被占用）不影响已经完成的删除，结果里会说明记录没能更新。
5. 只能删记录里的库：不是本工具还原的库不会出现在列表里，请用 SSMS / psql 自行处理。同名库被删除重建过、或核对不了身份（旧版本的记录、还原时身份没记上）的，列表里会标明「不会删除」；确认已经自行处理过的，用 **「仅移除记录」** 把它从列表里去掉（不连接服务器、不删除任何东西）。SQL Server 的库被改名之后（哪怕再改回原名）创建时间会变，同样会被判成「不是同一个库」而拒绝删除：这样的库请手动删除，再用「仅移除记录」。

## 从源码构建

```bash
pip install pyodbc py7zr
python -m PyInstaller DataGetTool.spec      # 产物：dist/DataGetTool.exe（单文件，无需安装 Python）
```

- `pyodbc`：读取备份头功能所需（打包必须；运行时缺 ODBC 驱动会提示）
- `py7zr`：可选，仅处理 7z 格式的 `.ba_` 文件时需要
- 测试：`python -m pytest -q`（不依赖真实 SQL Server / PostgreSQL，ODBC 和外部命令都用假对象模拟；个别界面用例需要能创建 Tk 窗口，创建不了时自动跳过）

## CLI sidecar（工具箱接入）

独立核心：`datagettool_core.py`；JSON 命令行：`datagettool_cli.py`。所有输出都是一行 JSON，退出码 0 = 成功、1 = 失败。

```powershell
python datagettool_cli.py inspect   --path backup.bak              # 格式 / 版本 / 兼容实例 / 可执行 SQL
python datagettool_cli.py instances [--path backup.bak]            # 本机实例，可同时判断谁能读该备份
python datagettool_cli.py header    --path backup.bak --server .\MSSQLSERVER22 `
                                    --auth sql --user sa --password-env SA_PWD `
                                    --script-out restore.sql --data-dir D:\MSSQL\Data
python datagettool_cli.py restore  --path backup.bak --server .\MSSQLSERVER22            # 只出方案，不改动任何东西
python datagettool_cli.py restore  --path backup.bak --server .\MSSQLSERVER22 --yes      # 确认执行；--replace 才允许覆盖同名库
python datagettool_cli.py restore  --path backup.dump --db-name restored --yes --progress   # pg_dump 归档 → PostgreSQL（同一条命令，按文件头识别）
python datagettool_cli.py tar       --path backup.tar --out .\out   # --out 可选：默认输出到输入文件所在目录
python datagettool_cli.py ba        --path backup.ba_ --out .\out
python datagettool_cli.py xml       --path data.xml
```

`header` 不指定 `--server` 时自动选用本机第一个兼容且在运行的实例；失败时返回
`{"ok": false, "error": {"code", "message", "native_code", "sqlstate", ...}}`，`message` 已是中文可操作提示。

`restore` 不加 `--yes` 时只返回方案（`executed: false`，退出码 0），加了才执行；`--progress` 把进度写到 stderr（stdout 仍只有一行 JSON），`--db-name` / `--data-dir` / `--log-dir` 可改库名和落点。

`.dump` 走 PostgreSQL：`--host` / `--port` / `--user` 指定连接，密码用 `--password-env`（或事先设好环境变量 `PGPASSWORD`），`--jobs` 开并行，`--pg-bin` 指定客户端工具目录；`--user` / `--db-name` / `--replace` / `--yes` / `--progress` 与 `.bak` 用法相同。

## 许可证

[MIT](LICENSE)

## 开发说明

本项目采用 **Vibe Coding** 方式开发，由 AI 编码助手（Kimi Code、OpenCode）协作完成：功能实现、调试、打包与发布均由自然语言驱动、AI 辅助编码。
