"""JSON CLI sidecar for the DataGetTool core.

The toolbox calls this file as a subprocess; it does not import the tkinter GUI.

Commands
    inspect    --path X.bak               诊断 .bak：格式 / 版本 / 兼容实例 / 可直接执行的 SQL
    instances  [--path X.bak]             列出本机 SQL Server 实例，可同时判断谁能读取 X.bak
    header     --path X.bak [--server S]  通过实例执行 RESTORE HEADERONLY / FILELISTONLY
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
            item.add_argument("--out", default="")

    instances = sub.add_parser("instances", help="列出本机 SQL Server 实例")
    instances.add_argument("--path", default="", help="可选：同时判断各实例能否读取该 .bak")

    header = sub.add_parser("header", help="通过 SQL Server 实例读取备份头并生成还原脚本")
    header.add_argument("--path", required=True)
    header.add_argument(
        "--server",
        default="",
        help=r"实例名，如 .\MSSQLSERVER22；省略时自动选用本机第一个兼容且在运行的实例",
    )
    header.add_argument("--auth", choices=("windows", "sql"), default="windows")
    header.add_argument("--user", default="")
    header.add_argument("--password-env", default="", help="从该环境变量读取密码（不要把密码写在命令行里）")
    header.add_argument("--password", default="", help="直接给密码（会留在 shell 历史里，仅供脚本内部使用）")
    header.add_argument("--driver", default="", help="指定 ODBC 驱动名，默认自动选择")
    header.add_argument("--timeout", type=int, default=10)
    header.add_argument("--no-files", action="store_true", help="只执行 RESTORE HEADERONLY")
    header.add_argument("--script-out", default="", help="把生成的 RESTORE DATABASE 脚本写到该文件")
    header.add_argument("--db-name", default="", help="还原脚本使用的数据库名，默认取备份头里的库名")
    header.add_argument("--data-dir", default="", help="数据文件目标目录（SQL Server 服务端路径）")
    header.add_argument("--log-dir", default="", help="日志文件目标目录（SQL Server 服务端路径）")
    return parser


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
    server = args.server
    if not server:
        info = core.describe_bak(args.path, instances=instances)
        running = [i for i in instances if i.get("compatible") and i.get("state") == "RUNNING"]
        pool = running or [i for i in instances if i.get("compatible")]
        if not pool:
            raise ToolError(
                "NO_COMPATIBLE_INSTANCE",
                "本机没有能读取该备份的 SQL Server 实例（或未安装），请用 --server 指定。",
                extra={"compatible_instances": [], "hints": info["hints"]},
            )
        server = pool[0]["server"]
    password = os.environ.get(args.password_env, "") if args.password_env else args.password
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


def _dispatch(args: argparse.Namespace) -> dict:
    if args.command == "inspect":
        return inspect_bak(args.path)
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
