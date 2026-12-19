# DataGetTool Desktop（Tauri/Rust 迁移壳）

## 当前功能

- 选择 `.bak` / `.tar` / `.tar.gz` / `.tgz` / `.ba_` / `.xml` / `.dump`；
- 自动调用 Rust CLI sidecar 执行诊断/解包/转换/拆分；
- 查看本机 SQL Server 实例；
- SQL Server 读取备份头并生成还原脚本；
- PostgreSQL / SQL Server 生成还原方案、确认后执行还原；
- 还原成功后记录数据库身份；支持还原记录列表、状态检查、身份核对、清理已还原数据库、仅移除记录；
- 结果区展示日志、方案和 SQL 脚本。

`restore` 已接入 Rust 实现：SQL Server 执行依赖 `sqlcmd.exe`，PostgreSQL 依赖 `psql.exe` / `pg_restore.exe`。已实际验证：
- SQL Server 2022 还原 `UFDATA.bak` 到测试库；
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

开发运行时会自动查找：

```text
DataGetTool\rust\target\release\datagettool.exe
```

打包后 sidecar 位于 Tauri resource 目录的 `rust\datagettool.exe`。

## 正式打包

需要 Tauri CLI 和 Windows 打包工具：

```powershell
npx @tauri-apps/cli@2 build
```

## 迁移顺序

1. Tauri 壳接管文件选择与文件处理流程；
2. Rust CLI 完成 `header` / `restore`；
3. 桌面版补 SQL Server/PostgreSQL 还原界面；
4. 移除 Python GUI 和 CLI 代理。
