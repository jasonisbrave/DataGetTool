# DataGetTool Desktop（Tauri/Rust 迁移壳）

## 当前功能

界面分为三个区块：

- **文件处理**：选择或拖入 `.bak` / `.tar` / `.tar.gz` / `.tgz` / `.ba_` / `.xml` / `.dump` 后点「执行」，也支持把文件拖到窗口或程序图标上自动处理；`.bak`（及只解出一个 `.bak` 的 `.ba_`）处理完成后依次弹框询问是否读取备份头、是否直接还原数据库，并展示方案与确认步骤；`.ba_` 解出多个 `.bak`（多年度备份集，每个年度一个文件）时列出全部文件，询问是否批量导入数据库，确认后进入 `.bak` 批量流程，取消则只保留解压结果；`.dump` 先读取归档信息，再弹框询问是否还原到 PostgreSQL；
- **批量处理同类文件**：「选择文件」可多选，另有「选择文件夹」（只取第一层，不含子文件夹）和「清空」。拖入/启动参数只有 1 个文件时照旧立即处理；2 个及以上时先在文件清单中列出（可逐个移除），点「执行」后才逐个处理，同时给出的其他类型文件记为忽略。TAR / `.ba_` / XML 经 sidecar `batch` 命令处理并按文件汇总，其中 `.ba_` 会把各压缩包解出的 `.bak` 汇总（去重），询问后一并进入 `.bak` 批量流程；`.bak` / `.dump` 先对全部文件做只读诊断，列出「文件 → 目标数据库（是否已存在）」后**统一确认一次**再依次还原（统一确认覆盖、不逐个弹框），单个文件失败不影响其余文件，目标数据库重名的只处理第一个；
- **SQL Server / PostgreSQL 设置**：只保留两项连接设置（SQL Server 实例/认证/账号、PostgreSQL 主机/端口/账号/客户端目录）；密码默认不保存，勾选「记住密码」后用当前 Windows 账号的 DPAPI 加密写入同一文件（`password_dpapi` / `pg_password_dpapi`，不存明文）；非密码项保存到 sidecar 同目录的 `DataGetTool-settings.json`（便携版即解压后的 `rust\DataGetTool-settings.json`）；
- **还原记录 / 清理**：记录以复选框列出，支持全选后批量检查状态、批量清理数据库、批量仅移除记录；清理前会核对数据库身份并弹框确认。

结果区展示日志、方案和 SQL 脚本（设置页不显示结果区）。

`restore` 已接入 Rust 实现：SQL Server 执行依赖 `sqlcmd.exe`，PostgreSQL 依赖 `psql.exe` / `pg_restore.exe`。已实际验证：
- SQL Server 2022 还原 `UFDATA.bak` 到测试库；
- 多年度账套备份（一个 `.bak` 内含多个备份集）逐年度还原为多个数据库，每个年度单独确认覆盖并记录；还原前弹出备份集复选框（默认全选，批量导入时按文件分组），只还原勾选的备份集；
- PostgreSQL 18.4 还原 566MB `.dump` 到测试库。

## 构建

```powershell
cd D:\Code\Projects\DataGetTool\desktop\src-tauri
$env:Path = "$env:USERPROFILE\.cargo\bin;$env:Path"
cargo build --release
```

产物：

```text
desktop\src-tauri\target\release\datagettool-desktop.exe
```

运行时依次查找 sidecar：`DATAGETTOOL_CLI` 环境变量 → 主程序同目录 `rust\datagettool.exe`（便携版布局，兼容同目录 `datagettool.exe`）→ Tauri resource 目录 `rust\datagettool.exe` → 开发目录 `DataGetTool\rust\target\release\datagettool.exe`。

## 便携版打包

只发布免安装便携版，不生成安装包（`tauri.conf.json` 中 `bundle.active` 已关闭）。使用脚本一键构建并打包：

```powershell
cd D:\Code\Projects\DataGetTool\desktop
pwsh -File .\build-portable.ps1          # 构建 Rust sidecar 与桌面版后打包
pwsh -File .\build-portable.ps1 -SkipBuild   # 复用已有构建产物
```

产物：`dist\DataGetTool-<version>-portable.zip`，解压后目录结构：

```text
DataGetTool.exe
rust\datagettool.exe
使用说明.txt
```

`DataGetTool.exe` 需与 `rust\datagettool.exe` 保持相对位置。

运行时的 `DataGetTool-settings.json`（不含明文密码）和 `DataGetTool-restored.json`（还原记录）都保存在 `rust\` 文件夹内，连同程序一起删除即可清理残留。旧版本放在 `%LOCALAPPDATA%\DataGetTool` 下的记录/设置会在首次读取时自动迁移并删除旧文件。

## 迁移顺序

1. Tauri 壳接管文件选择与文件处理流程；
2. Rust CLI 完成 `header` / `restore`；
3. 桌面版补 SQL Server/PostgreSQL 还原界面；
4. 移除 Python GUI 和 CLI 代理（已完成：Python 实现已归档到仓库的 `archive\python\`）。
