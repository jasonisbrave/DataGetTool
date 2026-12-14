"""今天踩过的坑都要有测试兜底：MSSQLBAK 识别、实例兼容性、ODBC 错误翻译、还原脚本。"""
from __future__ import annotations

import datetime
import decimal
import json
import random
import struct
import sys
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

    def execute(self, sql):
        self.conn.executed.append(sql)
        text = " ".join(sql.split())
        if self.conn.fail_on and self.conn.fail_on in text:
            raise RuntimeError(self.conn.error_text)
        if text.startswith("SET NOCOUNT"):
            self.description, self.rows = [], []
        elif text.startswith("SELECT CONVERT"):
            self.description, self.rows = [("v",), ("e",), ("n",)], [(self.conn.server_version, "Express Edition", "PC\\FAKE")]
        elif "RESTORE HEADERONLY" in text:
            self.description = [("DatabaseName",), ("BackupTypeDescription",), ("ServerName",), ("DatabaseVersion",),
                                ("SoftwareVersionMajor",), ("SoftwareVersionMinor",), ("SoftwareVersionBuild",),
                                ("BackupStartDate",), ("BackupFinishDate",), ("Compressed",), ("Position",), ("Size",)]
            self.rows = [("DB_RY25", "Database", "SRC", 957, 16, 0, 4150,
                          datetime.datetime(2026, 11, 22, 18, 0, 4), datetime.datetime(2026, 11, 22, 18, 2, 0), 1, 1,
                          decimal.Decimal("129526784"))]
        elif "RESTORE FILELISTONLY" in text:
            self.description = [("LogicalName",), ("PhysicalName",), ("Type",), ("Size",)]
            self.rows = [("DB_RY25", "C:\\Data\\DB_RY25.mdf", "D", 127401984), ("DB_RY25_log", "C:\\Data\\DB_RY25_log.ldf", "L", 137035776)]

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def nextset(self):
        return False


class FakeConn:
    def __init__(self, server_version="16.0.4150.1", fail_on=None, error_text=""):
        self.server_version = server_version
        self.fail_on = fail_on
        self.error_text = error_text
        self.executed: list[str] = []
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


@pytest.fixture
def fake_pyodbc(monkeypatch):
    state = {"conn": FakeConn()}
    mod = types.ModuleType("pyodbc")
    mod.drivers = lambda: ["SQL Server", "ODBC Driver 17 for SQL Server"]
    mod.connect = lambda conn_str, timeout=0: state["conn"]
    monkeypatch.setitem(sys.modules, "pyodbc", mod)
    return state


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


def test_gui_and_core_compile():
    root = Path(__file__).resolve().parents[1]
    for name in ("DataGetTool.py", "datagettool_core.py", "datagettool_cli.py"):
        compile((root / name).read_text(encoding="utf-8"), name, "exec")
