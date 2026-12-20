"""今天踩过的坑都要有测试兜底：MSSQLBAK 识别、实例兼容性、ODBC 错误翻译、还原脚本。"""
from __future__ import annotations

import datetime
import decimal
import json
import random
import re
import struct
import sys
import threading
import types
from pathlib import Path

import pytest

import datagettool_core as core
from datagettool_cli import main as cli_main

FAKE_INSTANCES = [
    {"name": "MSSQLSERVER08", "server": ".\\MSSQLSERVER08", "full_server": "PC\\MSSQLSERVER08",
     "service": "MSSQL$MSSQLSERVER08", "instance_id": "MSSQL10_50.MSSQLSERVER08",
     "version": "10.50.6000.34", "major": 10, "minor": 50, "product": "SQL Server 2008 R2", "state": "RUNNING"},
    {"name": "MSSQLSERVER19", "server": ".\\MSSQLSERVER19", "full_server": "PC\\MSSQLSERVER19",
     "service": "MSSQL$MSSQLSERVER19", "instance_id": "MSSQL15.MSSQLSERVER19",
     "version": "15.00.4360.2", "major": 15, "minor": 0, "product": "SQL Server 2019", "state": "RUNNING"},
    {"name": "MSSQLSERVER22", "server": ".\\MSSQLSERVER22", "full_server": "PC\\MSSQLSERVER22",
     "service": "MSSQL$MSSQLSERVER22", "instance_id": "MSSQL16.MSSQLSERVER22",
     "version": "16.0.4150.1", "major": 16, "minor": 0, "product": "SQL Server 2022", "state": "STOPPED"},
]


@pytest.fixture
def fake_instances(monkeypatch):
    monkeypatch.setattr(core, "list_local_sql_instances", lambda: [dict(i) for i in FAKE_INSTANCES])


def make_mssqlbak(path: Path, header_version: int = 1, flags: int = 1, body: bytes = b"\x07" * 4096) -> Path:
    path.write_bytes(core.MSSQLBAK_MAGIC + struct.pack("<II", header_version, flags) + b"\0" * 496 + body)
    return path


def make_tape(path: Path, code: int, msci_offset: int = 200) -> Path:
    size = max(8192, msci_offset + 4 + core.OFFSET_AFTER_MSCI + 16)
    data = bytearray(b"TAPE" + b"\0" * (size - 4))
    data[msci_offset:msci_offset + 4] = b"MSCI"
    data[msci_offset + 4 + 168:msci_offset + 4 + 170] = struct.pack("<h", code)
    path.write_bytes(bytes(data))
    return path


# ─── 文件头 ────────────────────────────────────────────────────────────────────

def test_read_mssqlbak_header(tmp_path):
    sig = core.read_backup_signature(make_mssqlbak(tmp_path / "a.bak", header_version=1, flags=1))
    assert sig == {"format": "MSSQLBAK", "header_version": 1, "flags": 1, "compressed": True}
    sig = core.read_backup_signature(make_mssqlbak(tmp_path / "b.bak", header_version=2, flags=3))
    assert sig["header_version"] == 2 and sig["flags"] == 3 and "encrypted" not in sig  # 标志位含义未证实，不臆测
    assert core.read_backup_signature(tmp_path / "missing.bak") == {"format": "unknown"}


def test_read_other_signatures(tmp_path):
    p = tmp_path / "x.bak"
    p.write_bytes(b"\x1f\x8b\x08\x00" + b"\0" * 100)
    sig = core.read_backup_signature(p)
    assert sig["format"] == "unknown" and sig["signature"]["label"] == "gzip"


def test_get_sql_version_handles_msci_across_chunk_boundary(tmp_path):
    # 今天之前 MSCI 正好跨 64KB 读取边界时偏移会算错
    p = make_tape(tmp_path / "edge.bak", code=904, msci_offset=65534)
    version, code = core.get_sql_version(p)
    assert (version, code) == ("SQL Server 2019 RTM", 904)
    version, code = core.get_sql_version(make_tape(tmp_path / "plain.bak", code=957))
    assert (version, code) == ("SQL Server 2022 RTM", 957)


# ─── 诊断 ──────────────────────────────────────────────────────────────────────

def test_describe_mssqlbak_points_to_2022_instance(tmp_path, fake_instances):
    p = make_mssqlbak(tmp_path / "DB_RY25_backup.bak")
    info = core.describe_bak(str(p))
    assert info["format"] == "MSSQLBAK"
    assert info["min_server_major"] == 16 and info["min_server_product"] == "SQL Server 2022"
    assert info["compatible_instances"] == [".\\MSSQLSERVER22"]
    text = "\n".join(info["hints"])
    assert "SQL Server 2022" in text and "3241" in text and "37000" in text
    assert "✓ .\\MSSQLSERVER22" in text and "✗ .\\MSSQLSERVER19" in text and "✗ .\\MSSQLSERVER08" in text
    assert 'net start "MSSQL$MSSQLSERVER22"' in text  # 可用但未启动
    assert info["sql_commands"]["headeronly"] == f"RESTORE HEADERONLY FROM DISK = N'{p}';"
    json.dumps(core.inspect_bak(str(p)), ensure_ascii=False)  # CLI 输出必须可序列化


def test_flags_bit_is_not_mistaken_for_encryption(tmp_path, fake_instances):
    # 今天那个 flags=3 的样本熵值明显偏态，是压缩数据而不是加密数据：不能凭标志位报“加密”
    p = make_mssqlbak(tmp_path / "flags3.bak", header_version=2, flags=3,
                      body=bytes(range(256)) * (5 << 10))
    info = core.describe_bak(str(p))
    assert info["encryption_check"]["checked"] is False and info["encryption_check"]["suspected"] is False
    assert "证书" not in "\n".join(info["hints"])


def test_random_body_is_suspected_encrypted(tmp_path, fake_instances):
    p = make_mssqlbak(tmp_path / "enc.bak", header_version=1, flags=1,
                      body=random.Random(1).randbytes(5 << 20))
    info = core.describe_bak(str(p))
    assert info["encryption_check"]["checked"] is True and info["encryption_check"]["suspected"] is True
    assert "证书" in "\n".join(info["hints"])
    assert "疑似加密" in core.inspect_bak(str(p))["logs"][2]


def test_skewed_body_is_not_suspected_encrypted(tmp_path, fake_instances):
    p = make_mssqlbak(tmp_path / "comp.bak", header_version=1, flags=1,
                      body=b"\x00\x07\x70\x77" * (5 << 18))
    info = core.describe_bak(str(p))
    assert info["encryption_check"]["checked"] is True and info["encryption_check"]["suspected"] is False
    assert "证书" not in "\n".join(info["hints"])


def test_describe_plain_backup_min_version(tmp_path, fake_instances):
    p = make_tape(tmp_path / "ufdata.bak", code=904)
    info = core.describe_bak(str(p))
    assert info["version"] == "SQL Server 2019 RTM" and info["min_server_major"] == 15
    assert info["compatible_instances"] == [".\\MSSQLSERVER19", ".\\MSSQLSERVER22"]


SQL_SERVER_2008 = {
    "name": "SQL08", "server": ".\\SQL08", "full_server": "PC\\SQL08", "service": "MSSQL$SQL08",
    "instance_id": "MSSQL10.SQL08", "version": "10.0.1600.22", "major": 10, "minor": 0,
    "product": "SQL Server 2008", "state": "RUNNING",
}


def test_2008r2_backup_requires_2008r2_not_2008(tmp_path):
    # 661 = 2008 R2 (10.50)：10.00 实例（2008）还原会报 Msg 3169，不能算兼容
    instances = [dict(SQL_SERVER_2008), dict(FAKE_INSTANCES[0])]
    p = make_tape(tmp_path / "ufdata.bak", code=661)
    info = core.describe_bak(str(p), instances=instances)
    assert info["min_server_version"] == "10.50"
    assert info["min_server_product"] == "SQL Server 2008 R2"
    assert info["compatible_instances"] == [".\\MSSQLSERVER08"]
    text = "\n".join(info["hints"])
    assert "需 SQL Server 2008 R2 及以上" in text
    assert "✗ .\\SQL08" in text and "✓ .\\MSSQLSERVER08" in text


def test_2008_backup_min_version_is_10_0(tmp_path, fake_instances):
    # 655 = 2008 (10.00)：10.50 实例可以还原
    p = make_tape(tmp_path / "old.bak", code=655)
    info = core.describe_bak(str(p))
    assert info["min_server_version"] == "10.00" and info["min_server_product"] == "SQL Server 2008"
    assert info["compatible_instances"] == [".\\MSSQLSERVER08", ".\\MSSQLSERVER19", ".\\MSSQLSERVER22"]


def test_2017_backup_min_version_is_14_0(tmp_path, fake_instances):
    # 869 = 2017 (14.0)，不能落在 2016 (13.0) 上
    p = make_tape(tmp_path / "y2017.bak", code=869)
    info = core.describe_bak(str(p))
    assert info["min_server_version"] == "14.00" and info["min_server_product"] == "SQL Server 2017"
    assert info["compatible_instances"] == [".\\MSSQLSERVER19", ".\\MSSQLSERVER22"]


def test_backup_type_reads_relative_to_msci(tmp_path):
    # 备份头随标签长度整体偏移时，类型字节在版本号前 7 字节（真实 UFDATA 备份在 3749）
    p = make_tape(tmp_path / "full.bak", code=661, msci_offset=3584)
    data = bytearray(p.read_bytes())
    data[3584 + 4 + core.OFFSET_AFTER_MSCI - 7] = ord("D")
    p.write_bytes(bytes(data))
    assert core.detect_backup_type(p) == "完整备份 (Full)"


def test_sql_path_single_quote_is_escaped(tmp_path):
    p = tmp_path / "it's.bak"
    p.write_bytes(b"TAPE" + b"\0" * 8192)
    cmd = core.build_sql_commands(p)["headeronly"]
    assert "N'" + str(p).replace("'", "''") + "';" in cmd


# ─── ODBC / SQL Server 报错翻译 ────────────────────────────────────────────────

