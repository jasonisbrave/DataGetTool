"""DataGetTool v0.1.2 —— 单一版本的桌面工具（tkinter）。

业务逻辑全部在 datagettool_core.py，这里只负责界面、线程与弹窗。

功能：
- 将 .tar / .tar.gz / .tgz 解包还原出 .dump 文件
- 读取 .bak 对应的 SQL Server 版本，诊断兼容的本机实例，给出可直接执行的 SQL
- 压缩/加密备份（MSSQLBAK）或读不到版本时，通过 SQL Server 实例读取备份头并生成还原脚本
- 处理 .ba_（gzip / 7z）解压后添加 .bak 后缀
- 检查 XML 是否 UTF-8，非 UTF-8 批量转换；超过 100MB 的 XML 自动拆分

把文件拖到 exe 图标上（或命令行传入路径）会自动开始处理。
"""
from __future__ import annotations

import os
import re
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import Menu, filedialog, font as tkfont, messagebox, simpledialog, ttk

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import datagettool_core as core  # noqa: E402

APP_VERSION = "0.1.2"
_VERSION_LABEL = "SQL Server 版本："
# 日志里需要高亮的版本名：来自核心的映射表，长名优先（"SQL Server 2008 R2" 不会被 "SQL Server 2008" 截断）
_VERSION_NAMES = sorted(
    {*core.VERSION_MAP.values(), *core.SQL_MAJOR_PRODUCT.values(), "SQL Server 2008 R2"},
    key=len,
    reverse=True,
)
_BUILD_RE = re.compile(r"\(\d+\.\d+\.\d+\)|Unknown \(code: \d+\)")
ABOUT_TEXT = (
    f"DataGetTool v{APP_VERSION}\n\n"
    "将 .tar / .tar.gz / .tgz 还原为 .dump 文件\n"
    "读取 .bak 对应的 SQL Server 版本，并列出本机可用的实例\n"
    "压缩/加密备份（MSSQLBAK，SQL Server 2022+）通过 SQL Server 实例\n"
    "读取备份头并生成还原脚本（菜单 [设置] 中配置连接）\n"
    "处理 .ba_ 文件（gzip 或 7z 压缩），解压后添加 .bak 后缀\n"
    "导入 .xml 文件：检查所在文件夹所有 XML 是否 UTF-8 编码，\n"
    "非 UTF-8 文件自动转换为 UTF-8 并保存到同级新文件夹；\n"
    "超过 100MB 的 XML 自动拆分为多个子文件（100万–250万行/个），\n"
    "并把同目录的 公共档案.xml 复制到拆分文件夹"
)


