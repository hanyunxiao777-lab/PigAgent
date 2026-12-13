"""本地 Agent 命令行。预检、确认和补件分别执行，默认不等待耗时任务。"""

import argparse
import os
import json
from pathlib import Path

from ..clients.database import PersistenceDisabled
from ..config import load_config
from ..paths import DEFAULT_CONFIG, Workspace
from .controller import LocalAgent
from pig_agent.agent.planning.modes import GOALS, MODES, validate_grant
from .state import DEFAULT_WORKSPACE, log_event


def read_json(path):
    """读取用户提供的配置，只接受 UTF-8 JSON 对象。"""
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise TypeError("方案和补件均需 JSON 对象")
    return value


def chat(agent, args):
    """绑定用户在本机指定的材料。单次调用返回 JSON，交互模式保留对话与方案上下文。"""
    from pig_agent.agent.dialogue.react import Conversation

    request = read_json(args.request) if args.request else None
    if args.table:
        request = {"inputs": {"tables": args.table}}
    if args.review_columns or (args.table and args.message is None):
        from pig_agent.agent.ingestion.columns import interview_tables

        if args.message is not None or request is None:
            raise ValueError("字段对话需要交互式 --table 或 --request 原始任务，不能配合 --message")
        request = interview_tables(request, agent.store.config)
        if request is None:
            return None
    if args.dataset_id:
        # 会话开始时固定版本，避免在多轮对话中途切到刚由其他人提交的补件。
        meta = agent.catalog.metadata(args.dataset_id, args.version_id)
        request = {"inputs": {key: meta[key] for key in ("dataset_id", "version_id")}}
    elif args.version_id:
        raise ValueError("--version-id 需要配合 --dataset-id")
    if args.mode or args.goal or args.authorization:
        if request is None:
            raise ValueError("模式与授权需要绑定档案或初始任务")
        if args.mode:
            request["mode"] = args.mode
        if args.goal:
            request["goal"] = args.goal
    session = Conversation(
        agent, request=request, plan_id=args.plan, run_id=args.run, config=load_config(args.config)
    )
    try:
        if args.authorization:
            session.authorization = read_json(args.authorization)
            validate_grant(request, session.authorization)
        if args.message is not None:
            return session.ask(args.message)
        print("输入问题，或使用 /show、/confirm 方案号、/status、/cancel、/exit。")
        while True:
            try:
                line = input("你 > ").strip()
                if line == "/exit":
                    break
                if line:
                    print(json.dumps(session.ask(line), ensure_ascii=False, indent=2, allow_nan=False))
            except (EOFError, KeyboardInterrupt):
                break
            except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
                log_event(agent.store.root, "chat.failed", error=type(exc).__name__)
                print(str(exc))
    finally:
        session.close()


