"""按工具名运行第 01–16 项。使用 python -m pig_agent.tools 工具名 --help 查看参数。"""

import argparse
import json
from pathlib import Path

from ..agent.state import log_event
from ..paths import Workspace
from pig_agent.domain.snapshot import load_snapshot
from . import TOOL_IDS, _tool_module, get_tool


def resolve(value):
    """递归展开参数文件里的快照和 JSON 引用。引用路径相对于工作目录。"""
    if isinstance(value, list):
        return [resolve(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"$snapshot"}:
        return load_snapshot(value["$snapshot"])
    if set(value) == {"$json"}:
        # 读取已有结果时不递归解释其中的原始用户数据。
        return json.loads(Path(value["$json"]).read_text(encoding="utf-8-sig"))
    return {key: resolve(item) for key, item in value.items()}


def main(argv=None):
    """解析注册名后将剩余参数完整交给相应入口，包括各工具自己的 --help 和 --output。"""
    parser = argparse.ArgumentParser(prog="python -m pig_agent.tools", description=__doc__)
    parser.add_argument("tool", choices=TOOL_IDS)
    parser.add_argument("arguments", nargs=argparse.REMAINDER, help="所选工具的参数")
    args = parser.parse_args(argv)
    prog = f"{parser.prog} {args.tool}"
    # 01–04 直接解析档案、表格与文件组。共用模块内的解析器，避免重复定义这些参数。
    command = getattr(_tool_module(args.tool), "main", None)
    if args.tool == "ingest":
        # 统一导入支持单独的工作空间设置，事件在导入入口登记，避免重复记录。
        return command(args.arguments, prog=prog)
    try:
        code = (command(args.arguments, prog=prog) if command is not None
                else _run_json(args.tool, args.arguments, prog))
    except SystemExit as exc:
        # argparse 的帮助请求以状态码 0 退出，不产生虚假的计算日志。
        if exc.code:
            log_event(Workspace().root, "tool.failed", tool=args.tool, exit_code=exc.code)
        raise
    except Exception as exc:
        log_event(Workspace().root, "tool.failed", tool=args.tool, error=type(exc).__name__)
        raise
    log_event(Workspace().root, "tool.finished", tool=args.tool, exit_code=code)
    return code


def _run_json(tool, argv, prog):
    """执行采用 JSON 关键字参数的分析工具。独立报告只允许新建，阻塞时返回退出码 2。"""
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("params", type=Path, help="UTF-8 JSON 关键字参数")
    parser.add_argument("--output", type=Path, help="可选的独立报告文件")
    args = parser.parse_args(argv)
    try:
        if args.output and args.output.exists():
            raise FileExistsError(f"目标已存在 {args.output}")
        params = resolve(json.loads(args.params.read_text(encoding="utf-8-sig")))
        report = get_tool(tool)(**params)
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf8") as stream:
                stream.write(payload + "\n")
        else:
            print(payload)
        return 0 if report["status"] == "SUCCEEDED" else 2
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
