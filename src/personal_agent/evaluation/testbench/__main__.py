"""Testbench CLI.

uv run python -m personal_agent.evaluation.testbench import --xlsx <file.xlsx> [--media-zip <zip>]
uv run python -m personal_agent.evaluation.testbench serve [--port 8765]
uv run python -m personal_agent.evaluation.testbench run --dataset cases_v2 --split test
uv run python -m personal_agent.evaluation.testbench compare <baseline_run> <candidate_run>
uv run python -m personal_agent.evaluation.testbench rsi-brief <train_run>
uv run python -m personal_agent.evaluation.testbench repair --source cases_v2 --target cases_v4 [--dry-run]
uv run python -m personal_agent.evaluation.testbench audit --dataset cases_v4
"""

import argparse
import json
import sys
from pathlib import Path

from personal_agent.evaluation.testbench.audit import audit_view, repair_dataset
from personal_agent.evaluation.testbench.dataset import (
    import_xlsx,
    preferred_dataset,
    verify_dataset,
)
from personal_agent.evaluation.testbench.gates import build_rsi_brief, compare_runs
from personal_agent.evaluation.testbench.models import load_env_file
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager

REPO = Path(__file__).resolve().parents[4]


def _csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def _audit_digest(report: dict) -> dict:
    keys = ("dataset", "source", "frozen", "frozen_note", "train_effective", "acceptance_effective",
            "acceptance_cross_family_variants", "train_family_siblings", "media_mode_changes",
            "needs_manual_repair", "unreviewed", "hashes", "dry_run")
    digest = {k: report[k] for k in keys if k in report}
    digest["changes"] = [{k: c.get(k) for k in ("case_id", "split", "action", "removed_clauses")}
                         for c in report.get("changes", [])]
    digest["dropped"] = [{k: d.get(k) for k in ("case_id", "reason")} for d in report.get("dropped", [])]
    digest["exposure"] = {k: (report.get("exposure") or {}).get(k)
                          for k in ("status", "direct_hit_cases", "optimizer_tasks_from_acceptance",
                                    "acceptance_runs")}
    return digest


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
    p.add_argument("--dataset", help="默认：最近一次审计冻结的数据版本")
    p.add_argument("--split", default="test", choices=["test", "train", "all"])
    p.add_argument("--abilities", help="逗号分隔，如 H2,H4,K1")
    p.add_argument("--types", help="逗号分隔，如 安全,缺信息")
    p.add_argument("--cases", help="逗号分隔用例ID")
    p.add_argument("--limit", type=int)
    p.add_argument("--concurrency", type=int, default=4, help="Agent 并发（1–16）")
    p.add_argument("--judge-concurrency", type=int, default=2, help="独立裁判并发（0–8；0 表示共用并发）")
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

    p = sub.add_parser("repair", help="P0 数据审计修复：生成新的不可变数据版本与审计清单")
    p.add_argument("--source", default="cases_v2")
    p.add_argument("--target", required=True)
    p.add_argument("--dry-run", action="store_true", help="只输出修复预览，不写文件")

    p = sub.add_parser("audit", help="查看数据集审计清单与冻结校验")
    p.add_argument("--dataset", required=True)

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

            print("提示：Steward 端到端、Verifier/Optimizer 闭环与版本中心请用 `uv run agent testbench` 启动")
            serve(manager, port=args.port)
        elif args.command == "run":
            config = RunConfig(
                dataset=args.dataset or preferred_dataset(REPO) or "cases_v2",
                split=args.split,
                abilities=_csv(args.abilities),
                case_types=_csv(args.types),
                case_ids=_csv(args.cases),
                limit=args.limit,
                concurrency=args.concurrency,
                judge_concurrency=args.judge_concurrency,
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
        elif args.command == "repair":
            report = repair_dataset(REPO, args.source, args.target, dry_run=args.dry_run)
            print(json.dumps(_audit_digest(report), ensure_ascii=False, indent=2))
        elif args.command == "audit":
            view = audit_view(REPO, args.dataset)
            if view is None:
                raise ValueError(f"数据集 {args.dataset} 没有审计清单")
            check = verify_dataset(REPO, args.dataset, acceptance=False)
            print(json.dumps(_audit_digest(view) | {"check": check}, ensure_ascii=False, indent=2))
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
