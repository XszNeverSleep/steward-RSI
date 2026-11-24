"""Testbench CLI.

uv run python -m personal_agent.evaluation.testbench import --xlsx <file.xlsx> [--media-zip <zip>]
uv run python -m personal_agent.evaluation.testbench serve [--port 8765]
uv run python -m personal_agent.evaluation.testbench run --dataset cases_v2 --split test
uv run python -m personal_agent.evaluation.testbench compare <baseline_run> <candidate_run>
uv run python -m personal_agent.evaluation.testbench rsi-brief <train_run>
"""

import argparse
import json
import sys
from pathlib import Path

from personal_agent.evaluation.testbench.dataset import import_xlsx
from personal_agent.evaluation.testbench.gates import build_rsi_brief, compare_runs
from personal_agent.evaluation.testbench.models import load_env_file
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager

REPO = Path(__file__).resolve().parents[4]


def _csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="testbench", description="Agent 能力测试台")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("import", help="导入 xlsx 用例集")
    p.add_argument("--xlsx", required=True, type=Path)
    p.add_argument("--media-zip", type=Path)
    p.add_argument("--name", default="cases_v2")
    p.add_argument("--sheet", default="全量数据")

    p = sub.add_parser("serve", help="启动本机可视化界面")
    p.add_argument("--port", type=int, default=8765)

    p = sub.add_parser("run", help="命令行批量运行")
    p.add_argument("--dataset", default="cases_v2")
    p.add_argument("--split", default="test", choices=["test", "train", "all"])
    p.add_argument("--abilities", help="逗号分隔，如 H2,H4,K1")
    p.add_argument("--types", help="逗号分隔，如 安全,缺信息")
    p.add_argument("--cases", help="逗号分隔用例ID")
    p.add_argument("--limit", type=int)
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--no-judge", action="store_true")
    p.add_argument(
        "--media-mode",
        default="simulated",
        choices=["simulated", "vision", "skip"],
        help="simulated=用用例图片文字描述模拟M0；vision=用真实图片调视觉模型；skip=跳过图片用例",
    )
    p.add_argument(
        "--confirm-policy",
        default="auto",
        choices=["auto", "all", "clear_only", "off"],
        help="图片识别候选的第二轮：auto=按用例期望的评测轮次（期望need_info评第一轮，否则确认后评第二轮）；"
        "all=总是全部确认；clear_only=只确认清晰项；off=不确认",
    )
    p.add_argument("--label", default="")

    p = sub.add_parser("compare", help="回归门禁对比")
    p.add_argument("baseline")
    p.add_argument("candidate")

    p = sub.add_parser("rsi-brief", help="基于训练集运行生成 RSI 任务包")
    p.add_argument("run_id")

    args = parser.parse_args(argv)
    load_env_file(REPO / ".env")
    manager = RunManager(REPO)
    try:
        if args.command == "import":
            info = import_xlsx(
                args.xlsx, REPO, name=args.name, sheet=args.sheet, media_zip=args.media_zip
            )
            print(info.model_dump_json(indent=2))
        elif args.command == "serve":
            from personal_agent.evaluation.testbench.server import serve

            serve(manager, port=args.port)
        elif args.command == "run":
            config = RunConfig(
                dataset=args.dataset,
                split=args.split,
                abilities=_csv(args.abilities),
                case_types=_csv(args.types),
                case_ids=_csv(args.cases),
                limit=args.limit,
                concurrency=args.concurrency,
                judge=not args.no_judge,
                media_mode=args.media_mode,
                confirm_policy=args.confirm_policy,
                label=args.label,
            )

            def progress(state):
                print(f"\r进度 {len(state.rows)}/{len(state.cases)}", end="", flush=True)

            run_id = manager.run_blocking(config, on_case=progress)
            summary = manager.get_run(run_id)["summary"]
            print(f"\n运行 {run_id} 完成")
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        elif args.command == "compare":
            print(
                json.dumps(
                    compare_runs(manager, args.baseline, args.candidate),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "rsi-brief":
            result = build_rsi_brief(manager, args.run_id)
            print(f"RSI 任务包：{result['path']}")
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
