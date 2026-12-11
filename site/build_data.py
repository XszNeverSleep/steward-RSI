#!/usr/bin/env python3
"""从 RSI 测试台运行记录生成产品页的评测数据快照（assets/data.js）。

只读取 artifacts/testbench/runs/*/manifest.json 和 benchmarks/datasets/cases_v4.meta.json，
只输出聚合指标（通过率、用例数、耗时），不读 results.jsonl，不包含任何用户原话或健康数值。

用法：
    python3 build_data.py                       # 默认读取上一级（仓库根）
    python3 build_data.py --repo /path/to/steward-RSI --tests 1398
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent

H2_SERIES = [
    ("h2-train", "v0"),
    ("h2-train-v2", "v2"),
    ("h2-train-v3", "v3"),
    ("h2-train-v4", "v4"),
    ("h2-train-v5", "v5"),
    ("h2-train-v6", "v6"),
    ("final-h2", "final"),
]
MEDIA_SERIES = [
    ("media-train-v1", "v1"),
    ("media-train-v2", "v2"),
    ("media-train-v3", "v3"),
    ("media-train-v4", "v4"),
    ("media-train-v6", "v6"),
]
SCALE_RUNS = [
    ("Steward 端到端 · 全量训练集 · 开启裁判", "steward-agent 端到端全量"),
    ("health-train-full-main-675d7cf", "健康 Agent 全量"),
    ("final-h2", "H2 身体指标 final"),
    ("final-sim", "多模态（模拟识图）final"),
    ("final-vision", "多模态（真实识图）final"),
    ("boundary-train-v2", "边界 / 越界拒答"),
    ("h2-device-v2", "手机设备数据"),
]
DOMAIN_NAMES = {
    "F": "金融 F1–F7",
    "H": "健康 H1–H6",
    "C": "跨域组合 C1–C11",
    "K": "健康组合 K1–K4",
    "M": "多模态 M0",
    "R": "路由 R1",
}


def load_runs(repo: Path) -> dict[str, dict]:
    runs: dict[str, dict] = {}
    for path in sorted((repo / "artifacts/testbench/runs").glob("*/manifest.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        label = (data.get("config") or {}).get("label") or data.get("run_id", "")
        runs[str(label)] = data
    return runs


def rate(run: dict | None) -> float | None:
    if not run or run.get("state") != "done":
        return None
    value = (run.get("summary") or {}).get("pass_rate")
    return round(float(value) * 100, 1) if isinstance(value, (int, float)) else None


def counted(run: dict) -> int:
    s = run.get("summary") or {}
    return int(s.get("counted") or s.get("done") or run.get("planned") or 0)


def series(runs: dict, spec: list[tuple[str, str]]) -> list[dict]:
    out = []
    for label, short in spec:
        r = rate(runs.get(label))
        if r is not None:
            out.append({"x": short, "label": label, "rate": r, "n": counted(runs[label])})
    return out


def domain_breakdown(run: dict | None) -> list[dict]:
    if not run:
        return []
    agg: dict[str, dict[str, int]] = {}
    for ability, v in ((run.get("summary") or {}).get("by_ability") or {}).items():
        key = str(ability)[:1]
        if key not in DOMAIN_NAMES or not isinstance(v, dict):
            continue
        slot = agg.setdefault(key, {"total": 0, "pass": 0})
        slot["total"] += int(v.get("total") or 0)
        slot["pass"] += int(v.get("pass") or 0)
    out = []
    for key in DOMAIN_NAMES:
        if key in agg and agg[key]["total"]:
            t, p = agg[key]["total"], agg[key]["pass"]
            out.append({"name": DOMAIN_NAMES[key], "total": t, "pass": p, "rate": round(p / t * 100, 1)})
    return out


def build(repo: Path, tests: int | None) -> dict:
    runs = load_runs(repo)
    meta_path = repo / "benchmarks/datasets/cases_v4.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    final_h2 = runs.get("final-h2") or {}
    fs = final_h2.get("summary") or {}

    scale = []
    for label, name in SCALE_RUNS:
        r = rate(runs.get(label))
        if r is not None:
            scale.append({"name": name, "n": counted(runs[label]), "rate": r})

    by_type = [
        {"name": k, "total": v.get("total", 0), "rate": round(float(v.get("rate") or 0) * 100, 1)}
        for k, v in (fs.get("by_type") or {}).items()
        if isinstance(v, dict)
    ]

    return {
        "snapshot": dt.date.today().isoformat(),
        "hero": {
            "cases_total": meta.get("total"),
            "cases_test": (meta.get("by_split") or {}).get("test"),
            "abilities": len(meta.get("by_ability") or {}),
            "runs": len(runs),
            "tests": tests,
        },
        "h2": series(runs, H2_SERIES),
        "media": series(runs, MEDIA_SERIES),
        "scale": scale,
        "domains": domain_breakdown(runs.get("Steward 端到端 · 全量训练集 · 开启裁判")),
        "final_h2": {
            "pass": (fs.get("verdicts") or {}).get("pass"),
            "total": fs.get("counted"),
            "rate": rate(final_h2),
            "p50_s": round(((fs.get("latency_ms") or {}).get("p50") or 0) / 1000, 1),
            "by_type": by_type,
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--tests", type=int, default=1398, help="pytest --collect-only 收集到的测试数")
    ap.add_argument("--out", type=Path, default=HERE / "assets/data.js")
    args = ap.parse_args()

    data = build(args.repo.resolve(), args.tests)
    payload = json.dumps(data, ensure_ascii=False, indent=2).replace("</", "<\\/")
    args.out.write_text(f"window.STEWARD_DATA = {payload};\n", encoding="utf-8")
    print(f"wrote {args.out} · runs={data['hero']['runs']} · h2={len(data['h2'])} · scale={len(data['scale'])}")


if __name__ == "__main__":
    main()