class DataGetTool:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title(f"DataGetTool v{APP_VERSION}")
        root.geometry("800x680")
        root.minsize(640, 480)
        self.input_file = tk.StringVar()
        self.output_dir = tk.StringVar()
        self.sql_config = core.load_sql_config()
        self.last_sql = ""
        self.create_menu()
        self.create_widgets()
        self.refresh_sql_status()

    # ─── 菜单 / 界面 ─────────────────────────────────────────────────────
    def create_menu(self) -> None:
        menubar = Menu(self.root)
        settings_menu = Menu(menubar, tearoff=0)
        settings_menu.add_command(label="SQL Server 连接设置…", command=self.show_sql_settings)
        menubar.add_cascade(label="设置", menu=settings_menu)
        help_menu = Menu(menubar, tearoff=0)
        help_menu.add_command(label="关于", command=self.show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)
        self.root.config(menu=menubar)

    def show_about(self) -> None:
        messagebox.showinfo("关于 DataGetTool", ABOUT_TEXT)

    def create_widgets(self) -> None:
        tk.Label(
            self.root, text="输入文件 (.tar / .tar.gz / .tgz / .bak / .ba_ / .xml):"
        ).pack(anchor="w", padx=10, pady=(10, 0))
        file_row = tk.Frame(self.root)
        file_row.pack(fill="x", padx=10)
        tk.Entry(file_row, textvariable=self.input_file, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(file_row, text="选择文件", command=self.select_input).pack(side="left", padx=(5, 0))

        tk.Label(self.root, text="输出目录（.bak / .ba_ / .xml 文件可省略）:").pack(
            anchor="w", padx=10, pady=(10, 0)
        )
        out_row = tk.Frame(self.root)
        out_row.pack(fill="x", padx=10)
        tk.Entry(out_row, textvariable=self.output_dir, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(out_row, text="选择目录", command=self.select_output).pack(side="left", padx=(5, 0))

        buttons = tk.Frame(self.root)
        buttons.pack(pady=10)
        self.execute_btn = tk.Button(
            buttons,
            text="执行",
            command=self.execute_extract,
            bg="#4CAF50",
            fg="white",
            font=("Arial", 12, "bold"),
            width=12,
        )
        self.execute_btn.pack(side="left", padx=5)
        self.copy_btn = tk.Button(
            buttons, text="复制 SQL / 还原脚本", command=self.copy_sql, state="disabled", width=22
        )
        self.copy_btn.pack(side="left", padx=5)

        self.progress = ttk.Progressbar(self.root, mode="indeterminate")
        self.progress.pack(fill="x", padx=10)

        body = tk.Frame(self.root)
        body.pack(fill="both", expand=True, padx=10, pady=(6, 4))
        scrollbar = tk.Scrollbar(body)
        scrollbar.pack(side="right", fill="y")
        self.log_text = tk.Text(body, height=18, wrap="word", yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self.log_text.yview)
        self._configure_log_tags()

        self.sql_status = tk.Label(self.root, text="", anchor="w", fg="gray")
        self.sql_status.pack(fill="x", padx=10, pady=(0, 6))

    def select_input(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 TAR / TAR.GZ / BAK / BA_ / XML 文件",
            filetypes=[
                ("所有支持格式", "*.tar *.tar.gz *.tgz *.bak *.ba_ *.xml"),
                ("TAR 文件", "*.tar"),
                ("TAR.GZ 文件", "*.tar.gz *.tgz"),
                ("BAK 文件", "*.bak"),
                ("BA_ 文件", "*.ba_"),
                ("XML 文件", "*.xml"),
            ],
        )
        if path:
            self.input_file.set(path)

    def select_output(self) -> None:
        path = filedialog.askdirectory(title="选择输出目录")
        if path:
            self.output_dir.set(path)

    def _configure_log_tags(self) -> None:
        """日志区样式：版本号高亮、可用实例标绿、版本过低的实例变灰、SQL 用等宽字体。"""
        base = tkfont.Font(font=self.log_text.cget("font"))
        size = base.cget("size")
        version_font = base.copy()
        version_font.configure(weight="bold", size=size + 1 if size > 0 else size - 1)
        bold = base.copy()
        bold.configure(weight="bold")
        sql_font = base.copy()
        sql_font.configure(family="Consolas", size=max(8, size - 1) if size > 0 else size + 1)
        self.log_text.tag_configure("version", font=version_font, foreground="#0D47A1", background="#FFF3C4")
        self.log_text.tag_configure("ok", font=bold, foreground="#1B5E20")
        self.log_text.tag_configure("dim", foreground="#9E9E9E")
        self.log_text.tag_configure("sql", font=sql_font, foreground="#4A148C")

    def _highlight_versions(self, first: str, last: str) -> None:
        """给刚写入的一行里的版本名加高亮标签（first/last 为该行首尾索引）。"""
        text = self.log_text.get(first, last)
        stripped = text.lstrip()
        if stripped.startswith("✓"):
            self.log_text.tag_add("ok", first, last)
            return
        if stripped.startswith("✗"):
            self.log_text.tag_add("dim", first, last)
            return
        line = first.split(".")[0]
        candidates = [(m.start(), m.end()) for m in _BUILD_RE.finditer(text)]
        search_from = len(_VERSION_LABEL) if text.startswith(_VERSION_LABEL) else 0
        for name in _VERSION_NAMES:
            index = text.find(name, search_from)
            while index != -1:
                candidates.append((index, index + len(name)))
                index = text.find(name, index + len(name))
        taken: list[tuple[int, int]] = []
        for start, end in sorted(candidates, key=lambda r: r[1] - r[0], reverse=True):
            if any(not (end <= s or start >= e) for s, e in taken):
                continue
            taken.append((start, end))
            self.log_text.tag_add("version", f"{line}.{start}", f"{line}.{end}")

    def log(self, msg: str, tag: str | None = None) -> None:
        self.log_text.insert("end", msg + "\n")
        first = self.log_text.index("end-2c linestart")
        last = self.log_text.index("end-2c lineend")
        if tag:
            self.log_text.tag_add(tag, first, last)
        else:
            self._highlight_versions(first, last)
        self.log_text.see("end")
        self.root.update_idletasks()

    def _show(self, builder) -> None:
        """把弹窗切回主线程执行。"""
        self.root.after(0, lambda: builder())

    def _ask(self, builder):
        """在主线程弹出对话框并阻塞等待结果（工作线程中调用）。"""
        result: dict = {}
        done = threading.Event()

        def run() -> None:
            try:
                result["value"] = builder()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                done.set()

        self.root.after(0, run)
        done.wait()
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def _confirm(self, title: str, text: str) -> bool:
        return bool(self._ask(lambda: messagebox.askyesno(title, text, parent=self.root)))

    def _ask_password(self, server: str, user: str) -> str | None:
        return self._ask(
            lambda: simpledialog.askstring(
                "SQL Server 密码", f"请输入 {user} @ {server} 的密码：", show="*", parent=self.root
            )
        )

    def copy_sql(self) -> None:
        if not self.last_sql:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.last_sql)
        self.root.update()
        self.log("已将 SQL 复制到剪贴板")

    def refresh_sql_status(self) -> None:
        cfg = self.sql_config
        server = cfg.get("server") or "未配置（查询时自动选用本机兼容实例）"
        auth = "Windows 认证" if cfg.get("auth", "windows") == "windows" else f"SQL 登录 {cfg.get('user', '')}".strip()
        self.sql_status.config(text=f"SQL Server 连接：{server} | {auth} | 密码每次询问，不保存")

    def show_sql_settings(self) -> None:
        """SQL Server 连接设置对话框（用于读取压缩备份的备份头）。密码不保存。"""
        win = tk.Toplevel(self.root)
        win.title("SQL Server 连接设置")
        win.transient(self.root)
        win.grab_set()
        win.resizable(False, False)

        cfg = dict(self.sql_config)
        server_var = tk.StringVar(value=cfg.get("server") or "")
        auth_var = tk.StringVar(value="sql" if cfg.get("auth") == "sql" else "windows")
        user_var = tk.StringVar(value=cfg.get("user") or "")

        # 说明文字限定宽度换行：否则本机实例多时会把横跨两列的标签撑到近千像素，把右侧控件挤出窗口
        wrap = 440
        body = tk.Frame(win, padx=14, pady=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        tk.Label(body, text="服务器/实例:").grid(row=0, column=0, sticky="w", pady=(0, 8))
        tk.Entry(body, textvariable=server_var, width=40).grid(row=0, column=1, sticky="ew", pady=(0, 8))

        def sync_user() -> None:
            user_entry.config(state="normal" if auth_var.get() == "sql" else "disabled")

        tk.Label(body, text="认证方式:").grid(row=1, column=0, sticky="w", pady=(0, 8))
        auth_frame = tk.Frame(body)
        auth_frame.grid(row=1, column=1, sticky="w", pady=(0, 8))
        tk.Radiobutton(auth_frame, text="Windows 集成认证", variable=auth_var, value="windows", command=sync_user).pack(
            side="left"
        )
        tk.Radiobutton(auth_frame, text="SQL Server 登录", variable=auth_var, value="sql", command=sync_user).pack(
            side="left", padx=(16, 0)
        )

        tk.Label(body, text="用户名:").grid(row=2, column=0, sticky="w", pady=(0, 8))
        user_entry = tk.Entry(body, textvariable=user_var, width=40)
        user_entry.grid(row=2, column=1, sticky="ew", pady=(0, 8))

        local = core.list_local_sql_instances()
        if local:
            instance_lines = ["本机实例："] + [
                f"  {i['server']:<20} {i.get('product') or '版本未知'}  [{i.get('state') or '状态未知'}]" for i in local
            ]
        else:
            instance_lines = ["本机实例：未发现 SQL Server 实例"]
        tk.Label(
            body, text="\n".join(instance_lines), fg="gray", justify="left", anchor="w", wraplength=wrap
        ).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        tk.Label(
            body,
            text=(
                "服务器留空时，每次自动选用本机能读取该备份的实例。\n"
                "密码不保存，每次查询时弹窗输入。\n"
                "提示：备份文件路径在 SQL Server 服务端解析，需对 SQL Server 服务账户可读。"
            ),
            fg="gray",
            justify="left",
            anchor="w",
            wraplength=wrap,
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        def on_save() -> None:
            self.sql_config = {
                "server": server_var.get().strip(),
                "auth": auth_var.get(),
                "user": user_var.get().strip(),
            }
            try:
                core.save_sql_config(self.sql_config)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("设置", f"保存配置失败：{exc}", parent=win)
                return
            self.refresh_sql_status()
            win.destroy()

        buttons = tk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e")
        tk.Button(buttons, text="保存", command=on_save, width=10).pack(side="left")
        tk.Button(buttons, text="取消", command=win.destroy, width=10).pack(side="left", padx=(8, 0))
        win.bind("<Escape>", lambda _event: win.destroy())

        # 尺寸按内容自适应（实例数量不同高度也不同），并居中到主窗口
        sync_user()
        win.update_idletasks()
        width, height = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 3
        win.geometry(f"{width}x{height}+{x}+{y}")

    # ─── 执行 ─────────────────────────────────────────────────────────────
    def execute_extract(self) -> None:
        input_path = self.input_file.get()
        output_path = self.output_dir.get()
        lower = input_path.lower()

        if not os.path.isfile(input_path):
            messagebox.showerror("错误", "请选择有效的输入文件")
            return
        needs_output = lower.endswith((".tar", ".tar.gz", ".tgz"))
        if needs_output and not os.path.isdir(output_path):
            messagebox.showerror("错误", "请选择有效的输出目录")
            return

        self.log(f"源文件: {input_path}")
        if output_path:
            self.log(f"输出目录: {output_path}")
        self.log("开始处理...")
        self.execute_btn.config(state="disabled")
        self.progress.start()
        threading.Thread(target=self._run, args=(input_path, output_path), daemon=True).start()

    def _run(self, input_path: str, output_path: str) -> None:
        try:
            lower = input_path.lower()
            if lower.endswith(".ba_"):
                self._do_ba(input_path, output_path)
            elif lower.endswith(".bak"):
                self._do_bak(input_path)
            elif lower.endswith(".xml"):
                self._do_xml(input_path)
            elif lower.endswith((".tar", ".tar.gz", ".tgz")):
                self._do_tar(input_path, output_path)
            else:
                raise core.ToolError("INVALID_INPUT", "不支持的文件格式")
        except core.ToolError as exc:
            self.log(f"错误：{exc.message}")
            self._show(lambda: messagebox.showerror("错误", exc.message))
        except Exception as exc:  # noqa: BLE001
            self.log(f"错误：{exc}")
            self._show(lambda: messagebox.showerror("错误", str(exc)))
        finally:
            self.root.after(0, self._finish)

    def _finish(self) -> None:
        self.execute_btn.config(state="normal")
        self.progress.stop()

    def _do_tar(self, input_path: str, output_path: str) -> None:
        self.log("检测到 TAR 文件，正在解包...")
        result = core.restore_tar(input_path, output_path)
        for line in result["logs"]:
            self.log(line)
        dumps = result["dump_files"]
        if dumps:
            self.log("找到 .dump 文件：")
            for dump in dumps:
                self.log(f"  - {dump}")
            self.log("还原完成！")
        else:
            self.log("未找到 .dump 文件（已解包所有文件）")
        entries = len(result["logs"]) - 1
        self._show(lambda: messagebox.showinfo("完成", f"共 {entries} 个条目，其中 {len(dumps)} 个 .dump 文件"))

    def _do_ba(self, input_path: str, output_path: str) -> None:
        self.log("检测到 .ba_ 文件，正在处理...")
        result = core.extract_ba(input_path, output_path)
        for line in result["logs"]:
            self.log(line)
        self.log("BA_ 文件处理完成！解压后的 .bak 在同级 extracted 文件夹中")
        self._show(
            lambda: messagebox.showinfo(
                "完成", f"已解压并转换 {len(result['bak_files'])} 个文件\n输出：{result['output_dir']}"
            )
        )

    def _do_xml(self, input_path: str) -> None:
        self.log("检测到 XML 文件，正在检查编码...")
        result = core.process_xml(input_path)
        for line in result["logs"]:
            self.log(line)
        total = len([p for p in Path(result["folder"]).iterdir() if p.is_file() and p.suffix.lower() == ".xml"])
        non_utf8 = len(result["non_utf8"])
        if non_utf8:
            message = f"发现 {non_utf8} 个非 UTF-8 文件，已转换到：\n{result['converted_folder']}"
        else:
            message = f"全部 {total} 个 XML 文件均为 UTF-8 编码。"
        if result["split_files"]:
            message += f"\n\n已拆分为 {len(result['split_files'])} 个子文件：\n{result['split_folder']}"
            if result.get("copied_files"):
                message += "\n已一并复制：" + "、".join(Path(p).name for p in result["copied_files"])
        elif result["split_folder"]:
            message += f"\n\n拆分未成功，详见日志。"
        self._show(lambda: messagebox.showinfo("处理完成", message))

    def _do_bak(self, input_path: str) -> None:
        self.log("检测到 .bak 文件，正在诊断...")
        info = core.inspect_bak(input_path)
        for line in info["logs"]:
            self.log(line)
        commands = info["sql_commands"]
        self.log("-" * 60)
        self.log("可直接执行的 SQL（备份路径按 SQL Server 服务端解析）：")
        for key in ("connect_hint", "headeronly", "filelistonly", "restore_template"):
            for part in commands[key].split("\n"):
                self.log("  " + part, "sql")
        self.last_sql = "\n".join(commands[key] for key in ("connect_hint", "headeronly", "filelistonly", "restore_template"))
        self.root.after(0, lambda: self.copy_btn.config(state="normal"))
        summary = (
            f"格式：{info['format']}\n"
            f"SQL Server 版本：{info['version'] or '需通过实例查询'}\n"
            f"备份类型：{info['backup_type']}\n\n" + "\n".join(info["hints"][:3])
        )
        needs_query = info["format"] == core.FORMAT_MSSQLBAK or (
            info["format"] == core.FORMAT_MTF and info["version_code"] is None
        )
        result = None
        if info["format"] == core.FORMAT_UNKNOWN:
            self._show(lambda: messagebox.showwarning("不是 SQL Server 备份", summary))
            return
        if needs_query:
            result = self._query_header(input_path, info)
        if result:
            self.log("-" * 60)
            self.log("查询成功：")
            for line in self._summary_lines(result):
                self.log(line)
            script_path = None
            if result["files"]:
                try:
                    script_path = core.write_restore_script(input_path, result["files"], result["header"][0])
                    self.last_sql = script_path.read_text(encoding="utf-8-sig")
                    self.log(f"已生成还原脚本：{script_path}")
                    self.log("  把脚本中的 <目录> 换成 SQL Server 服务端的数据目录，在 SSMS 中执行即可还原。")
                except Exception as exc:  # noqa: BLE001
                    self.log(f"生成还原脚本失败：{exc}")
            self.log("BAK 文件处理完成！")
            head = result["summary"]
            text = (
                f"数据库：{head['database']}\n备份类型：{head['backup_type']}\n"
                f"备份时间：{head['backup_start']}\n备份软件：{head['software']}\n\n"
                f"还原脚本：{script_path or '未生成'}"
            )
            self._show(lambda: messagebox.showinfo("完成", text))
            return
        self.log("BAK 文件处理完成！")
        self._show(lambda: messagebox.showinfo("完成", summary))

    def _summary_lines(self, result: dict) -> list[str]:
        head = result["summary"]
        server = result["server"]
        lines = [
            f"  实例：{server['server_name']}  {server['product']} {server['version']}（{server['edition']}）",
            f"  数据库：{head['database']}    备份类型：{head['backup_type']}",
            f"  备份时间：{head['backup_start']} ~ {head['backup_finish']}    来源服务器：{head['server']}",
            f"  备份软件：{head['software']}    数据库内部版本：{head['database_version']}"
            f"（{head['database_version_name'] or '未知'}）",
            f"  压缩：{'是' if head['compressed'] else '否'}  加密：{'是' if head['encrypted'] else '否'}  "
            f"校验和：{'有' if head['has_checksums'] else '无'}  损坏标志：{'是！' if head['damaged'] else '否'}",
        ]
        if result["backup_count"] > 1:
            lines.append(f"  文件内共 {result['backup_count']} 个备份集（脚本使用 Position={head['position']} 的那个）：")
            for row in result["header"]:
                lines.append(
                    f"    - Position {row.get('Position')}：{row.get('BackupTypeDescription') or row.get('BackupType')}"
                    f"  {row.get('DatabaseName')}  {row.get('BackupStartDate')}"
                )
        lines.append(f"  文件列表（{len(result['files'])} 个）：")
        for row in result["files"]:
            kind = {"D": "数据", "L": "日志"}.get(row.get("Type"), str(row.get("Type")))
            size = row.get("Size")
            size_text = f"  {float(size) / 1024 / 1024:.1f} MB" if isinstance(size, (int, float)) else ""
            lines.append(f"    - {row.get('LogicalName')}  [{kind}]{size_text}  ← {row.get('PhysicalName')}")
        return lines

    def _query_header(self, input_path: str, info: dict) -> dict | None:
        """通过 SQL Server 实例读取备份头；Windows 认证失败时可改用 SQL 账号重试。"""
        cfg = dict(self.sql_config)
        if not cfg.get("server"):
            usable = [i for i in info["local_instances"] if i.get("compatible")]
            running = [i for i in usable if i.get("state") == "RUNNING"]
            pick = (running or usable or [None])[0]
            if pick is None:
                self.log("没有能读取该备份的 SQL Server 实例，跳过备份头查询。")
                return None
            cfg["server"] = pick["server"]
            self.log(f"未配置连接，自动选用实例 {pick['server']}（{pick['product']}）")
        if not self._confirm("查询备份头", f"是否通过 {cfg['server']} 读取备份头并生成还原脚本？"):
            self.log("已跳过备份头查询。")
            return None
        auth = cfg.get("auth", "windows")
        user = cfg.get("user", "")
        for _attempt in range(3):
            password = ""
            if auth == "sql":
                password = self._ask_password(cfg["server"], user)
                if password is None:
                    self.log("已取消密码输入，跳过备份头查询。")
                    return None
            self.log(f"正在通过 {cfg['server']} 读取备份头（{'Windows 认证' if auth == 'windows' else user}）...")
            try:
                return core.query_backup_header(
                    input_path, server=cfg["server"], auth=auth, user=user, password=password,
                    instances=info["local_instances"],
                )
            except core.ToolError as exc:
                self.log(f"查询失败：{exc.message}")
                login_failed = exc.extra.get("native_code") in (18456, 18452, 4060)
                if login_failed and auth == "windows" and self._confirm(
                    "登录失败", "Windows 集成认证无法登录该实例。\n是否改用 SQL Server 账号（如 sa）重试？"
                ):
                    user = self._ask(
                        lambda: simpledialog.askstring(
                            "用户名", "SQL Server 登录名：", initialvalue=self.sql_config.get("user") or "sa",
                            parent=self.root,
                        )
                    ) or ""
                    if not user:
                        return None
                    auth = "sql"
                    continue
                return None
        return None


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    root = tk.Tk()
    app = DataGetTool(root)
    if argv and os.path.isfile(argv[0]):
        app.input_file.set(argv[0])
        root.after(200, app.execute_extract)
    root.mainloop()


if __name__ == "__main__":
    main()
