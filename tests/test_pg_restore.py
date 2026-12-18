"""PostgreSQL 归档（pg_dump -Fc 的 .dump）直接还原：用假的 psql / pg_restore，不连库、不起子进程。"""
from __future__ import annotations

import json
import os
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

import pytest

import datagettool_cli as cli
import datagettool_core as core

HEADER = "\n".join([
    ";",
    "; Archive created at 2026-03-21 01:22:02",
    ";     dbname: prod_thinkpark",
    ";     TOC Entries: 155491",
    ";     Compression: gzip",
    ";     Dump Version: 1.14-0",
    ";     Format: CUSTOM",
    ";     Integer: 4 bytes",
    ";     Offset: 8 bytes",
    ";     Dumped from database version: 12.8",
    ";     Dumped by pg_dump version: 12.8",
    ";",
    ";",
    "; Selected TOC Entries:",
    ";",
    "39375; 1247 1179733215 TYPE public udt_nvarchartable dumper",
])
NO_PASSWORD = 'psql: error: connection to server at "localhost" (::1), port 5432 failed: fe_sendauth: no password supplied'
# 本机中文 Windows 上 psql 的真实输出：服务器在认证阶段返回的消息是中文
BAD_PASSWORD_ZH = 'psql: 错误: 连接到"localhost" (::1)上的服务器，端口5432失败：致命错误:  用户 "audit" Password 认证失败'
BAD_PASSWORD_EN = (
    'psql: error: connection to server at "localhost" (::1), port 5432 failed: '
    'FATAL:  password authentication failed for user "audit"'
)


class FakeProc:
    def __init__(self, lines, code=0):
        self.stdout = iter(lines)
        self.code = code
        self.killed = False

    def wait(self):
        return self.code

    def kill(self):
        self.killed = True


class Databases(dict):
    """库名 → "属主|大小"；建库时分配 oid：同名库被删除重建之后 oid 会变，核心代码凭它认出「还是不是出方案时的那一个库」。"""

    def __init__(self, *args, next_oid=16384):
        super().__init__(*args)
        self.oids: dict[str, int] = {}
        self.next_oid = next_oid

    def __setitem__(self, name, value):
        if name not in self:
            self.oids[name] = self.next_oid
            self.next_oid += 1
        super().__setitem__(name, value)

    def pop(self, name, *default):
        self.oids.pop(name, None)
        return super().pop(name, *default)


class FakePg:
    """按 datagettool_core 实际发出的命令应答；任何没预料到的 SQL 都直接报错，防止悄悄放行。"""

    def __init__(self, databases=None, auth_error=""):
        self.databases = Databases(databases or {})
        self.auth_error = auth_error
        self.sql: list[str] = []
        self.restore_lines = ['pg_restore: processing data for table "public"."t"\n']
        self.restore_code = 0
        self.popen_calls: list[tuple[list[str], dict]] = []
        self.fail_sql_containing = ""  # 命中这段文本的 SQL 直接失败（命令没有执行）
        self.fail_sql_after = ""  # 命中这段文本的 SQL 服务器执行了，但客户端收到的是报错（断连 / 超时）
        self.fail_sql_error = "psql: error: ERROR:  permission denied to create database"
        self.header = HEADER
        self.proc = None  # 最近一次 pg_restore 的假进程
        self.after_restore = None  # pg_restore 启动后立刻执行的回调：模拟「还原期间」别的会话对数据库做的事
        self.active = {}  # 库名 → 活动连接数
        self.markers = {}  # 库名 → 数据库注释里本工具的还原标记

    def run_tool(self, argv, env=None, timeout=120):
        tool = Path(str(argv[0])).name.lower()
        if tool.startswith("pg_restore"):
            assert argv[1] == "-l", argv  # 出方案阶段只允许列目录，不允许导入
            return 0, self.header, ""
        assert tool.startswith("psql") and "-w" in argv, argv  # -w：缺密码必须直接失败，不能挂起等输入
        sql = argv[-1]
        self.sql.append(sql)
        if self.auth_error:
            return 2, "", self.auth_error
        if self.fail_sql_containing and self.fail_sql_containing in sql:
            return 3, "", self.fail_sql_error
        out = ""
        if "server_version_num" in sql:
            out = "18.4|18\n"
        elif "shobj_description" in sql:
            out = self.markers.get(sql.split("d.datname = ", 1)[1].rstrip(";").strip("'"), "") + "\n"
        elif "FROM pg_catalog.pg_database d WHERE d.datname" in sql:
            name = sql.split("d.datname = ", 1)[1].rstrip(";").strip("'")
            row = self.databases.get(name)
            if row:
                owner, size = row.split("|")
                out = f"{self.databases.oids[name]}|{owner}|{size}|{self.active.get(name, 0)}\n"
        elif "pg_terminate_backend" in sql:
            out = "1\n"
        elif sql.startswith("DROP DATABASE"):
            self.databases.pop(sql.split('"')[1], None)
        elif sql.startswith("CREATE DATABASE"):
            self.databases[sql.split('"')[1]] = "postgres|7 MB"
        elif sql.startswith("ALTER DATABASE"):
            staged, name = sql.split('"')[1], sql.split('"')[3]
            oid = self.databases.oids[staged]
            self.databases[name] = self.databases.pop(staged)
            self.databases.oids[name] = oid  # 改名只动系统表：库还是同一个
        elif sql.startswith("COMMENT ON DATABASE"):
            self.markers[sql.split('"')[1]] = sql.rsplit("'", 2)[-2]
        elif "pg_database_size" in sql:
            out = "593 MB\n"
        elif "pg_catalog.pg_class" in sql:
            out = "37\n"
        else:
            raise AssertionError(f"未预料到的 SQL：{sql}")
        if self.fail_sql_after and self.fail_sql_after in sql:
            return 3, "", self.fail_sql_error
        return 0, out, ""

    def popen(self, argv, env):
        self.popen_calls.append((argv, env))
        self.proc = FakeProc(self.restore_lines, self.restore_code)
        if self.after_restore:  # pg_restore 已经在跑：之后主流程看到的服务器状态是回调改过的
            self.after_restore()
        return self.proc


@pytest.fixture
def pg(tmp_path, monkeypatch):
    bin_dir = tmp_path / "pg" / "18" / "bin"
    bin_dir.mkdir(parents=True)
    for name in core.PG_TOOL_NAMES:
        (bin_dir / f"{name}{core._PG_EXE}").write_bytes(b"")
    dump = tmp_path / "prod.dump"
    dump.write_bytes(core.PG_ARCHIVE_MAGIC + b"\x00" * 64)
    fake = FakePg()
    monkeypatch.setattr(core, "_run_tool", fake.run_tool)
    monkeypatch.setattr(core, "_popen_restore", fake.popen)
    monkeypatch.setattr(core, "find_pg_bin", lambda *a, **k: str(bin_dir))  # 清理功能不带 pg_bin 参数时也用假目录
    fake.bin_dir, fake.dump = str(bin_dir), dump
    return fake


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    """「已还原数据库」记录写到临时目录：测试不能在源码目录里留下记录文件。"""
    path = tmp_path / "restored.json"
    monkeypatch.setattr(core, "restored_journal_path", lambda: path)
    return path


def make_plan(fake: FakePg, **overrides) -> dict:
    kwargs = {"host": "db", "port": 5433, "user": "audit", "pg_bin": fake.bin_dir, "config": {}}
    return core.plan_pg_restore(str(fake.dump), **{**kwargs, **overrides})


# ─── 找工具、读归档 ────────────────────────────────────────────────────────────

