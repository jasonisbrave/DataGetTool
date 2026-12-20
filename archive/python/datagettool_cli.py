"""JSON CLI sidecar for the DataGetTool core.

The toolbox calls this file as a subprocess; it does not import the tkinter GUI.

Commands
    inspect    --path X.bak               诊断 .bak：格式 / 版本 / 兼容实例 / 可直接执行的 SQL
    instances  [--path X.bak]             列出本机 SQL Server 实例，可同时判断谁能读取 X.bak
    header     --path X.bak [--server S]  通过实例执行 RESTORE HEADERONLY / FILELISTONLY
    restore    --path X.bak|X.dump [--yes]  直接还原：.bak → SQL Server 实例，.dump → PostgreSQL；不加 --yes 只出方案
    tar / ba / xml                        与 GUI 同名功能

All output is one JSON document on stdout; exit code 0 = ok, 1 = error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import datagettool_core as core
from datagettool_core import ToolError, extract_ba, inspect_bak, process_xml, restore_tar


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="datagettool-cli",
        description="DataGetTool 核心的 JSON 命令行入口。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "tar", "ba", "xml"):
        item = sub.add_parser(name)
        item.add_argument("--path", required=True)
        if name in ("tar", "ba"):
            item.add_argument("--out", default="", help="可选：输出目录，默认输出到输入文件所在目录")

    instances = sub.add_parser("instances", help="列出本机 SQL Server 实例")
    instances.add_argument("--path", default="", help="可选：同时判断各实例能否读取该 .bak")

    header = sub.add_parser("header", help="通过 SQL Server 实例读取备份头并生成还原脚本")
    header.add_argument("--path", required=True)
    _add_sql_options(header)
    header.add_argument("--no-files", action="store_true", help="只执行 RESTORE HEADERONLY")
    header.add_argument("--script-out", default="", help="把生成的 RESTORE DATABASE 脚本写到该文件")

    restore = sub.add_parser(
        "restore",
        help="直接还原数据库（按文件头自动识别）：.bak → SQL Server 实例，pg_dump 归档 .dump → PostgreSQL；不加 --yes 只出方案，不改动任何东西",
    )
    restore.add_argument("--path", required=True)
    _add_sql_options(restore)
    restore.add_argument("--replace", action="store_true", help="同名数据库已存在时允许覆盖（原数据无法恢复）")
    restore.add_argument("--yes", action="store_true", help="确认执行；不加则只输出方案")
    restore.add_argument("--progress", action="store_true", help="把还原进度写到 stderr（stdout 仍只有一行 JSON）")
    # 以下只对 PostgreSQL 归档（.dump）生效
    restore.add_argument("--host", default="", help="PostgreSQL 主机，默认取配置文件或 localhost")
    restore.add_argument("--port", type=int, default=0, help="PostgreSQL 端口，默认取配置文件或 5432")
    restore.add_argument("--jobs", type=int, default=1, help="pg_restore 并行数（大归档可用 4 左右加快）")
    restore.add_argument("--pg-bin", default="", help=r"PostgreSQL 客户端工具所在 bin 目录，默认到 C:\Program Files\PostgreSQL\<版本>\bin 里找")
    return parser


def _add_sql_options(item: argparse.ArgumentParser) -> None:
    """header 与 restore 共用的连接参数和落点参数。"""
    item.add_argument("--server", default="", help=r"实例名，如 .\MSSQLSERVER22；省略时自动选用本机第一个兼容且在运行的实例")
    item.add_argument("--auth", choices=("windows", "sql"), default="windows")
    item.add_argument("--user", default="")
    item.add_argument("--password-env", default="", help="从该环境变量读取密码（不要把密码写在命令行里）")
    item.add_argument("--password", default="", help="直接给密码（会留在 shell 历史里，仅供脚本内部使用）")
    item.add_argument("--driver", default="", help="指定 ODBC 驱动名，默认自动选择")
    item.add_argument("--timeout", type=int, default=10)
    item.add_argument("--db-name", default="", help="目标数据库名，默认取备份头（.bak）或归档头（.dump）里的库名")
    item.add_argument("--data-dir", default="", help="数据文件目标目录（SQL Server 服务端路径）")
    item.add_argument("--log-dir", default="", help="日志文件目标目录（SQL Server 服务端路径）")


def _pick_server(path: str, instances: list[dict]) -> str:
    """没指定 --server 时：优先本机兼容且在运行的实例，其次第一个兼容的（连不上时会提示怎么启动）。"""
    info = core.describe_bak(path, instances=instances)
    running = [i for i in instances if i.get("compatible") and i.get("state") == "RUNNING"]
    pool = running or [i for i in instances if i.get("compatible")]
    if not pool:
        raise ToolError(
            "NO_COMPATIBLE_INSTANCE",
            "本机没有能读取该备份的 SQL Server 实例（或未安装），请用 --server 指定。",
            extra={"compatible_instances": [], "hints": info["hints"]},
        )
    return pool[0]["server"]


def _password(args: argparse.Namespace) -> str:
    return os.environ.get(args.password_env, "") if args.password_env else args.password


def _run_instances(args: argparse.Namespace) -> dict:
    instances = core.list_local_sql_instances()
    result: dict = {"ok": True, "action": "instances", "instances": instances, "compatible_instances": []}
    if args.path:
        info = core.describe_bak(args.path, instances=instances)
        result["compatible_instances"] = info["compatible_instances"]
        result["min_server_product"] = info["min_server_product"]
        result["hints"] = info["hints"]
    else:
        for inst in instances:
            inst["compatible"] = True
    return result


def _run_header(args: argparse.Namespace) -> dict:
    instances = core.list_local_sql_instances()
    server = args.server or _pick_server(args.path, instances)
    password = _password(args)
    result = core.query_backup_header(
        args.path,
        server=server,
        auth=args.auth,
        user=args.user,
        password=password,
        timeout=args.timeout,
        driver=args.driver or None,
        include_files=not args.no_files,
        instances=instances,
    )
    result["server_requested"] = server
    if result["files"]:
        script = core.build_restore_script(
            args.path, result["files"], result["header"][0], args.db_name, args.data_dir, args.log_dir
        )
        result["script_text"] = script
        if args.script_out:
            target = Path(args.script_out).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(script, encoding="utf-8-sig")
            result["script"] = str(target)
    return result


def _run_restore(args: argparse.Namespace) -> dict:
    if core.is_pg_archive(args.path):
        return _run_pg_restore(args)
    instances = core.list_local_sql_instances()
    server = args.server or _pick_server(args.path, instances)
    password = _password(args)
    plan = core.plan_restore(
        args.path,
        server=server,
        auth=args.auth,
        user=args.user,
        password=password,
        timeout=args.timeout,
        driver=args.driver or None,
        db_name=args.db_name,
        data_dir=args.data_dir,
        log_dir=args.log_dir,
        replace=args.replace,
        instances=instances,
    )
    plan["server_requested"] = server
    if not args.yes:
        return {**plan, "ok": True, "executed": False}
    on_progress = None
    if args.progress:
        def on_progress(percent: float, eta: float | None) -> None:
            eta_text = f" eta {eta:.0f}s" if eta is not None else ""
            print(f"[restore] {int(percent):3d}%{eta_text}", file=sys.stderr, flush=True)  # 向下取整：没做完不显示 100%
    result = core.execute_restore(
        plan,
        auth=args.auth,
        user=args.user,
        password=password,
        timeout=args.timeout,
        driver=args.driver or None,
        on_progress=on_progress,
    )
    result["server_requested"] = server
    return result


def _run_pg_restore(args: argparse.Namespace) -> dict:
    """pg_dump 归档（文件头 PGDMP）：先出方案，--yes 才建库导入。--user / --password* / --db-name 与 SQL Server 共用。"""
    plan = core.plan_pg_restore(
        args.path,
        host=args.host,
        port=args.port,
        user=args.user,
        password=_password(args),
        db_name=args.db_name,
        replace=args.replace,
        pg_bin=args.pg_bin,
        jobs=args.jobs,
    )
    if not args.yes:
        return {**plan, "ok": True, "executed": False}
    on_progress = on_tick = None
    if args.progress:
        def on_progress(processed: int, total: int) -> None:
            print(f"[restore] {int(100 * processed / max(total, 1)):3d}%  {processed}/{total} 个对象", file=sys.stderr, flush=True)

        def on_tick(elapsed: float, processed: int, total: int) -> None:
            print(f"[restore] 已用时 {elapsed:.0f}s  {processed}/{total} 个对象", file=sys.stderr, flush=True)

    return core.execute_pg_restore(plan, password=_password(args), on_progress=on_progress, on_tick=on_tick)


def _dispatch(args: argparse.Namespace) -> dict:
    if args.command == "inspect":
        return inspect_bak(args.path)
    if args.command == "restore":
        return _run_restore(args)
    if args.command == "instances":
        return _run_instances(args)
    if args.command == "header":
        return _run_header(args)
    if args.command == "tar":
        return restore_tar(args.path, args.out)
    if args.command == "ba":
        return extract_ba(args.path, args.out)
    return process_xml(args.path)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = _dispatch(args)
    except ToolError as exc:
        error = {"code": exc.code, "message": exc.message, **exc.extra}
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": {"code": "INTERNAL", "message": str(exc)}}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
