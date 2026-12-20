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
import queue
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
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
    262: "没有创建数据库的权限：还原一个新库需要 sysadmin 或 dbcreator 服务器角色。",
    1834: "目标数据文件已被其它数据库占用：换一个数据库名或数据目录，或先处理占用该文件的库。",
    33111: "加密备份：实例上没有备份所用的证书（含私钥）或非对称密钥，需要先从源服务器还原该证书。",
    5133: "目标目录不存在或 SQL Server 服务账户没有写入权限：目录按实例所在机器解析，请核对数据 / 日志目录。",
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


def _stopped_instance_note(server: str, instances: list[dict[str, Any]] | None) -> str:
    """连接失败时，如果目标正是本机一个没在运行的实例，直接给出启动命令。"""
    target = (server or ".").lower().rstrip("\\")
    for inst in instances or []:
        names = {str(inst.get(key) or "").lower() for key in ("server", "full_server", "name")}
        if not (target in names or target in {name.rsplit("\\", 1)[-1] for name in names}):
            continue
        if inst.get("state") not in (None, "RUNNING"):
            return f"\n实例 {inst.get('server')} 当前未启动（{inst['state']}）：可执行 net start \"{inst.get('service')}\"。"
    return ""


def _connect_sql(
    server: str = "",
    auth: str = "windows",
    user: str = "",
    password: str = "",
    timeout: int = 10,
    driver: str | None = None,
    autocommit: bool = False,
    instances: list[dict[str, Any]] | None = None,
) -> tuple[Any, str]:
    """建立 ODBC 连接，返回 (连接, 连接串)；失败抛出带中文提示的 ToolError。

    RESTORE 这类不能在事务里执行的语句要用 autocommit=True。
    """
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
    try:
        conn = pyodbc.connect(conn_str, timeout=timeout, autocommit=True) if autocommit else pyodbc.connect(conn_str, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        info = explain_sql_error(exc)
        message = f"无法连接 {server}：{info['hint'] or '连接失败，请检查实例名、端口与网络。'}"
        if info["native_code"] not in (18456, 18452, 4060):  # 登录被拒说明实例其实开着，不必提示启动
            message += _stopped_instance_note(server, instances)
        raise ToolError("SQL_CONNECT_FAILED", message, exit_code=EXIT_CODES["SQL_ERROR"], extra=info) from exc
    return conn, conn_str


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
    conn = None
    try:
        conn, _conn_str = _connect_sql(server, auth, user, password, timeout, driver, instances=instances)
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


def database_identifier(value: Any) -> str:
    """只用于生成给人工执行的脚本：把库名规整成可以放进 [] 的标识符（非法字符换成 _）。"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(value)).strip("_") or "RestoredDB"


def restore_database_name(value: Any) -> str:
    """直接还原的目标库名：原样使用，只校验，不改写。

    把点、连字符换成下划线或去掉首尾空格，会让两个不同的名字落到同一个库，配合覆盖授权就可能还原错库。
    """
    name = str(value or "")
    bad = sorted({ch for ch in name if not (ch.isalnum() or ch in "_-.$# " or "\u4e00" <= ch <= "\u9fff")})
    if not name.strip():
        reason = "为空"
    elif name != name.strip():
        reason = "首尾带空格"
    elif bad:
        reason = f"含有不能使用的字符 {''.join(bad)!r}"
    elif len(name) > 128:
        reason = "超过 128 个字符"
    else:
        return name
    raise ToolError(
        "INVALID_INPUT",
        f"目标数据库名「{name}」{reason}：请指定另一个库名（CLI 为 --db-name），工具不会自动改名，以免还原到别的库。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
    )


def restore_moves(files: list[dict[str, Any]], db: str, data_dir: str = "", log_dir: str = "") -> list[dict[str, Any]]:
    """按 FILELISTONLY 结果算出每个文件的落点（SQL Server 服务端路径）；data_dir 为空时保留 <目录> 占位。"""
    moves: list[dict[str, Any]] = []
    used: set[str] = set()
    for index, row in enumerate(files, 1):
        physical = str(row.get("PhysicalName") or "").replace("/", "\\")
        file_name = ntpath.basename(physical)
        if not file_name:
            ext = ".ldf" if row.get("Type") == "L" else ".ndf"
            file_name = f"{db}_{index}{ext}"
        folder = log_dir if (row.get("Type") == "L" and log_dir) else data_dir or "<目录>"
        target = ntpath.join(folder, file_name)
        if _norm_server_path(target) in used:  # 不同目录下的同名文件落到同一目录：先加库名前缀，还重复再加序号
            stem, ext = ntpath.splitext(file_name)
            target = ntpath.join(folder, f"{db}_{file_name}")
            serial = 2
            while _norm_server_path(target) in used:
                target = ntpath.join(folder, f"{db}_{stem}_{serial}{ext}")
                serial += 1
        used.add(_norm_server_path(target))
        size = row.get("Size")
        moves.append(
            {
                "logical": row.get("LogicalName"),
                "type": row.get("Type"),
                "size_mb": round(float(size) / 1048576, 1) if isinstance(size, (int, float, decimal.Decimal)) else None,
                "target": target,
            }
        )
    return moves


def _move_aside(moves: list[dict[str, Any]], db: str, avoid: set[str]) -> list[dict[str, Any]]:
    """把落在 avoid（比较键集合，见 _norm_server_path）里的落点换个文件名：目录不变，先加库名前缀，再叠序号。"""
    taken = set(avoid) | {_norm_server_path(move["target"]) for move in moves}  # 旧落点上的文件还在磁盘上，同样要避开
    result = []
    for move in moves:
        target = move["target"]
        if _norm_server_path(target) in avoid:
            folder, file_name = ntpath.split(target)
            stem, ext = ntpath.splitext(file_name)
            candidate = ntpath.join(folder, f"{db}_{file_name}")
            serial = 2
            while _norm_server_path(candidate) in taken:
                candidate = ntpath.join(folder, f"{db}_{stem}_{serial}{ext}")
                serial += 1
            taken.add(_norm_server_path(candidate))
            move = {**move, "target": candidate}
        result.append(move)
    return result


def _restore_with_clause(moves: list[dict[str, Any]], position: Any, replace: bool, recovery: bool) -> str:
    """RESTORE ... WITH 之后的子句（FILE = / MOVE / REPLACE / RECOVERY / STATS）。"""
    lines: list[str] = []
    if isinstance(position, int) and position > 1:
        lines.append(f"    FILE = {position},")
    lines.append(",\n".join(f"    MOVE {tsql_string_literal(m['logical'])} TO {tsql_string_literal(m['target'])}" for m in moves) + ",")
    options = ["REPLACE"] if replace else []
    options += ["RECOVERY" if recovery else "NORECOVERY", "STATS = 10"]
    lines.append("    " + ", ".join(options))
    return "\n".join(lines)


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
    db = database_identifier(name)
    summary = summarize_header(header) if header else {}
    # 手动执行的脚本固定带 REPLACE：是否覆盖由操作者在 SSMS 里自行确认
    clause = _restore_with_clause(restore_moves(files, db, data_dir, log_dir), header.get("Position"), True, recovery)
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
        clause,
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


# ─── 直接还原到实例 ────────────────────────────────────────────────────────────

BACKUP_TYPE_CODES = {label: code for code, label in BACKUP_TYPES.items()}  # "Database" → 1


def _norm_dir(value: Any) -> str | None:
    """目录统一成反斜杠、去掉末尾分隔符（盘符根目录除外），便于展示和拼接。"""
    text = str(value or "").strip().replace("/", "\\")
    if len(text) > 3 and text.endswith("\\"):
        text = text[:-1]
    return text or None


def _instance_default_dirs(cursor: Any) -> tuple[str | None, str | None]:
    """实例默认的数据 / 日志目录（SQL Server 服务端路径）。

    SERVERPROPERTY('InstanceDefaultDataPath' / 'InstanceDefaultLogPath') 从 2012 起才有，
    更老的实例退回 master 数据文件所在目录。读不到返回 (None, None)，由调用方要求用户指定。
    """
    try:
        cursor.execute("SELECT SERVERPROPERTY('InstanceDefaultDataPath'), SERVERPROPERTY('InstanceDefaultLogPath')")
        row = cursor.fetchone()
        data, log = (row[0], row[1]) if row else (None, None)
        if not (data and log):
            cursor.execute("SELECT file_id, physical_name FROM sys.master_files WHERE database_id = 1 AND file_id IN (1, 2)")
            masters = {item[0]: ntpath.dirname(str(item[1]).replace("/", "\\")) for item in cursor.fetchall()}
            data, log = data or masters.get(1), log or masters.get(2) or masters.get(1)
        return _norm_dir(data), _norm_dir(log)
    except Exception:  # noqa: BLE001
        return None, None


def _database_identity(cursor: Any, db: str) -> dict[str, Any] | None:
    """同名库「是哪一个」：database_id + 创建时间 + Service Broker GUID，外加状态；实例上没有这个名字时返回 None。

    方案里记下这三样、执行前再读一遍：出方案之后被删除重建过的同名库是另一份数据，用户没有确认过要覆盖它。
    """
    cursor.execute("SELECT database_id, create_date, service_broker_guid, state_desc FROM sys.databases WHERE name = ?", db)
    row = cursor.fetchone()
    if not row or row[0] is None:
        return None
    created = row[1]
    if hasattr(created, "isoformat"):
        created = created.isoformat(sep=" ")
    return {
        "id": int(row[0]),
        "created": str(created).strip(),
        "broker_guid": str(row[2] or "").strip().lower(),
        "state": str(row[3]) if row[3] is not None else None,
    }


def _database_state(cursor: Any, db: str) -> str | None:
    identity = _database_identity(cursor, db)
    return identity["state"] if identity else None


def _database_files(cursor: Any, db: str) -> list[dict[str, Any]]:
    cursor.execute("SELECT type_desc, physical_name, size FROM sys.master_files WHERE database_id = DB_ID(?)", db)
    return [{"type": item[0], "path": item[1], "size_mb": round(float(item[2]) * 8 / 1024, 1)} for item in cursor.fetchall()]


def _server_messages(cursor: Any) -> list[str]:
    """取出 ODBC 累积的服务器消息（info / 警告，如 "xx percent processed"），尽力而为。"""
    try:
        raw = list(cursor.messages or [])
    except Exception:  # noqa: BLE001
        return []
    texts = []
    for item in raw:
        text = str(item[-1]) if isinstance(item, (tuple, list)) and item else str(item)
        texts.append(text.strip())
    return texts[-50:]


def _norm_server_path(value: Any) -> str:
    """服务端文件路径的比较键：统一斜杠、消解 .. 和重复分隔符、去掉末尾分隔符、不区分大小写。"""
    return ntpath.normcase(ntpath.normpath(str(value or "").replace("/", "\\"))).rstrip("\\")


def _existing_server_files(cursor: Any, targets: list[str]) -> tuple[set[str], str]:
    """目标里服务端磁盘上已经存在的文件：sys.master_files 里查不到的文件只能这样发现。

    用 master 里的 xp_fileexist。调用失败时不假装「不存在」：把第一段错误原样带回，由调用方决定是挡住还是提醒。
    返回（比较键集合，失败原因），比较键同 _norm_server_path。
    """
    found: set[str] = set()
    error = ""
    if not targets:
        return found, error
    try:
        # 先拿实例自己的 master 数据文件试一次：非 sysadmin 的 SQL 登录调用 xp_fileexist 不报错，
        # 却对任何路径都返回「不存在」。这种登录下后面的 0 不能当成「磁盘上没有这个文件」。
        cursor.execute("SELECT TOP (1) physical_name FROM sys.master_files WHERE database_id = 1 AND type = 0")
        probe = cursor.fetchone()
        if probe:
            cursor.execute(f"EXEC master.dbo.xp_fileexist {tsql_string_literal(probe[0])}")
            row = cursor.fetchone()
            if not row or int(row[0] or 0) != 1:
                return found, "当前登录探测不到服务端磁盘（xp_fileexist 对已知存在的文件也返回不存在，常见于非 sysadmin 的 SQL 账号）"
    except Exception as exc:  # noqa: BLE001
        return found, f"xp_fileexist 执行失败：{exc}"
    for target in targets:
        try:
            cursor.execute(f"EXEC master.dbo.xp_fileexist {tsql_string_literal(target)}")
            row = cursor.fetchone()
        except Exception as exc:  # noqa: BLE001
            error = error or f"xp_fileexist 执行失败：{exc}"
            continue
        if row and int(row[0] or 0) == 1:
            found.add(_norm_server_path(target))
    return found, error


def _restore_file_conflicts(cursor: Any, targets: list[str], db: str) -> tuple[list[dict[str, str]], str]:
    """找出不能写的目标文件：属于别的数据库的，或磁盘上已经存在但不属于任何数据库的（孤立文件）。

    属于别的库的文件只有带 REPLACE 才会被服务器覆盖；孤立文件不带 REPLACE 时服务器会拒绝（Msg 3142）。
    两种都提前拦下，给出比服务器错误更直接的说明。db 自己的文件不算：覆盖同名库时它们本来就要被重写。
    是否「同一个库」交给服务器按它自己的排序规则判断（大小写敏感的实例上 Foo 和 foo 是两个库）。
    第二个返回值是磁盘检查没能完成时的原因（空串 = 检查过）。
    """
    original = {_norm_server_path(target): target for target in targets}
    cursor.execute(
        "SELECT DB_NAME(database_id), physical_name, CASE WHEN database_id = DB_ID(?) THEN 1 ELSE 0 END FROM sys.master_files",
        db,
    )
    conflicts: list[dict[str, str]] = []
    unregistered = set(original)
    for owner, physical, same_db in cursor.fetchall():
        key = _norm_server_path(physical)
        if key not in original:
            continue
        unregistered.discard(key)
        if not same_db:
            conflicts.append({"target": original[key], "database": str(owner)})
    found, error = _existing_server_files(cursor, [original[key] for key in unregistered])
    for key in sorted(found):
        conflicts.append({"target": original[key], "database": ""})
    return conflicts, error


def _refuse_file_conflicts(conflicts: list[dict[str, str]], address: str) -> None:
    """目标文件会被别的数据占着时拒绝：继续执行就是直接覆盖那些文件。"""
    if not conflicts:
        return
    lines = "\n".join(
        f"  {item['target']} → 数据库 {item['database']}" if item["database"]
        else f"  {item['target']}（磁盘上已存在，不属于任何数据库）"
        for item in conflicts
    )
    raise ToolError(
        "RESTORE_FILE_CONFLICT",
        f"还原目标文件在实例 {address} 上已经存在、又不属于要还原的库，已中止（继续执行会把它们直接覆盖掉）：\n{lines}\n"
        "请更换目标库名，或用 --data-dir / --log-dir 指定其它目录；确认那些文件没用也可以先手动删除。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
        extra={"conflicts": conflicts},
    )


def _database_file_keys(cursor: Any, db: str) -> set[str]:
    """db 登记在 sys.master_files 里的文件（比较键同 _norm_server_path）。"""
    return {_norm_server_path(item["path"]) for item in _database_files(cursor, db)}


def _covers(files: set[str], targets: list[str]) -> bool:
    """落点是否全部落在 files 里（files 为空时不算：没有登记文件的库谈不上「原地」）。"""
    return bool(files) and all(_norm_server_path(target) in files for target in targets)


def _can_create_database(cursor: Any) -> bool:
    """当前登录能不能建库（sysadmin / dbcreator / CREATE ANY DATABASE）。"""
    cursor.execute("SELECT IS_SRVROLEMEMBER('sysadmin'), IS_SRVROLEMEMBER('dbcreator'), HAS_PERMS_BY_NAME(NULL, NULL, 'CREATE ANY DATABASE')")
    row = cursor.fetchone()
    return bool(row) and any(int(value or 0) for value in row)


_BACKUP_IDENTITY_LABELS = {
    "guid": "备份集 ID",
    "database": "源数据库名",
    "type": "备份类型",
    "position": "备份位置",
    "family_count": "文件数",
    "logical": "文件列表",
}


def _backup_kind(row: dict[str, Any]) -> Any:
    return row.get("BackupType") if row.get("BackupType") is not None else BACKUP_TYPE_CODES.get(row.get("BackupTypeDescription"))


def _backup_identity(header: dict[str, Any], kind: int, family_count: int) -> dict[str, Any]:
    """方案对应的那个备份集：执行前再读一遍备份头核对。

    同一路径上的文件在出方案之后被换成另一份备份（备份任务、同步程序都会这么干）时，文件照样「读得了」，
    但里面已经不是用户确认要还原的那份数据。
    """
    row = header["header"][0]
    return {
        "guid": str(row.get("BackupSetGUID") or "").strip().lower(),
        "database": row.get("DatabaseName"),
        "type": kind,
        "position": row.get("Position"),
        "family_count": family_count,
        "logical": sorted(str(item.get("LogicalName")) for item in header["files"]),
    }


def _rows_as_dicts(cursor: Any) -> list[dict[str, Any]]:
    names = [column[0] for column in (cursor.description or [])]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _reread_backup(cursor: Any, path: Path, address: str) -> dict[str, Any]:
    """执行前让服务器再读一遍备份头和文件列表（只读），返回现在的备份身份。

    方案可能已经放了一会儿（GUI 里看完方案再确认，中间可能隔几分钟）：这期间备份被移走、被占用、变得读不了，
    都要在动旧库之前发现。
    """
    try:
        cursor.execute(f"RESTORE HEADERONLY FROM DISK = {tsql_string_literal(path)}")
        header = _rows_as_dicts(cursor)
        while cursor.nextset():
            pass
        cursor.execute(f"RESTORE FILELISTONLY FROM DISK = {tsql_string_literal(path)}")
        files = _rows_as_dicts(cursor)
        while cursor.nextset():
            pass
        if not header:
            raise RuntimeError("备份头为空")
    except Exception as exc:  # noqa: BLE001
        info = explain_sql_error(exc)
        raise ToolError(
            "BACKUP_UNREADABLE",
            f"实例 {address} 现在读不了备份文件，没有改动任何数据库：{info['hint'] or '请确认备份文件还在原位、SQL Server 服务账号能读到它。'}\n"
            f"原始错误：{exc}",
            exit_code=EXIT_CODES["SQL_ERROR"],
            extra={**info, "path": str(path)},
        ) from exc
    kind = _backup_kind(header[0])
    if kind is None:
        raise ToolError(
            "BACKUP_UNREADABLE",
            f"服务器现在读不出这个备份的备份类型：文件可能被截断或损坏（现在 {path.stat().st_size / 1048576:.1f} MB）。"
            "没有改动任何数据库，请换一份完整的备份文件。",
            exit_code=EXIT_CODES["SQL_ERROR"],
        )
    return _backup_identity({"header": header, "files": files}, kind, header[0].get("FamilyCount") or 1)


def _check_backup_identity(expected: dict[str, Any], actual: dict[str, Any], path: Path) -> None:
    """执行前核对：路径上还是不是方案里的那个备份集。"""
    changed = [key for key in ("guid", "database", "type", "position", "family_count", "logical") if expected.get(key) != actual.get(key)]
    if not changed:
        return
    labels = "、".join(_BACKUP_IDENTITY_LABELS[key] for key in changed)
    raise ToolError(
        "BACKUP_CHANGED",
        f"备份文件 {path} 在出方案之后换了内容（{labels}），已中止，没有改动任何数据库。\n"
        "路径没变，但里面已经不是方案里的那个备份集：请重新执行一次，按现在的文件重新出方案、重新确认。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
        extra={"planned": expected, "current": actual},
    )


def _check_target_identity(planned: dict[str, Any] | None, current: dict[str, Any], db: str, address: str) -> None:
    """覆盖已有库之前核对：同名库还是不是出方案时的那一个。"""
    if planned and all(planned.get(key) == current.get(key) for key in ("id", "created", "broker_guid")):
        return
    what = "是在出方案之后才出现的" if not planned else "在出方案之后被删除重建过"
    raise ToolError(
        "TARGET_CHANGED",
        f"实例 {address} 上名为 {db} 的数据库{what}：它不是方案里确认要覆盖的那个库，已中止，没有改动任何数据库。\n"
        "确认要覆盖现在这个库，请重新执行一次（重新出方案、重新确认）。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
        extra={"database": db, "planned": planned, "current": current},
    )


def _staging_name(cursor: Any, db: str) -> str:
    """临时库名：带目标库名和随机后缀，保证实例上没有同名的库。"""
    for _ in range(50):
        name = f"{db[:100]}__restoring_{os.urandom(3).hex()}"
        if _database_state(cursor, name) is None:
            return name
    raise ToolError("INTERNAL", "找不到可用的临时数据库名，已中止，没有改动任何数据库。")


def _recheck_state(cursor: Any, db: str) -> tuple[bool, str | None]:
    """出错后重新查一次库的状态。连接已经断了就查不到：返回（是否查到，状态）。"""
    try:
        return True, _database_state(cursor, db)
    except Exception:  # noqa: BLE001
        return False, None


def _sql_stage_note(database: str, known: bool, state: str | None, dropped: bool | None) -> str:
    """还原语句失败后，同名库现在怎么样了：按重新查到的状态如实说，查不到就说查不到。

    dropped=None：这次不涉及已有库；True：旧库已经删掉；False：旧库正在被原地覆盖。
    """
    if dropped is None:
        return ""
    if not known:
        return f"连接已不可用，无法确认实例上名为 {database} 的数据库现在的状态：请到 SSMS 里确认后再决定是否重试。\n"
    if state is None:
        return f"实例上现在没有名为 {database} 的数据库，原有数据已不在：解决上面的问题后重试即可（会重新建库）。\n"
    if state == "ONLINE":
        if dropped:
            return f"数据库 {database} 现在是 ONLINE，但旧库已经被删除，它不可能是原来的数据。\n"
        return f"服务器在开始改写数据文件之前就中止了：数据库 {database} 仍是 ONLINE，原数据应仍在，不放心可以抽查确认。\n"
    return f"数据库 {database} 现在处于 {state}：数据不完整、无法使用，需要重新还原成功才能恢复。\n"


def _staging_failed_note(cursor: Any, db: str, staged: str) -> str:
    """还原到临时库失败时说明现状：旧库没有动过；停在半路的临时库要收掉，收不掉就把名字留给用户。"""
    note = f"这次是先把备份还原成临时库 {staged}，所以旧库 {db} 没有被改动"
    try:
        now = _database_state(cursor, db)
        note += f"（仍在实例上，状态 {now}）。\n" if now else "。\n"
    except Exception:  # noqa: BLE001
        note += "（连接已不可用，未能复查它的状态）。\n"
    try:
        if _database_state(cursor, staged) is not None:
            try:
                cursor.execute(f"DROP DATABASE [{staged}]")
            except Exception:  # noqa: BLE001
                cursor.execute(f"ALTER DATABASE [{staged}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
                cursor.execute(f"DROP DATABASE [{staged}]")
            while cursor.nextset():
                pass
            note += f"还原到一半的临时库 {staged} 已删除。\n"
    except Exception as exc:  # noqa: BLE001
        first_line = str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
        note += f"还原到一半的临时库 {staged} 未能自动删除（{first_line}）：它只是这次还原的半成品，确认后可以手动删除。\n"
    return note


def _same_database(planned: dict[str, Any] | None, current: dict[str, Any] | None) -> bool:
    return bool(planned) and bool(current) and all(planned.get(key) == current.get(key) for key in ("id", "created", "broker_guid"))


def _swap_staged_database(cursor: Any, db: str, staged: str, planned: dict[str, Any] | None, address: str) -> None:
    """新库已经完整还原成 staged 并确认 ONLINE：现在才删除旧库，再把新库改成目标名（改名只动元数据）。

    临时库可能还原了几十分钟：删除之前再核对一次同名库还是不是出方案时的那一个 —— 期间被删除重建过的是另一份数据，不能动。
    """
    finish = (
        "通常是还有程序连着旧库：关闭那些连接后，在 SSMS 里执行下面两行即可完成，不必重新还原：\n"
        f"DROP DATABASE [{db}];\nALTER DATABASE [{staged}] MODIFY NAME = [{db}];\n"
    )
    try:
        current = _database_identity(cursor, db)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(
            "RESTORE_FAILED",
            f"备份已完整还原并通过核对（临时库 {staged}），但删除旧库 {db} 之前没能确认同名库现在是不是方案里的那一个"
            f"（连接失败）：旧库和新库都没有被改动，没有数据丢失。\n"
            f"到 SSMS 里确认实例 {address} 上的 {db} 可以覆盖后，执行下面两行即可完成，不必重新还原：\n"
            f"DROP DATABASE [{db}];\nALTER DATABASE [{staged}] MODIFY NAME = [{db}];\n原始错误：{exc}",
            exit_code=EXIT_CODES["SQL_ERROR"],
            extra={"database": db, "staged": staged, "dropped": False, "stage": "check", "present": None},
        ) from exc
    if current and not _same_database(planned, current):
        raise ToolError(
            "TARGET_CHANGED",
            f"备份已完整还原并通过核对（临时库 {staged}），但实例 {address} 上名为 {db} 的数据库在还原期间被删除重建过："
            "它不是方案里确认要覆盖的那个库，没有动它；新还原的数据完整地保存在临时库 "
            f"{staged} 里，没有丢失。\n"
            "确认要覆盖现在这个库，可在 SSMS 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n"
            f"DROP DATABASE [{db}];\nALTER DATABASE [{staged}] MODIFY NAME = [{db}];",
            exit_code=EXIT_CODES["INVALID_INPUT"],
            extra={"database": db, "staged": staged, "planned": planned, "current": current, "dropped": False, "stage": "check", "present": True},
        )
    if current:
        try:
            cursor.execute(f"DROP DATABASE [{db}]")
        except Exception as exc:  # noqa: BLE001
            info = explain_sql_error(exc)
            try:
                after: dict[str, Any] | None = _database_identity(cursor, db)
            except Exception:  # noqa: BLE001
                # 服务器可能已经执行了删除、客户端却没收到结果：既不能说「旧库原样保留」，也不能说「已删除」
                raise ToolError(
                    "RESTORE_FAILED",
                    f"备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {db} 时连接中断（Msg {info['native_code']}），"
                    f"旧库是否已被删除无法确认：新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n"
                    "到 SSMS 里确认实例上的情况：旧库还在，关闭占用它的连接后执行下面两行；旧库已经不在，只执行第二行。都不必重新还原：\n"
                    f"DROP DATABASE [{db}];\nALTER DATABASE [{staged}] MODIFY NAME = [{db}];\n{info['hint'] or ''}\n原始错误：{exc}",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={**info, "database": db, "staged": staged, "dropped": None, "stage": "drop", "present": None, "state_after_failure": None},
                ) from exc
            if after is not None:
                if _same_database(planned, after):
                    raise ToolError(
                        "RESTORE_FAILED",
                        f"备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {db} 失败（Msg {info['native_code']}）："
                        f"旧库原样保留，没有数据丢失。\n{info['hint'] or ''}\n" + finish + f"原始错误：{exc}",
                        exit_code=EXIT_CODES["SQL_ERROR"],
                        extra={**info, "database": db, "staged": staged, "dropped": False, "stage": "drop", "present": True, "state_after_failure": after.get("state")},
                    ) from exc
                raise ToolError(
                    "RESTORE_FAILED",
                    f"备份已完整还原并通过核对（临时库 {staged}），删除同名库 {db} 的命令报错（Msg {info['native_code']}），"
                    f"而实例 {address} 上现在名为 {db} 的数据库已经不是方案里的那一个（被删除重建过），没有动它："
                    f"新还原的数据完整地保存在临时库 {staged} 里，没有丢失。\n"
                    "确认要覆盖现在这个库，可在 SSMS 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n"
                    f"DROP DATABASE [{db}];\nALTER DATABASE [{staged}] MODIFY NAME = [{db}];\n原始错误：{exc}",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={**info, "database": db, "staged": staged, "dropped": True, "stage": "drop", "present": True, "state_after_failure": after.get("state")},
                ) from exc
    try:
        cursor.execute(f"ALTER DATABASE [{staged}] MODIFY NAME = [{db}]")
    except Exception as exc:  # noqa: BLE001
        raise ToolError(
            "RESTORE_FAILED",
            f"备份已完整还原并通过核对，旧库 {db} 已删除，但把临时库 {staged} 改名为 {db} 失败：还原结果没有丢，目前完整的库是 {staged}。\n"
            f"在 SSMS 里执行 ALTER DATABASE [{staged}] MODIFY NAME = [{db}]; 即可。\n原始错误：{exc}",
            exit_code=EXIT_CODES["SQL_ERROR"],
            extra={"database": db, "staged": staged, "dropped": True},
        ) from exc


def _restore_warnings(state: str | None, replace: bool, address: str, db: str) -> list[str]:
    warnings: list[str] = []
    if not state:
        return warnings
    if replace:
        warnings.append(
            f"实例 {address} 上已有同名数据库 {db}（{state}）：已授权覆盖，执行时原库数据将被覆盖且无法恢复。"
            "执行期间请勿让其它会话删除或重建同名库（工具会在执行前、删除前各核对一次，但核对与删除之间不是原子操作）。"
        )
    else:
        warnings.append(
            f"实例 {address} 上已有同名数据库 {db}（{state}）：未选择覆盖，执行时会中止；"
            "确认可以覆盖请明确指定覆盖（CLI 为 --replace），原库数据将被覆盖且无法恢复。"
        )
    if state != "ONLINE":
        warnings.append(f"同名数据库 {db} 当前状态是 {state}：可能是上次未完成的还原留下的，覆盖前请确认它没有用。")
    return warnings


def plan_restore(
    value: str,
    server: str = "",
    auth: str = "windows",
    user: str = "",
    password: str = "",
    timeout: int = 10,
    driver: str | None = None,
    db_name: str = "",
    data_dir: str = "",
    log_dir: str = "",
    replace: bool = False,
    instances: list[dict[str, Any]] | None = None,
    header: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """规划一次直接还原，不做任何修改。

    读取备份头（已有结果可通过 header 传入，避免重复读取）→ 拦住不能单独还原的备份
    （差异 / 日志、加密、损坏标记、条带）→ 定目标库和落点（未指定时取实例默认目录）
    → 查同名库是否已存在 → 生成将要执行的语句。返回的方案交给 execute_restore() 执行。
    """
    header = header or query_backup_header(
        value, server=server, auth=auth, user=user, password=password, timeout=timeout, driver=driver, instances=instances
    )
    path = Path(header["path"])
    row = header["header"][0]
    summary = header["summary"]
    kind = row.get("BackupType")
    if kind is None:
        kind = BACKUP_TYPE_CODES.get(row.get("BackupTypeDescription"))
    if kind is None:
        # 实测：被截断的备份，HEADERONLY 照样返回一行，只是备份类型等字段是空的 —— 这是文件读不全，不是「另一种备份类型」
        raise ToolError(
            "BACKUP_UNREADABLE",
            f"服务器读不出这个备份的备份头（备份类型为空）：文件可能被截断或损坏（现在 {path.stat().st_size / 1048576:.1f} MB）。"
            "没有改动任何数据库，请换一份完整的备份文件。",
            exit_code=EXIT_CODES["SQL_ERROR"],
        )
    if kind != 1:
        raise ToolError(
            "NOT_FULL_BACKUP",
            f"备份类型是「{summary['backup_type']}」：差异 / 日志备份要先用 WITH NORECOVERY 还原它所基于的完整备份，"
            "再按顺序追加，工具只直接还原完整备份。请改用完整备份文件，或手动执行生成的脚本。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    if summary["encrypted"]:
        raise ToolError(
            "ENCRYPTED_BACKUP",
            "这是加密备份：还原前必须先把源服务器上加密所用的证书（含私钥）或非对称密钥还原到该实例，"
            "工具不处理证书。可手动执行生成的脚本。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    if summary["damaged"]:
        raise ToolError(
            "DAMAGED_BACKUP",
            "备份头带有 IsDamaged 标志：备份时遇到过错误，文件可能不完整。请先重新取得完整备份；"
            "确要尝试可手动执行脚本并加 WITH CONTINUE_AFTER_ERROR。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    family_count = row.get("FamilyCount") or 1
    if family_count > 1:
        raise ToolError(
            "STRIPED_BACKUP",
            f"该媒体集由 {family_count} 个 .bak 文件组成（条带备份）：需要同一媒体集的全部文件，工具只直接还原单文件备份。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    if not header["files"]:
        raise ToolError("INVALID_INPUT", "RESTORE FILELISTONLY 没有返回文件列表，无法确定数据文件落点。", exit_code=EXIT_CODES["INVALID_INPUT"])
    db = restore_database_name(db_name or row.get("DatabaseName") or path.stem)
    address = server or "."
    moved_aside: list[tuple[str, str]] = []
    conn, _conn_str = _connect_sql(address, auth, user, password, timeout, driver, instances=instances)
    try:
        cursor = conn.cursor()
        data_dir = _norm_dir(data_dir)
        log_dir = _norm_dir(log_dir)
        # 只给了数据目录时日志也放在那里（和生成的脚本一致，还原出来的文件集中在一处）；都没给才各用实例默认目录
        if not data_dir:
            data_dir, default_log = _instance_default_dirs(cursor)
            log_dir = log_dir or default_log or ""
        if not data_dir:
            raise ToolError("INVALID_INPUT", "无法确定实例默认的数据目录，请显式指定数据目录（SQL Server 服务端路径）。", exit_code=EXIT_CODES["INVALID_INPUT"])
        log_dir = log_dir or data_dir
        identity = _database_identity(cursor, db)
        state = identity["state"] if identity else None
        moves = restore_moves(header["files"], db, data_dir, log_dir)
        owned = _database_file_keys(cursor, db)
        in_place = bool(state and replace and _covers(owned, [move["target"] for move in moves]))
        if state and replace and not in_place:
            # 落点里有旧库自己登记的文件：新库不能写到旧库正在使用的文件上。换成同目录下的新文件名，旧文件随后随旧库一起删除
            before = {move["logical"]: move["target"] for move in moves}
            moves = _move_aside(moves, db, owned)
            moved_aside = sorted((before[move["logical"]], move["target"]) for move in moves if move["target"] != before[move["logical"]])
        conflicts, check_error = _restore_file_conflicts(cursor, [move["target"] for move in moves], db)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _refuse_file_conflicts(conflicts, address)
    info = header["server"]
    overwrite = bool(replace and state)
    warnings = _restore_warnings(state, bool(replace), address, db)
    for old_path, new_path in moved_aside:
        warnings.append(f"落点 {old_path} 是同名库现有的文件：新库会写到同目录的 {new_path}，旧文件随后随同名库一起删除。")
    if check_error and not in_place:
        warnings.append(
            f"没能检查目标目录里是否已有不属于任何数据库的文件（{check_error}）："
            "执行时语句不带 REPLACE，落到这种文件上 SQL Server 会拒绝还原（Msg 3142）而不是覆盖；届时换目录，或先手动清理。"
        )
    return {
        "path": str(path),
        "server": address,
        "server_name": info.get("server_name"),
        "server_product": info.get("product"),
        "server_version": info.get("version"),
        "database": db,
        "source_database": row.get("DatabaseName"),
        "backup_type": summary["backup_type"],
        "backup_start": summary["backup_start"],
        "position": row.get("Position"),
        "data_dir": data_dir,
        "log_dir": log_dir,
        "exists": state is not None,
        "existing_state": state,
        "target": identity,  # 出方案时同名库的身份：执行前核对它还是不是这一个
        # 只授权覆盖「出方案时就已经存在」的那个库：出方案之后才出现的同名库不算，执行时中止
        "replace": overwrite,
        "replace_requested": bool(replace),
        "files": moves,
        "files_check_error": check_error,
        # 覆盖方式。in-place：落点都是旧库自己登记的文件，一条带 REPLACE 的语句原地覆盖；
        # staged：落点换了，先把备份完整还原成临时库名的库、确认 ONLINE，再删除旧库并把新库改成目标名
        "replace_mode": "in-place" if in_place else ("staged" if overwrite else None),
        "backup": _backup_identity(header, kind, family_count),  # 执行前再读一遍备份头，核对还是同一个备份集
        "statement": f"RESTORE DATABASE [{db}]\nFROM DISK = {tsql_string_literal(path)}\nWITH\n"
        + _restore_with_clause(moves, row.get("Position"), in_place, True),
        "warnings": warnings,
    }


def _watch_restore(conn_str: str, spid: Any, stop: threading.Event, on_progress: Any, interval: float = 2.0) -> None:
    """另开一条连接轮询 sys.dm_exec_requests，把还原进度交给 on_progress(percent, eta_seconds)。

    pyodbc 在语句执行期间拿不到 STATS 进度消息，所以只能旁路查询。纯增强：任何异常都静默退出，
    不影响正在进行的还原。
    """
    conn = None
    try:
        import pyodbc

        conn = pyodbc.connect(conn_str, timeout=10, autocommit=True)
        conn.timeout = 30  # 每次轮询最多等 30 秒：服务端 / 网络卡住时线程才能从驱动调用里返回并退出
        last = -1
        while not stop.wait(interval):
            cursor = conn.cursor()
            cursor.execute(
                "SELECT percent_complete, estimated_completion_time FROM sys.dm_exec_requests "
                "WHERE session_id = ? AND command LIKE 'RESTORE%'",
                spid,
            )
            row = cursor.fetchone()
            if stop.is_set():  # 主流程已经结束：不再回调（窗口可能正在关闭）
                break
            if not row:
                continue
            percent = float(row[0] or 0)
            if int(percent) // 5 == last:  # 每 5% 汇报一次
                continue
            last = int(percent) // 5
            on_progress(percent, float(row[1]) / 1000.0 if row[1] is not None else None)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def execute_restore(
    plan: dict[str, Any],
    auth: str = "windows",
    user: str = "",
    password: str = "",
    timeout: int = 10,
    driver: str | None = None,
    replace: bool | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    """执行 plan_restore() 的方案：RESTORE DATABASE → 核对数据库已 ONLINE。

    动任何东西之前先确认两样都没变：备份还是方案里的那个备份集，要覆盖的同名库还是出方案时的那一个（变了就中止，要求重新出方案）。
    覆盖必须明确授权：同名库已存在而 replace 不为真时中止。授权覆盖时分两种情况：
    落点都是旧库自己登记的文件 → 一条带 REPLACE 的语句原地覆盖（备份读不了时服务器在改写数据文件之前就中止，旧库不受影响）；
    落点换了 → 先用临时库名把备份完整还原出来、确认 ONLINE，再 DROP 旧库并把新库改成目标名（备份确实还原成功之后旧库才会被删除）。
    """
    replace = plan["replace"] if replace is None else bool(replace)
    path = _require_file(plan["path"], "BAK 文件")
    db = plan["database"]
    conn, conn_str = _connect_sql(plan["server"], auth, user, password, timeout, driver, autocommit=True)
    started = time.monotonic()
    stop = threading.Event()
    monitor: threading.Thread | None = None
    try:
        cursor = conn.cursor()
        identity = _database_identity(cursor, db)
        state = identity["state"] if identity else None
        if state and not replace:
            message = f"实例 {plan['server']} 上已有数据库 {db}（{state}），未授权覆盖，已中止。"
            message += (
                "这是上次未完成的还原留下的库：确认可以覆盖请明确指定覆盖（CLI 为 --replace），"
                "或先在 SSMS 执行 RESTORE DATABASE … WITH RECOVERY 后删除。"
                if state == "RESTORING"
                else "确认可以覆盖请明确指定覆盖（CLI 为 --replace）：原库数据将被覆盖且无法恢复。"
            )
            raise ToolError("DB_EXISTS", message, exit_code=EXIT_CODES["INVALID_INPUT"], extra={"database": db, "existing_state": state})
        overwritten = bool(replace and state)
        if state:
            # 只授权覆盖「出方案时就已经存在、而且到现在还是那一个」的库：之后才出现、或被删除重建过的同名库是另一份数据，
            # 用户没有确认过要覆盖它
            _check_target_identity(plan.get("target"), identity, db, plan["server"])
        old_state = state
        moves = list(plan["files"])
        targets = [move["target"] for move in moves]
        notes: list[str] = []
        conflicts, check_error = _restore_file_conflicts(cursor, targets, db)
        _refuse_file_conflicts(conflicts, plan["server"])
        _check_backup_identity(plan.get("backup") or {}, _reread_backup(cursor, path, plan["server"]), path)
        use_replace = False  # 只有「落点全是旧库自己的文件」这一种情况才让语句带 REPLACE
        dropped = False
        staged = ""  # 非空：先把备份还原成这个临时库名，成功之后再删除旧库、把新库改成目标名
        old_files: list[str] = []
        if overwritten:
            # 落点全是旧库登记在 sys.master_files 里的文件：带 REPLACE 原地覆盖，不先 DROP。实测备份打不开（Msg 3201）、
            # 备份读不下去（Msg 3287）时服务器都在改写数据文件之前就中止，旧库仍是 ONLINE；先 DROP 再还原则会提前删掉旧库。
            use_replace = _covers(_database_file_keys(cursor, db), targets)
        if use_replace:
            # 旧库多出来的文件：备份里没有它们，REPLACE 不会清掉，新库也不再使用
            wanted = {_norm_server_path(target) for target in targets}
            spare = sorted(item["path"] for item in _database_files(cursor, db) if _norm_server_path(item["path"]) not in wanted)
            if spare:
                notes.append("旧库原有的这些文件不在备份里，还原后的库不再使用它们；确认不需要后可以手动删除：" + "、".join(spare))
        elif overwritten:
            # 落点里有旧库没登记的路径（换了目录，或文件布局不同）：REPLACE 会让服务器跳过「目标文件已存在」的检查，不能用。
            # 先把备份完整还原成一个临时名字的库，确认 ONLINE 之后再删除旧库、把新库改成目标名：
            # 备份读不下去、磁盘不够、目录不可写、建库被拒绝，这些都发生在旧库被删除之前。
            if not _can_create_database(cursor):
                raise ToolError(
                    "PERMISSION_DENIED",
                    f"还原的目标文件不是旧库现有的文件（换了目录，或文件布局不同），要先把备份还原成一个临时库、"
                    f"再删除旧库 {db} 并给新库改名；而当前登录没有创建数据库的权限。已中止，没有改动任何数据库。\n"
                    "请改用有 dbcreator / sysadmin 权限的账号，或不指定目录、按旧库原来的文件位置覆盖。",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={"database": db},
                )
            staged = _staging_name(cursor, db)
            old_files = sorted(item["path"] for item in _database_files(cursor, db))
            # 旧库自己的文件不能拿来写：方案里已经换过文件名，出方案之后旧库文件布局又变了的，这里再换一次
            moves = _move_aside(moves, db, _database_file_keys(cursor, db))
        target = staged or db
        statement = f"RESTORE DATABASE [{target}]\nFROM DISK = {tsql_string_literal(path)}\nWITH\n" + _restore_with_clause(
            moves, plan.get("position"), use_replace, True
        )
        if overwritten:
            # 确认框里展示的就是方案里的覆盖方式和落点：执行前发现实际情况变了（另一个会话改了旧库的文件布局、目标目录里多了文件），
            # 就按「方案已变」中止，不悄悄换成另一种覆盖方式、也不再挪一次落点
            actual_mode = "in-place" if use_replace else "staged"
            same_targets = [(m["logical"], m["target"]) for m in moves] == [(m["logical"], m["target"]) for m in plan["files"]]
            if plan.get("replace_mode") != actual_mode or not same_targets:
                how = {"in-place": "带 REPLACE 原地覆盖同名库现有的文件", "staged": "先还原成临时库、成功后再删除同名库并改名"}
                raise ToolError(
                    "PLAN_CHANGED",
                    f"执行前重新核对时发现实例 {plan['server']} 上的实际情况与确认的方案不一致，已中止，没有改动任何数据库。\n"
                    f"确认的方案：{how.get(plan.get('replace_mode'), '不覆盖')}；现在会是：{how[actual_mode]}"
                    + ("" if same_targets else "，而且文件落点需要调整") + "。\n"
                    "通常是另一个会话改动了旧库的文件布局或目标目录：请重新执行一次，按现在的情况重新出方案、重新确认。",
                    exit_code=EXIT_CODES["INVALID_INPUT"],
                    extra={"database": db, "planned_mode": plan.get("replace_mode"), "actual_mode": actual_mode, "same_targets": same_targets},
                )
        if check_error and not use_replace:
            # 磁盘检查没做成也不挡：语句不带 REPLACE，遇到不属于任何数据库的文件服务器自己会拒绝（Msg 3142），不会覆盖
            notes.append(
                f"没能核对目标目录里是否已有不属于任何数据库的文件（{check_error}）："
                "语句不带 REPLACE，落到这种文件上 SQL Server 会拒绝还原（Msg 3142）而不是覆盖，届时换目录或先手动清理。"
            )
        if overwritten:
            # 只读检查都做完了、马上就要动旧库：最后再核对一次同名库还是不是那一个（上面读备份头、查文件布局的这段时间里也可能被删除重建）
            _check_target_identity(plan.get("target"), _database_identity(cursor, db), db, plan["server"])
        if on_progress is not None:
            try:
                cursor.execute("SELECT @@SPID")
                spid = cursor.fetchone()[0]
                monitor = threading.Thread(target=_watch_restore, args=(conn_str, spid, stop, on_progress), daemon=True)
                monitor.start()
            except Exception:  # noqa: BLE001
                pass
        try:
            cursor.execute(statement)
            while cursor.nextset():  # RESTORE 是异步语句：execute() 在第一条进度消息就返回，把结果读到底语句才算做完
                pass
        except Exception as exc:  # noqa: BLE001
            info = explain_sql_error(exc)
            messages = _server_messages(cursor)
            if staged:
                raise ToolError(
                    "RESTORE_FAILED",
                    f"还原失败（Msg {info['native_code']}）：{info['hint'] or '请查看原始错误。'}\n"
                    + _staging_failed_note(cursor, db, staged) + f"原始错误：{exc}",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={**info, "database": db, "server_messages": messages, "dropped": False, "state_after_failure": _recheck_state(cursor, db)[1]},
                ) from exc
            known, now = _recheck_state(cursor, db)
            raise ToolError(
                "RESTORE_FAILED",
                f"还原失败（Msg {info['native_code']}）：{info['hint'] or '请查看原始错误。'}\n"
                + _sql_stage_note(db, known, now, dropped if overwritten else None) + f"原始错误：{exc}",
                exit_code=EXIT_CODES["SQL_ERROR"],
                extra={**info, "database": db, "server_messages": messages, "dropped": dropped, "state_after_failure": now},
            ) from exc
        finally:
            stop.set()
        messages = _server_messages(cursor)
        try:
            state = _database_state(cursor, target)
        except Exception as exc:  # noqa: BLE001
            # 语句已经返回，核对状态的查询却失败了：新库完不完整说不准，不能当成成功，也不能把原始异常直接抛给界面
            where = (
                f"旧库 {db} 没有被改动；请到 SSMS 检查临时库 {target}，确认 ONLINE 后删除旧库并把临时库改名为 {db}"
                f"（DROP DATABASE [{db}]; ALTER DATABASE [{target}] MODIFY NAME = [{db}];）。\n"
                if staged
                else f"请到 SSMS 检查数据库 {db} 的状态，确认 ONLINE 再使用。\n"
            )
            raise ToolError(
                "RESTORE_VERIFY_FAILED",
                f"RESTORE 语句已返回，但没能确认数据库 {target} 的状态，请到 SSMS 检查后再决定下一步。\n" + where + f"原始错误：{exc}",
                exit_code=EXIT_CODES["SQL_ERROR"],
                extra={"database": target, "staged": staged, "dropped": dropped, "stage": "verify", "state": None, "server_messages": messages},
            ) from exc
        if state != "ONLINE":
            note = (
                f"旧库 {db} 没有被改动；临时库 {target} 请到 SSMS 检查，确认不要了就删除。\n"
                if staged
                else _sql_stage_note(db, True, state, dropped if overwritten else None)
            )
            raise ToolError(
                "RESTORE_INCOMPLETE",
                f"RESTORE 语句已返回，但数据库 {target} 的状态是「{state or '不存在'}」而不是 ONLINE，请到 SSMS 检查该库。\n" + note,
                exit_code=EXIT_CODES["SQL_ERROR"],
                extra={"database": target, "state": state, "server_messages": messages, "dropped": dropped},
            )
        if staged:
            # 新库已经完整还原并确认 ONLINE：到这里才（再核对一次同名库之后）删除旧库，再把新库改成目标名
            _swap_staged_database(cursor, db, staged, plan.get("target"), plan["server"])
            dropped = True
            if old_state != "ONLINE":
                notes.append(f"旧库之前处于 {old_state}，它的数据文件可能没有随删除而去，确认后可以手动删除：" + "、".join(old_files))
            try:
                state = _database_state(cursor, db)
            except Exception as exc:  # noqa: BLE001
                # 旧库已经删除、改名也已被服务器接受：把已经发生的事说清楚，不让原始驱动异常盖过它
                raise ToolError(
                    "RESTORE_VERIFY_FAILED",
                    f"旧库 {db} 已删除，新库已从临时库 {staged} 改名为 {db}；但没能确认 {db} 当前的状态，使用前请到 SSMS 检查（应为 ONLINE）。\n"
                    f"原始错误：{exc}",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={"database": db, "staged": staged, "dropped": True, "stage": "after_swap", "state": None},
                ) from exc
            if state != "ONLINE":
                raise ToolError(
                    "RESTORE_VERIFY_FAILED",
                    f"旧库 {db} 已删除，新库已从临时库 {staged} 改名为 {db}；但 {db} 当前的状态是「{state or '不存在'}」而不是 ONLINE，"
                    "还原的数据都在这个库里，请到 SSMS 检查后再使用。",
                    exit_code=EXIT_CODES["SQL_ERROR"],
                    extra={"database": db, "staged": staged, "dropped": True, "stage": "after_swap", "state": state},
                )
        try:  # 清理功能删除之前要核对「还是当时还原的那一个库」：把库的身份记进还原记录
            identity = _database_identity(cursor, db)
        except Exception:  # noqa: BLE001
            identity = None  # 记不上身份的库，清理功能不会删（界面会如实说明）；不影响已经完成的还原
        try:
            files = _database_files(cursor, db)
        except Exception:  # noqa: BLE001
            # 只是给结果附上文件清单：查不到不影响已经完成的还原。字段要和 _database_files 一致（界面按 type / path / size_mb 取值）
            kinds = {"D": "ROWS", "L": "LOG", "S": "FILESTREAM", "F": "FULLTEXT"}
            files = [
                {"type": kinds.get(move["type"], move["type"]), "path": move["target"], "size_mb": move["size_mb"]}
                for move in plan["files"]
            ]
    finally:
        stop.set()
        if monitor is not None:
            monitor.join(timeout=5)
            if monitor.is_alive():  # 轮询查询正被服务端 / 网络卡住：等它超时返回（上面设了 30 秒）再收尾，不留挂着的线程和连接
                monitor.join(timeout=35)
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return {
        **plan,
        "ok": True,
        "action": "restore",
        "executed": True,
        "replace": bool(replace),
        "replaced": overwritten,
        "dropped": dropped,
        "replace_mode": "in-place" if use_replace else ("staged" if dropped else None),
        # 记进「已还原数据库」记录（exe 同目录的小本子），设置菜单里的清理功能只认它
        "recorded": record_restored("sqlserver", plan["server"], db, plan["path"], user=user, auth=auth, replaced=overwritten, extra={"identity": identity}),
        "statement": statement,
        "state": state,
        "files": files,
        "duration_sec": round(time.monotonic() - started, 1),
        "server_messages": messages,
        "warnings": notes + ([] if overwritten else plan.get("warnings", [])),
    }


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


def restore_tar(value: str, output_dir: str = "") -> dict[str, Any]:
    """解包 .tar / .tar.gz / .tgz；不给输出目录时解到压缩包所在的目录。"""
    source = _require_file(value, "TAR 文件")
    output = Path(output_dir).expanduser().resolve() if output_dir else source.parent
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


# ─── PostgreSQL 归档（pg_dump 自定义格式 .dump）直接还原 ───────────────────────
# .dump 由 pg_dump -Fc 生成，靠本机 PostgreSQL 自带的 psql / pg_restore 还原。
# 密码只通过子进程环境变量 PGPASSWORD 传递：不进命令行、不进日志、不进返回值。

PG_ARCHIVE_MAGIC = b"PGDMP"
PG_PROGRAM_FILES = r"C:\Program Files\PostgreSQL"
PG_TOOL_NAMES = ("psql", "pg_restore")
DEFAULT_PG_CONFIG = {"host": "localhost", "port": 5432, "user": "postgres"}
PG_HEARTBEAT_SEC = 15.0
PG_POLL_SEC = 5.0
_PG_EXE = ".exe" if os.name == "nt" else ""


def pg_config_path() -> Path:
    """PostgreSQL 连接配置（不含密码）与 SQL Server 配置放在同一目录。"""
    return sql_config_path().with_name("DataGetTool-postgresql.json")


def load_pg_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_PG_CONFIG)
    try:
        saved = json.loads(pg_config_path().read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            cfg.update({k: v for k, v in saved.items() if k in DEFAULT_PG_CONFIG})
    except (OSError, ValueError):
        pass
    cfg.pop("password", None)
    try:
        cfg["port"] = int(cfg["port"])
    except (TypeError, ValueError):
        cfg["port"] = DEFAULT_PG_CONFIG["port"]
    return cfg


def save_pg_config(cfg: dict[str, Any]) -> None:
    data = {k: cfg.get(k, "") for k in DEFAULT_PG_CONFIG}
    pg_config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def is_pg_archive(value: str) -> bool:
    """只看文件头：pg_dump 自定义格式的归档以 PGDMP 开头。"""
    try:
        with open(value, "rb") as handle:
            return handle.read(5) == PG_ARCHIVE_MAGIC
    except OSError:
        return False


def find_pg_bin(explicit: str = "", prefer: int = 0, roots: list[str] | None = None) -> str:
    """定位含 psql / pg_restore 的 bin 目录：显式指定 > 与目标服务器同大版本 > 版本最高的。"""
    exe = _PG_EXE

    def usable(folder: str) -> bool:
        return all((Path(folder) / f"{name}{exe}").is_file() for name in PG_TOOL_NAMES)

    if explicit:
        if usable(explicit):
            return explicit
        raise ToolError("PG_TOOLS_MISSING", f"{explicit} 下没有找到 {' / '.join(PG_TOOL_NAMES)}。")
    ranked: list[tuple[int, int, str]] = []  # (与目标同大版本, 工具大版本, 目录)
    on_path = shutil.which("pg_restore")
    if on_path and usable(str(Path(on_path).parent)):
        ranked.append((0, -1, str(Path(on_path).parent)))
    for root in roots if roots is not None else [PG_PROGRAM_FILES]:
        for folder in sorted(Path(root).glob("*/bin"), reverse=True):
            match = re.match(r"\D*(\d+)", folder.parent.name)
            major = int(match.group(1)) if match else 0
            if usable(str(folder)):
                ranked.append((1 if prefer and major == prefer else 0, major, str(folder)))
    if not ranked:
        raise ToolError(
            "PG_TOOLS_MISSING",
            "找不到 PostgreSQL 客户端工具 psql / pg_restore。请安装 PostgreSQL（或仅客户端工具），"
            f"或用 --pg-bin 指定其 bin 目录（默认在 {PG_PROGRAM_FILES}\\<版本>\\bin）。",
        )
    return max(ranked)[2]


def _pg_env(password: str = "") -> dict[str, str]:
    """子进程环境：固定 UTF-8 客户端编码和客户端英文消息；密码走 PGPASSWORD。"""
    env = dict(os.environ)
    env["PGCLIENTENCODING"] = "UTF8"
    env["LC_ALL"] = "C"  # 客户端自身的消息固定为英文；服务器在连接（认证）阶段返回的消息仍可能是中文
    env["LC_MESSAGES"] = "C"
    # 覆盖而不是沿用外层的 PGOPTIONS：固定会话参数，防止外部把 standard_conforming_strings 设成 off
    # （那样字面量里的反斜杠会吃掉引号，拼进 SQL 的库名就能越出字符串边界）
    # 只固定 standard_conforming_strings（任何账号都能设）。lc_messages 只有超级用户能改：放进 PGOPTIONS 会让
    # 仅有 CREATEDB 权限的账号连都连不上，所以不设；服务器端消息是中文还是英文都由 _pg_failure 识别。
    env["PGOPTIONS"] = "-c standard_conforming_strings=on"
    env.setdefault("PGCONNECT_TIMEOUT", "15")  # 连不上时 libpq 默认无限等，不如早点报连接失败
    if password:
        env["PGPASSWORD"] = password
    return env


def _pg_failure(err: str, host: str, port: int | str, user: str, code: int = 0) -> ToolError:
    """把 psql / pg_restore 的报错翻译成中文可操作提示。

    客户端自身的消息已固定为英文，但认证阶段的报错由服务器按它自己的语言给出（中文 Windows 上是中文），
    所以中英文关键字都认；都没命中时按 psql 退出码归类（2 = 连不上，3 = SQL 出错）。
    """
    text = " ".join(err.split()) or "（没有错误输出）"
    low = text.lower()
    target = f"{host}:{port}"
    if "no password supplied" in text or "没有提供口令" in text:
        return ToolError(
            "PG_PASSWORD_REQUIRED",
            f"连接 {target} 需要密码，但没有提供：命令行用 --password-env（或环境变量 PGPASSWORD），图形界面会弹窗询问。",
        )
    if "pg_hba.conf" in text:  # 服务器明确拒绝：不是密码问题
        return ToolError("PG_CONNECT_DENIED", f"{target} 的 pg_hba.conf 不允许用户 {user} 从本机连接：\n{text}")
    if any(key in text for key in ("password authentication failed", "authentication failed", "认证失败", "验证失败")):
        return ToolError("PG_AUTH_FAILED", f"用户 {user} 连接 {target} 失败：密码错误，或该用户不存在。\n{text}")
    if code == 2 or any(
        key in low for key in ("could not connect", "connection refused", "connection timed out", "timeout expired", "无法连接", "拒绝连接")
    ):
        return ToolError("PG_CONNECT_FAILED", f"无法连接 {target}：请确认 PostgreSQL 服务已启动、端口正确。\n{text}")
    if any(key in text for key in ("permission denied", "权限被拒绝", "权限不够")):
        return ToolError("PG_PERMISSION_DENIED", f"用户 {user} 权限不足（建库需要 CREATEDB 权限）：\n{text}")
    if ("does not exist" in text and "database" in text) or ("数据库" in text and "不存在" in text):
        return ToolError("PG_DB_NOT_FOUND", f"数据库不存在：{text}")
    return ToolError("PG_QUERY_FAILED", f"PostgreSQL 命令执行失败：{text}", extra={"detail": text})


def _pg_decode(raw: bytes) -> str:
    """客户端工具的输出编码随系统区域变化（中文 Windows 上 psql 的本地化消息是 GBK）：先按 UTF-8 严格解码，不行再按 GBK。"""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _run_tool(argv: list[str], env: dict[str, str] | None = None, timeout: float = 120) -> tuple[int, str, str]:
    """跑一个客户端工具并收集输出；stdin 接空，缺密码时直接失败而不是挂起等输入。"""
    name = Path(str(argv[0])).name
    try:
        proc = subprocess.run(
            [str(item) for item in argv],
            input=b"",
            capture_output=True,
            env=env,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError("PG_TOOL_TIMEOUT", f"{name} 超时（{timeout:.0f} 秒）。") from exc
    except OSError as exc:
        raise ToolError("PG_TOOLS_MISSING", f"无法启动 {name}：{exc}") from exc
    return proc.returncode, _pg_decode(proc.stdout or b""), _pg_decode(proc.stderr or b"")


def _psql_argv(bin_dir: str, host: str, port: int | str, user: str, database: str, sql: str) -> list[str]:
    """-w：绝不交互要密码；-tA：无表头、无对齐，便于取值；ON_ERROR_STOP：出错即非 0 退出。"""
    return [
        str(Path(bin_dir) / f"psql{_PG_EXE}"),
        "--no-psqlrc",
        "-w",
        "-X",
        "-h",
        str(host),
        "-p",
        str(port),
        "-U",
        str(user),
        "-d",
        str(database),
        "-v",
        "ON_ERROR_STOP=1",
        "-tA",
        "-c",
        sql,
    ]


def _psql_scalar(
    bin_dir: str, host: str, port: int | str, user: str, password: str, database: str, sql: str, timeout: float = 30
) -> str:
    """执行一条只返回值的 SQL；失败翻译成 ToolError。"""
    argv = _psql_argv(bin_dir, host, port, user, database, sql)
    code, out, err = _run_tool(argv, env=_pg_env(password), timeout=timeout)
    if code != 0:
        raise _pg_failure(err or out, host, port, user, code)
    return out.strip()


def describe_pg_archive(value: str, bin_dir: str = "") -> dict[str, Any]:
    """离线读 pg_dump 归档的头部（pg_restore -l）：只读文件，不连数据库。"""
    path = _require_file(value)
    if not is_pg_archive(str(path)):
        raise ToolError(
            "INVALID_INPUT",
            f"不是 PostgreSQL pg_dump 自定义格式归档（文件头应为 PGDMP）：{path.name}\n"
            "纯文本 / tar 格式的 SQL 转储请直接用 psql / pg_restore 手工还原。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    bin_dir = bin_dir or find_pg_bin()
    code, out, err = _run_tool(
        [str(Path(bin_dir) / f"pg_restore{_PG_EXE}"), "-l", str(path)], env=_pg_env(), timeout=900
    )
    if code != 0:
        raise ToolError("PG_ARCHIVE_UNREADABLE", f"pg_restore 读不了这个归档：{' '.join((err or out).split())[:300]}")
    info: dict[str, Any] = {
        "ok": True,
        "action": "pg_describe",
        "path": str(path),
        "size_mb": round(path.stat().st_size / 1048576, 1),
        "pg_bin": bin_dir,
        "format": "",
        "dump_version": "",
        "compression": "",
        "created_at": "",
        "source_db": "",
        "source_version": "",
        "pg_dump_version": "",
        "toc_entries": None,
    }
    keys = (
        ("archive created at", "created_at"),
        ("dbname:", "source_db"),
        ("toc entries:", "toc_entries"),
        ("compression:", "compression"),
        ("dump version:", "dump_version"),
        ("format:", "format"),
        ("dumped from database version:", "source_version"),
        ("dumped by pg_dump version:", "pg_dump_version"),
    )
    for line in out.splitlines():
        if not line.startswith(";"):
            break
        text = line.lstrip(";").lstrip()  # 只去行首的分号和空白：库名末尾的空格有意义，不能整体 strip()
        for key, name in keys:
            if text.lower().startswith(key):
                val = text[len(key):]
                val = val[1:] if val.startswith(" ") else val  # 只去掉分隔用的一个空格：库名首尾的空格是有意义的
                info[name] = int(val) if name == "toc_entries" and val.isdigit() else val
                break
    return info


def pg_quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def pg_quote_literal(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def pg_database_name(value: str) -> str:
    """目标库名：原样使用，只校验，不改写。

    PG 标识符最长 63 字节，超长会被静默截断成另一个库；去掉首尾空格同样会把 " foo " 变成另一个库 foo。
    含 = 或看起来像 URI 的名字会被 psql / pg_restore 当成连接串解析（可能连到别的库），这里一律拒绝。
    """
    name = str(value or "")
    if not name.strip():
        reason = "为空"
    elif name != name.strip():
        reason = "首尾带空白"
    elif "\x00" in name:
        reason = "含有 NUL 字符"
    elif len(name.encode("utf-8")) > 63:
        reason = "UTF-8 下超过 63 字节（PostgreSQL 会静默截断成另一个库）"
    elif "=" in name or name.lower().startswith(("postgresql://", "postgres://")):
        reason = "含 = 或看起来像连接串（客户端工具会把它当成连接参数解析，可能连到别的库）"
    else:
        return name
    raise ToolError(
        "INVALID_INPUT",
        f"数据库名不合法（{reason}）：{name!r}。请指定另一个库名（CLI 为 --db-name），工具不会自动改名。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
    )


def _major_version(text: Any) -> int:
    match = re.search(r"(\d+)", str(text or ""))
    return int(match.group(1)) if match else 0


def _cmdline(argv: list[str]) -> str:
    return " ".join(f'"{item}"' if re.search(r"\s", str(item)) else str(item) for item in argv)


def _pg_database_state(
    bin_dir: str, host: str, port: int, user: str, password: str, database: str
) -> dict[str, Any] | None:
    """只读：目标库是否存在，以及属主 / 大小 / 当前连接数。oid 也带出来：同名库被删除重建之后 oid 会变，凭它认出「还是不是出方案时的那一个库」。"""
    row = _psql_scalar(
        bin_dir,
        host,
        port,
        user,
        password,
        "postgres",
        "SELECT d.oid, pg_catalog.pg_get_userbyid(d.datdba),"
        " pg_catalog.pg_size_pretty(pg_catalog.pg_database_size(d.datname)),"
        " (SELECT count(*) FROM pg_catalog.pg_stat_activity a WHERE a.datname = d.datname)"
        f" FROM pg_catalog.pg_database d WHERE d.datname = {pg_quote_literal(database)};",
    )
    if not row:
        return None
    oid, owner, size, active = (row.split("|") + ["", "", "", "0"])[:4]
    return {
        "oid": int(oid.strip()) if oid.strip().isdigit() else None,
        "database": database,
        "owner": owner.strip(),
        "size": size.strip(),
        "active_connections": int(active.strip()) if active.strip().isdigit() else 0,
    }


def plan_pg_restore(
    value: str,
    host: str = "",
    port: int | str = 0,
    user: str = "",
    password: str = "",
    db_name: str = "",
    replace: bool = False,
    pg_bin: str = "",
    jobs: int = 1,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """连库只做只读查询（服务器版本、同名库是否存在），返回方案；不建库、不删库。"""
    cfg = {**DEFAULT_PG_CONFIG, **(load_pg_config() if config is None else config)}
    host = str(host or cfg.get("host") or DEFAULT_PG_CONFIG["host"]).strip()
    try:
        port = int(port or cfg.get("port") or DEFAULT_PG_CONFIG["port"])
    except (TypeError, ValueError) as exc:
        raise ToolError("INVALID_INPUT", f"PostgreSQL 端口不是数字：{port!r}") from exc
    user = str(user or cfg.get("user") or DEFAULT_PG_CONFIG["user"]).strip()
    try:
        jobs = max(1, int(jobs or 1))
    except (TypeError, ValueError) as exc:
        raise ToolError("INVALID_INPUT", f"并行数不是整数：{jobs!r}") from exc

    archive = describe_pg_archive(value, pg_bin)
    path = archive["path"]
    database = pg_database_name(db_name or archive["source_db"] or Path(path).stem)

    version_row = _psql_scalar(
        find_pg_bin(pg_bin),
        host,
        port,
        user,
        password,
        "postgres",
        "SELECT current_setting('server_version'), current_setting('server_version_num')::int / 10000;",
    )
    version, _, major_text = version_row.partition("|")
    server_major = int(major_text) if major_text.strip().isdigit() else _major_version(version)
    # 目标是哪个大版本的服务器，就优先用同大版本的客户端工具（新工具连旧服务器一般也行，同版本最稳）
    bin_dir = find_pg_bin(pg_bin, prefer=server_major)
    state = _pg_database_state(bin_dir, host, port, user, password, database)
    source_major = _major_version(archive["source_version"])

    warnings: list[str] = []
    if state and not replace:
        warnings.append(
            f"目标库 {database} 已存在（{state['owner']}，{state['size']}）：未授权覆盖，执行时会中止；"
            "确需覆盖请加 --replace（原数据无法恢复）。"
        )
    elif state:
        warnings.append(
            f"目标库 {database} 已存在（{state['owner']}，{state['size']}）：执行时会先把备份完整还原成一个临时库"
            "（还原期间请勿让其它会话删除或重建同名库：工具会核对，但核对与删除之间不是原子操作），"
            "确认成功后再删除它并把新库改成目标名（原数据无法恢复）。"
        )
        if state["active_connections"]:
            warnings.append(f"目标库当前有 {state['active_connections']} 个连接，执行时会被强制断开。")
    if source_major and server_major and source_major > server_major:
        warnings.append(f"目标 PostgreSQL {version} 比备份来源 {archive['source_version']} 旧，部分对象可能无法还原。")
    elif source_major and source_major != server_major:
        warnings.append(f"跨版本还原：来源 PostgreSQL {archive['source_version']} → 目标 {version}，个别对象若报错见日志。")
    warnings.append("归档里的属主和权限不迁移（--no-owner --no-privileges）：所有对象归执行还原的用户所有。")

    argv = [
        str(Path(bin_dir) / f"pg_restore{_PG_EXE}"),
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        "-d",
        database,
        "--no-owner",
        "--no-privileges",
        "--verbose",
    ]
    if jobs > 1:
        argv += ["-j", str(jobs)]
    argv.append(path)
    stat = Path(path).stat()
    return {
        "ok": True,
        "action": "pg_restore_plan",
        "executed": False,
        "path": path,
        "database": database,
        "host": host,
        "port": port,
        "user": user,
        "server_version": version.strip(),
        "server_major": server_major,
        "exists": state is not None,
        "existing": state,  # 出方案时同名库的身份（含 oid）：执行前核对它还是不是这一个
        "replace": bool(replace and state),
        "jobs": jobs,
        "pg_bin": bin_dir,
        "archive": archive,
        # 执行前再读一遍归档头核对：同一路径上的文件被换成另一份归档时，命令照样跑得起来，但导进去的不是用户确认过的那份数据
        "backup": {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "source_db": archive["source_db"],
            "created_at": archive["created_at"],
            "toc_entries": archive["toc_entries"],
            "dump_version": archive["dump_version"],
        },
        "warnings": warnings,
        "command": argv,
        "statement": _cmdline(argv),
    }


def _popen_restore(argv: list[str], env: dict[str, str]):
    """启动 pg_restore：stdout / stderr 合并成一行行文本，供调用方边跑边记日志。"""
    return subprocess.Popen(
        [str(item) for item in argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1 << 16,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _pg_restore_log_path(path: str) -> Path:
    """日志默认写到归档旁边；那里写不进去时退回系统临时目录。"""
    target = Path(path).with_name(Path(path).name + ".restore.log")
    try:
        with open(target, "a", encoding="utf-8"):
            pass
    except OSError:
        return Path(tempfile.gettempdir()) / target.name
    return target


def _check_pg_plan_targets(argv: list[str], database: str) -> None:
    """方案里的 pg_restore 命令必须连向要建 / 要删的那个库：方案被改过或传错了就拒绝执行。"""
    targets = [argv[index + 1] for index, item in enumerate(argv[:-1]) if item in ("-d", "--dbname")]
    targets += [item.split("=", 1)[1] for item in argv if item.startswith("--dbname=")]
    if targets != [database]:
        raise ToolError(
            "INVALID_INPUT", "方案里的 pg_restore 命令与目标数据库不一致，已中止：请重新出方案。", exit_code=EXIT_CODES["INVALID_INPUT"]
        )


def _pg_database_present(bin_dir: str, host: str, port: Any, user: str, password: str, database: str) -> bool | None:
    """失败后重新查一次同名库还在不在；查不到返回 None —— 没收到响应不等于没执行。"""
    try:
        return _pg_database_state(bin_dir, host, port, user, password, database) is not None
    except ToolError:
        return None


def _pg_check_backup(plan: dict[str, Any]) -> None:
    """执行前核对：路径上还是不是方案里的那份归档（大小 + 归档头里的创建时间 / 来源库 / TOC 条目数 / 格式版本）。

    修改时间不参与比较：同步、复制工具 touch 一下文件，内容并没有变，不该因此要求重新出方案。
    """
    expected = plan.get("backup")
    if not expected:
        return
    path = plan["path"]
    keys = ("size", "source_db", "created_at", "toc_entries", "dump_version")
    archive = describe_pg_archive(path, plan["pg_bin"])
    now = {
        "size": Path(path).stat().st_size,
        "source_db": archive["source_db"],
        "created_at": archive["created_at"],
        "toc_entries": archive["toc_entries"],
        "dump_version": archive["dump_version"],
    }
    changed = [key for key in keys if expected.get(key) != now.get(key)]
    if changed:
        raise ToolError(
            "BACKUP_CHANGED",
            f"备份文件 {path} 在出方案之后换了内容（大小 / 归档头对不上），已中止，没有改动任何数据库。\n"
            "路径没变，但里面已经不是方案里的那个归档：请重新执行一次，按现在的文件重新出方案、重新确认。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
            extra={"planned": expected, "current": now},
        )


def _pg_staging_name(conn: tuple, database: str) -> str:
    """临时库名：带目标库名和随机后缀，保证服务器上没有同名的库；总长不超过 63 字节（PostgreSQL 标识符上限）。"""
    for _ in range(50):
        suffix = f"__restoring_{os.urandom(3).hex()}"
        stem = database.encode("utf-8")[: 63 - len(suffix)].decode("utf-8", "ignore")  # 按字节截，不把一个汉字切成两半
        name = f"{stem}{suffix}"
        if _pg_database_state(*conn, name) is None:
            return name
    raise ToolError("INTERNAL", "找不到可用的临时数据库名，已中止，没有改动任何数据库。")


def _pg_launch_note(database: str, target: str, staged: str) -> str:
    """启动 pg_restore 之前的失败：空库已经建了，还原还没开始，什么都没导入。"""
    if staged:
        return (
            f"原来的同名库 {database} 没有被改动；临时库 {target} 已经建好但还是空的，还原没有开始，确认后可以删除。"
            "解决下面的问题后重试即可。\n"
        )
    return f"空数据库 {database} 已经建好，但还原还没有开始（库里没有数据）：解决下面的问题后重试即可。\n"


def _pg_drop_staged(conn: tuple, staged: str, server_major: int) -> None:
    """收掉半成品临时库；收不掉也不影响结论（旧库没动），所以不抛。"""
    suffix = " WITH (FORCE)" if server_major >= 13 else ""
    try:
        _psql_scalar(*conn, "postgres", f"DROP DATABASE {pg_quote_ident(staged)}{suffix};")
    except ToolError:
        pass


def _pg_drop_line(database: str, server_major: int) -> str:
    """删除旧库的语句：PG 13 起可以 WITH (FORCE) 踢掉连接；更早的版本要先断开连接。"""
    quoted = pg_quote_ident(database)
    return f"DROP DATABASE {quoted} WITH (FORCE);" if server_major >= 13 else f"DROP DATABASE {quoted};"


def _pg_swap_staged(conn: tuple, database: str, staged: str, server_major: int, planned: dict[str, Any] | None = None) -> None:
    """新库已经完整还原成 staged 并核对过：到这里才删除旧库，再把新库改成目标名（改名只动系统表，不重写数据）。

    临时库可能还原了几十分钟：删除之前再核对一次同名库还是不是出方案时的那一个 —— 期间被删除重建过的是另一份数据，不能动。
    """
    drop_line = _pg_drop_line(database, server_major)
    finish = (
        "通常是还有程序连着旧库：关闭那些连接后在 psql 里执行下面两行即可完成，不必重新还原：\n"
        f"{drop_line}\n"
        f"ALTER DATABASE {pg_quote_ident(staged)} RENAME TO {pg_quote_ident(database)};\n"
    )
    try:
        current = _pg_database_state(*conn, database)
    except ToolError as exc:
        raise ToolError(
            exc.code,
            f"备份已完整还原并通过核对（临时库 {staged}），但删除旧库 {database} 之前没能确认同名库现在是不是方案里的那一个"
            f"（{exc.message.splitlines()[0][:200] if exc.message else exc.code}）：旧库和新库都没有被改动，没有数据丢失。\n"
            "重新连接后确认这个库可以覆盖，再执行下面两行完成，不必重新还原：\n" + finish + exc.message,
            exit_code=exc.exit_code,
            extra={**(exc.extra or {}), "database": database, "staged": staged, "dropped": False, "stage": "check", "present": None},
        ) from exc
    if current and not (planned and planned.get("oid") is not None and planned["oid"] == current.get("oid")):
        raise ToolError(
            "TARGET_CHANGED",
            f"备份已完整还原并通过核对（临时库 {staged}），但服务器上名为 {database} 的数据库在还原期间被删除重建过："
            "它不是方案里确认要覆盖的那个库，没有动它；新还原的数据完整地保存在临时库 "
            f"{staged} 里，没有丢失。\n"
            "确认要覆盖现在这个库，可在 psql 里执行下面两行完成；否则保留现状、把临时库改成别的名字即可：\n" + finish,
            exit_code=EXIT_CODES["INVALID_INPUT"],
            extra={"database": database, "staged": staged, "planned": planned, "current": current, "dropped": False, "stage": "check", "present": True},
        )
    if current:
        try:
            if server_major >= 13:
                _psql_scalar(*conn, "postgres", drop_line)
            else:
                _psql_scalar(
                    *conn,
                    "postgres",
                    "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity"
                    f" WHERE datname = {pg_quote_literal(database)} AND pid <> pg_catalog.pg_backend_pid();",
                )
                _psql_scalar(*conn, "postgres", drop_line)
        except ToolError as exc:
            present = _pg_database_present(*conn, database)
            if present:  # 旧库确实还在：新数据在临时库里，旧数据在旧库里，两份都在
                raise ToolError(
                    exc.code,
                    f"备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {database} 失败：旧库原样保留，没有数据丢失。\n"
                    + finish + exc.message,
                    exit_code=exc.exit_code,
                    extra={**(exc.extra or {}), "database": database, "staged": staged, "dropped": False, "stage": "drop", "present": True},
                ) from exc
            if present is None:  # 连接断了：不知道旧库还在不在，把两种情况的做法都告诉用户
                raise ToolError(
                    exc.code,
                    f"备份已完整还原并通过核对（临时库 {staged}），但删除同名库 {database} 的命令失败，而且连接已不可用，"
                    f"无法确认旧库还在不在：新数据在 {staged} 里，没有丢失。\n"
                    "请重新连接后确认：旧库还在就执行下面两行，已经不在就只执行第二行：\n" + finish + exc.message,
                    exit_code=exc.exit_code,
                    extra={**(exc.extra or {}), "database": database, "staged": staged, "dropped": None, "stage": "drop", "present": None},
                ) from exc
        # 旧库确实已经不在了（服务器执行了删除、客户端却没收到结果）：按实际情况把改名做完
    try:
        _psql_scalar(*conn, "postgres", f"ALTER DATABASE {pg_quote_ident(staged)} RENAME TO {pg_quote_ident(database)};")
    except ToolError as exc:
        raise ToolError(
            exc.code,
            f"备份已完整还原并通过核对，旧库 {database} 已删除，但把临时库改名为 {database} 失败：还原结果没有丢，目前完整的库是 {staged}。\n"
            f"在 psql 里执行 ALTER DATABASE {pg_quote_ident(staged)} RENAME TO {pg_quote_ident(database)}; 即可。\n" + exc.message,
            exit_code=exc.exit_code,
            extra={**(exc.extra or {}), "database": database, "staged": staged, "dropped": True, "stage": "rename"},
        ) from exc


def _pg_stage_note(stage: str, database: str, dropped: bool, present: bool | None) -> str:
    """建库 / 删库阶段失败时，先说清楚服务器现在是什么状态。

    present 是失败后重新查到的结果（True / False = 同名库在 / 不在，None = 查不到），查不到时不能断言服务器上发生了什么。
    """
    if stage == "launch":
        gone = "原来的同名库已被删除，原数据已不在；" if dropped else ""
        return f"{gone}空数据库 {database} 已经建好，但还原还没有开始（库里没有数据）：解决下面的问题后重试即可。\n"
    if stage == "disconnect":
        return f"断开数据库 {database} 的现有连接失败，删除同名库的命令还没有发出，原库未受影响。\n"
    what = "删除同名库" if stage == "drop" else "创建数据库"
    gone = "" if stage == "drop" or not dropped else "；原来的同名库已被删除，原数据已不在，请立即重试（或换库名重新出方案）"
    if present is None:
        may = "可能已被删除" if stage == "drop" else "可能已建了一个空库"
        return (
            f"{what} {database} 的命令失败，且连接已不可用，无法确认服务器上的实际结果（{database} {may}）{gone}："
            "请重新连接后确认这个库是否还在，再决定是否重试。\n"
        )
    if stage == "drop":
        if present:
            return f"删除同名库 {database} 失败，原库仍在，数据未受影响。\n"
        return f"删除同名库 {database} 的命令报错，但数据库 {database} 已经不在了：原数据已丢失，请立即重试（或换库名重新出方案）。\n"
    if present:
        return f"创建数据库 {database} 的命令报错，但服务器上已经有名为 {database} 的库：请先确认它是不是刚建的空库再重试。{gone}\n"
    return f"创建数据库 {database} 失败；目标库尚未创建，服务器上没有新增的库。{gone}\n"


def execute_pg_restore(
    plan: dict[str, Any],
    password: str = "",
    replace: bool | None = None,
    on_progress=None,
    on_tick=None,
    heartbeat: float = PG_HEARTBEAT_SEC,
) -> dict[str, Any]:
    """按方案执行：CREATE DATABASE → pg_restore → 核对表数量和大小；授权覆盖同名库时，全部成功之后才删除旧库并把新库改成目标名。

    on_progress(processed, total)：每处理 200 个 TOC 对象调一次；on_tick(elapsed, processed, total)：长时间没有输出时的心跳。
    """
    database = plan["database"]
    argv = [str(item) for item in plan["command"]]
    _check_pg_plan_targets(argv, database)  # 先核对方案本身，再去碰服务器
    conn = (plan["pg_bin"], plan["host"], plan["port"], plan["user"], password)
    allow_replace = bool(plan.get("replace")) if replace is None else bool(replace)
    server_major = int(plan.get("server_major") or 0)
    # 执行前再查一次：方案可能已过期（出方案之后别人建了同名库，或者把同名库删除重建了）
    state = _pg_database_state(*conn, database)
    if state and not allow_replace:
        raise ToolError(
            "DB_EXISTS",
            f"数据库 {database} 已存在（{state['owner']}，{state['size']}），未授权覆盖，已中止。",
            extra=dict(state),
        )
    planned = plan.get("existing")
    if state and not (planned and planned.get("oid") is not None and planned["oid"] == state.get("oid")):
        # 只授权覆盖「出方案时就已经存在、而且到现在还是那一个」的库：之后才出现、或被删除重建过的同名库是另一份数据
        what = "是在出方案之后才出现的" if not planned else "在出方案之后被删除重建过"
        raise ToolError(
            "TARGET_CHANGED",
            f"服务器上名为 {database} 的数据库{what}：它不是方案里确认要覆盖的那个库，已中止，没有改动任何数据库。\n"
            "确认要覆盖现在这个库，请重新执行一次（重新出方案、重新确认）。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
            extra={"database": database, "planned": planned, "current": state},
        )
    _pg_check_backup(plan)
    started = time.monotonic()
    dropped = False
    staged = ""
    stage = "name"  # 失败时告诉用户停在哪一步：取临时库名 → 建库 → 导入 → 删除旧库 → 改名
    try:
        # 授权覆盖时先把备份完整还原成一个临时名字的库：pg_restore 中途失败、磁盘写满这些情况发生时旧库还在，成功了才删除旧库、改名
        staged = _pg_staging_name(conn, database) if state else ""
        target = staged or database
        stage = "create"
        _psql_scalar(*conn, "postgres", f"CREATE DATABASE {pg_quote_ident(target)} TEMPLATE template0;")
    except ToolError as exc:
        # 没收到响应不等于没执行：能连上就重新查一次，查不到就明说「不知道」
        if stage == "name":
            present, note = None, "还没来得及建任何库。\n"
        else:
            present = _pg_database_present(*conn, target)
            note = _pg_stage_note(stage, target, dropped, present)
        raise ToolError(
            exc.code,
            (f"原来的同名库 {database} 没有被改动。" if state else "") + note + exc.message,
            exit_code=exc.exit_code,
            extra={**(exc.extra or {}), "database": database, "dropped": dropped, "stage": stage, "present": present},
        ) from exc
    argv = [item if index == 0 or argv[index - 1] != "-d" else target for index, item in enumerate(argv)]

    log_path = _pg_restore_log_path(plan["path"])
    total = int((plan.get("archive") or {}).get("toc_entries") or 0)
    errors = warnings = processed = 0
    samples: list[str] = []
    last_tick = time.monotonic()
    try:
        log = open(log_path, "w", encoding="utf-8", errors="replace", newline="\n")
    except OSError as exc:  # 走到这里旧库可能已经删了：报错里必须带着它
        raise ToolError(
            "PG_LOG_UNWRITABLE",
            _pg_launch_note(database, target, staged) + f"无法写还原日志 {log_path}：{exc}",
            extra={"database": database, "dropped": False, "stage": "launch"},
        ) from exc
    with log:
        log.write(_cmdline(argv) + "\n\n")
        try:
            proc = _popen_restore(argv, _pg_env(password))
        except OSError as exc:
            raise ToolError(
                "PG_TOOLS_MISSING",
                _pg_launch_note(database, target, staged) + f"无法启动 pg_restore：{exc}",
                extra={"database": database, "dropped": False, "stage": "launch"},
            ) from exc
        lines: queue.Queue[str | None] = queue.Queue()

        def pump() -> None:
            try:
                for raw in proc.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        def report() -> None:
            if on_progress and total:
                on_progress(min(processed, total), total)  # 提示行可能比 TOC 条目多（并行连接等），进度不越过 100%

        try:
            threading.Thread(target=pump, daemon=True).start()  # 放在 try 里：线程起不来时同样要收掉已经启动的 pg_restore
            finished = False
            while not finished:
                try:
                    raw = lines.get(timeout=PG_POLL_SEC)
                except queue.Empty:
                    if on_tick and time.monotonic() - last_tick >= heartbeat:
                        last_tick = time.monotonic()
                        on_tick(time.monotonic() - started, min(processed, total), total)
                    continue
                if raw is None:
                    finished = True
                    continue
                line = raw.rstrip()
                log.write(line + "\n")
                if "pg_restore: error:" in line:
                    errors += 1
                    if len(samples) < 10:
                        samples.append(line.strip())
                elif "pg_restore: warning:" in line:
                    warnings += 1
                elif line.startswith("pg_restore: ") and not line.startswith("pg_restore: connecting"):
                    processed += 1  # --verbose 下每个 TOC 对象恰好输出一行（creating TABLE / processing data …），不只是 processing
                    if processed % 200 == 0:
                        report()
            code = proc.wait()
        except BaseException:
            proc.kill()  # 回调或写日志抛了异常：不能把 pg_restore 留在后台继续往库里写
            proc.wait()
            raise
    if processed % 200:
        report()  # 收尾再报一次，停在实际进度上
    duration = round(time.monotonic() - started, 1)
    result: dict[str, Any] = {
        "ok": code == 0,
        "action": "pg_restore",
        "executed": True,
        "database": database,
        "host": plan["host"],
        "port": plan["port"],
        "server_version": plan.get("server_version", ""),
        "duration_sec": duration,
        "replaced": bool(state),
        "dropped": dropped,
        "jobs": plan.get("jobs", 1),
        "log": str(log_path),
        "error_count": errors,
        "warning_count": warnings,
        "errors": samples[:5],
        "command": argv,
        "tables": None,
        "size": "",
        "verified": False,
    }
    verify_error = ""
    try:
        result["tables"] = int(_psql_scalar(
            *conn,
            target,
            "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.relkind IN ('r', 'p', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema');",
        ))
        result["size"] = _psql_scalar(
            *conn, target, f"SELECT pg_catalog.pg_size_pretty(pg_catalog.pg_database_size({pg_quote_literal(target)}));"
        )
        result["verified"] = True
    except (ToolError, ValueError) as exc:  # noqa: BLE001
        # pg_restore 已经返回，只是核对查询没做成：原因记下来，下面决定能不能切换
        verify_error = str(getattr(exc, "message", None) or exc).splitlines()[0][:200] or exc.__class__.__name__
    if verify_error and staged and code == 0:  # pg_restore 自己报了错就走下面的失败分支：那才是首要事实，半成品临时库也要收掉
        # 「导入并核对成功才删除旧库」：核对没做成就不能切换。新旧两份都完整，交给用户确认后两行收尾
        raise ToolError(
            "RESTORE_VERIFY_FAILED",
            f"pg_restore 已正常结束，但没能核对临时库 {staged} 里的还原结果（{verify_error}）。\n"
            f"原来的同名库 {database} 没有被改动，没有数据丢失；新还原的数据在临时库 {staged} 里。\n"
            "连接恢复后确认临时库无误，再执行下面两行完成，不必重新还原"
            "（旧库不需要覆盖时，把临时库改成别的名字即可）：\n"
            f"{_pg_drop_line(database, server_major)}\n"
            f"ALTER DATABASE {pg_quote_ident(staged)} RENAME TO {pg_quote_ident(database)};\n",
            exit_code=EXIT_CODES["SQL_ERROR"],
            extra={**result, "database": database, "staged": staged, "dropped": False, "stage": "verify", "verify_error": verify_error},
        )
    if code != 0:
        if staged:
            _pg_drop_staged(conn, staged, server_major)  # 半成品临时库：旧库没动，把它收掉
        raise ToolError(
            "RESTORE_FAILED",
            f"pg_restore 返回 {code}：{errors} 个错误、{warnings} 个警告。"
            + (
                f"这次是先还原到临时库 {staged}：原来的同名库 {database} 没有被改动，没有数据丢失（半成品临时库已尝试删除）。"
                if staged
                else f"数据库 {database} 已创建但可能不完整，请先检查再用。"
            )
            + f"\n日志：{log_path}" + ("\n" + "\n".join(samples[:3]) if samples else ""),
            extra={**result, "error_count": errors},
        )
    if staged:
        # 新库已经完整还原并核对过：到这里才（再核对一次同名库之后）删除旧库，再把新库改成目标名
        _pg_swap_staged(conn, database, staged, server_major, plan.get("existing"))
        result["dropped"] = True
    if verify_error:
        result["verify_error"] = verify_error  # 新建的库：没有旧库要保护，pg_restore 已正常返回，核对没做成只如实说明
    # 在还原好的数据库上留一条注释作为标记：清理功能删除之前靠它核对「还是当时还原的那一个库」
    result["recorded"] = record_restored(
        "postgresql",
        f"{plan['host']}:{plan['port']}",
        database,
        plan["path"],
        user=plan["user"],
        replaced=bool(result.get("dropped")),
        extra={"host": plan["host"], "port": plan["port"], "identity": _pg_mark_restored(conn, database)},
    )
    return result


# ─── 清理已还原数据库 ──────────────────────────────────────────────────────────
# 直接还原成功后，把「还原到了哪台服务器的哪个库」记在 exe（或脚本）同目录的记录文件里（不含密码）。
# 清理功能只认记录文件里的库：不是本工具还原的库一律不碰。


RESTORED_JOURNAL_MAX = 300
RESTORE_ENGINES = {"sqlserver": "SQL Server", "postgresql": "PostgreSQL"}


def restored_journal_path() -> Path:
    """已还原数据库的记录文件：库名、服务器、还原时间、来源备份；不含密码。"""
    return sql_config_path().with_name("DataGetTool-restored.json")


def load_restored_journal() -> list[dict[str, Any]]:
    try:
        data = json.loads(restored_journal_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [
        dict(item) for item in data
        if isinstance(item, dict) and item.get("engine") in RESTORE_ENGINES and item.get("server") and item.get("database")
    ]


def save_restored_journal(entries: list[dict[str, Any]]) -> None:
    restored_journal_path().write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def _journal_key(engine: Any, server: Any, database: Any) -> tuple[str, str, str]:
    engine = str(engine or "")
    # 服务器地址不区分大小写；库名原样比较：区分大小写的实例上 Foo 和 foo 是两个库，不能当成同一条记录
    return engine, str(server or "").lower(), str(database or "")


def _record_matches(item: dict[str, Any], engine: Any, server: Any, database: Any) -> bool:
    return _journal_key(item.get("engine"), item.get("server"), item.get("database")) == _journal_key(engine, server, database)


def record_restored(
    engine: str,
    server: str,
    database: str,
    source: str,
    user: str = "",
    auth: str = "",
    replaced: bool = False,
    extra: dict[str, Any] | None = None,
) -> bool:
    """还原成功后记一笔（同一个库再次还原只更新那一条）。记不上不影响已经完成的还原。"""
    try:
        entries = [item for item in load_restored_journal() if not _record_matches(item, engine, server, database)]
        entries.append({
            "engine": engine,
            "server": str(server),
            "database": str(database),
            "user": str(user or ""),
            "auth": str(auth or ""),
            "source": str(source),
            "replaced": bool(replaced),
            "restored_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **{key: value for key, value in (extra or {}).items() if key in ("host", "port", "identity")},
        })
        save_restored_journal(entries[-RESTORED_JOURNAL_MAX:])
        return True
    except Exception:  # noqa: BLE001
        return False


def restored_servers(entries: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """记录里出现过的服务器，最近还原过的排在前面。"""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for item in reversed(load_restored_journal() if entries is None else entries):
        key = _journal_key(item.get("engine"), item.get("server"), item.get("database"))[:2]
        if key not in found:
            found[key] = {
                "engine": item["engine"],
                "server": item["server"],
                "label": f"{RESTORE_ENGINES[item['engine']]}  {item['server']}",
            }
    return list(found.values())


def restored_entries_for(engine: str, server: str) -> list[dict[str, Any]]:
    """某一台服务器上还原过的库，最近还原的排在前面。"""
    key = _journal_key(engine, server, "")[:2]
    items = [
        item for item in load_restored_journal()
        if _journal_key(item.get("engine"), item.get("server"), item.get("database"))[:2] == key
    ]
    return sorted(items, key=lambda item: str(item.get("restored_at", "")), reverse=True)


def _forget_restored(engine: str, server: str, database: str) -> str | None:
    """从记录里去掉这一条。写不成（目录只读、文件被占用）时返回原因：库已经删掉的事实不能因此变成「失败」。"""
    try:
        save_restored_journal([item for item in load_restored_journal() if not _record_matches(item, engine, server, database)])
        return None
    except Exception as exc:  # noqa: BLE001
        return _first_line(exc)


def _journal_note(error: str | None) -> str:
    return f"（没能更新记录文件：{error}；下次刷新这条记录还会列出来，再清理一次只会清除记录）" if error else ""


def _cleared(journal_error: str | None) -> str:
    return "记录已清除。" if not journal_error else f"但记录没能清除（{journal_error}）：下次刷新还会列出来，可以再清理一次，或用「仅移除记录」。"


def forget_restored_record(entry: dict[str, Any]) -> dict[str, Any]:
    """只从记录里移除这一条：不连接服务器，不删除任何东西（核对不上身份、用户已经自行处理过的库用）。"""
    record = _restored_record(entry)
    error = _forget_restored(record["engine"], record["server"], record["database"])
    tail = "（没有连接服务器，没有删除任何东西）"
    if error:
        return {"ok": False, "database": record["database"], "journal_error": error,
                "message": f"没能移除数据库 {record['database']} 的还原记录：记录文件写入失败（{error}），下次刷新还会列出来。{tail}"}
    return {"ok": True, "database": record["database"], "message": f"已移除数据库 {record['database']} 的还原记录{tail}。"}


def _identity_ok(record: dict[str, Any], current: dict[str, Any] | None) -> bool | None:
    """服务器上现在这个同名库，是不是记录里当时还原的那一个：True 是 / False 不是 / None 没法核对（记录里没有身份信息）。"""
    planned = record.get("identity")
    if not isinstance(planned, dict) or not planned or current is None:
        return None
    if "marker" in planned or "oid" in planned:  # PostgreSQL：库的 oid 为主，还原后写在数据库注释里的标记为辅
        if planned.get("oid") is not None and current.get("oid") is not None:
            return str(planned["oid"]) == str(current["oid"])  # 只看 oid：注释后来被改掉、或被人照抄到别的库上，都不算数
        if planned.get("marker") and current.get("marker"):
            return planned["marker"] == current["marker"]  # 记录里没有 oid 的旧记录：只能靠标记
        return None  # 核对不了：不删
    if not planned.get("id") or not planned.get("created"):
        return None
    # 不比 service_broker_guid：执行过 SET NEW_BROKER 的库还是同一个库
    return all(str(planned.get(key)) == str(current.get(key)) for key in ("id", "created"))


def _refuse_unverified(record: dict[str, Any], identity_ok: bool | None, label: str, db: str) -> None:
    """删除之前核对身份：对不上、或者记录里没有身份信息，都不删（清理功能只删拿得出证据的库）。"""
    if identity_ok is True:
        return
    if identity_ok is False:
        raise ToolError(
            "DB_IDENTITY_MISMATCH",
            f"{label} 上的数据库 {db} 不是本工具当时还原的那一个（同名库被删除重建过，或者这是另一台服务器上的同名库）：没有删除，记录保留。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
            extra={"database": db, "dropped": False},
        )
    raise ToolError(
        "RECORD_INCOMPLETE",
        f"无法确认 {label} 上的数据库 {db} 就是本工具当时还原的那一个（还原记录里没有可核对的身份信息，或者库上的标记后来被改动过）：没有删除。\n"
        "这个库请手动删除，确认之后用「仅移除记录」把它从列表里去掉。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
        extra={"database": db, "dropped": False},
    )


def _restored_record(entry: dict[str, Any]) -> dict[str, Any]:
    """删除之前核对：这个库确实在记录文件里，而且库名、服务器都和记录一致。"""
    for item in load_restored_journal():
        if _record_matches(item, entry.get("engine"), entry.get("server"), entry.get("database")):
            return item
    raise ToolError(
        "NOT_RECORDED",
        f"数据库 {entry.get('database')} 不在已还原记录里：清理功能只删除本工具直接还原过的数据库。",
        exit_code=EXIT_CODES["INVALID_INPUT"],
    )


def _database_sessions(cursor: Any, db: str) -> int:
    """正在使用这个库的其它连接数（不含系统会话和当前这条连接）。"""
    cursor.execute(
        "SELECT count(*) FROM sys.dm_exec_sessions WHERE database_id = DB_ID(?) AND is_user_process = 1 AND session_id <> @@SPID",
        db,
    )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _bracket(name: Any) -> str:
    return "[" + str(name).replace("]", "]]") + "]"


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return (text.splitlines()[0] if text else exc.__class__.__name__)[:300]


def _drop_statement(record: dict[str, Any], db: str, single_user: bool) -> tuple[str, list[Any]]:
    """清理用的删除语句：同一条批处理里先核对「还是记录里那一个库」，再删除。

    Python 这边核对完到服务器执行 DROP 之间有一个很短的窗口（另一个会话恰好删除重建了同名库）；把核对和 DROP 放进同一条批处理，
    窗口就只剩一次判断的工夫。PostgreSQL 的 DROP DATABASE 不能带条件，那边做不到，靠确认框和说明提醒用户。
    """
    guard, params = "", []
    planned = record.get("identity") or {}
    try:  # 记录里的身份不完整时前面已经拒绝，走不到这里
        # create_date 是 1/300 秒精度的 datetime，驱动读出来只剩毫秒：按秒比较（再加上 database_id）。
        # 直接拿 datetime 参数比较，会把刚建好的库判成「不是同一个」（实测：.3833333 读成 .383000 之后对不上）
        params = [db, int(planned["id"]), str(planned["created"])[:19]]
        guard = (
            "IF NOT EXISTS (SELECT 1 FROM sys.databases WHERE name = ? AND database_id = ? AND CONVERT(varchar(19), create_date, 120) = ?)\n"
            "BEGIN\n"
            "    RAISERROR(N'DataGetTool: identity changed', 16, 1);\n"
            "END\n"
            "ELSE\n"
            "BEGIN\n"
        )
    except (KeyError, TypeError, ValueError):
        pass
    steps = [f"ALTER DATABASE {_bracket(db)} SET SINGLE_USER WITH ROLLBACK IMMEDIATE"] if single_user else []
    steps.append(f"DROP DATABASE {_bracket(db)}")
    if guard:
        # 实测（SQL Server 2022 + ODBC Driver 17）：RAISERROR 之后批处理照常往下走，XACT_ABORT 也管不住；THROW 能停但要 2012 起。
        # 所以把删除放进 ELSE 块：核对没过就只报错，ALTER / DROP 一句都不会执行。
        return "SET XACT_ABORT ON;\n" + guard + ";\n".join("    " + step for step in steps) + ";\nEND", params
    return ";\n".join(steps), params


def _pg_server_major(conn: tuple) -> int:
    row = _psql_scalar(*conn, "postgres", "SELECT current_setting('server_version'), current_setting('server_version_num')::int / 10000;")
    version, _, major_text = row.partition("|")
    return int(major_text) if major_text.strip().isdigit() else _major_version(version)


def _pg_entry_address(entry: dict[str, Any]) -> tuple[str, int]:
    """连接地址只认记录里的 server（主机:端口）：确认框里显示的和实际连接的必须是同一个地址。

    host / port 只是留着的备注；它们和 server 对不上的记录，清理功能不连接。
    """
    text = str(entry.get("server", ""))
    host, _, tail = text.rpartition(":")
    if not host or not tail.isdigit():
        raise ToolError("NOT_RECORDED", f"记录里的 PostgreSQL 地址「{text}」无法解析（应为 主机:端口）：清理功能不会连接它。",
                        exit_code=EXIT_CODES["INVALID_INPUT"])
    if str(entry.get("host") or host) != host or str(entry.get("port") or tail) != tail:
        raise ToolError(
            "NOT_RECORDED",
            f"记录里的 PostgreSQL 地址前后不一致（server 是 {text}，host / port 是 {entry.get('host')}:{entry.get('port')}）：清理功能不会连接它。",
            exit_code=EXIT_CODES["INVALID_INPUT"],
        )
    return host, int(tail)


PG_MARKER_PREFIX = "DataGetTool-restore:"


def _pg_database_marker(conn: tuple, database: str) -> str:
    """数据库注释里本工具的还原标记（没有就返回空串）。清理功能靠它核对「这个库就是当时还原的那一个」。"""
    text = _psql_scalar(
        *conn, "postgres",
        f"SELECT COALESCE(pg_catalog.shobj_description(d.oid, 'pg_database'), '') FROM pg_catalog.pg_database d "
        f"WHERE d.datname = {pg_quote_literal(database)};",
    )
    return next((line.strip() for line in text.splitlines() if line.strip().startswith(PG_MARKER_PREFIX)), "")


def _pg_mark_restored(conn: tuple, database: str) -> dict[str, Any]:
    """记下刚还原好的库的身份：oid，再加一条写在数据库注释里的标记（COMMENT ON DATABASE）。

    注释写不上（不是库的属主等）没关系，oid 足以认出这个库；两样都没记上时清理功能不会删它。
    """
    identity: dict[str, Any] = {"marker": None, "oid": None}
    try:
        identity["oid"] = (_pg_database_state(*conn, database) or {}).get("oid")
    except ToolError:
        pass
    marker = PG_MARKER_PREFIX + uuid.uuid4().hex
    try:
        _psql_scalar(*conn, "postgres", f"COMMENT ON DATABASE {pg_quote_ident(database)} IS {pg_quote_literal(marker)};")
        identity["marker"] = marker
    except ToolError:
        pass
    return identity


def _pg_in_use_error(text: str) -> bool:
    """DROP DATABASE 被拒绝：还有别的连接在用这个库（SQLSTATE 55006；服务器消息可能是中文）。"""
    return any(needle in text for needle in ("55006", "being accessed by other users", "其他用户访问", "正被其他用户使用"))


def check_restored_databases(
    entries: list[dict[str, Any]],
    password: str = "",
    timeout: int = 10,
    driver: str | None = None,
    pg_bin: str = "",
    auth: str = "",
    user: str = "",
) -> list[dict[str, Any]]:
    """给每条记录补上服务器上的现状：state（None = 已经不存在）、connections；查不成的原因写进 check_error。只做只读查询。

    auth / user 给了就用这一套登录去查（密码是按它问来的）；不给时用每条记录还原时的账号。
    """
    checked = [dict(item) for item in entries]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in checked:
        groups.setdefault(_journal_key(item.get("engine"), item.get("server"), item.get("database"))[:2], []).append(item)
    for items in groups.values():
        first = items[0]
        if first.get("engine") == "sqlserver":
            try:
                login = (first.get("auth") or "windows", first.get("user") or "")
                if auth or user:  # 覆盖参数给了就整套用（Windows 认证没有用户名：空就是空）
                    login = (auth or login[0], user)
                conn, _ = _connect_sql(first["server"], *login, password, timeout, driver)
            except ToolError as exc:
                for item in items:
                    item["check_error"] = exc.message.splitlines()[0]
                continue
            try:
                cursor = conn.cursor()
                for item in items:
                    try:
                        item["state"] = _database_state(cursor, item["database"])
                        item["connections"] = _database_sessions(cursor, item["database"])
                        item["identity_ok"] = _identity_ok(item, _database_identity(cursor, item["database"]) if item["state"] else None)
                    except Exception as exc:  # noqa: BLE001
                        item["check_error"] = _first_line(exc)
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        else:
            try:
                host, port = _pg_entry_address(first)
                conn = (find_pg_bin(pg_bin), host, port, user or first.get("user") or DEFAULT_PG_CONFIG["user"], password)
                for item in items:
                    try:
                        state = _pg_database_state(*conn, item["database"])
                        item["state"] = f"正常（属主 {state['owner']}，{state['size']}）" if state else None
                        item["connections"] = state["active_connections"] if state else 0
                        item["identity_ok"] = _identity_ok(item, {"marker": _pg_database_marker(conn, item["database"]), "oid": state.get("oid")}) if state else None
                    except ToolError as exc:
                        item["check_error"] = exc.message.splitlines()[0]
            except ToolError as exc:
                for item in items:
                    item.setdefault("check_error", exc.message.splitlines()[0])
    return checked


def _sql_db_present(server: str, login: tuple[str, str], password: str, timeout: int, driver: str | None, db: str) -> bool | None:
    """删库语句报错之后复核一次（新开连接）：True 还在 / False 已经不在 / None 无法确认。"""
    try:
        conn, _ = _connect_sql(server, *login, password, timeout, driver, autocommit=True)
        try:
            return _database_state(conn.cursor(), db) is not None
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None


def drop_restored_database(
    entry: dict[str, Any],
    password: str = "",
    force: bool = False,
    timeout: int = 10,
    driver: str | None = None,
    pg_bin: str = "",
    auth: str = "",
    user: str = "",
) -> dict[str, Any]:
    """删除一条已还原记录对应的数据库（DROP DATABASE，数据文件一并删除）。

    只删记录文件里登记过的库；库已经不在了就只清掉记录。
    有别的连接在用这个库时，不授权断开（force）就先停手，把情况报回去。
    auth / user 给了就用这一套登录（密码是按它问来的）；不给时用记录里还原时的账号。
    """
    record = _restored_record(entry)
    engine, server, db = record["engine"], record["server"], record["database"]
    label = f"{RESTORE_ENGINES[engine]} {server}"
    login = (record.get("auth") or "windows", record.get("user") or "")
    if auth or user:  # 覆盖参数给了就整套用（Windows 认证没有用户名：空就是空）
        login = (auth or login[0], user)
    if engine == "sqlserver":
        conn, _ = _connect_sql(server, *login, password, timeout, driver, autocommit=True)
        note = single_user_note = ""
        try:
            conn.timeout = max(int(timeout or 0), 0)  # 状态、连接数这些只读查询受超时约束
            cursor = conn.cursor()
            state = _database_state(cursor, db)
            if state is None:
                journal_error = _forget_restored(engine, server, db)
                return {"ok": True, "dropped": False, "existed": False, "database": db, "server": server, "journal_error": journal_error or None,
                        "message": f"数据库 {db} 在 {label} 上已经不存在，{_cleared(journal_error)}"}
            _refuse_unverified(record, _identity_ok(record, _database_identity(cursor, db)), label, db)
            connections = _database_sessions(cursor, db)
            if connections and not force:
                return {
                    "ok": False, "code": "DB_IN_USE", "database": db, "server": server, "state": state, "connections": connections,
                    "message": f"数据库 {db}（{state}）正被 {connections} 个连接使用，没有删除。确认可以断开这些连接后再试。",
                }
            # 删库本身可能要等（回滚大事务、删大文件）：给一个长的上限，超时了走下面的复核，不无限期卡住
            conn.timeout = max(int(timeout or 0) * 10, 600)
            try:
                statement, params = _drop_statement(record, db, single_user=bool(force))
                cursor.execute(statement, *params)
            except Exception as exc:  # noqa: BLE001
                if "DataGetTool: identity changed" in str(exc):  # 删除语句里的第二道核对没通过：同名库被别的会话删除重建了
                    # 核对和删除在 IF / ELSE 两边：核对没过，ALTER / DROP 一句都没执行，也就不用恢复多用户模式
                    present = _sql_db_present(server, login, password, timeout, driver, db)
                    seen = ("没有删除，记录保留。" if present is not False
                            else "本工具没有执行删除，但复核时这个库已经不在了（是别的会话删掉的），记录保留。")
                    raise ToolError(
                        "DB_IDENTITY_MISMATCH",
                        f"{label} 上的数据库 {db} 在清理期间被删除重建过：{seen}",
                        exit_code=EXIT_CODES["INVALID_INPUT"],
                        extra={"database": db, "dropped": False, "present": present},
                    ) from exc
                present = _sql_db_present(server, login, password, timeout, driver, db)  # 报错不等于没删：断连时服务器可能已经删了
                if force and present is not False:  # 库已经不在了就不用恢复多用户模式，也就不会留下「没恢复成」的假警告
                    try:
                        cursor.execute(f"ALTER DATABASE {_bracket(db)} SET MULTI_USER")  # 没删成：别把库留在单用户模式
                    except Exception as restore_exc:  # noqa: BLE001
                        single_user_note = (
                            f"\n注意：没能把数据库 {db} 恢复成多用户模式（{_first_line(restore_exc)}），它现在可能只允许一个连接；"
                            f"可在 SSMS 里执行：ALTER DATABASE {_bracket(db)} SET MULTI_USER"
                        )
                if present is not False:
                    where = ("数据库没有被删除，可以到 SSMS 里手动处理。" if present
                             else "无法确认数据库是否还在，请到 SSMS 里查看；记录已保留，库还在的话可以再清理一次。")
                    raise ToolError(
                        "DROP_FAILED",
                        f"删除 {label} 上的数据库 {db} 失败：{_first_line(exc)}\n{where}{single_user_note}",
                        exit_code=EXIT_CODES["SQL_ERROR"],
                        extra={"database": db, "server": server, "dropped": False if present else None, "multi_user_restored": not single_user_note},
                    ) from exc
                note = f"（删除语句报错：{_first_line(exc)}；复核确认库已经不存在）{single_user_note}"
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        journal_error = _forget_restored(engine, server, db)
        kicked = f"（先断开了 {connections} 个连接）" if force and connections else ""
        return {"ok": True, "dropped": True, "existed": True, "database": db, "server": server, "state": state, "forced": bool(force and connections),
                "journal_error": journal_error or None,
                "message": f"已删除 {label} 上的数据库 {db}{kicked}{note}。{_journal_note(journal_error)}"}
    host, port = _pg_entry_address(record)
    conn = (find_pg_bin(pg_bin), host, port, user or record.get("user") or DEFAULT_PG_CONFIG["user"], password)
    state = _pg_database_state(*conn, db)
    if state is None:
        journal_error = _forget_restored(engine, server, db)
        return {"ok": True, "dropped": False, "existed": False, "database": db, "server": server, "journal_error": journal_error or None,
                "message": f"数据库 {db} 在 {label} 上已经不存在，{_cleared(journal_error)}"}
    _refuse_unverified(record, _identity_ok(record, {"marker": _pg_database_marker(conn, db), "oid": state.get("oid")}), label, db)
    connections = int(state.get("active_connections") or 0)
    if connections and not force:
        return {
            "ok": False, "code": "DB_IN_USE", "database": db, "server": server, "state": "正常", "connections": connections,
            "message": f"数据库 {db} 正被 {connections} 个连接使用，没有删除。确认可以断开这些连接后再试。",
        }
    # 没有授权断开连接时用普通 DROP：核对之后又有连接进来，服务器会拒绝，不会悄悄把别人的连接掐掉
    suffix = " WITH (FORCE)" if force and _pg_server_major(conn) >= 13 else ""
    note = ""
    try:
        _psql_scalar(*conn, "postgres", f"DROP DATABASE {pg_quote_ident(db)}{suffix};", timeout=max(int(timeout or 0), 120))
    except ToolError as exc:
        if not force and _pg_in_use_error(exc.message):
            connections = int((_pg_database_state(*conn, db) or {}).get("active_connections") or 0)
            return {
                "ok": False, "code": "DB_IN_USE", "database": db, "server": server, "state": "正常", "connections": connections,
                "message": f"数据库 {db} 正被 {connections} 个连接使用，没有删除。确认可以断开这些连接后再试。",
            }
        present = _pg_database_present(*conn, db)  # 报错不等于没删：先复核再说
        if present is not False:
            where = ("数据库没有被删除，可以到 psql / pgAdmin 里手动处理。" if present
                     else "无法确认数据库是否还在，请到 psql / pgAdmin 里查看；记录已保留，库还在的话可以再清理一次。")
            raise ToolError(
                "DROP_FAILED",
                f"删除 {label} 上的数据库 {db} 失败：{exc.message}\n{where}",
                exit_code=EXIT_CODES["SQL_ERROR"],
                extra={"database": db, "server": server, "dropped": False if present else None},
            ) from exc
        note = f"（删除语句报错：{exc.message.splitlines()[0]}；复核确认库已经不存在）"
    journal_error = _forget_restored(engine, server, db)
    kicked = f"（先断开了 {connections} 个连接）" if connections else ""
    return {"ok": True, "dropped": True, "existed": True, "database": db, "server": server, "state": "正常", "forced": bool(connections),
            "journal_error": journal_error or None,
            "message": f"已删除 {label} 上的数据库 {db}{kicked}{note}。{_journal_note(journal_error)}"}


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
