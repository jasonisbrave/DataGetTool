"""Native DataGetTool operations shared by the desktop GUI, the JSON CLI and the toolbox.

All business logic lives here; ``DataGetTool.py`` (tkinter) and ``datagettool_cli.py`` are
thin front-ends so the same code is never duplicated across builds.
"""
from __future__ import annotations

import codecs
import collections
import datetime as _dt
import decimal
import gzip
import json
import ntpath
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

EXIT_CODES = {"INVALID_INPUT": 2, "INTERNAL": 5, "SQL_ERROR": 6, "DSH_UNAVAILABLE": 7}


class ToolError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.extra = extra or {}


VERSION_MAP = {
    406: "SQL Server 6.0",
    408: "SQL Server 6.5",
    515: "SQL Server 7.0",
    539: "SQL Server 2000",
    611: "SQL Server 2005",
    612: "SQL Server 2005 SP2+ (VarDecimal)",
    655: "SQL Server 2008",
    660: "SQL Server 2008 R2",
    661: "SQL Server 2008 R2",
    684: "SQL Server 2012 CTP1 (Denali)",
    706: "SQL Server 2012",
    782: "SQL Server 2014",
    852: "SQL Server 2016",
    854: "SQL Server 2016 SP1+",
    868: "SQL Server 2017",
    869: "SQL Server 2017",
    895: "SQL Server 2019 CTP 2.0",
    896: "SQL Server 2019 CTP 2.1/2.2",
    897: "SQL Server 2019 CTP 2.3-2.5",
    902: "SQL Server 2019 CTP 3.0/3.1",
    904: "SQL Server 2019 RTM",
    950: "SQL Server 2022 RC 1",
    957: "SQL Server 2022 RTM",
    997: "SQL Server 2025 CTP 1.5",
}
TAPE_MAGIC = b"TAPE"
MSCI_MAGIC = b"MSCI"
OFFSET_AFTER_MSCI = 168
BACKUP_TYPE_OFFSET = 3750  # 常见布局下的固定偏移
BACKUP_TYPE_BEFORE_VERSION = 7  # 备份头随介质标签长度整体偏移时，类型字节在内部版本号前 7 字节

# ─── 备份文件格式 ───────────────────────────────────────────────────────────────
# 普通未压缩备份是 MTF（Microsoft Tape Format），文件头为 TAPE。
# SQL Server 2022 起用 WITH COMPRESSION / WITH ENCRYPTION 生成的备份改用 MSSQLBAK 头，
# 备份头与数据都在压缩/加密块内，只有 2022 (16.x) 及以上实例能读取；
# 更低版本实例读取时报 Msg 3241「媒体簇格式不正确」（ODBC 层显示 SQLSTATE 37000）。
FORMAT_MTF = "MTF"
FORMAT_MSSQLBAK = "MSSQLBAK"
FORMAT_UNKNOWN = "unknown"
MSSQLBAK_MAGIC = b"MSSQLBAK"
MSSQLBAK_HEADER_SIZE = 512
MSSQLBAK_FLAG_COMPRESSED = 0x1  # 观察到的标志位；其余位含义未证实，只原样展示
MSSQLBAK_MIN_SERVER = (16, 0)

SQL_MAJOR_PRODUCT = {
    8: "SQL Server 2000",
    9: "SQL Server 2005",
    10: "SQL Server 2008",
    11: "SQL Server 2012",
    12: "SQL Server 2014",
    13: "SQL Server 2016",
    14: "SQL Server 2017",
    15: "SQL Server 2019",
    16: "SQL Server 2022",
    17: "SQL Server 2025",
}
# 数据库内部版本号 → 能还原它的最低实例版本 (major, minor)（SQL Server 不支持降级还原）
# 必须区分 2008 (10.00/655) 与 2008 R2 (10.50/660,661)：10.00 实例还原 661 备份会报 Msg 3169
VERSION_CODE_MIN_SERVER = {
    406: (8, 0), 408: (8, 0), 515: (8, 0), 539: (8, 0),
    611: (9, 0), 612: (9, 0),
    655: (10, 0),
    660: (10, 50), 661: (10, 50),
    684: (11, 0), 706: (11, 0),
    782: (12, 0),
    852: (13, 0), 854: (13, 0),
    868: (14, 0), 869: (14, 0),
    895: (15, 0), 896: (15, 0), 897: (15, 0), 902: (15, 0), 904: (15, 0),
    950: (16, 0), 957: (16, 0),
    997: (17, 0),
}
BACKUP_TYPES = {1: "Database", 2: "Transaction Log", 5: "Differential Database", 12: "Differential File", 13: "Differential Partial"}

