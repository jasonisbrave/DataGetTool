# DataGetTool Desktop（Tauri/Rust 迁移壳）

## 当前功能

界面分为三个区块：

- **文件处理**：选择或拖入 `.bak` / `.tar` / `.tar.gz` / `.tgz` / `.ba_` / `.xml` / `.dump` 后点「执行」，也支持把文件拖到窗口或程序图标上自动处理；`.bak`（及 `.ba_` 解出的单个 `.bak`）处理完成后依次弹框询问是否读取备份头、是否直接还原数据库，并展示方案与确认步骤；`.dump` 先读取归档信息，再弹框询问是否还原到 PostgreSQL；
- **SQL Server / PostgreSQL 设置**：只保留两项连接设置（SQL Server 实例/认证/账号、PostgreSQL 主机/端口/账号/客户端目录）；密码不保存，非密码项保存到 sidecar 同目录的 `DataGetTool-settings.json`（便携版即解压后的 `rust\DataGetTool-settings.json`）；
- **还原记录 / 清理**：记录以复选框列出，支持全选后批量检查状态、批量清理数据库、批量仅移除记录；清理前会核对数据库身份并弹框确认。

结果区展示日志、方案和 SQL 脚本（设置页不显示结果区）。

`restore` 已接入 Rust 实现：SQL Server 执行依赖 `sqlcmd.exe`，PostgreSQL 依赖 `psql.exe` / `pg_restore.exe`。已实际验证：
- SQL Server 2022 还原 `UFDATA.bak` 到测试库；
- 多年度账套备份（一个 `.bak` 内含多个备份集）逐年度还原为多个数据库，每个年度单独确认覆盖并记录；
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

运行时的 `DataGetTool-settings.json`（不含密码）和 `DataGetTool-restored.json`（还原记录）都保存在 `rust\` 文件夹内，连同程序一起删除即可清理残留。旧版本放在 `%LOCALAPPDATA%\DataGetTool` 下的记录/设置会在首次读取时自动迁移并删除旧文件。

## 迁移顺序

1. Tauri 壳接管文件选择与文件处理流程；
2. Rust CLI 完成 `header` / `restore`；
3. 桌面版补 SQL Server/PostgreSQL 还原界面；
4. 移除 Python GUI 和 CLI 代理。