def test_find_pg_bin_prefers_matching_server_version(tmp_path):
    root = tmp_path / "PostgreSQL"
    for major in ("18", "19"):
        bin_dir = root / major / "bin"
        bin_dir.mkdir(parents=True)
        for name in core.PG_TOOL_NAMES:
            (bin_dir / f"{name}{core._PG_EXE}").write_bytes(b"")
    assert core.find_pg_bin(roots=[str(root)]) == str(root / "19" / "bin")  # 不知道服务器版本：用最新的
    assert core.find_pg_bin(prefer=18, roots=[str(root)]) == str(root / "18" / "bin")  # 同大版本优先
    assert core.find_pg_bin(str(root / "19" / "bin"), prefer=18) == str(root / "19" / "bin")  # 显式指定最优先
    with pytest.raises(core.ToolError) as exc:
        core.find_pg_bin(roots=[str(tmp_path / "empty")])
    assert exc.value.code == "PG_TOOLS_MISSING" and "--pg-bin" in exc.value.message
    with pytest.raises(core.ToolError) as exc:
        core.find_pg_bin(str(root / "20" / "bin"))  # 显式指定但不存在：报错而不是悄悄换别的
    assert exc.value.code == "PG_TOOLS_MISSING"


def test_describe_reads_archive_header_without_connecting(pg):
    info = core.describe_pg_archive(str(pg.dump), pg.bin_dir)
    assert (info["source_db"], info["source_version"], info["pg_dump_version"]) == ("prod_thinkpark", "12.8", "12.8")
    assert (info["toc_entries"], info["format"], info["created_at"], info["compression"]) == (155491, "CUSTOM", "2026-03-21 01:22:02", "gzip")
    assert pg.sql == []  # 只读归档头，不连库


def test_rejects_files_that_are_not_pg_archives(pg):
    other = pg.dump.with_name("oracle.dmp")
    other.write_bytes(b"\x03\x01\x00\x00")
    assert core.is_pg_archive(str(other)) is False
    with pytest.raises(core.ToolError) as exc:
        core.describe_pg_archive(str(other), pg.bin_dir)
    assert exc.value.code == "INVALID_INPUT" and "PGDMP" in exc.value.message
    assert pg.sql == [] and not pg.popen_calls


# ─── 出方案：只读 ──────────────────────────────────────────────────────────────

def test_plan_only_reads_and_warns_about_existing_db(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, password="secret")
    assert plan["database"] == "prod_thinkpark" and plan["exists"] is True and plan["replace"] is False
    assert plan["existing"] == {"oid": 16384, "database": "prod_thinkpark", "owner": "alice", "size": "10 GB", "active_connections": 0}
    assert plan["backup"]["source_db"] == "prod_thinkpark" and plan["backup"]["toc_entries"] == 155491  # 执行前凭它核对文件没被换掉
    assert plan["server_version"] == "18.4" and plan["server_major"] == 18 and plan["executed"] is False
    assert plan["pg_bin"] == pg.bin_dir and plan["jobs"] == 1
    assert any("已存在" in warning for warning in plan["warnings"])
    assert any("跨版本还原：来源 PostgreSQL 12.8 → 目标 18.4" in warning for warning in plan["warnings"])
    command = plan["command"]
    for flag in ("--no-owner", "--no-privileges", "--verbose"):
        assert flag in command
    assert command[command.index("-d") + 1] == "prod_thinkpark" and command[-1] == str(pg.dump)
    assert "-j" not in command  # 默认单线程
    assert all(sql.lstrip().startswith("SELECT") for sql in pg.sql) and not pg.popen_calls
    assert "secret" not in json.dumps(plan, ensure_ascii=False)  # 密码不进方案


def test_plan_with_replace_and_jobs(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True, jobs=4)
    assert plan["replace"] is True and plan["jobs"] == 4
    assert plan["command"][plan["command"].index("-j") + 1] == "4"
    assert any("临时库" in warning for warning in plan["warnings"])


def test_plan_defaults_come_from_config(pg):
    plan = make_plan(pg, host="", port=0, user="", config={"host": "db.example", "port": 5433, "user": "audit"})
    assert (plan["host"], plan["port"], plan["user"]) == ("db.example", 5433, "audit")
    plan = make_plan(pg, config={"host": "ignored", "port": 1, "user": "nobody"})
    assert (plan["host"], plan["port"], plan["user"]) == ("db", 5433, "audit")  # 显式参数优先于配置


# ─── 执行：覆盖必须显式授权 ────────────────────────────────────────────────────

def test_execute_refuses_existing_db_without_replace(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg))
    assert exc.value.code == "DB_EXISTS" and exc.value.extra["owner"] == "alice"
    assert not any(sql.startswith(("CREATE", "DROP")) for sql in pg.sql) and not pg.popen_calls


def test_execute_rechecks_before_touching_the_server(pg):
    plan = make_plan(pg)
    pg.databases["prod_thinkpark"] = "someone|1 MB"  # 出方案之后别人建了同名库
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "DB_EXISTS"
    assert not any(sql.startswith(("CREATE", "DROP")) for sql in pg.sql)


def test_execute_replace_restores_first_and_swaps_only_after_it_checked_out(pg):
    # 旧库要等到新库完整还原、核对过之后才删除：pg_restore 中途失败时旧库还在，不会出现「旧的已删、新的没成」
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, password="secret", replace=True)
    result = core.execute_pg_restore(plan, password="secret")
    create = next(i for i, sql in enumerate(pg.sql) if sql.startswith("CREATE DATABASE"))
    staged = pg.sql[create].split('"')[1]
    assert staged.startswith("prod_thinkpark__restoring_") and staged != "prod_thinkpark"
    assert all(sql.lstrip().startswith("SELECT") for sql in pg.sql[:create])  # 建库之前只有只读查询
    drop = pg.sql.index('DROP DATABASE "prod_thinkpark" WITH (FORCE);')
    assert drop > create and pg.sql[drop + 1] == f'ALTER DATABASE "{staged}" RENAME TO "prod_thinkpark";'
    assert all(sql.lstrip().startswith("SELECT") for sql in pg.sql[create + 1:drop])  # 删旧库之前只做了还原和核对
    assert result["ok"] is True and result["executed"] is True and result["replaced"] is True and result["dropped"] is True
    assert result["tables"] == 37 and result["size"] == "593 MB" and result["error_count"] == 0
    argv, env = pg.popen_calls[0]
    assert argv[-1] == str(pg.dump) and argv[argv.index("-d") + 1] == staged  # 导入的是临时库，旧库到最后才动
    assert env["PGPASSWORD"] == "secret" and env["PGCLIENTENCODING"] == "UTF8"
    assert "secret" not in json.dumps(result) and "secret" not in " ".join(argv)  # 密码只走环境变量
    assert Path(result["log"]).name == "prod.dump.restore.log"
    assert dict(pg.databases) == {"prod_thinkpark": "postgres|7 MB"}  # 临时库改成了目标名，服务器上没留下多余的库