def test_explain_pyodbc_3241():
    text = str(('37000', "[37000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]"
                         "在设备“D:\\x.bak”上检测到媒体簇格式不正确。 (3241) (SQLExecDirectW)"))
    info = core.explain_sql_error(text)
    assert info["native_code"] == 3241 and info["sqlstate"] == "37000"
    assert "2022" in info["hint"]


def test_explain_3169_extracts_versions():
    text = ("Msg 3169, Level 16, State 1: The database was backed up on a server running version 16.00.4150.1. "
            "That version is incompatible with this server, which is running version 15.00.4360.2.")
    info = core.explain_sql_error(text)
    assert info["native_code"] == 3169
    assert info["backup_server_version"] == "16.00.4150.1" and info["target_server_version"] == "15.00.4360.2"
    assert "16.00.4150.1" in info["hint"]


def test_explain_login_failed_chinese():
    info = core.explain_sql_error("消息 18456，级别 14，状态 1，用户 'bingtang\\jason' 登录失败。")
    assert info["native_code"] == 18456 and "sa" in info["hint"]


# ─── 还原脚本 ──────────────────────────────────────────────────────────────────

def test_build_restore_script(tmp_path):
    p = make_tape(tmp_path / "DB_RY25.bak", code=957)
    files = [
        {"LogicalName": "DB_RY25", "PhysicalName": "C:\\Data\\DB_RY25.mdf", "Type": "D", "Size": 127401984},
        {"LogicalName": "DB_RY25_log", "PhysicalName": "C:\\Log\\DB_RY25_log.ldf", "Type": "L", "Size": 137035776},
    ]
    header = {"DatabaseName": "DB_RY25", "Position": 1, "BackupTypeDescription": "Database"}
    script = core.build_restore_script(str(p), files, header, data_dir="D:\\MSSQL")
    assert "RESTORE DATABASE [DB_RY25]" in script
    assert "MOVE N'DB_RY25' TO N'D:\\MSSQL\\DB_RY25.mdf'" in script
    assert "MOVE N'DB_RY25_log' TO N'D:\\MSSQL\\DB_RY25_log.ldf'" in script
    assert "REPLACE, RECOVERY, STATS = 10" in script and "FILE =" not in script
    script2 = core.build_restore_script(str(p), files, {**header, "Position": 2}, data_dir="D:\\MSSQL")
    assert "FILE = 2," in script2
    out = core.write_restore_script(str(p), files, header)
    assert out.name == "DB_RY25.bak.restore.sql" and out.read_text(encoding="utf-8-sig").startswith("-- 由 DataGetTool")


# ─── 通过实例查询（假 pyodbc）──────────────────────────────────────────────────

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = []
        self.rows = []
        self.pending = 0  # RESTORE 还没读完的结果集个数（见 FakeConn.restore_rounds）
        self.restoring = ""

    def execute(self, sql, *params):
        self.conn.executed.append(sql)
        if self.conn.down:  # 连接已中断：之后的任何查询都失败
            raise RuntimeError(self.conn.error_text)
        text = " ".join(sql.split())
        fail_on = self.conn.fail_on
        triggers = [fail_on] if isinstance(fail_on, str) or callable(fail_on) else list(fail_on or [])
        if any(item(text, params) if callable(item) else item in text for item in triggers):  # 也可以给 (sql, params) -> bool：只让某一次查询失败
            raise RuntimeError(self.conn.error_text)
        if text.startswith("SET NOCOUNT"):
            self.description, self.rows = [], []
        elif text.startswith("SELECT CONVERT"):
            self.description, self.rows = [("v",), ("e",), ("n",)], [(self.conn.server_version, "Express Edition", "PC\\FAKE")]
        elif "RESTORE HEADERONLY" in text:
            self.description = [("DatabaseName",), ("BackupTypeDescription",), ("ServerName",), ("DatabaseVersion",),
                                ("SoftwareVersionMajor",), ("SoftwareVersionMinor",), ("SoftwareVersionBuild",),
                                ("BackupStartDate",), ("BackupFinishDate",), ("Compressed",), ("Position",), ("Size",)]
            extra = self.conn.header_extra
            self.description += [("BackupSetGUID",)] + [(name,) for name in extra]
            self.rows = [("DB_RY25", self.conn.backup_type, "SRC", 957, 16, 0, 4150,
                          datetime.datetime(2026, 11, 22, 18, 0, 4), datetime.datetime(2026, 11, 22, 18, 2, 0), 1, 1,
                          decimal.Decimal("129526784"), self.conn.backup_guid, *extra.values())]
        elif "RESTORE FILELISTONLY" in text:
            self.description = [("LogicalName",), ("PhysicalName",), ("Type",), ("Size",)]
            self.rows = [("DB_RY25", "C:\\Data\\DB_RY25.mdf", "D", 127401984), ("DB_RY25_log", "C:\\Data\\DB_RY25_log.ldf", "L", 137035776)]
        elif "InstanceDefaultDataPath" in text:
            self.description, self.rows = [("data",), ("log",)], [self.conn.default_dirs]
        elif "DB_NAME(database_id), physical_name" in text:
            # 实例上的文件登记表：第三列 = 是否属于正在还原的库（由 SQL 里的 DB_ID(?) 判断）
            wanted = params[0] if params else None
            taken = {physical.lower() for physical in self.conn.other_files}
            self.description, self.rows = [("database",), ("physical_name",), ("same_db",)], [
                ("master", physical, 0) for _file_id, physical in self.conn.master_files
            ] + [(owner, physical, int(owner == wanted)) for physical, owner in self.conn.other_files.items()] + [
                (self.conn.db_files_owner, physical, int(self.conn.db_files_owner == wanted))
                for _type, physical, _size in self.conn.db_files
                if self.conn.db_files_owner and physical.lower() not in taken
            ]
        elif "xp_fileexist" in text:
            target = text.split("N'", 1)[1].split("'", 1)[0].replace("/", "\\").lower()
            on_disk = target in self.conn.orphan_files or target in {physical.lower() for _file_id, physical in self.conn.master_files}
            self.description, self.rows = [("exists",), ("is_dir",), ("parent",)], [(int(on_disk and not self.conn.file_probe_blind), 0, 1)]
        elif "physical_name FROM sys.master_files WHERE database_id = 1 AND type = 0" in text:
            self.description, self.rows = [("physical_name",)], [(self.conn.master_files[0][1],)]
        elif "FROM sys.master_files WHERE database_id = 1" in text:
            self.description, self.rows = [("file_id",), ("physical_name",)], list(self.conn.master_files)
        elif "FROM sys.databases WHERE name" in text and "DataGetTool: identity changed" not in text:
            state = self.conn.databases.get(params[0]) if params else None
            self.description = [("database_id",), ("create_date",), ("service_broker_guid",), ("state_desc",)]
            self.rows = [(*self.conn.identity(params[0]), state)] if state else []
        elif "FROM sys.master_files WHERE database_id = DB_ID" in text:
            mine = bool(self.conn.db_files_owner) and bool(params) and params[0] == self.conn.db_files_owner
            self.description, self.rows = [("type_desc",), ("physical_name",), ("size",)], list(self.conn.db_files) if mine else []
        elif "IS_SRVROLEMEMBER" in text:
            self.description, self.rows = [("sysadmin",), ("dbcreator",), ("create_any_db",)], [(int(self.conn.can_create),) * 3]
        elif text.startswith("SELECT @@SPID"):
            self.description, self.rows = [("spid",)], [(55,)]
        elif "sys.dm_exec_requests" in text:
            percent = self.conn.restore_percent
            self.description = [("percent_complete",), ("estimated_completion_time",)]
            self.rows = [(percent, 12500)] if percent is not None else []
        elif "DataGetTool: identity changed" in text:  # 清理功能：核对身份、切单用户、删除在同一条批处理里
            if self.conn.before_drop:  # 模拟「核对之后、删除之前」别的会话动了这个库
                self.conn.before_drop()
            name, database_id, created = params
            current = self.conn.identity(name) if name in self.conn.databases else None
            if current is None or (current[0], current[1][:19]) != (database_id, created):  # 身份按秒比较（见 _drop_statement）
                raise RuntimeError("('42000', \"[42000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]DataGetTool: identity changed (50000)\")")
            if self.conn.drop_then_unreachable:  # DROP 的结果未知，连接随之中断
                self.conn.down = True
                raise RuntimeError(self.conn.error_text)
            self.conn.databases.pop(name, None)
            self.conn.identities.pop(name, None)  # 之后再出现同名库，就是另一个库（身份不同）
            self.conn.single_user.discard(name)
            if self.conn.drop_commits_despite_error:  # 服务器已经删了库，客户端却因为超时收到报错（连接还能用，复查查得到）
                raise RuntimeError(self.conn.error_text)
            self.description, self.rows = [], []
        elif "sys.dm_exec_sessions" in text:
            self.description, self.rows = [("n",)], [(self.conn.sessions.get(params[0] if params else "", 0),)]
        elif text.startswith("ALTER DATABASE") and "SET SINGLE_USER" in text:
            self.description, self.rows = [], []
            self.conn.single_user.add(text.split("[", 1)[1].split("]", 1)[0])
        elif text.startswith("ALTER DATABASE") and "SET MULTI_USER" in text:
            self.description, self.rows = [], []
            self.conn.single_user.discard(text.split("[", 1)[1].split("]", 1)[0])
        elif text.startswith("DROP DATABASE"):
            self.description, self.rows = [], []
            name = text.split("[", 1)[1].split("]", 1)[0]
            if self.conn.drop_then_unreachable:  # DROP 的结果未知，连接随之中断（库里这个库还在，但客户端已经查不到）
                self.conn.down = True
                raise RuntimeError(self.conn.error_text)
            self.conn.databases.pop(name, None)
            self.conn.identities.pop(name, None)  # 之后再出现同名库，就是另一个库（身份不同）
            if self.conn.db_files_owner == name:
                if self.conn.drop_leaves_files:  # 停在 RESTORING 的库被 DROP 后，数据文件可能留在磁盘上
                    self.conn.orphan_files.update(path.lower() for _type, path, _size in self.conn.db_files)
                self.conn.db_files_owner = None
            if self.conn.drop_commits_despite_error:  # 服务器已经删了库，客户端却因为超时收到报错（连接还能用，复查查得到）
                raise RuntimeError(self.conn.error_text)
        elif text.startswith("ALTER DATABASE") and "MODIFY NAME" in text:
            # 把临时库改成目标名：只动元数据，文件和内容不变
            self.description, self.rows = [], []
            staged, name = text.split("[", 1)[1].split("]", 1)[0], text.rsplit("[", 1)[1].split("]", 1)[0]
            self.conn.databases[name] = self.conn.databases.pop(staged)
            if self.conn.db_files_owner == staged:
                self.conn.db_files_owner = name
        elif text.startswith("RESTORE DATABASE"):
            self.description, self.rows = [], []
            self.conn.restored.append(sql)
            self.restoring = text.split("[", 1)[1].split("]", 1)[0]
            moves = re.findall(r"MOVE N'([^']+)' TO N'([^']+)'", text)
            self.conn.db_files = [("LOG" if logical.endswith("_log") else "ROWS", target, 4000 if logical.endswith("_log") else 16000) for logical, target in moves]
            self.conn.db_files_owner = self.restoring
            self.conn.databases[self.restoring] = "RESTORING"
            # 真实服务器上 RESTORE 是异步语句：execute() 在第一条进度消息就返回，要读完全部结果集库才会 ONLINE
            self.pending = self.conn.restore_rounds
            if not self.pending:
                self._restore_done()

    def _restore_done(self):
        self.conn.databases[self.restoring] = self.conn.state_after_restore
        if self.conn.after_restore:  # 模拟「还原期间」别的会话对数据库做的事：在语句返回之前生效
            self.conn.after_restore()

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def nextset(self):
        if not self.pending:
            return False
        self.pending -= 1
        self.conn.nextsets += 1
        if not self.pending:  # 最后一个结果集读完，服务端的 RESTORE 才算做完
            self._restore_done()
        return True


