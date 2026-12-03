"""P0 data audit: missing-image rewrite/drop, family marks, acceptance permission, audit list."""

import json

import pytest

from personal_agent.evaluation.testbench.audit import audit_view, exposure_scan, repair_dataset
from personal_agent.evaluation.testbench.dataset import (
    Case,
    is_acceptance,
    list_datasets,
    load_cases,
    preferred_dataset,
    split_goal,
    verify_dataset,
)
from personal_agent.evaluation.testbench.gates import build_rsi_brief
from personal_agent.evaluation.testbench.runner import RunManager, source_of_cases


def _case(cid, split, *, family=None, image="", user_input="文字问题", path="", hard="", reference="参考回答", **kw):
    goal, descriptions = split_goal(user_input)
    return Case(case_id=cid, ability=cid.split("-")[0], family_id=family or cid.rsplit("-D", 1)[0], split=split,
                user_input=user_input, goal_text=goal, image_file=image, expected_path=path,
                hard_points=hard, reference_answer=reference, expected_status="success",
                image_descriptions=descriptions, **kw)


def _write(repo, name, cases):
    root = repo / "benchmarks" / "datasets"
    (root / "media").mkdir(parents=True, exist_ok=True)
    (root / "media" / "OK-01.png").write_bytes(b"png")
    with (root / f"{name}.jsonl").open("w", encoding="utf-8") as fh:
        for case in cases:
            fh.write(case.model_dump_json() + "\n")


def _source_cases():
    return [
        _case("OK-01", "train", image="真实案例图片/OK-01.png", user_input="📷 [体重秤：62.5kg]"),
        _case("K3-02", "train", user_input="[目标 1918] 午餐照片 + 晚饭怎么吃？", path="H5.2 → H5.1"),
        _case("K3-02-D1", "train", image="真实案例图片/K3-02.png", user_input="[目标 1918] 📷 [午餐照片] + 晚上吃点啥合适",
              path="M0 → H5.2 → H5.1"),
        _case("K3-02-D4", "train", image="真实案例图片/K3-02.png",
              user_input="[目标 1918；上文：早餐已估算约 350 kcal] 📷 [午餐照片：米饭、红烧肉、炒青菜] + 晚饭咋安排",
              path="M0 → H5.2 → H5.1", hard="午餐约 750 kcal；✅ 剩余额度 = 1918 − 350 − 750 = 818 kcal"),
        _case("K3-02-D5", "test", image="真实案例图片/K3-02.png",
              user_input="[目标 1918；已记录早餐 600、下午茶 500] 📷 [午餐照片：米饭、红烧肉、炒青菜] + 晚饭还能吃吗",
              path="M0 → H5.2 → H5.1", hard="午餐约 750 kcal；✅ 剩余额度约 68 kcal", reference="（测试集不提供参考回答）"),
        _case("C4-02-D1", "train", image="真实案例图片/C4-02.png",
              user_input="📷 [还款计划截图：100 万、3%、30 年、已还 5 年] + \"手里 20 万想提前还贷\"",
              path="→ F2 优先", reference="截图识别：贷款 100 万、3%、30 年、已还 5 年，请确认。\n\n建议先留足应急金。"),
        _case("H1-01", "test", reference="（测试集不提供参考回答）"),
    ]


@pytest.fixture
def repo(tmp_path):
    _write(tmp_path, "src_v1", _source_cases())
    return tmp_path


def test_reviewed_repairs_rewrite_drop_mark_and_freeze(repo):
    report = repair_dataset(repo, "src_v1", "fixed_v1")
    cases = {c.case_id: c for c in load_cases(repo / "benchmarks/datasets/fixed_v1.jsonl")}
    assert report["frozen"] is True
    assert "K3-02-D1" not in cases and [d["case_id"] for d in report["dropped"]] == ["K3-02-D1"]
    assert report["train_effective"] == 4 and report["acceptance_effective"] == 2

    d4 = cases["K3-02-D4"]
    assert d4.image_file == "" and not d4.image_descriptions and "📷" not in d4.user_input
    assert "图片" not in d4.goal_text and "红烧肉" in d4.goal_text
    assert d4.expected_path == "H5.2 → H5.1" and d4.media_mode == "text_rewrite"
    assert d4.hard_points.startswith("午餐约 750 kcal")  # non-visual assertions are kept verbatim

    c4 = cases["C4-02-D1"]
    assert c4.expected_path == "→ F2 优先"  # only M0 nodes are touched
    assert "截图识别" not in c4.reference_answer and "建议先留足应急金" in c4.reference_answer

    d5 = cases["K3-02-D5"]  # acceptance member keeps its ID, rewritten instead of deleted
    assert d5.access == "acceptance_only" and d5.acceptance_only and d5.media_mode == "text_rewrite"
    assert d5.family_link == "acceptance_variant" and d5.cross_split_family
    assert cases["K3-02"].family_link == "train_sibling" and cases["K3-02"].access == "optimizer_visible"
    assert cases["H1-01"].family_link == "" and cases["H1-01"].acceptance_only
    assert cases["OK-01"].media_mode == "image" and cases["OK-01"].image_file

    assert report["families"] == [{"family_id": "K3-02", "train": ["K3-02", "K3-02-D4"], "acceptance": ["K3-02-D5"]}]
    assert report["media_mode_changes"] == {"image→text_rewrite": 3, "image→dropped": 1}
    assert report["id_map"]["K3-02-D1"]["action"] == "dropped" and report["id_map"]["K3-02-D1"]["after"] is None
    assert report["id_map"]["K3-02-D4"]["action"] == "rewritten"
    assert report["id_map"]["OK-01"]["action"] == "kept"
    assert report["ability_coverage"]["train_changed"] == {"K3": [3, 2]}
    assert report["reference_column"]["acceptance_placeholder"] == 2
    assert report["after"]["missing_image_cases"] == []
    view = audit_view(repo, "fixed_v1")
    assert "id_map" not in view and view["id_map_summary"] == {"kept": 3, "rewritten": 3, "dropped": 1}

    check = verify_dataset(repo, "fixed_v1", acceptance=True)
    assert check["frozen"] and check["sha256"] == report["hashes"]["target_sha256"]
    assert [d.name for d in list_datasets(repo) if d.frozen] == ["fixed_v1"]
    assert preferred_dataset(repo) == "fixed_v1"

    path = repo / "benchmarks/datasets/fixed_v1.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="哈希不一致"):
        verify_dataset(repo, "fixed_v1", acceptance=False)