def test_execute_replace_leaves_the_old_db_alone_when_pg_restore_fails(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    pg.restore_code = 1
    pg.restore_lines = ["pg_restore: error: out of disk space\n"]
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["dropped"] is False
    assert "没有被改动" in exc.value.message and "没有数据丢失" in exc.value.message
    assert dict(pg.databases) == {"prod_thinkpark": "alice|10 GB"}  # 旧库原样，半成品临时库已收掉
    drops = [sql for sql in pg.sql if sql.startswith("DROP DATABASE")]
    assert len(drops) == 1 and drops[0].startswith('DROP DATABASE "prod_thinkpark__restoring_')


def test_execute_replace_finishes_the_swap_when_the_drop_took_effect_despite_the_error(pg):
    # 服务器已经删了旧库，客户端却没收到结果：复查发现旧库确实没了，就把改名做完
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    pg.fail_sql_after = 'DROP DATABASE "prod_thinkpark" WITH (FORCE);'
    pg.fail_sql_error = "psql: error: FATAL:  connection lost"
    result = core.execute_pg_restore(make_plan(pg, replace=True))
    assert result["ok"] is True and result["dropped"] is True and result["replaced"] is True
    assert dict(pg.databases) == {"prod_thinkpark": "postgres|7 MB"}


def test_execute_replace_says_where_the_finished_data_is_when_the_rename_fails(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    pg.fail_sql_containing = "RENAME TO"
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    staged = exc.value.extra["staged"]
    assert staged.startswith("prod_thinkpark__restoring_") and exc.value.extra["dropped"] is True and exc.value.extra["stage"] == "rename"
    assert "还原结果没有丢" in exc.value.message and f"目前完整的库是 {staged}" in exc.value.message
    assert "ALTER DATABASE" in exc.value.message  # 告诉用户在 psql 里敲哪一句就能收尾
    assert dict(pg.databases) == {staged: "postgres|7 MB"}


def test_execute_refuses_when_the_same_named_db_was_recreated_after_the_plan(pg):
    # 方案是对「当时那个库」确认的；之后同名库被删除重建，里面是另一份数据，不能照着旧方案覆盖
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True)
    assert plan["replace"] is True
    pg.databases.pop("prod_thinkpark")
    pg.databases["prod_thinkpark"] = "mallory|1 MB"  # 另一个会话删了旧库、建了同名的新库
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "TARGET_CHANGED" and "被删除重建过" in exc.value.message and "没有改动任何数据库" in exc.value.message
    assert dict(pg.databases) == {"prod_thinkpark": "mallory|1 MB"}
    assert not any(sql.startswith(("CREATE", "DROP", "ALTER")) for sql in pg.sql) and not pg.popen_calls


def test_execute_refuses_when_the_db_only_appeared_after_the_plan(pg):
    plan = make_plan(pg)
    assert plan["existing"] is None
    pg.databases["prod_thinkpark"] = "someone|1 MB"  # 出方案之后别人才建的库
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan, replace=True)  # 即使在这里强行授权覆盖也不行
    assert exc.value.code == "TARGET_CHANGED" and "出方案之后才出现" in exc.value.message
    assert dict(pg.databases) == {"prod_thinkpark": "someone|1 MB"} and not pg.popen_calls


def test_execute_refuses_when_the_archive_on_disk_changed_after_the_plan(pg):
    # 同步程序在同一路径上换上了另一份归档：命令照样跑得起来，但导进去的不是用户确认过的那份数据
    plan = make_plan(pg)
    pg.header = HEADER.replace("TOC Entries: 155491", "TOC Entries: 12").replace("dbname: prod_thinkpark", "dbname: other")
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "BACKUP_CHANGED" and "没有改动任何数据库" in exc.value.message
    assert not any(sql.startswith(("CREATE", "DROP", "ALTER")) for sql in pg.sql) and not pg.popen_calls


def test_execute_rechecks_the_old_db_right_before_dropping_it(pg):
    # 临时库可能还原了几十分钟：期间同名库被别人删除重建过 —— 删除之前必须再核对一次（oid）
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True)

    def recreate():  # 另一个会话：删除后重建了同名库（另一个 oid）
        pg.databases.pop("prod_thinkpark")
        pg.databases["prod_thinkpark"] = "mallory|1 MB"

    pg.after_restore = recreate
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "TARGET_CHANGED" and "在还原期间被删除重建过" in exc.value.message and "没有丢失" in exc.value.message
    assert exc.value.extra["dropped"] is False and dict(pg.databases)["prod_thinkpark"] == "mallory|1 MB"
    assert exc.value.extra["staged"] in dict(pg.databases)  # 新旧两份都留着
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in pg.sql)


def test_execute_only_renames_when_the_old_db_vanished_during_the_restore(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True)
    pg.after_restore = lambda: pg.databases.pop("prod_thinkpark")  # 别人已经把它删了：目标名空出来了
    result = core.execute_pg_restore(plan)
    assert result["dropped"] is True and dict(pg.databases) == {"prod_thinkpark": "postgres|7 MB"}
    assert not any(sql.startswith("DROP DATABASE") for sql in pg.sql) and any(sql.startswith("ALTER DATABASE") for sql in pg.sql)


def test_execute_never_swaps_when_the_result_could_not_be_verified(pg):
    # 「导入并核对成功才删除旧库」：核对查询失败就不能切换，新旧两份都留着并给出收尾命令
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True)
    pg.fail_sql_containing = "pg_catalog.pg_class"  # pg_restore 正常返回，核对表数量的查询却失败
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "RESTORE_VERIFY_FAILED" and "没能核对" in exc.value.message and exc.value.extra["dropped"] is False
    assert dict(pg.databases)["prod_thinkpark"] == "alice|10 GB" and exc.value.extra["staged"] in dict(pg.databases)
    assert not any(sql.startswith(("DROP DATABASE", "ALTER DATABASE")) for sql in pg.sql)
    fresh = make_plan(pg, db_name="fresh_one")  # 新建的库：没有旧库要保护，pg_restore 已正常返回，核对不上只如实说明
    result = core.execute_pg_restore(fresh)
    assert result["tables"] is None and result["verified"] is False and result["verify_error"]
    assert dict(pg.databases)["fresh_one"] == "postgres|7 MB"


def test_execute_reports_the_failed_import_first_when_verification_also_fails(pg):
    # pg_restore 报错退出，随后的核对查询也失败：如实报「导入失败」并收掉半成品临时库，不能说成「pg_restore 已正常结束」
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    plan = make_plan(pg, replace=True)
    pg.restore_code = 1
    pg.restore_lines = ["pg_restore: error: out of disk space\n"]
    pg.fail_sql_containing = "pg_catalog.pg_class"
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(plan)
    assert exc.value.code == "RESTORE_FAILED" and "pg_restore 返回 1" in exc.value.message and "正常结束" not in exc.value.message
    assert dict(pg.databases) == {"prod_thinkpark": "alice|10 GB"}  # 旧库没动，半成品临时库已收掉


def test_staging_name_fits_the_postgres_identifier_limit(pg):
    conn = (pg.bin_dir, "db", 5433, "audit", "")
    long_name = core._pg_staging_name(conn, "a" * 46)
    cjk_name = core._pg_staging_name(conn, "订单系统" * 12)  # 中文库名按字符截会超：一个汉字 3 字节
    assert len(long_name.encode("utf-8")) <= 63 and long_name.startswith("a" * 40)
    assert len(cjk_name.encode("utf-8")) <= 63 and cjk_name.isprintable() and "__restoring_" in cjk_name


def test_execute_ignores_an_archive_whose_mtime_changed_but_content_did_not(pg):
    # 同步 / 复制工具 touch 了一下文件：内容没变，不该要求重新出方案
    plan = make_plan(pg)
    stat = pg.dump.stat()
    os.utime(pg.dump, ns=(stat.st_atime_ns + 10_000_000_000, stat.st_mtime_ns + 10_000_000_000))
    assert core.execute_pg_restore(plan)["ok"] is True


def test_execute_without_existing_db_never_drops(pg):
    result = core.execute_pg_restore(make_plan(pg))
    assert result["replaced"] is False and 'CREATE DATABASE "prod_thinkpark" TEMPLATE template0;' in pg.sql
    assert not any(sql.startswith("DROP") for sql in pg.sql)


