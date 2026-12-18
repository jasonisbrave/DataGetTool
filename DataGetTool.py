"""DataGetTool v0.1.2 —— 单一版本的桌面工具（tkinter）。

业务逻辑全部在 datagettool_core.py，这里只负责界面、线程与弹窗。

功能：
- 将 .tar / .tar.gz / .tgz 解包还原出 .dump 文件
- 读取 .bak 对应的 SQL Server 版本，诊断兼容的本机实例，给出可直接执行的 SQL
- 压缩/加密备份（MSSQLBAK）或读不到版本时，通过 SQL Server 实例读取备份头并生成还原脚本
- 勾选后可直接还原（默认不覆盖同名数据库）：完整备份 .bak → SQL Server 实例；pg_dump 归档 .dump → PostgreSQL；
  .ba_ 解出的 .bak 也会接着还原
- 处理 .ba_（gzip / 7z）解压后添加 .bak 后缀
- 在 [设置] 菜单里清理本工具直接还原过的数据库（删除前弹框确认）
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
    "勾选后可直接还原（默认不覆盖同名数据库）：完整备份 .bak → SQL Server 实例，\n"
    "pg_dump 归档 .dump → PostgreSQL；.ba_ 解出的 .bak 也会接着还原\n"
    "在 [设置] 菜单里清理本工具还原过的数据库（删除前会弹框确认）\n"
    "处理 .ba_ 文件（gzip 或 7z 压缩），解压后添加 .bak 后缀\n"
    "导入 .xml 文件：检查所在文件夹所有 XML 是否 UTF-8 编码，\n"
    "非 UTF-8 文件自动转换为 UTF-8 并保存到同级新文件夹；\n"
    "超过 100MB 的 XML 自动拆分为多个子文件（100万–250万行/个），\n"
    "并把同目录的 公共档案.xml 复制到拆分文件夹"
)


_REQUIRED_COLOR = "#C62828"


def _required_label(parent, text: str) -> tk.Frame:
    """必填项的标签：红色星号 + 文字。"""
    frame = tk.Frame(parent)
    tk.Label(frame, text="*", fg=_REQUIRED_COLOR).pack(side="left")
    tk.Label(frame, text=text).pack(side="left")
    return frame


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
        self._sql_session: dict = {}  # 本次查询实际连上的连接参数（含密码），任务结束后清空
        self.create_menu()
        self.create_widgets()
        self.refresh_sql_status()

    # ─── 菜单 / 界面 ─────────────────────────────────────────────────────
    def create_menu(self) -> None:
        menubar = Menu(self.root)
        settings_menu = Menu(menubar, tearoff=0)
        settings_menu.add_command(label="SQL Server 连接设置…", command=self.show_sql_settings)
        settings_menu.add_separator()
        settings_menu.add_command(label="清理已还原数据库…", command=self.show_cleanup)
        menubar.add_cascade(label="设置", menu=settings_menu)
        help_menu = Menu(menubar, tearoff=0)
        help_menu.add_command(label="关于", command=self.show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)
        self.root.config(menu=menubar)

    def show_about(self) -> None:
        messagebox.showinfo("关于 DataGetTool", ABOUT_TEXT)

    def create_widgets(self) -> None:
        _required_label(self.root, "输入文件 (.tar / .tar.gz / .tgz / .bak / .ba_ / .dump / .xml):").pack(
            anchor="w", padx=10, pady=(10, 0)
        )
        file_row = tk.Frame(self.root)
        file_row.pack(fill="x", padx=10)
        tk.Entry(file_row, textvariable=self.input_file, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(file_row, text="选择文件", command=self.select_input).pack(side="left", padx=(5, 0))

        tk.Label(self.root, text="输出目录（可选：留空时输出到输入文件所在目录）:").pack(
            anchor="w", padx=10, pady=(10, 0)
        )
        out_row = tk.Frame(self.root)
        out_row.pack(fill="x", padx=10)
        tk.Entry(out_row, textvariable=self.output_dir, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(out_row, text="选择目录", command=self.select_output).pack(side="left", padx=(5, 0))
        tk.Button(out_row, text="清除", width=4, command=lambda: self.output_dir.set("")).pack(side="left", padx=(5, 0))

        self.restore_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            self.root,
            variable=self.restore_var,
            text="直接还原到数据库服务器（.bak → SQL Server 实例；.dump → PostgreSQL）\n"
                 "      .ba_ 解出的 .bak 也会接着还原；同名库已存在时会再问一次是否覆盖",
            justify="left",
        ).pack(anchor="w", padx=10, pady=(6, 0))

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
            title="选择 TAR / TAR.GZ / BAK / BA_ / DUMP / XML 文件",
            filetypes=[
                ("所有支持格式", "*.tar *.tar.gz *.tgz *.bak *.ba_ *.dump *.xml"),
                ("TAR 文件", "*.tar"),
                ("TAR.GZ 文件", "*.tar.gz *.tgz"),
                ("BAK 文件", "*.bak"),
                ("BA_ 文件", "*.ba_"),
                ("PostgreSQL dump", "*.dump"),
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
        """在主线程弹出对话框并阻塞等待结果（工作线程中调用）。

        已经在主线程里时直接弹：主线程靠事件循环执行回调，在这里等它就是等自己，界面会卡死。
        """
        if threading.current_thread() is threading.main_thread():
            return builder()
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
            sql_login = auth_var.get() == "sql"
            user_entry.config(state="normal" if sql_login else "disabled")
            user_star.config(text="*" if sql_login else "")  # Windows 集成认证用的是当前 Windows 账号，不需要用户名

        _required_label(body, "认证方式:").grid(row=1, column=0, sticky="w", pady=(0, 8))
        auth_frame = tk.Frame(body)
        auth_frame.grid(row=1, column=1, sticky="w", pady=(0, 8))
        tk.Radiobutton(auth_frame, text="Windows 集成认证", variable=auth_var, value="windows", command=sync_user).pack(
            side="left"
        )
        tk.Radiobutton(auth_frame, text="SQL Server 登录", variable=auth_var, value="sql", command=sync_user).pack(
            side="left", padx=(16, 0)
        )

        user_label = tk.Frame(body)
        user_star = tk.Label(user_label, text="*", fg=_REQUIRED_COLOR)
        user_star.pack(side="left")
        tk.Label(user_label, text="用户名（SQL Server 登录时必填）:").pack(side="left")
        user_label.grid(row=2, column=0, sticky="w", pady=(0, 8))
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
                "带 * 的为必填项。\n"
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
            if auth_var.get() == "sql" and not user_var.get().strip():
                messagebox.showwarning("设置", "认证方式为「SQL Server 登录」时，用户名为必填项。", parent=win)
                user_entry.focus_set()
                return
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

    # ─── 清理已还原数据库 ───────────────────────────────────────────────────
    def _confirm_cleanup(self, entries: list[dict], parent) -> bool:
        """删除数据库之前必须弹框确认：列出要删的库和它所在的服务器（取自每条记录本身），默认选「否」。"""
        labels = sorted({f"{core.RESTORE_ENGINES.get(item.get('engine'), '')} {item.get('server', '')}".strip() for item in entries})
        several = len(labels) > 1  # 列表里正常只有一台服务器；万一是多台，库名后面标上各自的服务器
        names = "\n".join(
            f"  • {item['database']}" + (f"（{item.get('server', '')}）" if several else "") + (f"（{item['state']}）" if item.get("state") else "")
            for item in entries
        )
        return bool(messagebox.askyesno(
            "确认清理数据库",
            f"将从 {'、'.join(labels)} 删除以下 {len(entries)} 个数据库。\n数据库及其数据文件会被一并删除，无法恢复：\n\n{names}\n\n"
            "清理期间请勿让其它程序删除并重建同名数据库。\n确定删除吗？",
            icon="warning",
            default=messagebox.NO,
            parent=parent,
        ))

    def show_cleanup(self) -> None:
        """列出本工具直接还原过的数据库，选中后删除。只认记录文件里的库；删除之前一定弹框确认。"""
        win = tk.Toplevel(self.root)
        win.title("清理已还原数据库")
        win.transient(self.root)
        win.grab_set()
        win.geometry("980x460")
        servers = core.restored_servers()
        state: dict = {"entries": [], "password": "", "busy": False, "auth": "windows", "user": ""}
        server_var = tk.StringVar(value=servers[0]["label"] if servers else "")
        status = tk.StringVar(value="")

        top = tk.Frame(win)
        top.pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(top, text="服务器:").pack(side="left")
        box = ttk.Combobox(
            top, textvariable=server_var, values=[item["label"] for item in servers],
            state="readonly" if servers else "disabled", width=44,
        )
        box.pack(side="left", padx=(6, 0))
        box.bind("<<ComboboxSelected>>", lambda _event: refresh())
        tk.Button(top, text="刷新", command=lambda: refresh(), width=8).pack(side="left", padx=(8, 0))
        tk.Label(
            win,
            fg="gray",
            justify="left",
            anchor="w",
            text="只列出本工具直接还原过的数据库。清理 = 删除数据库及其数据文件，删除后无法恢复。\n"
                 "刷新时会连接服务器查看现状；需要密码时会弹窗询问，密码只在本次窗口中使用。",
        ).pack(fill="x", padx=14, pady=(4, 8))
        columns = (("database", "数据库", 220), ("state", "状态", 190), ("connections", "连接数", 60),
                   ("restored_at", "还原时间", 140), ("source", "来源", 300))
        body = tk.Frame(win)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 4))
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        tree = ttk.Treeview(body, columns=[item[0] for item in columns], show="headings", selectmode="extended")
        for key, text, width in columns:
            tree.heading(key, text=text)
            tree.column(key, width=width, anchor="w")
        tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        tree.configure(yscrollcommand=scroll.set)
        tk.Label(win, textvariable=status, fg="gray", anchor="w").pack(fill="x", padx=14)
        buttons = tk.Frame(win)
        buttons.pack(pady=(4, 12))
        tk.Button(buttons, text="全选", width=8, command=lambda: tree.selection_set(tree.get_children())).pack(side="left")
        tk.Button(buttons, text="清理所选数据库", width=16, command=lambda: cleanup()).pack(side="left", padx=(8, 0))
        tk.Button(buttons, text="仅移除记录", width=12, command=lambda: forget()).pack(side="left", padx=(8, 0))
        tk.Button(buttons, text="关闭", width=8, command=win.destroy).pack(side="left", padx=(8, 0))

        def current() -> dict:
            return next((item for item in servers if item["label"] == server_var.get()), {})

        def ask_password(server: dict) -> str | None:
            # 一台服务器只问一次密码：之后查看 / 删除这台服务器上的库，都用 state 里记下的这一套账号
            user = state["user"]
            if server["engine"] == "postgresql":
                return simpledialog.askstring(
                    "PostgreSQL 密码", f"请输入 {server['server']} 上 {user} 的密码（服务器不要求密码时留空）：",
                    show="*", parent=win,
                )
            if state["auth"] != "sql":
                return ""
            return simpledialog.askstring(
                "SQL Server 密码", f"请输入 {user} @ {server['server']} 的密码：", show="*", parent=win
            )

        def show_rows(rows: list[dict]) -> None:
            state["entries"] = rows
            tree.delete(*tree.get_children())
            for index, item in enumerate(rows):
                if item.get("check_error"):
                    shown, connections = f"查不到：{item['check_error']}", ""
                else:
                    shown = item["state"] if item.get("state") else ("已不存在" if "state" in item else "未核对")
                    if item.get("state") and item.get("identity_ok") is not True:
                        shown += "（无法核对是当时还原的那一个：不会删除）"
                    connections = item.get("connections", "")
                tree.insert("", "end", iid=f"r{index}", values=(
                    item["database"], shown, connections, item.get("restored_at", ""), item.get("source", ""),
                ))

        def refresh() -> None:
            server = current()
            state["generation"] = state.get("generation", 0) + 1  # 每次刷新一个新的序号：晚到的旧结果不许覆盖新结果
            generation = state["generation"]
            show_rows([])
            if state["busy"]:
                return
            if not server:
                status.set("还没有还原记录。用本工具直接还原成功的数据库会出现在这里。")
                return
            entries = core.restored_entries_for(server["engine"], server["server"])
            if not entries:
                status.set("这台服务器上没有还原记录。")
                return
            if server["engine"] == "postgresql":
                state["auth"], state["user"] = "", entries[0].get("user") or "postgres"
            else:  # 密码按最近一次还原用的账号来问；这台服务器上的库随后都用这一套账号去查、去删
                state["auth"] = entries[0].get("auth") or self.sql_config.get("auth") or "windows"
                state["user"] = entries[0].get("user") or (self.sql_config.get("user") if state["auth"] == "sql" else "")
            password = ask_password(server)
            if password is None:  # 取消输入密码：只列记录，不核对服务器
                show_rows(entries)
                status.set("已列出还原记录（没有连接服务器，状态未核对）。")
                return
            state["password"] = password
            status.set("正在连接服务器查看现状...")
            win.config(cursor="watch")
            login = {"auth": state["auth"], "user": state["user"]}

            def work() -> None:
                try:
                    rows = core.check_restored_databases(entries, password=password, **login)
                except Exception as exc:  # noqa: BLE001
                    rows = [{**item, "check_error": str(exc).splitlines()[0][:200]} for item in entries]
                self.root.after(0, lambda: done(server, login, generation, rows))

            def done(for_server: dict, used_login: dict, generation: int, rows: list[dict]) -> None:
                if generation != state["generation"] or current() is not for_server or login != used_login:
                    return  # 查询期间换了服务器或又刷新过：这批结果已经对不上现在的选择，丢掉
                try:
                    win.config(cursor="")
                    show_rows(rows)
                except tk.TclError:  # 窗口已经关了
                    return
                missing = [item for item in rows if not item.get("check_error") and item.get("state") is None]
                status.set("已更新。" + (f"{len(missing)} 个库已经不存在，选中后清理只会清除记录。" if missing else ""))

            threading.Thread(target=work, daemon=True).start()

        def selected_records() -> list[dict]:
            return [state["entries"][int(iid[1:])] for iid in tree.selection()]

        def cleanup() -> None:
            if state["busy"]:  # 正在删：重复点击不再启动第二个任务
                return
            selected = selected_records()
            server = current()
            if not selected or not server:
                messagebox.showwarning("提示", "请先在列表里选中要清理的数据库（按住 Ctrl / Shift 可多选）。", parent=win)
                return
            if not self._confirm_cleanup(selected, win):
                self.log(f"已取消清理 {server['label']} 上的 {len(selected)} 个数据库。")
                return
            state["busy"] = True
            win.config(cursor="watch")
            status.set("正在删除...")
            password, login = state["password"], {"auth": state["auth"], "user": state["user"]}

            def work() -> None:
                results, in_use = [], []
                for item in selected:
                    if state.get("closed"):  # 窗口已经关了：剩下的库不再处理
                        results.append({**item, "skipped": True})
                        continue
                    try:
                        result = core.drop_restored_database(item, password=password, **login)
                    except Exception as exc:  # noqa: BLE001 — 单个库出错不能中断后面的库
                        message = exc.message if isinstance(exc, core.ToolError) else f"清理时出现意外错误：{exc}"
                        results.append({"database": item["database"], "ok": False, "message": message})
                        continue
                    if result.get("code") == "DB_IN_USE":  # 有别的连接在用：单独问一次要不要断开
                        in_use.append((item, result))
                    else:
                        results.append(result)
                for item, pending in in_use:
                    if state.get("closed"):  # 窗口关了就没人能回答「是否断开连接」：不删
                        results.append({**pending, "skipped": True})
                        continue
                    name, count = item["database"], pending.get("connections", 0)
                    where = f"{core.RESTORE_ENGINES[item['engine']]} {item['server']}"  # 取自所选记录本身
                    ok = self._ask(lambda: messagebox.askyesno(
                        "数据库正在使用",
                        f"{where} 上的数据库 {name} 正被 {count} 个连接使用，没有删除。\n\n"
                        "断开这些连接并继续删除吗？连接里正在执行的操作会被回滚。",
                        icon="warning", default=messagebox.NO, parent=win,
                    ))
                    if not ok:
                        results.append({**pending, "skipped": True})
                        continue
                    try:
                        results.append(core.drop_restored_database(item, password=password, force=True, **login))
                    except Exception as exc:  # noqa: BLE001
                        message = exc.message if isinstance(exc, core.ToolError) else f"清理时出现意外错误：{exc}"
                        results.append({"database": name, "ok": False, "message": message})
                self.root.after(0, lambda: done(results))

            def done(results: list[dict]) -> None:
                state["busy"] = False
                for item in results:
                    self.log("清理：" + item.get("message", item["database"]))
                if state.get("closed"):  # 窗口已经关了：结果记在主界面日志里就够了
                    return
                deleted = [item["database"] for item in results if item.get("dropped")]
                stale = [item["database"] for item in results if item.get("journal_error")]  # 库处理完了，记录文件却没写成
                gone = [item["database"] for item in results if item.get("ok") and not item.get("dropped") and not item.get("journal_error")]
                failed = [item for item in results if not item.get("ok") and not item.get("skipped")]
                skipped = [item["database"] for item in results if item.get("skipped")]
                lines = [f"已删除 {len(deleted)} 个数据库：{'、'.join(deleted) or '无'}"]
                if gone:
                    lines.append(f"已经不存在、只清除了记录：{'、'.join(gone)}")
                if stale:
                    lines.append(f"记录没能更新（下次刷新还会列出来，再清理一次只会清除记录）：{'、'.join(stale)}")
                if skipped:
                    lines.append(f"正在使用、没有删除：{'、'.join(skipped)}")
                if failed:
                    lines.append(f"删除失败 {len(failed)} 个：" + "；".join(f"{item['database']}（{item['message'].splitlines()[0]}）" for item in failed))
                status.set("清理结束。")
                try:
                    win.config(cursor="")
                except tk.TclError:
                    pass
                (messagebox.showwarning if failed or stale else messagebox.showinfo)("清理结果", "\n".join(lines), parent=win)
                refresh()

            def guarded() -> None:
                try:
                    work()
                except Exception as exc:  # noqa: BLE001 — 意外错误也要回到界面，窗口不能一直停在「正在删除」
                    failed = {"database": "、".join(item["database"] for item in selected), "ok": False, "message": f"清理时出现意外错误：{exc}"}
                    self.root.after(0, lambda: done([failed]))

            threading.Thread(target=guarded, daemon=True).start()

        def forget() -> None:
            """只从记录里移除：不连接服务器、不删除任何东西（给核对不上身份、或者已经手动处理过的库用）。"""
            selected = selected_records()
            if not selected:
                messagebox.showwarning("提示", "请先在列表里选中要移除记录的数据库。", parent=win)
                return
            names = "、".join(item["database"] for item in selected)
            if not messagebox.askyesno(  # 按钮回调本身就在界面线程里：直接问
                "仅移除记录",
                f"只把 {len(selected)} 条还原记录从列表里去掉，不连接服务器、不删除任何数据库：\n\n  • {names}\n\n确定移除吗？",
                icon="question", default=messagebox.NO, parent=win,
            ):
                return
            for item in selected:
                try:
                    self.log("记录：" + core.forget_restored_record(item)["message"])
                except Exception as exc:  # noqa: BLE001
                    self.log(f"记录：移除 {item['database']} 的记录失败：{exc}")
            refresh()

        def closing(event) -> None:
            if event.widget is win:
                state["closed"] = True  # 正在进行的批量清理不再处理剩下的库

        win.bind("<Destroy>", closing)
        win.bind("<Escape>", lambda _event: win.destroy())
        refresh()

    # ─── 执行 ─────────────────────────────────────────────────────────────
    def execute_extract(self) -> None:
        input_path = self.input_file.get()
        output_path = self.output_dir.get()
        lower = input_path.lower()

        if not os.path.isfile(input_path):
            messagebox.showerror("错误", "请选择有效的输入文件")
            return
        if output_path and not os.path.isdir(output_path):
            messagebox.showerror("错误", f"输出目录不存在：\n{output_path}\n请重新选择，或点「清除」后输出到输入文件所在目录。")
            return

        self.log(f"源文件: {input_path}")
        self.log(f"输出目录: {output_path}" if output_path else "输出目录: 未选择，输出到输入文件所在目录")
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
            elif lower.endswith(".dump"):
                self._do_dump(input_path)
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
        self.progress.config(mode="indeterminate", value=0)
        self._sql_session = {}  # 密码只在一次任务期间留在内存里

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
        self.log(f"解包输出目录: {result['output_dir']}")
        self._show(lambda: messagebox.showinfo(
            "完成", f"共 {entries} 个条目，其中 {len(dumps)} 个 .dump 文件\n输出：{result['output_dir']}"
        ))

    def _do_ba(self, input_path: str, output_path: str) -> None:
        self.log("检测到 .ba_ 文件，正在处理...")
        result = core.extract_ba(input_path, output_path)
        for line in result["logs"]:
            self.log(line)
        baks = [str(item) for item in result["bak_files"]]
        self.log(f"BA_ 文件处理完成！解压后的 .bak 在：{result['output_dir']}")
        if self.restore_var.get():
            if len(baks) == 1:
                self.log("-" * 60)
                self.log(f"已勾选「直接还原」：接着处理解出来的 {Path(baks[0]).name}（先读备份头，再确认）。")
                return self._do_bak(baks[0])  # 读备份头、确认、执行都在 .bak 的流程里
            if baks:
                self.log(f"解出了 {len(baks)} 个 .bak，无法判断要还原哪一个：请把要还原的那个 .bak 作为输入文件重新执行。")
        self._show(
            lambda: messagebox.showinfo(
                "完成", f"已解压并转换 {len(baks)} 个文件\n输出：{result['output_dir']}"
            )
        )

    def _do_dump(self, input_path: str) -> None:
        """PostgreSQL pg_dump 归档：默认只读归档信息并给出手动还原命令；勾选后才连库还原。"""
        self.log("检测到 PostgreSQL dump 文件，正在读取归档信息（不连数据库）...")
        info = core.describe_pg_archive(input_path)
        self.log(f"  来源数据库：{info['source_db']}    归档时间：{info['created_at']}")
        self.log(f"  来源 PostgreSQL：{info['source_version']}    pg_dump：{info['pg_dump_version']}    大小：{info['size_mb']} MB")
        self.log(f"  TOC 条目：{info['toc_entries']}    格式：{info['format']}（{info['compression']}）")
        cfg = core.load_pg_config()
        if not self.restore_var.get():
            self.log("未勾选直接还原。手动还原可执行（目标库需先建好）：")
            self.log(
                f'pg_restore -h {cfg["host"]} -p {cfg["port"]} -U {cfg["user"]} -d <目标库> '
                f'--no-owner --no-privileges "{input_path}"',
                "sql",
            )
            self._show(lambda: messagebox.showinfo(
                "PostgreSQL dump",
                f"来源：{info['source_db']}（PostgreSQL {info['source_version']}）\n\n"
                "如需直接还原，勾选「直接还原到数据库服务器」后再执行。",
            ))
            return
        settings = self._ask(lambda: self._pg_dialog(cfg, info["source_db"]))
        if not settings:
            self.log("已取消直接还原。")
            return
        try:
            plan = core.plan_pg_restore(
                input_path,
                host=settings["host"],
                port=settings["port"],
                user=settings["user"],
                password=settings["password"],
                db_name=settings["database"],
            )
        except core.ToolError as exc:
            self.log(f"直接还原不可用：{exc.message}")
            self._show(lambda: messagebox.showwarning("无法直接还原", exc.message))
            return
        cfg.update({key: settings[key] for key in ("host", "port", "user")})
        try:
            core.save_pg_config(cfg)  # 只存主机 / 端口 / 用户，密码不落盘
        except OSError as exc:
            self.log(f"（连接配置未保存：{exc}）")
        self.log("-" * 60)
        self.log("直接还原方案（尚未执行）：")
        self.log(f"  服务器：{plan['host']}:{plan['port']}（PostgreSQL {plan['server_version']}）    用户：{plan['user']}")
        self.log(f"  目标数据库：{plan['database']}    并行：{plan['jobs']}")
        self.log(f"  客户端工具：{plan['pg_bin']}")
        for warning in plan["warnings"]:
            self.log(f"  注意：{warning}")
        self.log(f"  将执行：{plan['statement']}", "sql")
        archive = plan["archive"]
        text = (
            f"将连接 {plan['host']}:{plan['port']}（PostgreSQL {plan['server_version']}），用户 {plan['user']}。\n\n"
            f"1. 创建数据库 {plan['database']}\n"
            f"2. pg_restore 导入：{Path(input_path).name}\n"
            f"   （来源 {archive['source_db']}，PostgreSQL {archive['source_version']}，{archive['size_mb']} MB）\n\n"
            "确定要还原吗？"
        )
        if not self._confirm("确认直接还原", text):
            self.log("已取消直接还原。")
            return
        if plan["exists"]:
            existing = plan["existing"]
            overwrite = self._ask(lambda: messagebox.askyesno(
                "同名数据库已存在",
                f"服务器上已有数据库 {plan['database']}（{existing['owner']}，{existing['size']}）。\n\n"
                "继续会用备份覆盖它：先把备份完整还原成一个临时库，确认成功后才删除现在这个库，原有数据无法恢复。\n确定覆盖吗？",
                icon="warning",
                default=messagebox.NO,
                parent=self.root,
            ))
            if not overwrite:
                self.log("未确认覆盖同名库，已取消直接还原。")
                return
        self.log("正在还原（大归档可能需要几十分钟）...")
        outcome = core.execute_pg_restore(
            plan,
            password=settings["password"],
            replace=plan["exists"],
            on_progress=self._on_pg_progress,
            on_tick=self._on_pg_tick,
        )
        self.root.after(0, lambda: self._show_progress(100, 4, None))
        self.log("-" * 60)
        tables = f"共 {outcome['tables']} 张表，" if outcome.get("tables") is not None else ""
        size = f"大小 {outcome['size']}，" if outcome.get("size") else ""
        self.log(f"还原完成：数据库 {outcome['database']} {tables}{size}用时 {outcome['duration_sec'] / 60:.1f} 分钟", "ok")
        self.log(f"  日志：{outcome['log']}")
        if outcome["warning_count"]:
            self.log(f"  注意：pg_restore 给出 {outcome['warning_count']} 条警告，详见日志。")
        if outcome.get("verify_error"):  # pg_restore 正常返回、只是核对查询没做成：不算失败，但要说清楚
            self.log(f"  注意：没能核对还原后的表数量和大小（{outcome['verify_error']}），使用前请自行确认。")
        detail = (tables + size).rstrip("，")
        self._show(lambda: messagebox.showinfo(
            "还原完成",
            f"数据库 {outcome['database']} 已还原到 {plan['host']}:{plan['port']}。" + (f"\n{detail}。" if detail else ""),
        ))

    def _pg_dialog(self, cfg: dict, default_db: str) -> dict | None:
        """PostgreSQL 连接参数 + 目标库名的小表单（主线程里弹出）；取消返回 None。密码只在本次任务中使用。"""
        win = tk.Toplevel(self.root)
        win.title("还原到 PostgreSQL")
        win.transient(self.root)
        win.grab_set()
        values = {
            "host": tk.StringVar(value=str(cfg.get("host", "localhost"))),
            "port": tk.StringVar(value=str(cfg.get("port", 5432))),
            "user": tk.StringVar(value=str(cfg.get("user", "postgres"))),
            "password": tk.StringVar(value=""),
            "database": tk.StringVar(value=default_db or ""),
        }
        rows = (("主机 *", "host", ""), ("端口 *", "port", ""), ("用户 *", "user", ""), ("密码", "password", "*"), ("目标数据库名 *", "database", ""))
        form = tk.Frame(win)
        form.pack(padx=14, pady=(12, 6))
        entries: dict[str, tk.Entry] = {}
        for row, (label, key, show) in enumerate(rows):
            tk.Label(form, text=label, width=14, anchor="w").grid(row=row, column=0, sticky="w", pady=3)
            entry = tk.Entry(form, textvariable=values[key], width=40, show=show)
            entry.grid(row=row, column=1, pady=3, padx=(6, 0))
            entries[key] = entry
        tk.Label(
            win,
            fg="gray",
            justify="left",
            text="带 * 的为必填项。同名库已存在时，下一步会单独询问是否覆盖。\n密码只在本次任务中使用，不会保存；服务器不要求密码时可以留空。",
        ).pack(anchor="w", padx=14, pady=(0, 8))
        result: dict = {}

        def ok() -> None:
            for key, name in (("host", "主机"), ("port", "端口"), ("user", "用户")):
                if not values[key].get().strip():
                    messagebox.showwarning("提示", f"{name}为必填项", parent=win)
                    entries[key].focus_set()
                    return
            if not values["database"].get().strip():
                messagebox.showwarning("提示", "目标数据库名不能为空", parent=win)
                return
            try:
                port = int(values["port"].get().strip())
            except ValueError:
                messagebox.showwarning("提示", "端口必须是数字", parent=win)
                return
            result["value"] = {
                "host": values["host"].get().strip(),
                "port": port,
                "user": values["user"].get().strip(),
                "password": values["password"].get(),
                "database": values["database"].get(),  # 原样交给 core 校验：去掉首尾空格就成了另一个库名
            }
            win.destroy()

        buttons = tk.Frame(win)
        buttons.pack(pady=(0, 12))
        tk.Button(buttons, text="确定", command=ok, width=10).pack(side="left")
        tk.Button(buttons, text="取消", command=win.destroy, width=10).pack(side="left", padx=(8, 0))
        win.bind("<Return>", lambda _event: ok())
        win.bind("<Escape>", lambda _event: win.destroy())
        entries["database"].focus_set()
        self.root.wait_window(win)
        return result.get("value")

    def _on_pg_progress(self, processed: int, total: int) -> None:
        percent = 100.0 * processed / max(total, 1)
        self.root.after(0, lambda: self._show_progress(percent, int(percent) // 25, None))

    def _on_pg_tick(self, elapsed: float, processed: int, total: int) -> None:
        # 这里在后台线程里被调用：控件只在主线程碰，否则 Tk 一报错就会打断还原
        self.root.after(0, lambda: self.log(f"  仍在还原：已用时 {elapsed / 60:.0f} 分钟，已处理 {processed} / {total} 个对象"))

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
        direct = bool(self.restore_var.get())  # 勾选了「直接还原」：任何 .bak 都要先读备份头
        result = None
        if info["format"] == core.FORMAT_UNKNOWN:
            self._show(lambda: messagebox.showwarning("不是 SQL Server 备份", summary))
            return
        if needs_query or direct:
            result = self._query_header(input_path, info, restore=direct)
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
            if direct:
                self._restore_direct(input_path, result, info)
                return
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

    def _query_header(self, input_path: str, info: dict, restore: bool = False) -> dict | None:
        """通过 SQL Server 实例读取备份头；Windows 认证失败时可改用 SQL 账号重试。

        restore=True 表示之后还要直接还原：把实际连上的连接参数记到 self._sql_session 供还原复用。
        """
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
        purpose = "读取备份头（之后会给出还原方案，由你确认后再执行）" if restore else "读取备份头并生成还原脚本"
        if not self._confirm("查询备份头", f"是否通过 {cfg['server']} {purpose}？"):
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
                result = core.query_backup_header(
                    input_path, server=cfg["server"], auth=auth, user=user, password=password,
                    instances=info["local_instances"],
                )
                self._sql_session = {"server": cfg["server"], "auth": auth, "user": user, "password": password}
                return result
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

    def _restore_direct(self, input_path: str, result: dict, info: dict) -> None:
        """勾选了「直接还原」：出方案 → 确认 → 执行。规划阶段被拒绝只提示，不影响已生成的脚本。

        同名库已存在时先问是否覆盖，同意后按「覆盖」重新出方案再确认：确认框里展示的落点和语句必须是实际执行的那一版。
        """
        session = self._sql_session
        try:
            plan = core.plan_restore(
                input_path,
                server=session["server"],
                auth=session["auth"],
                user=session["user"],
                password=session["password"],
                header=result,
                instances=info["local_instances"],
            )
        except core.ToolError as exc:
            self.log(f"直接还原不可用：{exc.message}")
            self._show(
                lambda: messagebox.showwarning("无法直接还原", exc.message + "\n\n可改用已生成的还原脚本手动执行。")
            )
            return
        replace = False
        if plan["exists"]:
            replace = self._ask(
                lambda: messagebox.askyesno(
                    "同名数据库已存在",
                    f"实例上已有数据库 {plan['database']}（状态 {plan['existing_state']}）。\n\n"
                    "继续会用备份覆盖它，原有数据无法恢复。\n确定覆盖吗？",
                    icon="warning",
                    default=messagebox.NO,
                    parent=self.root,
                )
            )
            if not replace:
                self.log("未确认覆盖同名库，已取消直接还原。")
                return
            # 同意覆盖后按「覆盖」重新出方案：确认框里展示的落点和语句，必须是实际执行的那一版
            try:
                plan = core.plan_restore(
                    input_path,
                    server=session["server"],
                    auth=session["auth"],
                    user=session["user"],
                    password=session["password"],
                    header=result,
                    replace=True,
                    instances=info["local_instances"],
                )
            except core.ToolError as exc:
                self.log(f"直接还原不可用：{exc.message}")
                self._show(
                    lambda: messagebox.showwarning("无法直接还原", exc.message + "\n\n可改用已生成的还原脚本手动执行。")
                )
                return
            self.log(f"已确认覆盖 {plan['server']} 上的同名数据库 {plan['database']}：以下按覆盖重新出的方案执行。")
        self.log("-" * 60)
        self.log("直接还原方案（尚未执行）：")
        self.log(f"  实例：{plan['server']}    数据库：{plan['database']}    备份类型：{plan['backup_type']}")
        self.log(f"  数据目录：{plan['data_dir']}")
        self.log(f"  日志目录：{plan['log_dir']}")
        for item in plan["files"]:
            size = f"  {item['size_mb']:.0f} MB" if item.get("size_mb") is not None else ""
            self.log(f"  {item['logical']}{size}  →  {item['target']}")
        for warning in plan["warnings"]:
            self.log(f"  注意：{warning}")
        if plan["replace"]:
            # 让人在确认前就知道会怎么覆盖：原地覆盖时旧库多出来的文件会留着；还原到临时库时旧库要等新库完整还原之后才删除
            mode = (
                "用备份原地覆盖同名库现有的文件，不删除同名库"
                if plan["replace_mode"] == "in-place"
                else "先把备份完整还原成一个临时库，确认成功后才删除同名库并把新库改成目标名"
            )
            self.log(f"  已授权覆盖：{mode}")
        for part in plan["statement"].split("\n"):
            self.log("  " + part, "sql")
        moves = "\n".join(f"  {item['logical']}  →  {item['target']}" for item in plan["files"])
        overwrite = ""
        if plan["replace"]:
            overwrite = (
                "\n同名库将被原地覆盖，原有数据无法恢复。\n"
                if plan["replace_mode"] == "in-place"
                else "\n备份会先还原成一个临时库，确认成功后才删除同名库；原有数据无法恢复。\n"
            )
        text = (
            f"将通过 {plan['server']} 执行：\n\nRESTORE DATABASE [{plan['database']}]\n\n"
            f"数据目录：{plan['data_dir']}\n日志目录：{plan['log_dir']}\n\n{moves}\n\n"
            f"备份时间：{plan['backup_start']}\n{overwrite}\n确定要还原吗？"
        )
        if not self._confirm("确认直接还原", text):
            self.log("已取消直接还原。")
            return
        self.log("正在还原（大文件可能需要几分钟）...")
        outcome = core.execute_restore(
            plan,
            auth=session["auth"],
            user=session["user"],
            password=session["password"],
            replace=plan["replace"],
            on_progress=self._on_restore_progress,
        )
        self.root.after(0, lambda: self._show_progress(100, 4, None))
        self.log("-" * 60)
        self.log(f"还原完成：数据库 {outcome['database']} 已 ONLINE，用时 {outcome['duration_sec']} 秒", "ok")
        for item in outcome["files"]:
            size = f"{item['size_mb']:>9.1f} MB" if item.get("size_mb") is not None else "   大小未知"
            self.log(f"  {item['type']:<5} {size}  {item['path']}")
        for warning in outcome["warnings"]:  # 例如旧库的数据文件没有随 DROP 删除、新库换了文件名
            self.log(warning)
        note = "（已覆盖原同名数据库）" if outcome["replaced"] else ""
        self._show(
            lambda: messagebox.showinfo(
                "还原完成",
                f"数据库 {outcome['database']} 已还原到 {plan['server']}{note}。\n用时 {outcome['duration_sec']} 秒。",
            )
        )

    def _on_restore_progress(self, percent: float, eta: float | None) -> None:
        """还原进度回调（在后台线程里被调用）：切回主线程更新进度条，每 25% 写一行日志。"""
        self.root.after(0, lambda: self._show_progress(percent, int(percent) // 25, eta))

    def _show_progress(self, percent: float, step: int, eta: float | None) -> None:
        self.progress.config(mode="determinate", maximum=100, value=percent)
        if step != getattr(self, "_progress_step", -1):
            self._progress_step = step
            eta_text = f"，预计还需 {eta:.0f} 秒" if eta is not None else ""
            self.log(f"  还原进度 {int(percent)}%{eta_text}")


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