def test_unreviewed_gaps_leave_version_unfrozen(repo):
    _write(repo, "src_v2", [
        _case("Z1-01-D1", "train", image="x/Z1-01.png", user_input="📷 [账单：餐饮 320 元，交通 80 元] 帮我记账"),
        _case("Z1-01-D2", "train", image="x/Z1-01.png", user_input="📷 [照片] 这是什么"),
        _case("Z1-01-D5", "test", image="x/Z1-01.png", user_input="📷 [照片] 还能吃吗"),
    ])
    report = repair_dataset(repo, "src_v2", "fixed_v2")
    assert report["frozen"] is False
    assert report["unreviewed"] == ["Z1-01-D1", "Z1-01-D2"]
    assert report["needs_manual_repair"] == ["Z1-01-D5"]
    rewritten = {c.case_id: c for c in load_cases(repo / "benchmarks/datasets/fixed_v2.jsonl")}
    assert "待人工审核" in rewritten["Z1-01-D1"].repair_note
    assert verify_dataset(repo, "fixed_v2", acceptance=False)["frozen"] is False
    with pytest.raises(ValueError, match="尚未冻结"):
        verify_dataset(repo, "fixed_v2", acceptance=True)


def test_versions_are_immutable_and_preview_writes_nothing(repo):
    preview = repair_dataset(repo, "src_v1", "fixed_v3", dry_run=True)
    assert preview["dry_run"] and not (repo / "benchmarks/datasets/fixed_v3.jsonl").exists()
    repair_dataset(repo, "src_v1", "fixed_v3")
    with pytest.raises(ValueError, match="已存在"):
        repair_dataset(repo, "src_v1", "fixed_v3")
    with pytest.raises(ValueError, match="不可原地修改"):
        repair_dataset(repo, "src_v1", "src_v1")


def test_exposure_scan_flags_acceptance_text_in_agent_prompts(tmp_path):
    secret = "晚餐建议清淡少量，蔬菜加少量蛋白，可接受轻微超标"
    cases = [
        Case(case_id="H5-09-D5", ability="H5", split="test", access="acceptance_only", user_input="晚饭还能吃吗",
             goal_text="晚饭还能吃吗", reference_answer=secret),
        Case(case_id="H5-01", ability="H5", split="train", access="optimizer_visible", user_input="晚饭还能吃吗",
             goal_text="晚饭还能吃吗"),
    ]
    clean = exposure_scan(tmp_path, cases)
    assert clean["status"] == "no_direct_exposure_found"
    assert clean["train_acceptance_same_text"] == [{"acceptance": "H5-09-D5", "train": ["H5-01"]}]
    prompt = tmp_path / "src/personal_agent/agents/health/prompts/reply.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text(f"示例：{secret}\n", encoding="utf-8")
    leaked = exposure_scan(tmp_path, cases)
    assert leaked["status"] == "suspected_exposure"
    assert leaked["direct_hit_cases"] == ["H5-09-D5"]


def test_acceptance_cases_never_reach_optimizer_material(tmp_path):
    accept = {"case_id": "H1-01", "split": "train", "access": "acceptance_only"}
    assert is_acceptance(accept) and is_acceptance({"split": "test"}) and not is_acceptance({"split": "train"})
    assert source_of_cases({"split": "train"}, [accept]) == "acceptance"
    assert source_of_cases({"split": "train"}, [{"split": "train", "access": "optimizer_visible"}]) == "train"

    manager = RunManager(tmp_path, adapter_factory=lambda c: None, judge_factory=lambda: (None, {}))
    run = manager.root / "20261129-000000-abcdef"
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps(
        {"run_id": run.name, "state": "done", "source": "train", "planned": 1,
         "config": {"split": "train", "dataset": "x", "agent": "steward"}}), encoding="utf-8")
    record = {"case": {"case_id": "H1-01", "family_id": "H1-01", "ability": "H1", "goal_text": "q",
                       "split": "train", "access": "acceptance_only", "user_input": "q"},
              "outcome": {"status": "success", "reply": "r"},
              "verification": {"verdict": "fail", "checks": [{"dimension": "content", "item": "x", "passed": False}],
                               "primary_attribution": "health", "attribution": ["health"]}}
    (run / "results.jsonl").write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = manager.verifier_summary(run.name)
    assert summary["round"]["source"] == "acceptance"
    assert summary["round"]["optimizer_visible"] is False
    with pytest.raises(ValueError, match="独立验收样本"):
        build_rsi_brief(manager, run.name)
