# DataGetTool Desktop（Tauri/Rust 迁移壳）

## 当前功能

- 选择 `.bak` / `.tar` / `.tar.gz` / `.tgz` / `.ba_` / `.xml`；
- 自动调用 Rust CLI sidecar 执行诊断/解包/转换/拆分；
- 查看本机 SQL Server 实例；
- 结果区展示日志和 `.bak` 可执行 SQL 模板。

当前 `header` / `restore` 仍通过 Rust CLI 代理 Python 命令，桌面版暂未放数据库还原界面。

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