# 文件不是 SQL Server 备份时，常见其它文件头的识别与提示
OTHER_SIGNATURES = (
    (b"\x1f\x8b", "gzip", "文件实为 gzip 压缩包：改名为 .ba_ 用本工具解压，或手动解压后再处理。"),
    (b"7z\xbc\xaf\x27\x1c", "7z", "文件实为 7z 压缩包：解压后再处理。"),
    (b"PK\x03\x04", "zip", "文件实为 zip 压缩包：解压后再处理。"),
    (b"Rar!\x1a\x07", "RAR", "文件实为 RAR 压缩包：解压后再处理。"),
    (b"SQLite format 3\x00", "SQLite", "文件是 SQLite 数据库文件，不是 SQL Server 备份。"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE（Access/Office）", "文件是 Access 数据库或 Office 文档，不是 SQL Server 备份。"),
    (b"%PDF", "PDF", "文件是 PDF 文档，不是 SQL Server 备份。"),
)


def _require_file(value: str, label: str = "文件") -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise ToolError("INVALID_INPUT", f"{label}不存在：{path}", exit_code=EXIT_CODES["INVALID_INPUT"])
    return path


def product_name(major: int | None, minor: int = 0) -> str:
    if major is None:
        return "未知版本"
    if major == 10 and minor >= 50:
        return "SQL Server 2008 R2"
    return SQL_MAJOR_PRODUCT.get(major, f"SQL Server ({major}.x)")


def min_server_version_for(version_code: int | None) -> tuple[int, int] | None:
    if version_code is None:
        return None
    return VERSION_CODE_MIN_SERVER.get(version_code)


def _instance_version(inst: dict[str, Any]) -> tuple[int, int]:
    return (inst.get("major") or 0, inst.get("minor") or 0)


def get_sql_version(path: Path) -> tuple[str | None, int | None]:
    try:
        with path.open("rb") as f:
            if f.read(4) != TAPE_MAGIC:
                return None, None
            buffer = b""
            base = f.tell()  # buffer[0] 在文件中的绝对偏移（已越过 TAPE 魔数）
            while True:
                chunk = f.read(65536)
                if not chunk:
                    return None, None
                buffer += chunk
                idx = buffer.find(MSCI_MAGIC)
                if idx != -1:
                    position = base + idx + len(MSCI_MAGIC)
                    f.seek(position + OFFSET_AFTER_MSCI)
                    break
                keep = len(MSCI_MAGIC) - 1
                base += len(buffer) - keep
                buffer = buffer[-keep:]
            raw = f.read(2)
            if len(raw) < 2:
                return None, None
            version = struct.unpack("<h", raw)[0]
            return VERSION_MAP.get(version, f"Unknown (code: {version})"), version
    except Exception:  # noqa: BLE001
        return None, None


def read_backup_signature(path: Path) -> dict[str, Any]:
    """读取文件头判断备份格式。永不抛异常，读不到一律按 unknown 处理。"""
    try:
        with path.open("rb") as f:
            head = f.read(MSSQLBAK_HEADER_SIZE)
    except Exception:  # noqa: BLE001
        return {"format": FORMAT_UNKNOWN}
    if head.startswith(MSSQLBAK_MAGIC):
        header_version, flags = struct.unpack_from("<II", head, 8)
        return {
            "format": FORMAT_MSSQLBAK,
            "header_version": header_version,
            "flags": flags,
            "compressed": bool(flags & MSSQLBAK_FLAG_COMPRESSED),
        }
    if head.startswith(TAPE_MAGIC):
        return {"format": FORMAT_MTF}
    for magic, label, hint in OTHER_SIGNATURES:
        if head.startswith(magic):
            return {"format": FORMAT_UNKNOWN, "signature": {"label": label, "hint": hint}}
    return {"format": FORMAT_UNKNOWN}


def estimate_encryption(path: Path, sample_size: int = 65536, min_size: int = 4 * 1024 * 1024) -> dict[str, Any]:
    """粗略判断 MSSQLBAK 备份是否疑似加密。

    加密后的字节在统计上均匀随机（256 个取值的卡方统计量落在自由度 255 附近），
    压缩数据则明显偏态。只作提示，是否加密最终以实例查到的备份头（KeyAlgorithm /
    EncryptorType）为准。样本不足或读取失败时 suspected=False。
    """
    try:
        size = path.stat().st_size
        if size < min_size:
            return {"checked": False, "suspected": False, "reason": "文件太小，未做统计判断"}
        chi_values: list[float] = []
        with path.open("rb") as f:
            for ratio in (1, 2, 3, 4):
                f.seek(min(size * ratio // 5, size - sample_size))
                block = f.read(sample_size)
                expected = len(block) / 256
                counts = collections.Counter(block)
                chi = sum((count - expected) ** 2 / expected for count in counts.values())
                chi += (256 - len(counts)) * expected
                chi_values.append(round(chi, 1))
        suspected = bool(chi_values) and all(value < 350 for value in chi_values)
        return {"checked": True, "suspected": suspected, "chi2": chi_values}
    except Exception:  # noqa: BLE001
        return {"checked": False, "suspected": False, "reason": "读取失败"}


def detect_backup_type(path: Path) -> str:
    types = {
        b"D": "完整备份 (Full)",
        b"L": "事务日志备份 (Log)",
        b"I": "差异备份 (Differential)",
    }
    try:
        sig = read_backup_signature(path)
        if sig["format"] == FORMAT_MSSQLBAK:
            return f"压缩备份 (Compressed, MSSQLBAK v{sig.get('header_version')})"
        if sig["format"] != FORMAT_MTF:
            return "未知类型"
        with path.open("rb") as f:
            head = f.read(8192)
        candidates = [BACKUP_TYPE_OFFSET]
        msci = head.find(MSCI_MAGIC)
        if msci != -1:
            candidates.append(msci + len(MSCI_MAGIC) + OFFSET_AFTER_MSCI - BACKUP_TYPE_BEFORE_VERSION)
        for offset in candidates:
            label = types.get(head[offset:offset + 1])
            if label:
                return label
        return "未知类型"
    except Exception:  # noqa: BLE001
        return "未知类型"


# ─── 本机 SQL Server 实例 ───────────────────────────────────────────────────────

_SQL_INSTANCE_KEY = r"SOFTWARE\Microsoft\Microsoft SQL Server\Instance Names\SQL"
_SERVICE_STATE_NAMES = {
    "1": "STOPPED",
    "2": "START_PENDING",
    "3": "STOP_PENDING",
    "4": "RUNNING",
    "5": "CONTINUE_PENDING",
    "6": "PAUSE_PENDING",
    "7": "PAUSED",
}


def _service_state(service: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        completed = subprocess.run(
            ["sc", "query", service],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"STATE\s*:\s*(\d+)\s*([A-Z_]+)?", completed.stdout or "")
    if not match:
        return None
    return match.group(2) or _SERVICE_STATE_NAMES.get(match.group(1), "UNKNOWN")


def list_local_sql_instances() -> list[dict[str, Any]]:
    """从注册表列出本机 SQL Server 实例（名称、版本、服务状态）。

    仅 Windows 有效，其它平台或读取失败时返回空列表。
    """
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    found: dict[str, dict[str, Any]] = {}
    for view in (getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SQL_INSTANCE_KEY, 0, winreg.KEY_READ | view) as key:
                pairs = [winreg.EnumValue(key, i) for i in range(winreg.QueryInfoKey(key)[1])]
        except OSError:
            continue
        for name, instance_id, _kind in pairs:
            if not isinstance(instance_id, str) or name in found:
                continue
            version = None
            try:
                sub_key = rf"SOFTWARE\Microsoft\Microsoft SQL Server\{instance_id}\Setup"
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub_key, 0, winreg.KEY_READ | view) as sub:
                    version = winreg.QueryValueEx(sub, "Version")[0]
            except OSError:
                pass
            found[name] = {"instance_id": instance_id, "version": version}
    host = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "localhost"
    result: list[dict[str, Any]] = []
    for name in sorted(found, key=str.lower):
        item = found[name]
        major = minor = None
        parts = re.match(r"(\d+)(?:\.(\d+))?", item["version"] or "")
        if parts:
            major, minor = int(parts.group(1)), int(parts.group(2) or 0)
        is_default = name.upper() == "MSSQLSERVER"
        service = "MSSQLSERVER" if is_default else f"MSSQL${name}"
        result.append(
            {
                "name": name,
                "server": "." if is_default else f".\\{name}",
                "full_server": host if is_default else f"{host}\\{name}",
                "service": service,
                "instance_id": item["instance_id"],
                "version": item["version"],
                "major": major,
                "minor": minor,
                "product": product_name(major, minor) if major is not None else None,
                "state": _service_state(service),
            }
        )
    return result


def _instance_can_read(inst: dict[str, Any], min_version: tuple[int, int] | None) -> bool:
    if min_version is None:
        return True
    return _instance_version(inst) >= min_version


# ─── .bak 诊断 ──────────────────────────────────────────────────────────────────

def tsql_string_literal(value: Any) -> str:
    return "N'" + str(value).replace("'", "''") + "'"


def build_sql_commands(path: Path, compatible: list[str] | None = None) -> dict[str, str]:
    """生成可直接在 SSMS 中执行的 RESTORE 语句；路径按 SQL Server 服务端解析。"""
    disk = f"DISK = {tsql_string_literal(path)}"
    connect = f"-- 在 SSMS 中连接 {compatible[0]}（或其它兼容实例）后执行：" if compatible else "-- 在 SSMS 中连接兼容的 SQL Server 实例后执行："
    return {
        "connect_hint": connect,
        "headeronly": f"RESTORE HEADERONLY FROM {disk};",
        "filelistonly": f"RESTORE FILELISTONLY FROM {disk};",
        "restore_template": (
            "-- 还原为临时库：把 <数据文件LogicalName> 换成 FILELISTONLY 的 LogicalName，路径为 SQL Server 服务端路径\n"
            f"RESTORE DATABASE [<数据库名>]\nFROM {disk}\n"
            "WITH MOVE N'<数据文件LogicalName>' TO N'<目录>\\<数据库名>.mdf',\n"
            "     MOVE N'<日志LogicalName>'     TO N'<目录>\\<数据库名>_log.ldf',\n"
            "     REPLACE, STATS = 10;"
        ),
    }


def build_bak_hints(
    path: Path,
    sig: dict[str, Any],
    version: str | None,
    code: int | None,
    min_version: tuple[int, int] | None,
    instances: list[dict[str, Any]],
    suspect_encrypted: bool | None = None,
) -> list[str]:
    """根据文件头、版本和本机实例生成给操作者看的说明（每条一行）。"""
    lines: list[str] = []
    fmt = sig.get("format")
    if fmt == FORMAT_MSSQLBAK:
        lines.append(
            f"文件格式：MSSQLBAK（头版本 {sig.get('header_version')}，标志位 {sig.get('flags')}）"
            "—— SQL Server 2022 及以上版本用 WITH COMPRESSION / WITH ENCRYPTION 生成的备份，"
            "版本号在压缩块内，无法直接读取。"
        )
        if suspect_encrypted:
            lines.append(
                "数据分布接近均匀随机，疑似加密备份：还原需要源服务器上加密所用的证书（含私钥）或非对称密钥，"
                "否则无法还原（可通过实例查询备份头确认）。"
            )
        lines.append(
            "兼容性：只有 SQL Server 2022 (16.x) 及以上实例能读取。2019 及以下实例会报 Msg 3241「媒体簇格式不正确」，"
            "经 ODBC 的第三方采集工具（如鼎信诺）则显示为 SQLSTATE = 37000 —— 这不是文件损坏，而是实例版本过低。"
        )
    elif fmt == FORMAT_MTF:
        if code is not None:
            lines.append(f"兼容性：数据库内部版本 {code} 对应 {version}，只能还原到 {version} 或更高版本的实例（SQL Server 不支持降级还原）。")
        else:
            lines.append("未能读取数据库内部版本号：可能不是有效的 SQL Server 备份，或文件不完整。")
    else:
        det = sig.get("signature")
        if det:
            lines.append(f"文件不是 SQL Server 备份（TAPE / MSSQLBAK）格式；检测到 {det['label']} 文件头。{det['hint']}")
        else:
            lines.append("文件头既不是 TAPE 也不是 MSSQLBAK：不是 SQL Server 原生备份（可能是第三方备份工具格式或已损坏）。")
    if min_version is not None:
        need = product_name(*min_version)
        upgrade_hint = "可安装 SQL Server 2022 Express（免费，单库上限 10GB）后还原。" if min_version[0] >= 16 else "请安装相应版本的 SQL Server 实例。"
        if not instances:
            lines.append(f"本机未发现已安装的 SQL Server 实例。{upgrade_hint}")
        else:
            lines.append(f"本机 SQL Server 实例（需 {need} 及以上）：")
            for inst in instances:
                ok = _instance_can_read(inst, min_version)
                detail = f"{inst.get('product')} ({inst.get('version')})" if inst.get("version") else "版本未知"
                lines.append(
                    f"  {'✓' if ok else '✗'} {inst.get('server'):<22} {detail}  [{inst.get('state') or '状态未知'}]"
                    f"{'' if ok else ' —— 版本过低'}"
                )
            if not any(_instance_can_read(i, min_version) for i in instances):
                lines.append(f"本机没有能读取该备份的实例。{upgrade_hint}")
        for inst in instances:
            if _instance_can_read(inst, min_version) and inst.get("state") not in (None, "RUNNING"):
                lines.append(f"实例 {inst.get('server')} 当前未启动（{inst['state']}）：可执行 net start \"{inst.get('service')}\"。")
    lines.append("提示：备份文件路径按 SQL Server 服务端解析，SQL Server 服务账户需对该文件有读取权限。")
    return lines


def describe_bak(value: str, instances: list[dict[str, Any]] | None = None, probe_instances: bool = True) -> dict[str, Any]:
    """诊断一个 .bak：格式、版本、备份类型、兼容的实例、提示与可直接执行的 SQL。"""
    path = _require_file(value, "BAK 文件")
    sig = read_backup_signature(path)
    version, code = get_sql_version(path)
    encryption: dict[str, Any] | None = None
    if sig["format"] == FORMAT_MSSQLBAK:
        min_version = MSSQLBAK_MIN_SERVER
        encryption = estimate_encryption(path)
    else:
        min_version = min_server_version_for(code)
    if instances is None:
        instances = list_local_sql_instances() if probe_instances else []
    for inst in instances:
        inst["compatible"] = _instance_can_read(inst, min_version)
    compatible = [inst["server"] for inst in instances if inst["compatible"]]
    hints = build_bak_hints(path, sig, version, code, min_version, instances, encryption["suspected"] if encryption else None)
    commands = build_sql_commands(path, compatible)
    return {
        "path": str(path),
        "format": sig["format"],
        "header": {k: v for k, v in sig.items() if k != "format"},
        "version": version,
        "version_code": code,
        "backup_type": detect_backup_type(path),
        "encryption_check": encryption,
        "min_server_major": min_version[0] if min_version is not None else None,
        "min_server_version": f"{min_version[0]}.{min_version[1]:02d}" if min_version is not None else None,
        "min_server_product": product_name(*min_version) if min_version is not None else None,
        "local_instances": instances,
        "compatible_instances": compatible,
        "hints": hints,
        "sql_commands": commands,
    }


def inspect_bak(value: str) -> dict[str, Any]:
    info = describe_bak(value)
    backup_type = info["backup_type"]
    if (info.get("encryption_check") or {}).get("suspected"):
        backup_type += "（数据分布疑似加密）"
    logs = [
        f"文件：{Path(info['path']).name}",
        f"SQL Server 版本：{info['version'] or '未识别'}（内部版本号：{info['version_code'] or '—'}）",
        f"备份类型：{backup_type}",
        *info["hints"],
    ]
    return {"ok": True, "action": "inspect", **info, "logs": logs}


# ─── 通过 SQL Server 实例读取备份头 ────────────────────────────────────────────

DEFAULT_SQL_CONFIG = {"server": "", "auth": "windows", "user": ""}  # 密码永不保存
ODBC_DRIVER_PREFERENCE = (
    "ODBC Driver 17 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server Native Client 10.0",
    "ODBC Driver 18 for SQL Server",
    "SQL Server",
)

SQL_ERROR_HINTS = {
    18456: "登录失败（账号或密码错误，或该账户未被授权登录此实例）：请改用 sa 或其它 sysadmin 账号；"
           "Windows 账户未授权时可改用 SQL Server 登录。",
    18452: "登录失败：该实例只接受 SQL Server 账号登录，请改用 sa 或其它 SQL Server 账号。",
    3201: "无法打开备份设备：DISK 路径按 SQL Server 服务端解析——请确认实例所在机器上存在该文件，"
          "且 SQL Server 服务账户有读取权限（操作系统错误 3=路径不存在，5=拒绝访问）。",
    3241: "媒体簇格式不正确：当前实例不认识该文件格式。若文件头为 MSSQLBAK，说明是 SQL Server 2022+ 的压缩/加密备份，"
          "请改用 2022 及以上实例；否则可能是文件未下载完整、已损坏或并非 SQL Server 备份。",
    3275: "该媒体集由多个文件组成（条带备份）：需要提供同一媒体集的全部 .bak 文件。",
    3169: "数据库由更高版本的 SQL Server 备份，当前实例版本过低，无法还原（SQL Server 不支持降级还原）。",
    3154: "备份集中的数据库与服务器上已有的同名数据库不同：还原时需加 WITH REPLACE，或换一个数据库名。",
    3101: "无法获得数据库的独占访问权：请关闭其它连接（SSMS 查询窗口、采集工具），"
          "或先执行 ALTER DATABASE [库名] SET SINGLE_USER WITH ROLLBACK IMMEDIATE。",
    3104: "无法获得数据库的独占访问权：请关闭其它连接后再还原。",
    3013: "RESTORE 异常终止：请查看紧随其前的具体错误。",
    3456: "无法重做事务日志记录：备份链不完整或文件已损坏。",
}


def explain_sql_error(text: Any) -> dict[str, Any]:
    """把 ODBC / SQL Server 的原始报错翻译成 Msg 号、SQLSTATE 和可操作的提示。"""
    text = str(text)
    sqlstate = None
    native = None
    match = re.search(r"\(\s*'([0-9A-Z]{5})'\s*,", text)  # pyodbc: ('37000', "[37000] ... (3241) (SQLExecDirectW)")
    if match:
        sqlstate = match.group(1)
    else:
        match = re.search(r"\[([0-9A-Z]{5})\]\s*\[", text)
        if match:
            sqlstate = match.group(1)
    for pattern in (r"\((\d{3,5})\)\s*\(SQL\w+\)", r"(?:Msg|消息)\s+(\d{3,5})", r"错误\s*(\d{3,5})", r"\((\d{3,5})\)"):
        match = re.search(pattern, text, re.S)
        if match:
            native = int(match.group(1))
            break
    hint = SQL_ERROR_HINTS.get(native) if native else None
    extra: dict[str, Any] = {}
    if native == 3169:
        versions = re.findall(r"running version\s+(\d+\.\d+\.\d+(?:\.\d+)?)", text)
        if len(versions) < 2:
            versions = re.findall(r"\b(\d{1,2}\.\d{2}\.\d{3,5}\.\d{1,2})\b", text)
        if len(versions) >= 2:
            extra["backup_server_version"] = versions[0]
            extra["target_server_version"] = versions[1]
            hint = (
                f"{hint} 备份来自 {versions[0]}，当前实例为 {versions[1]}；"
                "请把备份文件指向更高版本的实例后再试。"
            )
    if hint is None and sqlstate == "37000":
        hint = "SQLSTATE 37000 是 ODBC 对「语法错误或访问冲突」类错误的统一编码，具体原因以 Msg 号为准。"
    return {"native_code": native, "sqlstate": sqlstate, "hint": hint, **extra}


def sql_config_path() -> Path:
    """连接配置（不含密码）保存在 exe（或脚本）同目录。"""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / "DataGetTool-sqlserver.json"


def load_sql_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_SQL_CONFIG)
    try:
        saved = json.loads(sql_config_path().read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            cfg.update({k: v for k, v in saved.items() if k in DEFAULT_SQL_CONFIG})
    except (OSError, ValueError):
        pass
    cfg.pop("password", None)
    if cfg.get("auth") not in ("windows", "sql"):
        cfg["auth"] = "windows"
    return cfg


def save_sql_config(cfg: dict[str, Any]) -> None:
    data = {k: cfg.get(k, "") for k in DEFAULT_SQL_CONFIG}
    sql_config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def pick_odbc_driver(available: list[str]) -> str | None:
    for candidate in ODBC_DRIVER_PREFERENCE:
        if candidate in available:
            return candidate
    return None


def build_connection_string(driver: str, server: str, auth: str, user: str, password: str) -> str:
    parts = [f"DRIVER={{{driver}}}", f"SERVER={server}"]
    if driver.startswith("ODBC Driver 1"):  # 17/18：避免本机自签证书导致连接失败
        parts += ["Encrypt=no", "TrustServerCertificate=yes"]
    if auth == "sql":
        parts += [f"UID={user}", f"PWD={password}"]
    else:
        parts.append("Trusted_Connection=yes")
    return ";".join(parts) + ";"


def _jsonable(value: Any) -> Any:
    if isinstance(value, _dt.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (_dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value) if value.is_finite() else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex().upper()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _fetch_rows(cursor: Any) -> list[dict[str, Any]]:
    columns = [column[0] if isinstance(column, (tuple, list)) else column for column in (cursor.description or [])]
    rows = [{k: _jsonable(v) for k, v in zip(columns, row)} for row in cursor.fetchall()]
    while cursor.nextset():
        try:
            cursor.fetchall()
        except Exception:  # noqa: BLE001
            pass
    return rows


def summarize_header(row: dict[str, Any]) -> dict[str, Any]:
    major, minor, build = row.get("SoftwareVersionMajor"), row.get("SoftwareVersionMinor"), row.get("SoftwareVersionBuild")
    product = product_name(major, minor) if major is not None else None
    db_version = row.get("DatabaseVersion")
    return {
        "database": row.get("DatabaseName"),
        "backup_type": row.get("BackupTypeDescription") or BACKUP_TYPES.get(row.get("BackupType")),
        "server": row.get("ServerName"),
        "backup_start": row.get("BackupStartDate"),
        "backup_finish": row.get("BackupFinishDate"),
        "software": f"{product} ({major}.{minor}.{build})" if major is not None else None,
        "database_version": db_version,
        "database_version_name": VERSION_MAP.get(db_version) if db_version is not None else None,
        "compressed": bool(row.get("Compressed")),
        "encrypted": bool(row.get("KeyAlgorithm") or row.get("EncryptorType")),
        "has_checksums": bool(row.get("HasBackupChecksums")),
        "damaged": bool(row.get("IsDamaged")),
        "position": row.get("Position"),
    }


def _server_info(cursor: Any) -> dict[str, Any]:
    cursor.execute(
        "SELECT CONVERT(varchar(30), SERVERPROPERTY('ProductVersion')), "
        "CONVERT(varchar(100), SERVERPROPERTY('Edition')), "
        "CONVERT(varchar(128), SERVERPROPERTY('ServerName'))"
    )
    row = cursor.fetchone()
    version = row[0] if row else None
    major = minor = None
    parts = re.match(r"(\d+)(?:\.(\d+))?", version or "")
    if parts:
        major, minor = int(parts.group(1)), int(parts.group(2) or 0)
    return {
        "version": version,
        "major": major,
        "minor": minor,
        "product": product_name(major, minor),
        "edition": row[1] if row else None,
        "server_name": row[2] if row else None,
    }


def query_backup_header(
    value: str,
    server: str = "",
    auth: str = "windows",
    user: str = "",
    password: str = "",
    timeout: int = 10,
    driver: str | None = None,
    include_files: bool = True,
    instances: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """连接 SQL Server 实例执行 RESTORE HEADERONLY / FILELISTONLY。

    先核对实例版本能否读取该备份（MSSQLBAK 需 2022+），版本过低直接给出明确原因，
    不再让用户面对 Msg 3241。失败时抛出带中文提示的 ToolError。
    """
    path = _require_file(value, "BAK 文件")
    sig = read_backup_signature(path)
    need_version = MSSQLBAK_MIN_SERVER if sig["format"] == FORMAT_MSSQLBAK else min_server_version_for(get_sql_version(path)[1])
    try:
        import pyodbc
    except ImportError as exc:
        raise ToolError("PYODBC_MISSING", "缺少 pyodbc 模块：pip install pyodbc", exit_code=EXIT_CODES["DSH_UNAVAILABLE"]) from exc
    driver = driver or pick_odbc_driver(pyodbc.drivers())
    if not driver:
        raise ToolError(
            "NO_ODBC_DRIVER",
            "未找到可用的 SQL Server ODBC 驱动，请安装「ODBC Driver 17/18 for SQL Server」。",
            exit_code=EXIT_CODES["DSH_UNAVAILABLE"],
        )
    conn_str = build_connection_string(driver, server or ".", auth, user, password)
    conn = None
    try:
        try:
            conn = pyodbc.connect(conn_str, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            info = explain_sql_error(exc)
            raise ToolError(
                "SQL_CONNECT_FAILED",
                f"无法连接 {server}：{info['hint'] or '连接失败，请检查实例名、端口与网络。'}",
                exit_code=EXIT_CODES["SQL_ERROR"],
                extra=info,
            ) from exc
        cursor = conn.cursor()
        try:
            server_info = _server_info(cursor)
        except Exception as exc:  # noqa: BLE001
            info = explain_sql_error(exc)
            raise ToolError("SQL_CONNECT_FAILED", f"无法读取 {server} 的版本信息：{exc}", exit_code=EXIT_CODES["SQL_ERROR"], extra=info) from exc
        if need_version and (
            server_info["major"] is None or (server_info["major"], server_info["minor"] or 0) < need_version
        ):
            usable = [i["server"] for i in (instances or list_local_sql_instances()) if _instance_can_read(i, need_version)]
            message = f"{server} 是 {server_info['product']}（{server_info['version']}），无法读取该备份：需要 {product_name(*need_version)} 及以上实例。"
            if usable:
                message += "本机可用：" + "、".join(usable) + "。"
            raise ToolError("SERVER_TOO_OLD", message, exit_code=EXIT_CODES["SQL_ERROR"])
        cursor.execute("SET NOCOUNT ON")
        disk = f"DISK = {tsql_string_literal(path)}"

        def run(sql: str) -> list[dict[str, Any]]:
            try:
                cursor.execute(sql)
            except Exception as exc:  # noqa: BLE001
                info = explain_sql_error(exc)
                label = " ".join(sql.split()[:2])
                code_note = f"（Msg {info['native_code']}）" if info.get("native_code") else ""
                raise ToolError(
                    "SQL_ERROR",
                    f"{label} 失败{code_note}：{info['hint'] or '请查看原始错误。'}\n原始错误：{exc}",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra=info,
                ) from exc
            return _fetch_rows(cursor)

        header = run(f"RESTORE HEADERONLY FROM {disk}")
        if not header:
            raise ToolError("NO_BACKUPSET", "备份文件中没有可识别的备份集（文件可能不完整）。", exit_code=EXIT_CODES["SQL_ERROR"])
        files = run(f"RESTORE FILELISTONLY FROM {disk}") if include_files else []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return {
        "ok": True,
        "action": "header",
        "path": str(path),
        "server": server_info,
        "format": sig["format"],
        "backup_count": len(header),
        "summary": summarize_header(header[0]),
        "header": header,
        "files": files,
    }


def build_restore_script(
    value: str,
    files: list[dict[str, Any]],
    header: dict[str, Any] | None = None,
    db_name: str = "",
    data_dir: str = "",
    log_dir: str = "",
    recovery: bool = True,
) -> str:
    """根据 FILELISTONLY 结果生成 RESTORE DATABASE ... WITH MOVE 脚本（路径为服务端路径）。"""
    path = _require_file(value, "BAK 文件")
    header = header or {}
    if not files:
        raise ToolError("INVALID_INPUT", "缺少文件列表，需要先执行 RESTORE FILELISTONLY。", exit_code=EXIT_CODES["INVALID_INPUT"])
    name = db_name or header.get("DatabaseName") or path.stem
    db = re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(name)).strip("_") or "RestoredDB"
    summary = summarize_header(header) if header else {}
    moves: list[str] = []
    used: set[str] = set()
    for index, row in enumerate(files, 1):
        physical = str(row.get("PhysicalName") or "").replace("/", "\\")
        file_name = ntpath.basename(physical)
        if not file_name:
            ext = ".ldf" if row.get("Type") == "L" else ".ndf"
            file_name = f"{db}_{index}{ext}"
        folder = log_dir if (row.get("Type") == "L" and log_dir) else data_dir or "<目录>"
        target = ntpath.join(folder, file_name)
        if target.lower() in used:
            target = ntpath.join(folder, f"{db}_{file_name}")
        used.add(target.lower())
        moves.append(f"    MOVE {tsql_string_literal(row.get('LogicalName'))} TO N'{target}'")
    options = ["REPLACE", "RECOVERY" if recovery else "NORECOVERY", "STATS = 10"]
    position = header.get("Position")
    with_clause = []
    if isinstance(position, int) and position > 1:
        with_clause.append(f"    FILE = {position},")
    with_clause.append(",\n".join(moves) + ",")
    with_clause.append("    " + ", ".join(options))
    notes = [
        f"-- 由 DataGetTool 生成 | 备份文件：{path.name}",
        f"-- 数据库：{summary.get('database') or db} | 备份类型：{summary.get('backup_type')} | 备份时间：{summary.get('backup_start')}",
        f"-- 备份软件：{summary.get('software')} | 数据库内部版本：{summary.get('database_version')}",
        "-- 注意：所有路径均为 SQL Server 服务端路径；执行账号需要 sysadmin / dbcreator 权限。",
        "-- <目录> 换成实例的数据目录；若同名库已存在且确认可覆盖，取消下一行注释。",
        "USE [master];",
        "GO",
        f"-- ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;",
        f"RESTORE DATABASE [{db}]",
        f"FROM DISK = {tsql_string_literal(path)}",
        "WITH",
        *with_clause,
        "GO",
        "-- 如后续还要继续还原差异 / 日志备份，请把 RECOVERY 改为 NORECOVERY。",
    ]
    return "\n".join(notes) + "\n"


def write_restore_script(
    value: str,
    files: list[dict[str, Any]],
    header: dict[str, Any] | None = None,
    db_name: str = "",
    data_dir: str = "",
    log_dir: str = "",
) -> Path:
    """把还原脚本写到备份文件旁边（<备份文件名>.restore.sql），返回脚本路径。"""
    path = _require_file(value, "BAK 文件")
    script = build_restore_script(str(path), files, header, db_name, data_dir, log_dir)
    target = path.with_name(path.name + ".restore.sql")
    target.write_text(script, encoding="utf-8-sig")
    return target


# ─── tar / .ba_ ────────────────────────────────────────────────────────────────

def _safe_extract_tar(tar: tarfile.TarFile, output: Path) -> list[str]:
    logs: list[str] = []
    members = tar.getmembers()
    for member in members:
        try:
            tar.extract(member, path=output, filter="data")
            logs.append(f"已解包：{member.name}")
        except (tarfile.FilterError, OSError) as exc:
            raise ToolError("INVALID_INPUT", f"解包失败 {member.name}：{exc}", exit_code=EXIT_CODES["INVALID_INPUT"]) from exc
    return logs


def restore_tar(value: str, output_dir: str) -> dict[str, Any]:
    source = _require_file(value, "TAR 文件")
    output = Path(output_dir).expanduser().resolve()
    if not output.is_dir():
        raise ToolError("INVALID_INPUT", f"输出目录不存在：{output}", exit_code=EXIT_CODES["INVALID_INPUT"])
    lower = source.name.lower()
    temp_tar: Path | None = None
    logs: list[str] = []
    try:
        if lower.endswith((".tar.gz", ".tgz")):
            handle = tempfile.NamedTemporaryFile(suffix=".tar", delete=False)
            temp_tar = Path(handle.name)
            handle.close()
            with gzip.open(source, "rb") as src, temp_tar.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            tar_path = temp_tar
            logs.append("已解压 gzip 外层")
        elif lower.endswith(".tar"):
            tar_path = source
        else:
            raise ToolError("INVALID_INPUT", "只支持 .tar / .tar.gz / .tgz", exit_code=EXIT_CODES["INVALID_INPUT"])
        with tarfile.open(tar_path, "r:*") as tar:
            logs.extend(_safe_extract_tar(tar, output))
        dumps = sorted(str(path) for path in output.rglob("*") if path.is_file() and path.suffix.lower() == ".dump")
        logs.append(f"共解包 {len(logs) - 1} 个条目，找到 {len(dumps)} 个 .dump 文件")
        return {"ok": True, "action": "tar", "output_dir": str(output), "dump_files": dumps, "logs": logs}
    finally:
        if temp_tar and temp_tar.exists():
            temp_tar.unlink(missing_ok=True)


def extract_ba(value: str, output_dir: str = "") -> dict[str, Any]:
    source = _require_file(value, "BA_ 文件")
    output = Path(output_dir).expanduser().resolve() if output_dir else source.parent
    if not output.is_dir():
        raise ToolError("INVALID_INPUT", f"输出目录不存在：{output}", exit_code=EXIT_CODES["INVALID_INPUT"])
    base = source.name[:-4] if source.name.lower().endswith(".ba_") else source.stem
    extract_dir = output / f"{base}_extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    magic = source.read_bytes()[:6]
    logs = [f"文件：{source.name}", f"输出：{extract_dir}"]
    if magic[:2] == b"\x1f\x8b":
        target = extract_dir / base
        with gzip.open(source, "rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        logs.append("检测到 gzip，已解压")
    elif magic == b"\x37\x7a\xbc\xaf\x27\x1c":
        try:
            import py7zr
        except ImportError as exc:
            raise ToolError("INVALID_INPUT", "7z 需要 py7zr：pip install py7zr", exit_code=EXIT_CODES["INVALID_INPUT"]) from exc
        temp = Path(tempfile.gettempdir()) / f"{base}_{os.getpid()}.7z"
        shutil.copy2(source, temp)
        try:
            with py7zr.SevenZipFile(temp, mode="r") as archive:
                archive.extractall(path=extract_dir)
            logs.append("检测到 7z，已解压")
        finally:
            temp.unlink(missing_ok=True)
    else:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise ToolError("INVALID_INPUT", f"不支持的 .ba_ 文件头：{magic.hex()}", exit_code=EXIT_CODES["INVALID_INPUT"])
    baks: list[str] = []
    for path in extract_dir.rglob("*"):
        if not path.is_file():
            continue
        target = path if path.suffix.lower() == ".bak" else path.with_name(path.name + ".bak")
        if target != path:
            path.rename(target)
            logs.append(f"重命名：{path.name} → {target.name}")
        baks.append(str(target))
    for bak in baks:
        bak_path = Path(bak)
        version, code = get_sql_version(bak_path)
        note = ""
        if read_backup_signature(bak_path)["format"] == FORMAT_MSSQLBAK:
            note = "，需 SQL Server 2022+ 实例读取（低版本报 Msg 3241 / SQLSTATE 37000）"
        logs.append(f"  {bak_path.name}：{version or '未识别 SQL Server 版本'}（{code or '—'}），{detect_backup_type(bak_path)}{note}")
    return {"ok": True, "action": "ba", "output_dir": str(extract_dir), "bak_files": baks, "logs": logs}


# ─── XML ───────────────────────────────────────────────────────────────────────

def check_xml_utf8(path: Path) -> tuple[bool, bool, str | None]:
    has_bom = False
    declared = None
    try:
        head = path.read_bytes()[:512]
        has_bom = head.startswith(b"\xef\xbb\xbf")
        match = re.search(rb'encoding\s*=\s*["\']([^"\']+)["\']', head, re.IGNORECASE)
        if match:
            declared = match.group(1).decode("ascii", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        with path.open("rb") as f:
            decoder = codecs.getincrementaldecoder("utf-8")()
            while True:
                chunk = f.read(65536)
                if not chunk:
                    decoder.decode(b"", final=True)
                    break
                decoder.decode(chunk, final=False)
        return True, has_bom, declared
    except UnicodeDecodeError:
        return False, has_bom, declared


def convert_xml_to_utf8(source: Path, target: Path) -> tuple[bool, str | None, str | None]:
    try:
        raw = source.read_bytes()
    except Exception as exc:  # noqa: BLE001
        return False, None, f"读取失败：{exc}"
    declared = None
    match = re.search(rb'encoding\s*=\s*["\']([^"\']+)["\']', raw[:512], re.IGNORECASE)
    if match:
        declared = match.group(1).decode("ascii", errors="replace")
    if raw[:2] == b"\xff\xfe":
        candidates = ["utf-16-le"]
    elif raw[:2] == b"\xfe\xff":
        candidates = ["utf-16-be"]
    else:
        candidates = ["utf-8"]
        if declared and declared.lower() not in ("utf-8", "utf-8-sig"):
            candidates.append(declared)
        for enc in ("gb18030", "big5"):
            if enc not in candidates:
                candidates.append(enc)
    text = None
    source_encoding = None
    for enc in candidates:
        try:
            text = raw.decode(enc)
            if text.startswith("\ufeff"):
                text = text[1:]
            source_encoding = enc
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        return False, None, "无法识别编码（已尝试：" + ", ".join(candidates) + "）"
    new_text = re.sub(
        r'(<\?xml[^>]*?encoding\s*=\s*["\'])[^"\']+(["\'])',
        r"\1utf-8\2",
        text,
        count=1,
        flags=re.IGNORECASE,
    )
    try:
        target.write_bytes(new_text.encode("utf-8"))
        return True, source_encoding, None
    except Exception as exc:  # noqa: BLE001
        return False, source_encoding, f"写入失败：{exc}"


def split_large_xml(
    path: Path,
    output_dir: Path,
    logs: list[str] | None = None,
    max_lines: int = 2_500_000,
    min_lines: int = 1_000_000,
) -> tuple[list[str], str | None]:
    budget = logs if logs is not None else []
    try:
        content = path.read_text(encoding="utf-8-sig")
    except Exception as exc:  # noqa: BLE001
        return [], f"读取文件失败：{exc}"
    decl_match = re.match(r"<\?xml[^>]*\?>", content)
    if decl_match:
        declaration = re.sub(r'encoding="[^"]+"', 'encoding="utf-8"', decl_match.group(0), count=1)
        decl_end = decl_match.end()
    else:
        declaration = '<?xml version="1.0" encoding="utf-8"?>'
        decl_end = 0
    root_start = decl_end
    while root_start < len(content) and content[root_start] in " \t\r\n":
        root_start += 1
    if root_start >= len(content) or content[root_start] != "<":
        return [], "无法找到根元素"
    i = root_start + 1
    in_quote = None
    while i < len(content):
        char = content[i]
        if in_quote:
            if char == in_quote:
                in_quote = None
        elif char in "\"'":
            in_quote = char
        elif char == ">":
            break
        i += 1
    root_open_end = i + 1
    root_open_tag = content[root_start:root_open_end]
    name_match = re.match(r"<([^\s/>]+)", root_open_tag)
    if not name_match:
        return [], "无法解析根标签名"
    root_name = name_match.group(1)
    root_close_tag = f"</{root_name}>"
    root_close_pos = content.rfind(root_close_tag)
    if root_close_pos == -1:
        return [], "无法找到根闭标签"
    inner_start, inner_end = root_open_end, root_close_pos
    elements: list[tuple[int, int, int]] = []
    pos, depth = inner_start, 0
    while pos < inner_end:
        lt = content.find("<", pos)
        if lt == -1 or lt >= inner_end:
            break
        if content[lt : lt + 4] == "<!--":
            ce = content.find("-->", lt + 4)
            pos = ce + 3 if ce != -1 else len(content)
            continue
        if content[lt : lt + 9] == "<![CDATA[":
            ce = content.find("]]>", lt + 9)
            pos = ce + 3 if ce != -1 else len(content)
            continue
        j = lt + 1
        quote = None
        while j < inner_end:
            char = content[j]
            if quote:
                if char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char == ">":
                break
            j += 1
        tag_end = j + 1
        tag_text = content[lt:tag_end]
        if tag_text.startswith("</"):
            depth -= 1
            pos = tag_end
        elif tag_text.rstrip().endswith("/>"):
            if depth == 0:
                elements.append((lt, tag_end, len(re.findall(r">\s*<", content[lt:tag_end])) + 1))
            pos = tag_end
        else:
            if depth == 0:
                element_start = lt
                element_name = re.match(r"<([^\s/>]+)", tag_text).group(1)
                search_pos, d = tag_end, 1
                while d > 0 and search_pos < inner_end:
                    next_lt = content.find("<", search_pos)
                    if next_lt == -1 or next_lt >= inner_end:
                        break
                    if content[next_lt : next_lt + 4] == "<!--":
                        ce = content.find("-->", next_lt + 4)
                        search_pos = ce + 3 if ce != -1 else len(content)
                        continue
                    if content[next_lt : next_lt + 9] == "<![CDATA[":
                        ce = content.find("]]>", next_lt + 9)
                        search_pos = ce + 3 if ce != -1 else len(content)
                        continue
                    k = next_lt + 1
                    inner_quote = None
                    while k < inner_end:
                        char = content[k]
                        if inner_quote:
                            if char == inner_quote:
                                inner_quote = None
                        elif char in "\"'":
                            inner_quote = char
                        elif char == ">":
                            break
                        k += 1
                    nt_end = k + 1
                    nt_text = content[next_lt:nt_end]
                    if nt_text.startswith("</"):
                        close_name = re.match(r"</([^\s/>]+)", nt_text)
                        if close_name and close_name.group(1) == element_name:
                            d -= 1
                            if d == 0:
                                elements.append(
                                    (element_start, nt_end, len(re.findall(r">\s*<", content[element_start:nt_end])) + 1)
                                )
                                search_pos = nt_end
                                break
                    elif not nt_text.rstrip().endswith("/>"):
                        open_name = re.match(r"<([^\s/>]+)", nt_text)
                        if open_name and open_name.group(1) == element_name:
                            d += 1
                    search_pos = nt_end
                pos = search_pos if d == 0 else inner_end
            else:
                depth += 1
                pos = tag_end
    if not elements:
        return [], "未找到一级子元素"
    total_lines = sum(item[2] for item in elements)
    budget.append(f"共 {len(elements)} 个一级子元素，预计约 {total_lines} 行")
    chunks: list[list[tuple[int, int]]] = []
    current: list[tuple[int, int]] = []
    current_lines = 0
    for start, end, lines in elements:
        if current and current_lines + lines > max_lines and current_lines >= min_lines:
            chunks.append(current)
            current = []
            current_lines = 0
        current.append((start, end))
        current_lines += lines
    if current:
        chunks.append(current)
    if len(chunks) <= 1:
        budget.append(f"约 {total_lines} 行，未超过拆分阈值")
        return [], None
    base = path.stem
    split_files: list[str] = []
    for index, chunk in enumerate(chunks, 1):
        target = output_dir / f"{base}_part{index}.xml"
        try:
            with target.open("w", encoding="utf-8") as f:
                f.write(declaration + "\n")
                f.write(root_open_tag + "\n")
                for start, end in chunk:
                    f.write(re.sub(r">\s*<", ">\n<", content[start:end]) + "\n")
                f.write(root_close_tag + "\n")
            split_files.append(str(target))
            budget.append(f"已生成：{target.name}")
        except Exception as exc:  # noqa: BLE001
            return split_files, f"写入子文件失败：{exc}"
    return split_files, None


# 拆分后取数仍需与子文件放在一起的同目录文件：公共档案.xml 与总账等数据文件配套导入
SPLIT_COMPANIONS = ("公共档案.xml",)


def copy_split_companions(source_dir: Path, split_file: Path, split_folder: Path, logs: list[str]) -> list[str]:
    """把与被拆分文件同目录的配套文件（SPLIT_COMPANIONS）复制进拆分文件夹，返回复制后的路径。

    复制而非移动：原目录保持完整，重新拆分时仍能带上配套文件。被拆分的文件本身跳过。
    """
    copied: list[str] = []
    for name in SPLIT_COMPANIONS:
        companion = source_dir / name
        if companion == split_file:
            continue
        if not companion.is_file():
            logs.append(f"同目录没有 {name}，拆分文件夹不附带")
            continue
        try:
            shutil.copy2(companion, split_folder / name)
        except OSError as exc:
            logs.append(f"复制 {name} 到拆分文件夹失败：{exc}")
            continue
        copied.append(str(split_folder / name))
        logs.append(f"已复制 {name} 到拆分文件夹")
    return copied


def process_xml(value: str, split_threshold_mb: int = 100) -> dict[str, Any]:
    source = _require_file(value, "XML 文件")
    folder = source.parent
    xml_files = sorted(path for path in folder.iterdir() if path.is_file() and path.suffix.lower() == ".xml")
    logs = [f"文件：{source.name}", f"目录：{folder}", f"发现 {len(xml_files)} 个 XML"]
    non_utf8: list[Path] = []
    for path in xml_files:
        is_utf8, has_bom, declared = check_xml_utf8(path)
        logs.append(f"{path.name}：{'UTF-8' if is_utf8 else '非 UTF-8'}{'（BOM）' if has_bom else ''}{f'，声明 {declared}' if declared else ''}")
        if not is_utf8:
            non_utf8.append(path)
    converted_folder = None
    split_folder = None
    split_files: list[str] = []
    copied_files: list[str] = []
    file_to_split = source
    if non_utf8:
        converted_folder = folder / ("UTF8转换_" + time.strftime("%Y%m%d_%H%M%S"))
        converted_folder.mkdir(parents=True, exist_ok=True)
        for path in xml_files:
            target = converted_folder / path.name
            ok, enc, exc = convert_xml_to_utf8(path, target)
            logs.append(f"转换 {path.name}：{'成功' if ok else '失败'}{f'（{enc}）' if enc else ''}{f'：{exc}' if exc else ''}")
        file_to_split = converted_folder / source.name
    size_mb = file_to_split.stat().st_size / 1024 / 1024
    if file_to_split.stat().st_size > split_threshold_mb * 1024 * 1024:
        split_folder = (converted_folder or folder) / ("拆分_" + time.strftime("%Y%m%d_%H%M%S"))
        split_folder.mkdir(parents=True, exist_ok=True)
        split_files, exc = split_large_xml(file_to_split, split_folder, logs)
        if exc:
            logs.append(f"拆分失败：{exc}")
        if split_files:
            copied_files = copy_split_companions(file_to_split.parent, file_to_split, split_folder, logs)
    else:
        logs.append(f"{size_mb:.1f}MB，未超过 {split_threshold_mb}MB，无需拆分")
    return {
        "ok": True,
        "action": "xml",
        "folder": str(folder),
        "converted_folder": str(converted_folder) if converted_folder else None,
        "split_folder": str(split_folder) if split_folder else None,
        "split_files": split_files,
        "copied_files": copied_files,
        "non_utf8": [path.name for path in non_utf8],
        "logs": logs,
    }