def test_execute_replace_on_old_server_terminates_first(pg):
    pg.databases["prod_thinkpark"] = "alice|1 MB"
    plan = make_plan(pg, replace=True)
    plan["server_major"] = 12  # PG 13 以前没有 DROP … WITH (FORCE)
    core.execute_pg_restore(plan)
    drop = pg.sql.index('DROP DATABASE "prod_thinkpark";')
    assert "pg_terminate_backend" in pg.sql[drop - 1]


def test_execute_reports_pg_restore_errors(pg):
    pg.restore_lines = [
        'pg_restore: processing data for table "public"."t"\n',
        "pg_restore: error: relation does not exist\n",
        "pg_restore: warning: something is off\n",
    ]
    pg.restore_code = 1
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg))
    assert exc.value.code == "RESTORE_FAILED" and exc.value.extra["error_count"] == 1
    assert exc.value.extra["warning_count"] == 1 and exc.value.extra["tables"] == 37  # 失败也保留库并报告现状
    assert "relation does not exist" in exc.value.message and "可能不完整" in exc.value.message
    assert Path(exc.value.extra["log"]).read_text(encoding="utf-8").count("pg_restore: error:") == 1
    assert 'CREATE DATABASE "prod_thinkpark" TEMPLATE template0;' in pg.sql


def test_progress_and_heartbeat_callbacks(pg, monkeypatch):
    monkeypatch.setattr(core, "PG_POLL_SEC", 0.05)
    lines = [
        f'pg_restore: processing data for table "public"."t{i}"\n' if i % 2 == 0 else 'pg_restore: creating TABLE "public"."t"\n'
        for i in range(450)
    ]

    def slow():
        for index, line in enumerate(lines):
            if index == 300:
                time.sleep(0.2)  # 一条大表数据期间没有输出 → 应触发心跳
            yield line

    monkeypatch.setattr(core, "_popen_restore", lambda argv, env: FakeProc(slow(), 0))
    calls: list[tuple] = []
    result = core.execute_pg_restore(
        make_plan(pg),
        on_progress=lambda done, total: calls.append(("progress", done, total)),
        on_tick=lambda elapsed, done, total: calls.append(("tick", done, total)),
        heartbeat=0,
    )
    assert result["ok"] is True
    assert ("progress", 200, 155491) in calls and ("progress", 400, 155491) in calls  # 每 200 个 TOC 对象报一次，建表和建索引都算
    assert ("tick", 300, 155491) in calls  # 卡在第 300 行输出之前时已处理 300 个对象
    assert calls[-1] == ("progress", 450, 155491)  # 收尾再报一次；真实样本上曾因只数 processing 行而卡在 25%


# ─── 报错翻译 ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("err, code, needle", [
    (NO_PASSWORD, "PG_PASSWORD_REQUIRED", "--password-env"),
    (BAD_PASSWORD_EN, "PG_AUTH_FAILED", "audit"),
    (BAD_PASSWORD_ZH, "PG_AUTH_FAILED", "audit"),
    ("psql: error: connection to server at \"db\" (127.0.0.1), port 5433 failed: Connection refused", "PG_CONNECT_FAILED", "db:5433"),
    ("psql: error: FATAL:  no pg_hba.conf entry for host \"127.0.0.1\", user \"audit\"", "PG_CONNECT_DENIED", "pg_hba.conf"),
])
def test_connection_errors_are_translated(pg, err, code, needle):
    pg.auth_error = err
    with pytest.raises(core.ToolError) as exc:
        make_plan(pg)
    assert exc.value.code == code and needle in exc.value.message
    assert not pg.popen_calls and not any(sql.startswith(("CREATE", "DROP")) for sql in pg.sql)


def test_database_name_is_validated_and_quoted(pg):
    with pytest.raises(core.ToolError) as exc:
        core.pg_database_name("数" * 40)  # 120 字节 > 63：PG 会静默截断成另一个库名
    assert exc.value.code == "INVALID_INPUT"
    with pytest.raises(core.ToolError):
        core.pg_database_name("   ")
    plan = make_plan(pg, db_name='a"b; DROP DATABASE x')
    core.execute_pg_restore(plan)
    assert 'CREATE DATABASE "a""b; DROP DATABASE x" TEMPLATE template0;' in pg.sql  # 引号翻倍，整串只是一个标识符


# ─── 命令行入口 ───────────────────────────────────────────────────────────────