class FakeConn:
    def __init__(self, server_version="16.0.4150.1", fail_on=None, error_text="",
                 default_dirs=("C:\\PgData", "C:\\PgLog"), databases=None, state_after_restore="ONLINE",
                 backup_type="Database", header_extra=None, restore_percent=None, restore_rounds=0,
                 drop_leaves_files=False, file_probe_blind=False, can_create=True, drop_commits_despite_error=False,
                 drop_then_unreachable=False):
        self.server_version = server_version
        self.fail_on = fail_on
        self.error_text = error_text
        self.executed: list[str] = []
        self.closed = False
        self.nextsets = 0  # 通过 nextset() 读完的结果集个数
        self.restore_rounds = restore_rounds  # > 0 时模拟异步 RESTORE：读完全部结果集库才 ONLINE
        self.drop_leaves_files = drop_leaves_files  # DROP DATABASE 后把该库的文件留成磁盘上的孤立文件
        # 直接还原会查的实例状态
        self.default_dirs = default_dirs  # InstanceDefaultDataPath / InstanceDefaultLogPath；老实例是 (None, None)
        self.master_files = [(1, "C:\\MSSQL\\DATA\\master.mdf"), (2, "C:\\MSSQL\\LOG\\mastlog.ldf")]
        self.databases: dict[str, str] = dict(databases or {})  # 库名 → state_desc
        self.state_after_restore = state_after_restore
        self.restored: list[str] = []
        self.restore_percent = restore_percent  # 非 None 时进度轮询返回这个百分比
        self.backup_type = backup_type
        self.backup_guid = "AAAAAAAA-1111-2222-3333-444444444444"  # HEADERONLY 的 BackupSetGUID：同一个备份集不会变
        self.identities: dict[str, tuple] = {}  # 库名 → (database_id, create_date, service_broker_guid)，见 identity()
        self.header_extra: dict = dict(header_extra or {})  # 追加到 HEADERONLY 行末尾的列（FamilyCount / IsDamaged / KeyAlgorithm）
        self.other_files: dict[str, str] = {}  # 属于别的数据库的文件：物理路径 → 库名
        self.orphan_files: set[str] = set()  # 磁盘上存在、但不属于任何数据库的文件（小写）
        data_dir, log_dir = default_dirs[0] or "C:\\MSSQL\\DATA", default_dirs[1] or "C:\\MSSQL\\DATA"
        self.db_files = [("ROWS", data_dir + "\\DB_RY25.mdf", 16000), ("LOG", log_dir + "\\DB_RY25_log.ldf", 4000)]
        self.db_files_owner = "DB_RY25" if "DB_RY25" in self.databases else None  # db_files 登记在哪个库名下（None = 库已不存在）
        self.file_probe_blind = file_probe_blind  # 非 sysadmin 的 SQL 账号：xp_fileexist 不报错，却对任何路径都返回「不存在」
        self.can_create = can_create  # 当前登录能不能建库（sysadmin / dbcreator / CREATE ANY DATABASE）
        self.drop_commits_despite_error = drop_commits_despite_error  # DROP 已在服务器上生效，客户端却收到报错
        self.drop_then_unreachable = drop_then_unreachable  # DROP 的结果未知，连接随之中断
        self.down = False  # 连接是否已中断
        self.after_restore = None  # RESTORE 结束时立刻执行的回调：模拟「还原期间」别的会话对数据库做的改动
        self.sessions = {}  # 库名 → 其它连接数（sys.dm_exec_sessions）
        self.single_user = set()  # 被切成单用户模式的库（清理时断开连接的做法）
        self.before_drop = None  # 删除语句执行前立刻执行的回调：模拟「核对之后、删除之前」别的会话做了改动

    def identity(self, name):
        """同名库的身份：每个「建出来」的库一套新的，删除后再出现就是另一个库。"""
        if name not in self.identities:
            serial = len(self.identities) + 1
            self.identities[name] = (5 + serial, f"2026-11-30 13:56:55.{serial:06d}", f"{"a" * 8}-0000-0000-0000-{serial:012d}")
        return self.identities[name]

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


@pytest.fixture
def fake_pyodbc(monkeypatch):
    state = {"conn": FakeConn()}
    mod = types.ModuleType("pyodbc")
    mod.drivers = lambda: ["SQL Server", "ODBC Driver 17 for SQL Server"]
    mod.connect = lambda conn_str, timeout=0, **kwargs: state["conn"]
    monkeypatch.setitem(sys.modules, "pyodbc", mod)
    return state


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    """「已还原数据库」记录写到临时目录：测试不能在源码目录里留下记录文件。"""
    path = tmp_path / "restored.json"
    monkeypatch.setattr(core, "restored_journal_path", lambda: path)
    return path