def main(argv=None):
    """把命令分派到同一控制器，输出可供后续程序解析的 JSON 和运行号。"""
    parser = argparse.ArgumentParser(prog="python -m pig_agent.agent", description=__doc__)
    parser.add_argument("--workspace", default=DEFAULT_WORKSPACE, help="档案、运行、日志和知识库根目录")
    parser.add_argument("--config", default=os.getenv('PIGAGENT_CONFIG', DEFAULT_CONFIG), help="数据库、LLM 和检索的 INI 文件")
    parser.add_argument("--workers", type=int, default=2, help="生成方案时指定每次运行的并发上限")
    sub = parser.add_subparsers(dest="action", required=True)
    mapping = sub.add_parser("map-columns", help="只检查单张表的列名，不导入数据")
    mapping.add_argument("path")
    mapping.add_argument("--sheet")
    mapping.add_argument("--registry")
    mapping.add_argument("--llm", action="store_true", help="授权发送全部表头及候选标准键给 LLM")
    archive = sub.add_parser("import", help="将任务 JSON 的 inputs 登记为新数据集或补件版本")
    archive.add_argument("request")
    archive.add_argument("--dataset-id", help="给已有数据集追加原件")
    versions = sub.add_parser("datasets", help="查看已归档的数据集及版本")
    versions.add_argument("dataset_id", nargs="?")
    build = sub.add_parser("kb-build", help="用选定的 Markdown 或 TXT 全量重建知识库")
    build.add_argument("files", nargs="+")
    build.add_argument(
        "--download-model", action="store_true",
        help="允许从 Hugging Face 获取嵌入模型并缓存。仅首次联网建库需要，不授予资料外发权限",
    )
    build.add_argument("--allow-llm", action="store_true", help="授权将命中片段随问题发送给 LLM")
    sub.add_parser("search", help="本地混合检索").add_argument("query")
    dialogue = sub.add_parser("chat", help="LLM 自然语言规划或本地会话控制")
    source = dialogue.add_mutually_exclusive_group()
    source.add_argument("--request", help="任务 JSON")
    source.add_argument("--plan", help="已有方案号")
    source.add_argument("--run", help="已有运行号")
    source.add_argument("--table", action="append", help="本地表格，交互模式会发送列名给 LLM 逐表核对")
    dialogue.add_argument("--review-columns", action="store_true", help="授权逐列识别、追问和确认原始任务表头")
    source.add_argument("--dataset-id", help="已归档的数据集编号")
    dialogue.add_argument("--version-id", help="指定档案版本，默认绑定会话开始时的最新版本")
    dialogue.add_argument("--mode", choices=MODES, help="新会话分析模式")
    dialogue.add_argument("--goal", choices=GOALS, help="分析目标")
    dialogue.add_argument("--authorization", help="自动分析的用户授权 JSON 路径")
    dialogue.add_argument("--message", help="只处理一条消息，省略时开启多轮会话")
    for name, help_text in (("inspect", "只读预检"), ("plan", "生成待确认方案")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("request")
        if name == "plan":
            command.add_argument("--mode", choices=MODES)
            command.add_argument("--goal", choices=GOALS)
            command.add_argument("--authorization", help="自动分析的用户授权 JSON 路径")
    for name in ("show", "confirm", "revise"):
        item = sub.add_parser(name)
        item.add_argument("plan_id")
        if name == "confirm":
            item.add_argument("--wait", action="store_true")
        if name == "revise":
            item.add_argument("patch")
    for name in ("status", "watch", "wait", "result", "cancel", "resume"):
        item = sub.add_parser(name)
        item.add_argument("run_id")
        if name == "resume":
            item.add_argument("patch", nargs="?")
        if name == "result":
            item.add_argument("step", nargs="?")
    args = parser.parse_args(argv)
    try:
        if args.action == "map-columns":
            # 表头诊断无需业务库，不受外部数据库可用性影响。
            from pig_agent.agent.ingestion.columns import suggest_columns

            result = suggest_columns(args.path, sheet=args.sheet, registry=args.registry,
                                     use_llm=args.llm, config=load_config(args.config))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        name = args.action
        # 纯知识库命令无需启动业务库和报告缓存，切换 MySQL 时仍使用同一工作空间的知识库。
        if name not in ("kb-build", "search"):
            agent = LocalAgent(args.workspace, max_workers=args.workers, config_path=args.config)
        if name == "datasets":
            result = agent.catalog.versions(args.dataset_id)
        elif name == "import":
            result = agent.import_dataset(read_json(args.request)["inputs"], dataset_id=args.dataset_id)
        elif name in ("kb-build", "search"):
            from pig_agent.agent.dialogue.rag import KnowledgeBase

            # 联网许可只对本次建库生效。日常搜索和对话不隐式下载大文件。
            kb = KnowledgeBase(
                Workspace(args.workspace).knowledge, load_config(args.config),
                download_model=name == "kb-build" and args.download_model,
            )
            if name == "kb-build":
                result = kb.build(args.files, allow_llm=args.allow_llm)
            else:
                result = kb.search(args.query)
            log_event(Workspace(args.workspace).root, "knowledge." + name, device=result.get("device"),
                      index_version=result.get("version") or result.get("index_version"))
        elif name == "chat":
            result = chat(agent, args)
            if result is None:
                return 0
        elif name == "inspect":
            result = agent.inspect_dataset(read_json(args.request)["inputs"])
        elif name == "plan":
            request = read_json(args.request)
            if args.mode:
                request["mode"] = args.mode
            if args.goal:
                request["goal"] = args.goal
            grant = read_json(args.authorization) if args.authorization else None
            result = agent.draft_plan(request, authorization=grant)
        elif name == "show":
            result = agent.get_plan(args.plan_id)
        elif name == "revise":
            result = agent.revise_plan(args.plan_id, read_json(args.patch))
        elif name == "confirm":
            result = agent.confirm_plan(args.plan_id, wait=args.wait)
        elif name == "resume":
            result = agent.resume_run(args.run_id, read_json(args.patch) if args.patch else {})
        elif name == "result":
            result = agent.query_results(args.run_id, args.step)
        elif name == "cancel":
            result = agent.cancel_run(args.run_id)
        elif name == "wait":
            result = agent.wait(args.run_id)
        elif name == "watch":
            for run in agent.watch(args.run_id):
                event = {
                    k: run[k]
                    for k in ("run_id", "dataset_id", "version_id", "version", "status", "progress", "delivered", "unresolved")
                }
                print(json.dumps(event, ensure_ascii=False), flush=True)
            return 0
        else:
            result = agent.get_run(args.run_id)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except PersistenceDisabled as exc:
        # 业务存储未启用时不创建持久化的命令日志。
        parser.error(str(exc))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, ImportError) as exc:
        log_event(Workspace(args.workspace).root, "command.failed", command=args.action, error=type(exc).__name__)
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