def test_cli_restore_dump_plan_then_execute(pg, capsys):
    base = ["restore", "--path", str(pg.dump), "--pg-bin", pg.bin_dir, "--host", "db", "--port", "5433", "--user", "audit"]
    rc = cli.main([*base, "--db-name", "restored"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["executed"] is False and payload["action"] == "pg_restore_plan"
    assert payload["database"] == "restored" and payload["server_version"] == "18.4"
    assert not any(sql.startswith(("CREATE", "DROP")) for sql in pg.sql)  # 不加 --yes 只出方案

    rc = cli.main([*base, "--db-name", "restored", "--yes", "--progress"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert rc == 0 and payload["executed"] is True and payload["database"] == "restored" and payload["ok"] is True
    assert payload["tables"] == 37 and payload["size"] == "593 MB"
    assert set(pg.databases) == {"restored"} and captured.out.count("\n") == 1  # stdout 仍只有一行 JSON

    rc = cli.main([*base, "--db-name", "restored", "--yes"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["error"]["code"] == "DB_EXISTS"  # 同名库已存在且没带 --replace


# ─── 图形界面 ─────────────────────────────────────────────────────────────────

def _gui(monkeypatch):
    try:
        root = _new_tk()
    except Exception as exc:  # noqa: BLE001 — 没有桌面会话的环境跳过
        pytest.skip(f"tkinter 不可用：{exc}")
    root.withdraw()
    from DataGetTool import DataGetTool

    app = DataGetTool(root)
    saved: list[dict] = []
    boxes: list[str] = []
    monkeypatch.setattr(core, "save_pg_config", saved.append)
    monkeypatch.setattr("DataGetTool.messagebox.askyesno", lambda *a, **k: boxes.append("yes") or True)
    for name in ("showinfo", "showwarning", "showerror"):
        monkeypatch.setattr(f"DataGetTool.messagebox.{name}", lambda *a, _name=name, **k: boxes.append(_name))
    return root, app, saved, boxes


def _widgets(widget, cls):
    found = []
    for child in widget.winfo_children():
        if isinstance(child, cls):
            found.append(child)
        found.extend(_widgets(child, cls))
    return found


def _fill_pg_dialog(root, values) -> None:
    """等连接窗口出现后按顺序填表并点「确定」；窗口还没出来就稍后再试（最多约 5 秒）。"""
    state = {"tries": 0}

    def act():
        tops = [widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel)]
        if not tops:
            state["tries"] += 1
            if state["tries"] < 100:
                root.after(50, act)
            return
        for entry, value in zip(_widgets(tops[0], tk.Entry), values):
            entry.delete(0, "end")
            entry.insert(0, value)
        next(button for button in _widgets(tops[0], tk.Button) if button.cget("text") == "确定").invoke()

    root.after(50, act)


def _run_with_mainloop(root, worker) -> None:
    """在真正的 Tk 主循环里跑工作线程（与程序实际运行方式一致，跨线程调用才安全）。"""
    def watch():
        if worker.is_alive():
            root.after(20, watch)
        else:
            root.quit()

    root.after(20, watch)
    worker.start()
    root.mainloop()


def test_gui_dump_without_checkbox_only_describes(pg, monkeypatch):
    root, app, saved, boxes = _gui(monkeypatch)
    try:
        monkeypatch.setattr(core, "find_pg_bin", lambda *a, **k: pg.bin_dir)
        app.restore_var.set(False)
        app._do_dump(str(pg.dump))
        log = app.log_text.get("1.0", "end")
        assert "来源数据库：prod_thinkpark" in log and "未勾选直接还原" in log
        assert 'pg_restore -h localhost -p 5432 -U postgres -d <目标库> --no-owner --no-privileges' in log
        assert pg.sql == [] and not pg.popen_calls and not saved  # 不连库、不起子进程、不写配置
    finally:
        root.destroy()


def test_gui_dump_direct_restore_goes_through_dialog_and_confirm(pg, monkeypatch):
    root, app, saved, boxes = _gui(monkeypatch)
    try:
        monkeypatch.setattr(core, "find_pg_bin", lambda *a, **k: pg.bin_dir)
        app.restore_var.set(True)
        _fill_pg_dialog(root, ["db.example", "5433", "audit", "secret", "gui_db"])
        _run_with_mainloop(root, threading.Thread(target=app._do_dump, args=(str(pg.dump),)))
        assert 'CREATE DATABASE "gui_db" TEMPLATE template0;' in pg.sql
        argv, env = pg.popen_calls[0]
        assert argv[argv.index("-d") + 1] == "gui_db" and env["PGPASSWORD"] == "secret"
        assert saved == [{"host": "db.example", "port": 5433, "user": "audit"}]  # 只存连接信息，密码不落盘
        assert boxes == ["yes", "showinfo"]  # 先确认，完成后提示
        log = app.log_text.get("1.0", "end")
        assert "还原完成：数据库 gui_db 共 37 张表" in log and "secret" not in log
    finally:
        root.destroy()


def test_gui_ba_with_checkbox_continues_with_the_extracted_bak(monkeypatch):
    # 勾选了「直接还原」：.ba_ 解出唯一的 .bak 之后接着走 .bak 的直接还原（读备份头、确认都在那一步里）
    root, app, saved, boxes = _gui(monkeypatch)
    try:
        monkeypatch.setattr(core, "extract_ba", lambda path, out="": {
            "ok": True, "output_dir": r"C:\out\x_extracted", "bak_files": [r"C:\out\x_extracted\FULL.bak"], "logs": ["文件：x.ba_"],
        })
        seen: list[str] = []
        monkeypatch.setattr(app, "_do_bak", lambda bak: seen.append(bak))
        app.restore_var.set(True)
        app._do_ba(r"C:\in\x.ba_", "")
        assert seen == [r"C:\out\x_extracted\FULL.bak"] and boxes == []  # 接着还原，不再弹「完成」让人重新选文件
        assert "已勾选「直接还原」：接着处理解出来的 FULL.bak" in app.log_text.get("1.0", "end")
    finally:
        root.destroy()


def test_gui_ba_without_checkbox_or_with_several_baks_only_reports(monkeypatch):
    root, app, saved, boxes = _gui(monkeypatch)
    try:
        monkeypatch.setattr(core, "extract_ba", lambda path, out="": {
            "ok": True, "output_dir": r"C:\out\x_extracted",
            "bak_files": [r"C:\out\x_extracted\A.bak", r"C:\out\x_extracted\B.bak"], "logs": [],
        })
        seen: list[str] = []
        monkeypatch.setattr(app, "_do_bak", lambda bak: seen.append(bak))
        app._do_ba(r"C:\in\x.ba_", "")  # 没勾选：只解压
        app.restore_var.set(True)  # 勾了，但解出两个 .bak：不知道该还原哪个，不猜
        app._do_ba(r"C:\in\x.ba_", "")
        assert seen == [] and "解出了 2 个 .bak" in app.log_text.get("1.0", "end")
    finally:
        root.destroy()


# ─── 清理已还原数据库 ─────────────────────────────────────────────────────────

def test_successful_pg_restore_is_recorded_and_can_be_cleaned_up(pg, journal):
    result = core.execute_pg_restore(make_plan(pg, db_name="restored"))
    assert result["recorded"] is True and journal.exists()
    entry = core.load_restored_journal()[0]
    assert (entry["engine"], entry["server"], entry["database"], entry["host"], entry["port"], entry["user"]) == (
        "postgresql", "db:5433", "restored", "db", 5433, "audit",
    )
    assert core.restored_servers() == [{"engine": "postgresql", "server": "db:5433", "label": "PostgreSQL  db:5433"}]
    assert [item["database"] for item in core.restored_entries_for("postgresql", "db:5433")] == ["restored"]
    rows = core.check_restored_databases([entry])
    assert rows[0]["state"].startswith("正常") and rows[0]["connections"] == 0 and rows[0]["identity_ok"] is True
    assert entry["identity"]["marker"].startswith("DataGetTool-restore:")  # 库上留了标记：清理前靠它核对身份
    result = core.drop_restored_database(entry)
    assert result["dropped"] is True and "已删除" in result["message"]
    assert pg.sql[-1] == 'DROP DATABASE "restored";' and "restored" not in dict(pg.databases)  # 没有授权断开连接：普通 DROP
    assert core.load_restored_journal() == []  # 库删了，记录也清掉


def test_failed_pg_restore_leaves_no_record(pg, journal):
    pg.auth_error = "psql: error: fe_sendauth: no password supplied"
    with pytest.raises(core.ToolError):
        core.execute_pg_restore(make_plan(pg, db_name="restored"))
    assert core.load_restored_journal() == [] and not journal.exists()


def test_pg_drop_waits_while_the_database_is_in_use(pg, journal):
    core.execute_pg_restore(make_plan(pg, db_name="busy"))
    pg.active["busy"] = 4
    entry = core.load_restored_journal()[0]
    sql_seen = len(pg.sql)
    result = core.drop_restored_database(entry)
    assert result["ok"] is False and result["code"] == "DB_IN_USE" and result["connections"] == 4
    assert "正被 4 个连接使用" in result["message"] and "busy" in dict(pg.databases) and len(core.load_restored_journal()) == 1
    assert not any(sql.startswith("DROP DATABASE") for sql in pg.sql[sql_seen:])  # 没有授权断开连接：一句 DROP 都没发
    result = core.drop_restored_database(entry, force=True)
    assert result["dropped"] is True and result["forced"] is True and pg.sql[-1] == 'DROP DATABASE "busy" WITH (FORCE);'
    assert core.load_restored_journal() == []


def test_pg_drop_failure_keeps_the_record(pg, journal):
    core.execute_pg_restore(make_plan(pg, db_name="stuck"))
    pg.fail_sql_containing = 'DROP DATABASE "stuck"'
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0])
    assert exc.value.code == "DROP_FAILED" and exc.value.extra["dropped"] is False and "stuck" in dict(pg.databases)
    assert len(core.load_restored_journal()) == 1


def test_main_window_marks_required_and_optional_fields(monkeypatch):
    root, app, _saved, _boxes = _gui(monkeypatch)
    try:
        labels = [widget.cget("text") for widget in _widgets(root, tk.Label)]
        assert "*" in labels  # 必填项用红色星号标出
        assert any("输入文件" in text and ".dump" in text for text in labels)
        assert any("输出目录" in text and "可选" in text for text in labels)
        assert "清除" in [widget.cget("text") for widget in _widgets(root, tk.Button)]  # 选了输出目录还能改回「不选」
        assert app._ask(lambda: "answered") == "answered"  # 界面线程里调用不会去等自己（那样会卡死界面）
    finally:
        root.destroy()


def _new_tk():
    """同一进程里反复创建 Tk 偶发读不了 init.tcl（环境问题，与本工具无关）：稍等重试，仍不行才跳过。"""
    for attempt in range(6):
        try:
            return tk.Tk()
        except tk.TclError:
            if attempt == 5:
                raise
            time.sleep(0.5)


def _phases(root, phases, timeout=15.0) -> list[str]:
    """在真正的 Tk 主循环里依次走完各阶段（条件成立就执行动作）。返回没走完的说明，空列表 = 全部走完。"""
    state = {"index": 0, "problems": []}
    deadline = time.monotonic() + timeout

    def watch():
        index = state["index"]
        if index == len(phases):
            root.quit()
            return
        if time.monotonic() > deadline:
            state["problems"].append(f"第 {index + 1} 阶段超时")
            root.quit()
            return
        ready, action = phases[index]
        try:
            if ready():
                action()
                state["index"] = index + 1
        except Exception as exc:  # noqa: BLE001 — 断言发生在 Tk 回调里，要自己接住再交给测试
            state["problems"].append(f"第 {index + 1} 阶段：{exc!r}")
            root.quit()
            return
        root.after(20, watch)

    root.after(20, watch)
    root.mainloop()
    return state["problems"]


def _cleanup_button(widgets, text):
    return next(button for button in widgets if button.cget("text") == text)


def test_gui_cleanup_asks_for_confirmation_before_dropping(pg, journal, monkeypatch):
    root, app, _saved, boxes = _gui(monkeypatch)
    try:
        core.record_restored("postgresql", "db:5433", "gui_db", str(pg.dump), user="audit",
                             extra={"host": "db", "port": 5433, "identity": {"marker": "DataGetTool-restore:m-gui"}})
        pg.databases["gui_db"] = "audit|7 MB"
        pg.markers["gui_db"] = "DataGetTool-restore:m-gui"
        monkeypatch.setattr("DataGetTool.simpledialog.askstring", lambda *a, **k: "")
        confirmations: list[tuple[tuple, dict]] = []

        def answer(*args, **kwargs):
            confirmations.append((args, kwargs))
            return False  # 先选「否」：什么都不能删

        monkeypatch.setattr("DataGetTool.messagebox.askyesno", answer)
        app.show_cleanup()
        win = next(widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel))
        tree = _widgets(win, ttk.Treeview)[0]
        steps: list[str] = []
        log = lambda: app.log_text.get("1.0", "end")  # noqa: E731
        button = _cleanup_button(_widgets(win, tk.Button), "清理所选数据库")

        def refuse():  # 列表出来后：选中并点清理，确认框答「否」
            assert len(tree.get_children()) == 1
            tree.selection_set(tree.get_children())
            button.invoke()
            assert len(confirmations) == 1
            text, options = confirmations[0][0][1], confirmations[0][1]
            assert "gui_db" in text and "无法恢复" in text and "PostgreSQL db:5433" in text  # 地址取自所选记录本身
            assert options["default"] == "no" and options["icon"] == "warning"  # 默认选「否」
            assert not any(sql.startswith("DROP DATABASE") for sql in pg.sql) and "gui_db" in dict(pg.databases)
            steps.append("refuse")

        def agree():  # 「否」之后什么都没删；再点一次清理，这次确认框答「是」
            assert "已取消清理 PostgreSQL  db:5433 上的 1 个数据库。" in log() and len(core.load_restored_journal()) == 1
            monkeypatch.setattr("DataGetTool.messagebox.askyesno", lambda *a, **k: True)
            tree.selection_set(tree.get_children())
            button.invoke()
            steps.append("agree")

        def finish():
            assert 'DROP DATABASE "gui_db";' in pg.sql and "gui_db" not in dict(pg.databases)  # 没有别的连接：普通 DROP，不带 FORCE
            assert "清理：已删除 PostgreSQL db:5433 上的数据库 gui_db" in log() and core.load_restored_journal() == []
            steps.append("finish")

        problems = _phases(root, [
            (lambda: bool(tree.get_children()), refuse),
            (lambda: "refuse" in steps, agree),
            (lambda: "agree" in steps and boxes and boxes[-1] == "showinfo", finish),  # 删完给出结果汇总，不是再问一次
        ])
        assert problems == [] and steps == ["refuse", "agree", "finish"]
    finally:
        root.destroy()


def test_gui_forget_record_never_touches_the_server(pg, journal, monkeypatch):
    # 同名库被删除重建过：列表里说清楚「不会删除」，清理的确认框只能答「否」；出口是「仅移除记录」
    root, app, _saved, _boxes = _gui(monkeypatch)
    try:
        core.record_restored("postgresql", "db:5433", "unverified", str(pg.dump), user="audit",
                             extra={"host": "db", "port": 5433, "identity": {"marker": "old"}})
        pg.databases["unverified"], pg.markers["unverified"] = "audit|7 MB", "DataGetTool-restore:rebuilt"
        monkeypatch.setattr("DataGetTool.simpledialog.askstring", lambda *a, **k: "")
        confirmations: list[tuple] = []
        monkeypatch.setattr("DataGetTool.messagebox.askyesno", lambda *args, **kwargs: confirmations.append(args) or len(confirmations) > 1)
        app.show_cleanup()
        win = next(widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel))
        tree = _widgets(win, ttk.Treeview)[0]
        buttons = _widgets(win, tk.Button)
        steps: list[str] = []
        log = lambda: app.log_text.get("1.0", "end")  # noqa: E731

        def try_delete():  # 点「清理所选数据库」：第一次确认答「否」
            assert len(tree.get_children()) == 1
            assert "无法核对" in tree.item(tree.get_children()[0], "values")[1]
            tree.selection_set(tree.get_children())
            _cleanup_button(buttons, "清理所选数据库").invoke()
            assert "unverified" in confirmations[0][1]
            steps.append("refused")

        def forget():  # 再点「仅移除记录」：第二次确认答「是」
            tree.selection_set(tree.get_children())
            _cleanup_button(buttons, "仅移除记录").invoke()
            assert "unverified" in confirmations[1][1] and "不删除任何数据库" in confirmations[1][1]
            steps.append("asked")

        def finish():
            assert "已移除数据库 unverified 的还原记录" in log() and "unverified" in dict(pg.databases)
            assert not any("DROP DATABASE" in sql for sql in pg.sql)
            steps.append("finish")

        problems = _phases(root, [
            (lambda: bool(tree.get_children()), try_delete),
            (lambda: steps == ["refused"] and "已取消清理" in log(), forget),
            (lambda: steps == ["refused", "asked"] and core.load_restored_journal() == [] and not tree.get_children(), finish),
        ])
        assert problems == [] and steps == ["refused", "asked", "finish"]
    finally:
        root.destroy()


def test_gui_cleanup_ignores_a_stale_refresh_result(pg, journal, monkeypatch):
    # 同一台服务器连点两次「刷新」：第一次的结果晚到，不许覆盖第二次显示的新状态
    root, app, _saved, _boxes = _gui(monkeypatch)
    monkeypatch.setattr("DataGetTool.simpledialog.askstring", lambda *a, **k: "pw")  # 刷新时先问密码：不能弹真窗口
    release, first_done = threading.Event(), threading.Event()
    calls: list[int] = []

    def check(entries, **_kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:  # 第一次刷新很慢
            release.wait(15)
            rows = [{**item, "state": "旧状态", "connections": 0, "identity_ok": True} for item in entries]
            first_done.set()
            return rows
        return [{**item, "state": "新状态", "connections": 0, "identity_ok": True} for item in entries]

    monkeypatch.setattr(core, "check_restored_databases", check)
    core.record_restored("postgresql", "db:5433", "slow", str(pg.dump), user="audit", extra={"host": "db", "port": 5433})
    try:
        app.show_cleanup()
        win = next(widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel))
        tree = _widgets(win, ttk.Treeview)[0]
        buttons = _widgets(win, tk.Button)
        shown = lambda: [tree.item(iid, "values")[1] for iid in tree.get_children()]  # noqa: E731
        steps: list[str] = []

        def second_refresh():
            _cleanup_button(buttons, "刷新").invoke()
            steps.append("refreshed")

        def let_the_first_finish():
            release.set()  # 第二次刷新的结果已经显示出来，这时第一次的结果才回来
            steps.append("released")

        def nothing_changed():
            for _ in range(25):
                root.update()
                time.sleep(0.02)
            assert shown() == ["新状态"]  # 晚到的旧结果被丢掉，没有覆盖新状态
            steps.append("kept")

        problems = _phases(root, [
            (lambda: len(calls) == 1, second_refresh),
            (lambda: steps == ["refreshed"] and shown() == ["新状态"], let_the_first_finish),
            (lambda: steps == ["refreshed", "released"] and first_done.is_set(), nothing_changed),
        ])
        assert problems == [] and steps == ["refreshed", "released", "kept"]
    finally:
        release.set()
        root.destroy()


def test_pg_drop_checks_the_server_when_the_statement_reports_an_error(pg, journal):
    # 服务器已经删了库，客户端却因为断连收到报错：复核之后如实报告「已经删除」
    core.execute_pg_restore(make_plan(pg, db_name="flaky"))
    pg.fail_sql_after = 'DROP DATABASE "flaky"'
    pg.fail_sql_error = "psql: error: connection to server was lost"
    result = core.drop_restored_database(core.load_restored_journal()[0])
    assert result["dropped"] is True and "复核确认库已经不存在" in result["message"] and "connection to server was lost" in result["message"]
    assert "flaky" not in dict(pg.databases) and core.load_restored_journal() == []


@pytest.mark.parametrize("message", [
    "psql: error: ERROR:  database \"raced\" is being accessed by other users",
    "psql: error: 错误:  数据库 \"raced\" 正被其他用户访问",  # 中文消息的服务器
])
def test_pg_drop_without_force_is_refused_by_the_server_when_a_connection_sneaks_in(pg, journal, message):
    # 核对连接数之后、DROP 之前又有连接进来：普通 DROP 被服务器拒绝 → 报「正在使用」，不会悄悄掐掉别人的连接
    core.execute_pg_restore(make_plan(pg, db_name="raced"))
    pg.active["raced"] = 1
    pg.fail_sql_containing = 'DROP DATABASE "raced"'
    pg.fail_sql_error = message
    result = core.drop_restored_database(core.load_restored_journal()[0])
    assert result["ok"] is False and result["code"] == "DB_IN_USE" and result["connections"] == 1
    assert "正被 1 个连接使用" in result["message"] and "没有删除" in result["message"]
    assert "raced" in dict(pg.databases) and len(core.load_restored_journal()) == 1


def test_pg_drop_refuses_a_same_named_database_that_is_not_the_one_the_tool_restored(pg, journal):
    core.execute_pg_restore(make_plan(pg, db_name="rebuilt"))
    pg.databases.pop("rebuilt")
    pg.databases["rebuilt"] = "audit|7 MB"  # 同名库被删除重建过：oid 变了，注释里的标记也跟着没了
    pg.markers["rebuilt"] = ""
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(core.load_restored_journal()[0])
    assert exc.value.code == "DB_IDENTITY_MISMATCH" and "不是本工具当时还原的那一个" in exc.value.message
    assert "rebuilt" in dict(pg.databases) and not any(sql.startswith("DROP DATABASE") for sql in pg.sql)
    assert len(core.load_restored_journal()) == 1
    assert core.check_restored_databases(core.load_restored_journal())[0]["identity_ok"] is False


def test_pg_record_whose_address_does_not_add_up_is_never_connected(pg, journal):
    # 记录被改动过：显示用的 server 和连接用的 host / port 对不上 —— 不连接、不删除
    core.execute_pg_restore(make_plan(pg, db_name="moved"))
    entry = core.load_restored_journal()[0]
    entry["host"] = "elsewhere"
    core.save_restored_journal([entry])
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(entry)
    assert exc.value.code == "NOT_RECORDED" and "前后不一致" in exc.value.message
    assert "moved" in dict(pg.databases) and not any("DROP DATABASE" in sql for sql in pg.sql)


def test_pg_marker_that_cannot_be_written_still_leaves_the_oid(pg, journal):
    # 不是库的属主、注释写不上：记录里还有 oid，清理功能照样认得出这个库（不会凭名字去删）
    pg.fail_sql_containing = "COMMENT ON DATABASE"
    result = core.execute_pg_restore(make_plan(pg, db_name="nomark"))
    assert result["ok"] is True and result["recorded"] is True  # 还原成功不受影响
    identity = core.load_restored_journal()[0]["identity"]
    assert identity["marker"] is None and identity["oid"] is not None
    assert core.drop_restored_database(core.load_restored_journal()[0])["dropped"] is True and "nomark" not in dict(pg.databases)


def test_pg_drop_still_works_after_the_comment_is_overwritten(pg, journal):
    # 管理员后来改了数据库注释（COMMENT ON DATABASE … IS …）：标记没了，但 oid 相同，还是同一个库
    core.execute_pg_restore(make_plan(pg, db_name="relabelled"))
    pg.markers["relabelled"] = ""
    entry = core.load_restored_journal()[0]
    assert core.check_restored_databases([entry])[0]["identity_ok"] is True
    assert core.drop_restored_database(entry)["dropped"] is True and "relabelled" not in dict(pg.databases)
    core.execute_pg_restore(make_plan(pg, db_name="relabelled"))
    legacy = core.load_restored_journal()[0]
    legacy["identity"] = {"marker": "DataGetTool-restore:gone"}  # 只有标记、没有 oid 的旧式记录，标记又对不上：核对不了，不删
    core.save_restored_journal([legacy])
    pg.markers["relabelled"] = ""
    assert core.check_restored_databases([legacy])[0]["identity_ok"] is None
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(legacy)
    assert exc.value.code == "RECORD_INCOMPLETE" and "relabelled" in dict(pg.databases)


def test_pg_drop_refuses_when_the_marker_was_copied_onto_a_new_database(pg, journal):
    # 同名库被重建后，有人把旧库的注释原样抄了过来：标记一样，但 oid 不同 —— 不是同一个库，不删
    core.execute_pg_restore(make_plan(pg, db_name="twice"))
    old = core.load_restored_journal()[0]
    pg.databases.pop("twice")
    pg.databases["twice"] = "audit|7 MB"  # 重建：新的 oid
    pg.markers["twice"] = old["identity"]["marker"]
    assert core.check_restored_databases([old])[0]["identity_ok"] is False
    with pytest.raises(core.ToolError) as exc:
        core.drop_restored_database(old)
    assert exc.value.code == "DB_IDENTITY_MISMATCH" and "twice" in dict(pg.databases)
    assert not any("DROP DATABASE" in sql for sql in pg.sql)


# ─── 独立复核发现的高风险点 ────────────────────────────────────────────────────

def test_execute_refuses_a_plan_whose_command_targets_another_database(pg):
    plan = make_plan(pg)
    tampered = {**plan, "database": "other"}  # 方案被改过（或传错了）：要建 / 要删的库和 pg_restore 要连的库不是同一个
    sql_seen, popen_seen = list(pg.sql), list(pg.popen_calls)
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(tampered)
    assert exc.value.code == "INVALID_INPUT" and "不一致" in exc.value.message
    assert pg.sql == sql_seen and pg.popen_calls == popen_seen  # 没有再去碰服务器


def test_execute_says_whether_the_old_database_survived_a_failed_start(pg):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    pg.fail_sql_containing = "CREATE DATABASE"
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.code == "PG_PERMISSION_DENIED"
    assert exc.value.extra["dropped"] is False and exc.value.extra["stage"] == "create" and exc.value.extra["present"] is False
    assert "原来的同名库 prod_thinkpark 没有被改动" in exc.value.message and "没有被删除" not in exc.value.message
    assert dict(pg.databases) == {"prod_thinkpark": "alice|10 GB"}  # 建临时库这一步就失败了：旧库原样
    pg.fail_sql_containing = 'DROP DATABASE "prod_thinkpark"'  # 旧库删不掉，例如还有程序连着它
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.extra["dropped"] is False and exc.value.extra["present"] is True and exc.value.extra["stage"] == "drop"
    assert "旧库原样保留" in exc.value.message and "没有数据丢失" in exc.value.message
    assert "ALTER DATABASE" in exc.value.message and pg.databases["prod_thinkpark"] == "alice|10 GB"
    staged = exc.value.extra["staged"]
    assert pg.databases[staged] == "postgres|7 MB"  # 完整还原出来的临时库留着：新数据也没丢


@pytest.mark.parametrize("ok_calls, stage, needle", [
    (2, "name", "还没来得及建任何库"),  # 取临时库名的时候连不上：什么都还没做
    (3, "create", "无法确认服务器上的实际结果"),  # 建库命令报错，出错后的复查也连不上：不知道临时库建没建
])
def test_execute_says_so_when_it_cannot_confirm_the_server_state(pg, monkeypatch, ok_calls, stage, needle):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    pg.fail_sql_containing = "CREATE DATABASE"
    real, calls = core._pg_database_state, []

    def flaky(*args):  # 出方案查一次、执行前查一次都正常；之后的查询连不上
        calls.append(1)
        if len(calls) > ok_calls:
            raise core.ToolError("PG_CONNECT_FAILED", "连接被重置")
        return real(*args)

    monkeypatch.setattr(core, "_pg_database_state", flaky)
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.extra["dropped"] is False and exc.value.extra["present"] is None and exc.value.extra["stage"] == stage
    assert needle in exc.value.message and "原来的同名库 prod_thinkpark 没有被改动" in exc.value.message
    assert "已被删除" not in exc.value.message and "原样保留" not in exc.value.message  # 服务器连不上：不能说复查过
    assert dict(pg.databases) == {"prod_thinkpark": "alice|10 GB"}


def test_a_launch_failure_leaves_the_old_db_untouched_and_says_so(pg, monkeypatch, tmp_path):
    pg.databases["prod_thinkpark"] = "alice|10 GB"
    monkeypatch.setattr(core, "_pg_restore_log_path", lambda path: str(tmp_path / "missing-dir" / "x.log"))  # 目录不存在：日志打不开
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.code == "PG_LOG_UNWRITABLE" and exc.value.extra["dropped"] is False and exc.value.extra["stage"] == "launch"
    assert "原来的同名库 prod_thinkpark 没有被改动" in exc.value.message and "还原没有开始" in exc.value.message
    assert "已被删除" not in exc.value.message
    staged = exc.value.extra["staged"] if "staged" in exc.value.extra else next(name for name in pg.databases if name != "prod_thinkpark")
    assert dict(pg.databases) == {"prod_thinkpark": "alice|10 GB", staged: "postgres|7 MB"}  # 旧库没动；空的临时库建好了，还没来得及导入


def test_launch_failure_of_pg_restore_itself_also_says_what_state_things_are_in(pg, monkeypatch):
    pg.databases["prod_thinkpark"] = "alice|10 GB"

    def boom(argv, env):
        raise OSError("Access is denied")

    monkeypatch.setattr(core, "_popen_restore", boom)
    with pytest.raises(core.ToolError) as exc:
        core.execute_pg_restore(make_plan(pg, replace=True))
    assert exc.value.code == "PG_TOOLS_MISSING" and exc.value.extra["dropped"] is False
    assert "原来的同名库 prod_thinkpark 没有被改动" in exc.value.message and "无法启动 pg_restore" in exc.value.message
    assert pg.databases["prod_thinkpark"] == "alice|10 GB"


def test_pg_restore_is_killed_when_a_callback_raises(pg):
    pg.restore_lines = ['pg_restore: creating TABLE "public"."t"\n'] * 200

    def boom(processed, total):
        raise RuntimeError("界面已关闭")

    with pytest.raises(RuntimeError):
        core.execute_pg_restore(make_plan(pg), on_progress=boom)
    assert pg.proc.killed is True  # 不能把 pg_restore 留在后台继续往库里写


def test_progress_never_exceeds_the_archive_size(pg):
    calls = []
    pg.restore_lines = ['pg_restore: creating TABLE "public"."t"\n'] * 450  # 提示行可能比 TOC 条目多（小归档、并行连接）
    plan = make_plan(pg)
    plan["archive"]["toc_entries"] = 8
    core.execute_pg_restore(plan, on_progress=lambda processed, total: calls.append((processed, total)))
    assert calls[-1] == (8, 8) and all(processed <= total for processed, total in calls)


def test_pg_env_pins_session_settings_and_ignores_inherited_options(monkeypatch):
    monkeypatch.setenv("PGOPTIONS", "-c standard_conforming_strings=off -c search_path=evil")
    env = core._pg_env("secret")
    assert env["PGOPTIONS"] == "-c standard_conforming_strings=on"  # 不设 lc_messages：那是超级用户才能改的参数
    assert env["PGCONNECT_TIMEOUT"] == "15" and env["PGPASSWORD"] == "secret"


def test_database_names_libpq_would_treat_as_a_connection_string_are_refused():
    # psql / pg_restore 的 -d 值含 = 或看起来像 URI 时会按连接串解析，可能连到别的库
    for bad in ("dbname=postgres", "host=evil dbname=x", "postgresql://evil/x", "POSTGRES://evil/x"):
        with pytest.raises(core.ToolError) as exc:
            core.pg_database_name(bad)
        assert exc.value.code == "INVALID_INPUT" and "连接串" in exc.value.message
    for bad in (" foo", "foo ", "foo\n"):  # 首尾空白有意义：去掉就变成了另一个库
        with pytest.raises(core.ToolError) as exc:
            core.pg_database_name(bad)
        assert exc.value.code == "INVALID_INPUT" and "首尾带空白" in exc.value.message
    assert core.pg_database_name("foo bar") == "foo bar"


def test_archive_header_name_is_not_silently_trimmed(pg):
    pg.header = HEADER.replace("dbname: prod_thinkpark", "dbname:  spaced")
    archive = core.describe_pg_archive(str(pg.dump), pg.bin_dir)
    assert archive["source_db"] == " spaced"  # 只去掉分隔用的一个空格
    with pytest.raises(core.ToolError) as exc:
        make_plan(pg)
    assert exc.value.code == "INVALID_INPUT" and "首尾带空白" in exc.value.message
    pg.header = HEADER.replace("dbname: prod_thinkpark", "dbname: prod_thinkpark ")  # 尾部空格同样有意义
    assert core.describe_pg_archive(str(pg.dump), pg.bin_dir)["source_db"] == "prod_thinkpark "
    with pytest.raises(core.ToolError) as exc:
        make_plan(pg)
    assert exc.value.code == "INVALID_INPUT" and "首尾带空白" in exc.value.message


def test_pg_restore_is_killed_when_the_output_pump_cannot_start(pg, monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(core.threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError):
        core.execute_pg_restore(make_plan(pg))
    assert pg.proc.killed is True  # 子进程已经起来了：收尾时必须一并收掉