def test_header_refuses_old_instance_before_running_restore(tmp_path, fake_instances, fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(server_version="10.50.6000.34")
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    with pytest.raises(core.ToolError) as exc:
        core.query_backup_header(str(p), server=".\\MSSQLSERVER08", instances=[dict(i) for i in FAKE_INSTANCES])
    assert exc.value.code == "SERVER_TOO_OLD"
    assert "SQL Server 2008 R2" in exc.value.message and "SQL Server 2022" in exc.value.message
    assert ".\\MSSQLSERVER22" in exc.value.message  # 告诉用户本机哪个能用
    assert not any("RESTORE" in sql for sql in fake_pyodbc["conn"].executed)


def test_header_refuses_2008_for_2008r2_backup(tmp_path, fake_instances, fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(server_version="10.0.1600.22")
    p = make_tape(tmp_path / "ufdata.bak", code=661)
    with pytest.raises(core.ToolError) as exc:
        core.query_backup_header(str(p), server=".\\SQL08", instances=[dict(SQL_SERVER_2008), dict(FAKE_INSTANCES[0])])
    assert exc.value.code == "SERVER_TOO_OLD"
    assert "需要 SQL Server 2008 R2" in exc.value.message
    assert ".\\MSSQLSERVER08" in exc.value.message
    assert not any("RESTORE" in sql for sql in fake_pyodbc["conn"].executed)


def test_header_success_and_cli_script(tmp_path, fake_instances, fake_pyodbc, capsys):
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    script_out = tmp_path / "out" / "restore.sql"
    rc = cli_main(["header", "--path", str(p), "--server", ".\\MSSQLSERVER22", "--script-out", str(script_out),
                   "--data-dir", "D:\\MSSQL"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True
    assert payload["summary"]["database"] == "DB_RY25"
    assert payload["summary"]["software"] == "SQL Server 2022 (16.0.4150)"
    assert payload["summary"]["backup_start"] == "2026-11-22 18:00:04"
    assert payload["header"][0]["Size"] == 129526784.0
    assert [f["LogicalName"] for f in payload["files"]] == ["DB_RY25", "DB_RY25_log"]
    assert "RESTORE DATABASE [DB_RY25]" in payload["script_text"]  # 不落盘也返回脚本，供工具箱直接展示
    assert "RESTORE DATABASE [DB_RY25]" in script_out.read_text(encoding="utf-8-sig")
    assert "D:\\MSSQL\\DB_RY25.mdf" in script_out.read_text(encoding="utf-8-sig")
    rc = cli_main(["header", "--path", str(p), "--server", ".\\MSSQLSERVER22", "--no-files"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["files"] == [] and "script_text" not in payload


def test_header_translates_3241(tmp_path, fake_instances, fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(fail_on="RESTORE HEADERONLY", error_text=str(
        ('37000', "[37000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]媒体簇格式不正确 (3241) (SQLExecDirectW)")))
    p = make_mssqlbak(tmp_path / "x.bak")
    with pytest.raises(core.ToolError) as exc:
        core.query_backup_header(str(p), server=".\\MSSQLSERVER22")
    assert exc.value.code == "SQL_ERROR" and exc.value.extra["native_code"] == 3241
    assert "Msg 3241" in exc.value.message and "2022" in exc.value.message


def test_cli_header_login_failed_is_json_error(tmp_path, fake_instances, fake_pyodbc, capsys):
    fake_pyodbc["conn"] = None
    mod = sys.modules["pyodbc"]
    mod.connect = lambda conn_str, timeout=0: (_ for _ in ()).throw(
        RuntimeError("('28000', \"[28000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]用户 'X' 登录失败。 (18456) (SQLExecDirectW)\")"))
    p = make_mssqlbak(tmp_path / "x.bak")
    rc = cli_main(["header", "--path", str(p), "--server", ".\\MSSQLSERVER22"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["ok"] is False
    assert payload["error"]["code"] == "SQL_CONNECT_FAILED"
    assert payload["error"]["native_code"] == 18456 and "sa" in payload["error"]["message"]


def test_cli_header_without_compatible_instance(tmp_path, monkeypatch, fake_pyodbc):
    monkeypatch.setattr(core, "list_local_sql_instances", lambda: [dict(i) for i in FAKE_INSTANCES[:2]])
    p = make_mssqlbak(tmp_path / "x.bak")
    rc = cli_main(["header", "--path", str(p)])
    assert rc == 1  # 只有 2008R2 / 2019，读不了 2022 的压缩备份


def test_cli_instances_and_inspect(tmp_path, fake_instances, capsys):
    rc = cli_main(["instances"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and [i["server"] for i in payload["instances"]] == [
        ".\\MSSQLSERVER08", ".\\MSSQLSERVER19", ".\\MSSQLSERVER22"]
    p = make_mssqlbak(tmp_path / "x.bak")
    rc = cli_main(["instances", "--path", str(p)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["compatible_instances"] == [".\\MSSQLSERVER22"]
    rc = cli_main(["inspect", "--path", str(p)])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["format"] == "MSSQLBAK" and payload["backup_type"].startswith("压缩备份")


def test_cli_no_local_instances_still_gives_hints(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(core, "list_local_sql_instances", lambda: [])
    p = make_mssqlbak(tmp_path / "x.bak")
    payload = json.loads((cli_main(["inspect", "--path", str(p)]), capsys.readouterr().out)[1])
    assert "未发现已安装的 SQL Server 实例" in "\n".join(payload["hints"])
    assert "Express" in "\n".join(payload["hints"])


# ─── 直接还原（假 pyodbc）──────────────────────────────────────────────────────

INSTANCES = lambda: [dict(i) for i in FAKE_INSTANCES]  # noqa: E731


@pytest.mark.parametrize("conn_kwargs, code", [
    ({"backup_type": "Differential Database"}, "NOT_FULL_BACKUP"),
    ({"header_extra": {"KeyAlgorithm": "AES_256"}}, "ENCRYPTED_BACKUP"),
    ({"header_extra": {"IsDamaged": True}}, "DAMAGED_BACKUP"),
    ({"header_extra": {"FamilyCount": 2}}, "STRIPED_BACKUP"),
])
def test_plan_restore_refuses_what_it_cannot_do(tmp_path, fake_pyodbc, conn_kwargs, code):
    # 差异 / 日志、加密、损坏、条带：只拒绝并说明，绝不能带病执行
    fake_pyodbc["conn"] = FakeConn(**conn_kwargs)
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    with pytest.raises(core.ToolError) as exc:
        core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert exc.value.code == code
    assert not any(sql.startswith("RESTORE DATABASE") for sql in fake_pyodbc["conn"].executed)


def test_truncated_backup_is_reported_as_unreadable_not_as_another_backup_type(tmp_path, fake_pyodbc):
    # 实测：被截断的备份，HEADERONLY 照样返回一行，只是备份类型等字段是空的 —— 不能说成「备份类型是 None」
    conn = fake_pyodbc["conn"]
    conn.backup_type = None
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    with pytest.raises(core.ToolError) as exc:
        core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert exc.value.code == "BACKUP_UNREADABLE" and "被截断或损坏" in exc.value.message
    assert not conn.restored


def test_plan_restore_only_reads_and_never_writes(tmp_path, fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert plan["database"] == "DB_RY25" and plan["data_dir"] == "C:\\PgData" and plan["log_dir"] == "C:\\PgLog"
    assert plan["exists"] is True and plan["existing_state"] == "ONLINE" and plan["replace"] is False
    assert [m["target"] for m in plan["files"]] == ["C:\\PgData\\DB_RY25.mdf", "C:\\PgLog\\DB_RY25_log.ldf"]
    assert "REPLACE" not in plan["statement"] and "RECOVERY, STATS = 10" in plan["statement"]
    assert "MOVE N'DB_RY25' TO N'C:\\PgData\\DB_RY25.mdf'" in plan["statement"]
    assert plan["warnings"] and "DB_RY25" in plan["warnings"][0]  # 同名库已存在且未授权覆盖 → 方案里就要提示
    assert not any(sql.startswith("RESTORE DATABASE") for sql in fake_pyodbc["conn"].executed)


def test_plan_restore_falls_back_to_master_dirs(tmp_path, fake_pyodbc):
    # 2012 以前的实例没有 InstanceDefault*Path：退回 master 数据文件所在目录
    fake_pyodbc["conn"] = FakeConn(default_dirs=(None, None))
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert (plan["data_dir"], plan["log_dir"]) == ("C:\\MSSQL\\DATA", "C:\\MSSQL\\LOG")


def test_plan_restore_puts_the_log_next_to_the_data_when_only_a_data_dir_is_given(tmp_path, fake_pyodbc):
    # 和生成的脚本一致：只指定数据目录时日志也落在那里，不会一半在指定目录、一半在实例默认目录
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", data_dir="D:\\Restores", instances=INSTANCES())
    assert (plan["data_dir"], plan["log_dir"]) == ("D:\\Restores", "D:\\Restores")
    assert [m["target"] for m in plan["files"]] == ["D:\\Restores\\DB_RY25.mdf", "D:\\Restores\\DB_RY25_log.ldf"]
    only_log = core.plan_restore(str(p), server=".\\MSSQLSERVER22", log_dir="D:\\Restores", instances=INSTANCES())
    assert (only_log["data_dir"], only_log["log_dir"]) == ("C:\\PgData", "D:\\Restores")  # 只指定日志目录：数据用实例默认目录


def test_execute_restore_refuses_existing_db_without_replace(tmp_path, fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "DB_EXISTS" and exc.value.extra["existing_state"] == "ONLINE"
    assert not fake_pyodbc["conn"].restored


def test_execute_restore_never_drops_or_replaces_without_an_existing_db(tmp_path, fake_pyodbc):
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    conn = fake_pyodbc["conn"]
    kwargs = dict(server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    plan = core.plan_restore(str(p), **kwargs)
    assert plan["replace"] is False and "REPLACE" not in plan["statement"] and plan["replace_mode"] is None
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["state"] == "ONLINE" and result["replaced"] is False and result["dropped"] is False
    assert "REPLACE" not in result["statement"] and "NORECOVERY" not in result["statement"]
    assert conn.databases == {"DB_RY25": "ONLINE"}  # 即使带了 --replace，同名库不存在时什么都不删
    assert not any(sql.startswith("DROP DATABASE") for sql in conn.executed)
    assert [f["type"] for f in result["files"]] == ["ROWS", "LOG"] and result["files"][0]["size_mb"] == 125.0
    assert conn.closed is True


def test_execute_restore_overwrites_in_place_when_targets_are_the_old_db_files(tmp_path, fake_pyodbc):
    # 最常见的覆盖：同名库、文件位置不变。一条带 REPLACE 的语句原地覆盖，不先 DROP ——
    # 实测备份打不开（Msg 3201）/ 读不下去（Msg 3287）时服务器在改写文件之前就中止，旧库不受影响；先 DROP 就把旧库提前删了
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files.append(("ROWS", "C:\\PgData\\DB_RY25_extra.ndf", 8000))  # 旧库多出来的文件：备份里没有
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace"] is True and plan["replace_mode"] == "in-place" and "REPLACE" in plan["statement"]
    conn.executed.clear()
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["replaced"] is True and result["dropped"] is False
    assert result["replace_mode"] == "in-place"
    steps = [" ".join(sql.split()[:2]) for sql in conn.executed if sql.startswith(("DROP DATABASE", "RESTORE"))]
    assert steps == ["RESTORE HEADERONLY", "RESTORE FILELISTONLY", "RESTORE DATABASE"]  # 动旧库之前让服务器把备份再读一遍；没有 DROP
    assert "REPLACE" in result["statement"] and "NORECOVERY" not in result["statement"]
    assert any("不再使用它们" in note and "C:\\PgData\\DB_RY25_extra.ndf" in note for note in result["warnings"])
    assert conn.databases == {"DB_RY25": "ONLINE"} and conn.closed is True


def test_execute_restore_stages_the_restore_before_dropping_the_old_db(tmp_path, fake_pyodbc):
    # 落点换了目录（或旧库文件布局不同）：REPLACE 会跳过「目标文件已存在」的检查，不能用。
    # 先把备份完整还原成一个临时库名的库，确认 ONLINE 之后再删除旧库、把新库改名 —— 备份有问题时旧库还在
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000), ("LOG", "D:\\Old\\DB_RY25_log.ldf", 4000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace"] is True and plan["replace_mode"] == "staged" and "REPLACE" not in plan["statement"]
    assert plan["target"]["state"] == "ONLINE" and plan["backup"]["logical"] == ["DB_RY25", "DB_RY25_log"]
    conn.executed.clear()
    result = core.execute_restore(plan)
    assert result["replaced"] is True and result["dropped"] is True and result["replace_mode"] == "staged"
    assert result["database"] == "DB_RY25" and result["state"] == "ONLINE"
    staged = conn.restored[0].split("[", 1)[1].split("]", 1)[0]
    assert staged.startswith("DB_RY25__restoring_") and "REPLACE" not in conn.restored[0]
    steps = [sql.split("[", 1)[0].strip() for sql in conn.executed if sql.startswith(("DROP DATABASE", "RESTORE DATABASE", "ALTER DATABASE"))]
    assert steps == ["RESTORE DATABASE", "DROP DATABASE", "ALTER DATABASE"]  # 先完整还原，再删除旧库，最后改名：顺序不能反
    assert conn.databases == {"DB_RY25": "ONLINE"} and conn.closed is True  # 临时库已经改成目标名，实例上没留下别的库


def test_execute_restore_keeps_both_databases_when_the_old_db_cannot_be_dropped(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]  # 落点换了目录 → 先还原成临时库
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    conn.fail_on = "DROP DATABASE"  # 例如还有程序连着旧库（Msg 3702）
    conn.error_text = "('37000', \"[Microsoft][ODBC Driver 17 for SQL Server][SQL Server]无法删除数据库，因为该数据库当前正在使用 (3702)\")"
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["dropped"] is False
    assert exc.value.extra["state_after_failure"] == "ONLINE" and exc.value.extra["staged"].startswith("DB_RY25__restoring_")
    assert "旧库原样保留" in exc.value.message and "没有数据丢失" in exc.value.message and "3702" in exc.value.message
    assert "MODIFY NAME" in exc.value.message  # 告诉用户怎么不重新还原、把剩下的两步做完
    assert conn.databases["DB_RY25"] == "ONLINE" and len(conn.restored) == 1  # 旧库没动；完整还原出来的临时库也留着


def test_execute_restore_finishes_the_swap_when_the_drop_took_effect_despite_the_error(tmp_path, fake_pyodbc):
    # 服务器已经删了旧库，客户端却因为断连 / 超时收到报错：复查发现旧库确实没了，就按实际情况把改名做完
    conn = fake_pyodbc["conn"] = FakeConn(
        databases={"DB_RY25": "ONLINE"}, drop_commits_despite_error=True,
        error_text="('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")",
    )
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["dropped"] is True and result["state"] == "ONLINE"
    assert conn.databases == {"DB_RY25": "ONLINE"} and conn.closed is True


def test_execute_restore_says_so_when_it_cannot_tell_whether_the_old_db_survived(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"] = FakeConn(
        databases={"DB_RY25": "ONLINE"}, drop_then_unreachable=True,
        error_text="('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")",
    )
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    conn.executed.clear()
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["dropped"] is None  # 说不准旧库在不在，就不能说「没删」
    assert exc.value.extra["state_after_failure"] is None and exc.value.extra["present"] is None
    assert "无法确认" in exc.value.message and "原样保留" not in exc.value.message and "没有丢失" in exc.value.message
    assert "MODIFY NAME" in exc.value.message
    assert len(conn.restored) == 1 and conn.closed is True  # 备份已经完整还原成临时库：新数据没丢，剩下的事报错里写清楚了


def test_execute_restore_result_keeps_its_shape_when_the_final_file_query_fails(tmp_path, fake_pyodbc):
    # 还原已经成功，只是最后附带的文件清单查询失败：结果字段必须和正常时一致（界面按 type / path / size_mb 取值）
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    conn.fail_on = lambda sql, params: "sys.master_files WHERE database_id = DB_ID" in sql
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["state"] == "ONLINE"
    assert [(item["type"], item["path"], "size_mb" in item) for item in result["files"]] == [
        ("ROWS", "C:\\PgData\\DB_RY25.mdf", True),
        ("LOG", "C:\\PgLog\\DB_RY25_log.ldf", True),
    ]


def test_execute_restore_rechecks_the_old_db_right_before_dropping_it(tmp_path, fake_pyodbc):
    # 临时库可能还原了几十分钟：期间同名库被别人删除重建过，里面是另一份数据 —— 删除之前必须再核对一次
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]  # 落点换了目录 → 先还原成临时库
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")

    def recreate():  # 另一个会话：删除后重建了同名库（身份不同）
        conn.databases.pop("DB_RY25")
        conn.identities.pop("DB_RY25")
        conn.databases["DB_RY25"] = "ONLINE"

    conn.after_restore = recreate
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "TARGET_CHANGED" and "在还原期间被删除重建过" in exc.value.message and "没有丢失" in exc.value.message
    assert exc.value.extra["dropped"] is False and exc.value.extra["staged"].startswith("DB_RY25__restoring_")
    assert conn.databases["DB_RY25"] == "ONLINE" and exc.value.extra["staged"] in conn.databases  # 新旧两份都留着
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in conn.executed) and conn.closed is True


def test_execute_restore_only_renames_when_the_old_db_vanished_during_the_restore(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    conn.after_restore = lambda: (conn.databases.pop("DB_RY25"), conn.identities.pop("DB_RY25"))  # 别人已经把它删了：目标名空出来了
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["dropped"] is True and conn.databases == {"DB_RY25": "ONLINE"}
    assert not any(sql.startswith("DROP DATABASE") for sql in conn.executed) and any("MODIFY NAME" in sql for sql in conn.executed)


def test_execute_restore_keeps_both_databases_when_the_new_db_cannot_be_checked_after_the_restore(tmp_path, fake_pyodbc):
    # 新库还原完、核对它是否 ONLINE 的那一刻连接出问题：说不准新库完不完整，就不能删旧库
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")

    def cut():
        conn.fail_on = "FROM sys.databases WHERE name"
        conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"

    conn.after_restore = cut
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_VERIFY_FAILED" and exc.value.extra["stage"] == "verify" and "没能确认" in exc.value.message
    assert exc.value.extra["dropped"] is False and exc.value.extra["staged"].startswith("DB_RY25__restoring_")
    assert conn.databases["DB_RY25"] == "ONLINE" and exc.value.extra["staged"] in conn.databases
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in conn.executed)


def test_execute_restore_keeps_both_databases_when_the_old_db_cannot_be_checked_before_the_drop(tmp_path, fake_pyodbc):
    # 新库已确认 ONLINE，删除旧库之前再核对身份时连接出问题：说不准旧库现在是不是方案里的那一个，就不能删它
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")

    def cut():  # 只让「查旧库身份」的那一次查询失败：临时库的 ONLINE 核对已经过去了
        conn.fail_on = lambda sql, params: "sys.databases WHERE name" in sql and bool(params) and params[0] == "DB_RY25"
        conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"

    conn.after_restore = cut
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["stage"] == "check" and exc.value.extra["present"] is None
    assert "没能确认" in exc.value.message and "没有数据丢失" in exc.value.message and "MODIFY NAME" in exc.value.message
    assert conn.databases["DB_RY25"] == "ONLINE" and exc.value.extra["staged"] in conn.databases
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in conn.executed) and conn.closed is True


def test_execute_restore_reports_the_finished_swap_when_the_final_check_fails(tmp_path, fake_pyodbc):
    # 改名已经被服务器接受，事后查状态的连接却断了：不能让原始驱动异常盖过「旧库已删、新库已改名」这个事实
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    armed: list[str] = []

    def after_rename(sql, params):  # 改名之后再断
        if "MODIFY NAME" in sql:
            armed.append("yes")
            return False
        return bool(armed)

    def cut():
        conn.fail_on = after_rename
        conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"

    conn.after_restore = cut
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_VERIFY_FAILED" and exc.value.extra["stage"] == "after_swap" and exc.value.extra["dropped"] is True
    assert "已删除" in exc.value.message and "改名为" in exc.value.message and "没能确认" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and "MODIFY NAME" in " ".join(conn.executed)


def test_execute_restore_stops_when_the_real_world_no_longer_matches_the_confirmed_plan(tmp_path, fake_pyodbc):
    # 确认的是「先还原成临时库、成功后再删除旧库」；确认之后旧库文件布局变了，执行时会变成带 REPLACE 的原地覆盖 ——
    # 那是另一种操作，不能悄悄换过来
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000), ("LOG", "D:\\Old\\DB_RY25_log.ldf", 4000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace_mode"] == "staged"
    conn.db_files = [("ROWS", "C:\\PgData\\DB_RY25.mdf", 16000), ("LOG", "C:\\PgLog\\DB_RY25_log.ldf", 4000)]  # 另一个会话把旧库的文件挪到了方案里的落点
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "PLAN_CHANGED" and "没有改动任何数据库" in exc.value.message
    assert exc.value.extra["planned_mode"] == "staged" and exc.value.extra["actual_mode"] == "in-place"
    assert conn.databases == {"DB_RY25": "ONLINE"} and not conn.restored and conn.closed is True


def test_execute_restore_rereads_the_backup_before_touching_the_old_db(tmp_path, fake_pyodbc):
    # GUI 里方案可能放了几分钟：这期间备份被移走，必须在动旧库之前发现
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    conn.fail_on = "RESTORE HEADERONLY"
    conn.error_text = "('42000', \"[42000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]无法打开备份设备 'D:\\x.bak'。设备出现错误或设备脱机 (3201)\")"
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "BACKUP_UNREADABLE" and "没有改动任何数据库" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and not conn.restored
    assert not any(sql.startswith("DROP DATABASE") for sql in conn.executed)


def test_execute_restore_refuses_to_start_when_the_login_cannot_create_databases(tmp_path, fake_pyodbc):
    # 只有这个库的权限、没有建库权限的账号：先还原成临时库这一步就走不通，在动任何东西之前中止
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"}, can_create=False)
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "PERMISSION_DENIED" and "没有改动任何数据库" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and not conn.restored
    assert not any(sql.startswith("DROP DATABASE") for sql in conn.executed)


@pytest.mark.parametrize("same_layout, dropped, needle", [
    (True, False, "仍是 ONLINE"),  # 原地覆盖：服务器在改写文件之前就中止，旧库还在
    (False, False, "没有被改动"),  # 先还原到临时库：失败的时候旧库根本还没被碰
])
def test_execute_restore_reports_the_real_state_after_a_failed_restore(tmp_path, fake_pyodbc, same_layout, dropped, needle):
    conn = fake_pyodbc["conn"] = FakeConn(
        databases={"DB_RY25": "ONLINE"}, fail_on="RESTORE DATABASE",
        error_text="('42000', \"[42000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]文件无法创建 (3154)\")",
    )
    if not same_layout:
        conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000), ("LOG", "D:\\Old\\DB_RY25_log.ldf", 4000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["dropped"] is dropped
    assert needle in exc.value.message and conn.closed is True
    assert conn.databases == {"DB_RY25": "ONLINE"}  # 换目录的情况下没有留下临时库，实例上只有原来的库


def test_execute_restore_refuses_when_the_same_named_db_was_recreated_after_the_plan(tmp_path, fake_pyodbc):
    # 方案是对「当时那个库」确认的；之后同名库被删除重建，里面是另一份数据，不能照着旧方案覆盖
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace_mode"] == "in-place"
    conn.identities["DB_RY25"] = (77, "2026-12-18 20:00:00.0000000", "bbbbbbbb-0000-0000-0000-000000000077")
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "TARGET_CHANGED" and "被删除重建过" in exc.value.message
    assert "没有改动任何数据库" in exc.value.message and conn.databases == {"DB_RY25": "ONLINE"} and not conn.restored


def test_execute_restore_refuses_when_the_db_only_appeared_after_the_plan(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace"] is False and plan["target"] is None
    conn.databases["DB_RY25"] = "ONLINE"  # 出方案之后别人才建的库
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan, replace=True)  # 即使在这里强行授权覆盖也不行
    assert exc.value.code == "TARGET_CHANGED" and "出方案之后才出现" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and not conn.restored


@pytest.mark.parametrize("change, label", [
    ({"backup_guid": "BBBBBBBB-1111-2222-3333-444444444444"}, "备份集 ID"),  # 同一路径上被换成了另一份备份
    ({"backup_type": "Differential Database"}, "备份类型"),
])
def test_execute_restore_refuses_when_the_backup_file_changed_after_the_plan(tmp_path, fake_pyodbc, change, label):
    # 备份任务、同步程序会在同一路径上换文件：换上来的备份照样读得了，但不是用户确认要还原的那一份
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    for key, value in change.items():
        setattr(conn, key, value)
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "BACKUP_CHANGED" and label in exc.value.message
    assert "没有改动任何数据库" in exc.value.message and conn.databases == {} and not conn.restored


def test_staged_restore_that_stops_halfway_leaves_the_old_db_alone(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"}, state_after_restore="RESTORING")
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    staged = conn.restored[0].split("[", 1)[1].split("]", 1)[0]
    assert exc.value.code == "RESTORE_INCOMPLETE" and "没有被改动" in exc.value.message and staged in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE", staged: "RESTORING"}  # 旧库没动；停在半路的临时库留着让人看，报错里说了怎么处理


def test_staged_restore_says_where_the_finished_data_is_when_the_rename_fails(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"}, fail_on="MODIFY NAME")
    conn.db_files = [("ROWS", "D:\\Old\\DB_RY25.mdf", 16000)]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    staged = conn.restored[0].split("[", 1)[1].split("]", 1)[0]
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["dropped"] is True and exc.value.extra["staged"] == staged
    assert "还原结果没有丢" in exc.value.message and f"目前完整的库是 {staged}" in exc.value.message
    assert conn.databases == {staged: "ONLINE"}  # 旧库已删除，完整的新库还在，只是还顶着临时名


def test_unfinished_disk_check_is_reported_not_hidden(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    conn.fail_on = "xp_fileexist"  # 账号没有权限执行：不能悄悄当成「磁盘上没有同名文件」
    conn.error_text = "('42000', \"[Microsoft][ODBC Driver 17 for SQL Server][SQL Server]拒绝了对象 'xp_fileexist' 的 EXECUTE 权限 (229)\")"
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert "xp_fileexist" in plan["files_check_error"]
    assert any("没能检查目标目录" in warning and "拒绝还原" in warning for warning in plan["warnings"])
    result = core.execute_restore(plan)  # 语句不带 REPLACE：磁盘上多出来的文件由服务器自己拦（Msg 3142），不会被覆盖
    assert result["ok"] is True and "REPLACE" not in result["statement"]
    assert any("没能核对目标目录" in note for note in result["warnings"])  # 执行结果里也要留着这句话


def test_blind_file_probe_is_recognized_and_reported(tmp_path, fake_pyodbc):
    # 实测：非 sysadmin 的 SQL 登录调用 xp_fileexist 不报错，却对任何路径都返回 0 —— 不自检就会被当成「磁盘上没有同名文件」
    conn = fake_pyodbc["conn"] = FakeConn(file_probe_blind=True)
    conn.orphan_files = {"c:\\pgdata\\db_ry25.mdf"}
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    assert "探测不到服务端磁盘" in plan["files_check_error"]
    assert any("没能检查目标目录" in warning and "拒绝还原" in warning for warning in plan["warnings"])
    result = core.execute_restore(plan)
    assert result["ok"] is True and "REPLACE" not in result["statement"]
    assert any("没能核对目标目录" in note for note in result["warnings"])


def test_execute_restore_waits_until_the_server_is_done(tmp_path, fake_pyodbc):
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    conn = fake_pyodbc["conn"]
    conn.restore_rounds = 9  # 真实服务器上 execute() 在第一条进度消息就返回：读完 9 条进度之后库才 ONLINE
    result = core.execute_restore(core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES()))
    assert conn.nextsets == 9 and conn.closed is True
    assert result["state"] == "ONLINE" and result["ok"] is True  # 提前收工会把还在 RESTORING 的库报成还原失败


def test_execute_restore_writes_new_files_when_a_target_overlaps_the_old_db(tmp_path, fake_pyodbc):
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    conn = fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "RESTORING"})  # 上次还原中断留下的库
    # 旧库的数据文件正好是这次的落点之一，日志文件在别的目录：落点不全是旧库的文件，走临时库
    conn.db_files = [("ROWS", "C:\\PgData\\DB_RY25.mdf", 16000), ("LOG", "D:\\Old\\DB_RY25_log.ldf", 4000)]
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    assert plan["replace_mode"] == "staged"
    assert [move["target"] for move in plan["files"]] == ["C:\\PgData\\DB_RY25_DB_RY25.mdf", "C:\\PgLog\\DB_RY25_log.ldf"]
    assert any("落点 C:\\PgData\\DB_RY25.mdf 是同名库现有的文件" in warning for warning in plan["warnings"])
    conn.executed.clear()
    result = core.execute_restore(plan)
    assert result["ok"] is True and result["dropped"] is True and "REPLACE" not in result["statement"]
    assert [item["path"] for item in result["files"]] == ["C:\\PgData\\DB_RY25_DB_RY25.mdf", "C:\\PgLog\\DB_RY25_log.ldf"]
    assert steps_of(conn) == ["RESTORE DATABASE", "DROP DATABASE", "ALTER DATABASE"]
    # 临时库还原的时候旧库还在，它的文件一个都没被写过；旧库状态不是 ONLINE，提醒它的文件可能留在磁盘上
    assert any("可能没有随删除而去" in note and "C:\\PgData\\DB_RY25.mdf" in note for note in result["warnings"])
    assert conn.databases == {"DB_RY25": "ONLINE"}


def steps_of(conn):
    return [sql.split("[", 1)[0].strip() for sql in conn.executed if sql.startswith(("DROP DATABASE", "RESTORE DATABASE", "ALTER DATABASE"))]


@pytest.mark.parametrize("conn_kwargs, code", [
    ({"state_after_restore": "RESTORING"}, "RESTORE_INCOMPLETE"),
    ({"fail_on": "RESTORE DATABASE",
      "error_text": "('37000', \"[Microsoft][ODBC Driver 17 for SQL Server][SQL Server]文件无法创建 (3154)\")"}, "RESTORE_FAILED"),
])
def test_execute_restore_reports_failure(tmp_path, fake_pyodbc, conn_kwargs, code):
    fake_pyodbc["conn"] = FakeConn(**conn_kwargs)
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == code
    assert fake_pyodbc["conn"].closed is True  # 失败也要把连接关掉


def test_watch_restore_reports_progress(fake_pyodbc):
    fake_pyodbc["conn"] = FakeConn(restore_percent=42.0)
    stop, seen = threading.Event(), []
    core._watch_restore(
        "DRIVER={x};PWD=secret", 55, stop,
        lambda percent, eta: (seen.append((percent, eta)), stop.set()), interval=0.01,
    )
    assert seen == [(42.0, 12.5)]  # 毫秒 → 秒


def test_cli_restore_plan_then_execute(tmp_path, fake_instances, fake_pyodbc, capsys):
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    conn = fake_pyodbc["conn"]
    rc = cli_main(["restore", "--path", str(p), "--server", ".\\MSSQLSERVER22"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["ok"] is True and payload["executed"] is False  # 不加 --yes 只出方案
    assert payload["database"] == "DB_RY25" and "REPLACE" not in payload["statement"]
    assert not conn.restored
    rc = cli_main(["restore", "--path", str(p), "--server", ".\\MSSQLSERVER22", "--yes", "--progress",
                   "--db-name", "Restored_RY25"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert rc == 0 and payload["executed"] is True and payload["state"] == "ONLINE"
    assert payload["database"] == "Restored_RY25" and set(conn.databases) == {"Restored_RY25"}
    assert captured.out.count("\n") == 1  # stdout 永远只有一行 JSON，进度只走 stderr
    rc = cli_main(["restore", "--path", str(p), "--server", ".\\MSSQLSERVER22", "--yes",
                   "--db-name", "Restored_RY25"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["error"]["code"] == "DB_EXISTS"  # 同名库已存在且没带 --replace：拒绝，退出码 1


def test_gui_restore_is_opt_in():
    import time
    import tkinter as tk

    for attempt in range(6):  # 同一进程里反复创建 Tk 偶发读不了 init.tcl（环境问题）：稍等重试
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            if attempt == 5:
                pytest.skip("tkinter 不可用")
            time.sleep(0.5)
    root.withdraw()
    try:
        from DataGetTool import DataGetTool

        app = DataGetTool(root)
        assert app.restore_var.get() is False  # 默认关闭：直接还原必须由用户主动勾选
        app.progress.config(mode="determinate", value=60)
        app._finish()
        assert str(app.progress.cget("mode")) == "indeterminate" and not app._sql_session
    finally:
        root.destroy()


# ─── 清理已还原数据库 ─────────────────────────────────────────────────────────

def _restored(tmp_path, fake_pyodbc, **kwargs) -> dict:
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES(), **kwargs)
    return core.execute_restore(plan, auth="sql", user="sa", password="Secret#2026")


def test_successful_restore_is_recorded_without_the_password(tmp_path, fake_pyodbc, journal):
    result = _restored(tmp_path, fake_pyodbc)
    assert result["recorded"] is True and journal.exists()
    entry = core.load_restored_journal()[0]
    assert (entry["engine"], entry["server"], entry["database"], entry["user"], entry["auth"]) == (
        "sqlserver", ".\\MSSQLSERVER22", "DB_RY25", "sa", "sql",
    )
    assert entry["source"].endswith("DB_RY25.bak") and entry["replaced"] is False
    assert "Secret#2026" not in journal.read_text(encoding="utf-8")  # 记录文件里不放密码
    _restored(tmp_path, fake_pyodbc, replace=True)  # 同一个库再还原一次：还是一条，只更新
    assert len(core.load_restored_journal()) == 1 and core.load_restored_journal()[0]["replaced"] is True
    assert core.restored_servers() == [{"engine": "sqlserver", "server": ".\\MSSQLSERVER22", "label": "SQL Server  .\\MSSQLSERVER22"}]
    assert [item["database"] for item in core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22")] == ["DB_RY25"]
    assert core.restored_entries_for("sqlserver", ".\\SQL08") == []  # 别的实例上看不到这条记录


def test_failed_restore_leaves_no_record(tmp_path, fake_pyodbc, journal):
    fake_pyodbc["conn"] = FakeConn(databases={"DB_RY25": "ONLINE"})
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    plan = core.plan_restore(str(p), server=".\\MSSQLSERVER22", instances=INSTANCES())
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "DB_EXISTS" and core.load_restored_journal() == [] and not journal.exists()


def test_drop_only_touches_databases_the_tool_restored(tmp_path, fake_pyodbc, journal):
    conn = fake_pyodbc["conn"]
    conn.databases["someone_elses"] = "ONLINE"
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database({"engine": "sqlserver", "server": ".\\MSSQLSERVER22", "database": "someone_elses"})
    assert exc.value.code == "NOT_RECORDED" and conn.databases == {"someone_elses": "ONLINE"} and conn.executed == []
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    with pytest.raises(core.ToolError) as exc:  # 记录里的服务器被换成了别的实例：也不算
        core.drop_restored_database({"engine": "sqlserver", "server": ".\\SQL08", "database": "DB_RY25"})
    assert exc.value.code == "NOT_RECORDED" and conn.executed == []
    assert conn.databases == {"DB_RY25": "ONLINE", "someone_elses": "ONLINE"}


def test_check_reports_what_is_still_on_the_server(tmp_path, fake_pyodbc, journal, monkeypatch):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.sessions["DB_RY25"] = 3
    core.record_restored("sqlserver", ".\\MSSQLSERVER22", "gone_db", "x.bak")
    conn.executed.clear()
    rows = core.check_restored_databases(core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22"))
    assert {item["database"]: (item["state"], item["connections"]) for item in rows} == {"DB_RY25": ("ONLINE", 3), "gone_db": (None, 0)}
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE", "RESTORE")) for sql in conn.executed)  # 只看不动

    def offline(*_args, **_kwargs):
        raise core.ToolError("SQL_CONNECT_FAILED", "无法连接 .\\MSSQLSERVER22：连接失败。")

    monkeypatch.setattr(core, "_connect_sql", offline)
    rows = core.check_restored_databases(core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22"))
    assert all("无法连接" in item["check_error"] for item in rows) and "state" not in rows[0]


def test_drop_removes_the_database_and_its_record(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.databases["keep_me"] = "ONLINE"
    conn.executed.clear()
    result = core.drop_restored_database(core.load_restored_journal()[0], password="x")
    assert result["ok"] is True and result["dropped"] is True and "已删除" in result["message"]
    assert conn.databases == {"keep_me": "ONLINE"} and core.load_restored_journal() == []
    batch = [sql for sql in conn.executed if "DROP DATABASE [DB_RY25]" in sql]
    assert len(batch) == 1 and batch[0].startswith("SET XACT_ABORT ON") and "SINGLE_USER" not in batch[0]  # 核对身份和删除在同一条批处理里
    assert "CONVERT(varchar(19), create_date, 120) = ?" in batch[0] and conn.timeout >= 600  # 建库时间按秒比；删库语句有上限，不会无限期等
    assert batch[0].index("RAISERROR") < batch[0].index("ELSE") < batch[0].index("DROP DATABASE")  # 删除在 ELSE 块里：核对没过就一句都不执行
    assert conn.closed is True


def test_drop_of_a_database_that_is_already_gone_only_clears_the_record(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.databases.clear()
    conn.executed.clear()
    result = core.drop_restored_database(core.load_restored_journal()[0])
    assert result["ok"] is True and result["dropped"] is False and result["existed"] is False and "已经不存在" in result["message"]
    assert "记录已清除" in result["message"] and core.load_restored_journal() == []
    assert not any("DROP DATABASE" in sql for sql in conn.executed)


def test_drop_waits_while_other_connections_are_using_the_database(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.sessions["DB_RY25"] = 2
    conn.executed.clear()
    entry = core.load_restored_journal()[0]
    result = core.drop_restored_database(entry)
    assert result["ok"] is False and result["code"] == "DB_IN_USE" and result["connections"] == 2
    assert "正被 2 个连接使用" in result["message"] and "没有删除" in result["message"]
    assert conn.databases == {"DB_RY25": "ONLINE"} and len(core.load_restored_journal()) == 1
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in conn.executed)
    result = core.drop_restored_database(entry, force=True)  # 明确同意断开连接：先切单用户，再删
    assert result["ok"] is True and result["dropped"] is True and result["forced"] is True
    batch = [sql for sql in conn.executed if "DROP DATABASE [DB_RY25]" in sql]
    assert len(batch) == 1  # 核对身份 → 切单用户 → 删除：一条批处理里按顺序做完，中间没有别人插进来的空当
    assert batch[0].index("DataGetTool: identity changed") < batch[0].index("SET SINGLE_USER WITH ROLLBACK IMMEDIATE") < batch[0].index("DROP DATABASE")
    assert conn.databases == {} and conn.single_user == set() and core.load_restored_journal() == []


def test_drop_failure_puts_the_database_back_in_multi_user_mode(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.sessions["DB_RY25"] = 1
    conn.fail_on = "DROP DATABASE"  # 例如还有别的会话拉住了这个库
    conn.error_text = "('42000', \"[42000] [Microsoft][ODBC Driver 17 for SQL Server][SQL Server]无法删除数据库，因为该数据库当前正在使用 (3702)\")"
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0], force=True)
    assert exc.value.code == "DROP_FAILED" and exc.value.extra["dropped"] is False and "3702" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and conn.single_user == set() and len(core.load_restored_journal()) == 1


def test_drop_checks_the_server_when_the_statement_reports_an_error(tmp_path, fake_pyodbc, journal):
    # 服务器已经删了库，客户端却因为断连收到报错：复核之后如实报告「已经删除」
    conn = fake_pyodbc["conn"] = FakeConn(drop_commits_despite_error=True)
    conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    result = core.drop_restored_database(core.load_restored_journal()[0])
    assert result["dropped"] is True and "复核确认库已经不存在" in result["message"] and "10054" in result["message"]
    assert conn.databases == {} and core.load_restored_journal() == []


def test_drop_says_so_when_it_cannot_confirm_the_result(tmp_path, fake_pyodbc, journal):
    conn = fake_pyodbc["conn"] = FakeConn()
    conn.drop_then_unreachable = True  # DROP 语句执行后连接就断了，出错后的复查也连不上
    conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0])
    assert exc.value.code == "DROP_FAILED" and exc.value.extra["dropped"] is None
    assert "无法确认" in exc.value.message and "没有被删除" not in exc.value.message
    assert len(core.load_restored_journal()) == 1  # 说不准就保留记录：库还在的话可以再清理一次


def test_cleanup_uses_the_one_login_the_password_was_asked_for(tmp_path, fake_pyodbc, journal, monkeypatch):
    # 窗口里按一套账号问了一次密码：这台服务器上的库都用它去查、去删，而不是各条记录还原时的账号
    _restored(tmp_path, fake_pyodbc)  # 记录里的账号：sql / sa
    entries = core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22")
    seen: list[tuple] = []
    real = core._connect_sql

    def spy(server, auth="windows", user="", password="", *args, **kwargs):
        seen.append((auth, user, password))
        return real(server, auth, user, password, *args, **kwargs)

    monkeypatch.setattr(core, "_connect_sql", spy)
    rows = core.check_restored_databases(entries, password="pw2", auth="windows", user="")
    result = core.drop_restored_database(entries[0], password="pw2", auth="windows", user="")
    assert rows[0]["state"] == "ONLINE" and result["dropped"] is True and seen
    assert set(seen) == {("windows", "", "pw2")}  # 不带覆盖参数时才会用记录里的 sql / sa


def test_drop_refuses_a_same_named_database_that_is_not_the_one_the_tool_restored(tmp_path, fake_pyodbc, journal):
    # 还原之后有人把这个库删除重建过：里面是另一份数据，名字一样也不能删
    conn = fake_pyodbc["conn"]
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    conn.identities.pop("DB_RY25")  # 删除重建：database_id / create_date / service_broker_guid 都变了
    conn.identity("some_other_db")  # 假件按顺序编号：先让别的库占掉原来的编号，重建出来的身份才和原来不同
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0])
    assert exc.value.code == "DB_IDENTITY_MISMATCH" and "不是本工具当时还原的那一个" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and not any(sql.startswith("DROP DATABASE") for sql in conn.executed)
    assert len(core.load_restored_journal()) == 1
    rows = core.check_restored_databases(core.load_restored_journal())
    assert rows[0]["identity_ok"] is False and rows[0]["state"] == "ONLINE"


def test_drop_refuses_a_record_without_identity(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.executed.clear()
    legacy = core.load_restored_journal()[0]
    legacy.pop("identity")  # 身份记不全的记录：拿不出证据就不删
    core.save_restored_journal([legacy])
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(legacy)
    assert exc.value.code == "RECORD_INCOMPLETE" and "仅移除记录" in exc.value.message
    assert conn.databases == {"DB_RY25": "ONLINE"} and not any(sql.startswith("DROP DATABASE") for sql in conn.executed)
    assert core.check_restored_databases([legacy])[0]["identity_ok"] is None
    conn.executed.clear()
    result = core.forget_restored_record(legacy)  # 出口：只移除记录，不连接服务器
    assert result["ok"] is True and core.load_restored_journal() == [] and conn.executed == []
    assert conn.databases == {"DB_RY25": "ONLINE"}


def test_records_tell_apart_names_that_differ_only_by_case(tmp_path, fake_pyodbc, journal):
    # 区分大小写的实例上 Foo 和 foo 是两个库：记录和删除都必须各归各
    conn = fake_pyodbc["conn"]
    conn.databases.update({"Foo": "ONLINE", "foo": "ONLINE"})
    for name in ("Foo", "foo"):
        core.record_restored("sqlserver", ".\\MSSQLSERVER22", name, f"{name}.bak",
                             extra={"identity": core._database_identity(conn.cursor(), name)})
    assert [item["database"] for item in core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22")] == ["Foo", "foo"]
    core.drop_restored_database(core.restored_entries_for("sqlserver", ".\\MSSQLSERVER22")[1], password="x")
    assert conn.databases == {"Foo": "ONLINE"} and [item["database"] for item in core.load_restored_journal()] == ["Foo"]


def test_drop_result_survives_a_journal_write_failure(tmp_path, fake_pyodbc, journal, monkeypatch):
    # 库已经删了，记录文件却写不进去（目录只读、文件被占用）：结果仍然是「已删除」，只是说明记录没能更新
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.executed.clear()

    def read_only(*_args, **_kwargs):
        raise OSError("[Errno 13] Permission denied")

    monkeypatch.setattr(core, "save_restored_journal", read_only)
    result = core.drop_restored_database(core.load_restored_journal()[0])
    assert result["dropped"] is True and conn.databases == {} and "Permission denied" in result["journal_error"]
    assert "没能更新记录文件" in result["message"] and "已删除" in result["message"]


def test_drop_failure_reports_when_the_database_is_left_in_single_user_mode(tmp_path, fake_pyodbc, journal):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    conn.sessions["DB_RY25"] = 1
    conn.fail_on = ("DROP DATABASE", "SET MULTI_USER")  # 删除失败，恢复多用户模式的语句也没执行成功
    conn.error_text = "('37000', \"[37000] 无法删除数据库，因为该数据库当前正在使用 (3702)\")"
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0], force=True)
    assert exc.value.code == "DROP_FAILED" and exc.value.extra["multi_user_restored"] is False
    assert "没能把数据库 DB_RY25 恢复成多用户模式" in exc.value.message and "ALTER DATABASE [DB_RY25] SET MULTI_USER" in exc.value.message


@pytest.mark.parametrize("force", [False, True])
def test_drop_refuses_when_the_database_is_rebuilt_between_the_check_and_the_drop(tmp_path, fake_pyodbc, journal, force):
    # 核对通过之后、服务器执行删除之前，另一个会话把同名库删除重建了：删除语句里的第二道核对必须拦住
    conn = fake_pyodbc["conn"]
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()

    def rebuild():  # 另一个会话：删除后重建（身份不同）
        conn.databases.pop("DB_RY25")
        conn.identities.pop("DB_RY25")
        conn.identity("some_other_db")  # 假件按顺序编号：先让别的库占掉原来的编号
        conn.databases["DB_RY25"] = "ONLINE"

    conn.before_drop = rebuild
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0], force=force)
    assert exc.value.code == "DB_IDENTITY_MISMATCH" and "在清理期间被删除重建过" in exc.value.message
    assert exc.value.extra["dropped"] is False and conn.databases == {"DB_RY25": "ONLINE"} and conn.single_user == set()
    assert len(core.load_restored_journal()) == 1  # 新库和记录都留着


def test_drop_still_works_after_set_new_broker(tmp_path, fake_pyodbc, journal):
    # 执行过 SET NEW_BROKER 的库还是同一个库：核对只看 database_id 和创建时间，不拿 Service Broker GUID 当身份
    conn = fake_pyodbc["conn"]
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    database_id, created, _guid = conn.identities["DB_RY25"]
    conn.identities["DB_RY25"] = (database_id, created, "bbbbbbbb-0000-0000-0000-000000000009")
    assert core.drop_restored_database(core.load_restored_journal()[0])["dropped"] is True and conn.databases == {}


def test_record_file_that_cannot_be_written_is_never_reported_as_cleared(tmp_path, fake_pyodbc, journal, monkeypatch):
    _restored(tmp_path, fake_pyodbc)
    conn = fake_pyodbc["conn"]
    entry = core.load_restored_journal()[0]

    def read_only(*_args, **_kwargs):
        raise OSError("[Errno 13] Permission denied")

    monkeypatch.setattr(core, "save_restored_journal", read_only)
    conn.databases.clear()
    result = core.drop_restored_database(entry)  # 库已经不在了，记录却写不掉：不能说「记录已清除」
    assert result["dropped"] is False and result["journal_error"] and "但记录没能清除" in result["message"]
    assert "记录已清除" not in result["message"] and len(core.load_restored_journal()) == 1
    conn.databases["DB_RY25"] = "ONLINE"
    result = core.forget_restored_record(entry)
    assert result["ok"] is False and result["message"].startswith("没能移除数据库 DB_RY25 的还原记录")
    assert "没有删除任何东西" in result["message"] and "DB_RY25" in conn.databases


def test_drop_that_took_effect_despite_the_error_does_not_warn_about_multi_user(tmp_path, fake_pyodbc, journal):
    # force 模式：服务器已经删了库，客户端却收到报错。库都不在了，就不该再去「恢复多用户模式」，更不能留下没恢复成的假警告
    conn = fake_pyodbc["conn"] = FakeConn(drop_commits_despite_error=True)
    conn.error_text = "('08S01', \"[08S01] [Microsoft][ODBC Driver 17 for SQL Server]通信链故障 (10054)\")"
    conn.sessions["DB_RY25"] = 1
    _restored(tmp_path, fake_pyodbc)
    conn.executed.clear()
    result = core.drop_restored_database(core.load_restored_journal()[0], force=True)
    assert result["dropped"] is True and "多用户" not in result["message"] and "复核确认库已经不存在" in result["message"]
    assert not any("SET MULTI_USER" in sql for sql in conn.executed) and conn.databases == {}


def test_gui_and_core_compile():
    root = Path(__file__).resolve().parents[1]
    for name in ("DataGetTool.py", "datagettool_core.py", "datagettool_cli.py"):
        compile((root / name).read_text(encoding="utf-8"), name, "exec")


def test_direct_restore_keeps_the_database_name_as_given(tmp_path, fake_pyodbc):
    # 不把点、连字符、空格改写成下划线：否则 sales.2026 和 sales-2026 会落到同一个库，配合覆盖授权就可能还原错库
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    kwargs = dict(server=".\\MSSQLSERVER22", instances=INSTANCES())
    plan = core.plan_restore(str(p), db_name="sales.2026", **kwargs)
    assert plan["database"] == "sales.2026" and plan["statement"].startswith("RESTORE DATABASE [sales.2026]")
    assert core.plan_restore(str(p), db_name="销售 Data-1", **kwargs)["database"] == "销售 Data-1"
    for bad in ("sales[1]", "x'; DROP DATABASE y; --", " foo", "foo ", "   "):
        with pytest.raises(core.ToolError) as exc:
            core.plan_restore(str(p), db_name=bad, **kwargs)
        assert exc.value.code == "INVALID_INPUT" and "不会自动改名" in exc.value.message
    assert not fake_pyodbc["conn"].restored


def test_restore_moves_never_point_two_files_at_the_same_target():
    files = [{"LogicalName": name, "PhysicalName": f"{drive}\\data.mdf", "Type": "D"} for name, drive in (("a", "C:"), ("b", "D:"), ("c", "E:"))]
    moves = core.restore_moves(files, "db", "C:\\out", "C:\\out")
    assert [move["target"] for move in moves] == ["C:\\out\\data.mdf", "C:\\out\\db_data.mdf", "C:\\out\\db_data_2.mdf"]


def test_restore_refuses_files_that_do_not_belong_to_the_target_database(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    kwargs = dict(server=".\\MSSQLSERVER22", instances=INSTANCES())
    conn.other_files = {"c:/pgdata/../pgdata/DB_RY25.MDF": "OTHER"}  # 比较时统一斜杠、消解 ..、不分大小写
    with pytest.raises(core.ToolError) as exc:
        core.plan_restore(str(p), **kwargs)
    assert exc.value.code == "RESTORE_FILE_CONFLICT"
    assert exc.value.extra["conflicts"] == [{"target": "C:\\PgData\\DB_RY25.mdf", "database": "OTHER"}]
    assert "数据库 OTHER" in exc.value.message
    assert not any(sql.startswith("RESTORE DATABASE") for sql in conn.executed)
    conn.other_files = {}
    plan = core.plan_restore(str(p), **kwargs)  # 出方案时目标文件都还不存在
    conn.orphan_files = {"c:\\pglog\\db_ry25_log.ldf"}  # 之后磁盘上多了一个不属于任何库的文件：REPLACE 之下照样会被覆盖
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "RESTORE_FILE_CONFLICT" and not conn.restored
    assert exc.value.extra["conflicts"] == [{"target": "C:\\PgLog\\DB_RY25_log.ldf", "database": ""}]
    assert "不属于任何数据库" in exc.value.message
    # 目标库自己的文件不算冲突：授权覆盖同名库时它们本来就要被重写
    conn.orphan_files = set()
    conn.databases["OTHER"] = "ONLINE"
    conn.other_files = {"C:\\PgData\\DB_RY25.mdf": "OTHER"}
    plan = core.plan_restore(str(p), db_name="OTHER", replace=True, **kwargs)
    assert plan["replace"] is True and plan["files"][0]["target"] == "C:\\PgData\\DB_RY25.mdf"


def test_replace_is_authorized_only_for_the_db_seen_when_planning(tmp_path, fake_pyodbc):
    conn = fake_pyodbc["conn"]
    p = make_mssqlbak(tmp_path / "DB_RY25.bak")
    kwargs = dict(server=".\\MSSQLSERVER22", replace=True, instances=INSTANCES())
    plan = core.plan_restore(str(p), **kwargs)
    assert plan["replace_requested"] is True and plan["replace"] is False
    conn.databases["DB_RY25"] = "ONLINE"  # 出方案之后才出现的同名库：当时的 --replace 不算对它的授权
    with pytest.raises(core.ToolError) as exc:
        core.execute_restore(plan)
    assert exc.value.code == "DB_EXISTS" and not conn.restored
    plan = core.plan_restore(str(p), **kwargs)
    assert plan["replace"] is True and any("已授权覆盖" in warning for warning in plan["warnings"])
