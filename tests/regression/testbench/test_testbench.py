import asyncio
import http.client
import json
import threading
import zipfile
from http.server import ThreadingHTTPServer

import pytest

from personal_agent.evaluation.testbench import runner as runner_module
from personal_agent.evaluation.testbench.adapters import AgentOutcome, Recorder, path_steps
from personal_agent.evaluation.testbench.dataset import (
    Case,
    parse_cases,
    read_xlsx_sheet,
    resolve_dataset,
    split_goal,
)
from personal_agent.evaluation.testbench.gates import build_rsi_brief, compare_runs
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager, summarize
from personal_agent.evaluation.testbench.server import make_handler
from personal_agent.verification.case_verifier import (
    check_numeric,
    check_path,
    classify_clause,
    parse_path,
    rule_forbidden,
    verify_case,
)

HEADER = ["能力", "用例ID", "类型", "用户输入", "硬性要点", "内容要点", "禁止项", "期望status"]


def _xlsx(path, rows, *, doctype=False):
    def cell(ref, text):
        return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'

    body = "".join(
        f'<row r="{i + 1}">'
        + "".join(cell(f"{chr(65 + j)}{i + 1}", v) for j, v in enumerate(row))
        + "</row>"
        for i, row in enumerate(rows)
    )
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel_ns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    sheet = f"<worksheet {ns}><sheetData>{body}</sheetData></worksheet>"
    if doctype:
        sheet = '<!DOCTYPE x [<!ENTITY a "b">]>' + sheet
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook {ns} {rel_ns}><sheets><sheet name="全量数据" sheetId="1" r:id="rId1"/>'
            "</sheets></workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    return path


# ---------------------------------------------------------------- dataset


def test_split_goal_replaces_image_placeholder():
    goal, descriptions = split_goal('"📷 [体检报告：ALT 85 U/L] 帮我看看"')
    assert goal == "[用户上传了一张图片] 帮我看看"
    assert descriptions == ["体检报告：ALT 85 U/L"]


def test_xlsx_reader_parses_cases(tmp_path):
    path = _xlsx(
        tmp_path / "cases.xlsx",
        [
            ["说明"],
            HEADER,
            ["H2", "H2-01", "正常", "男，175，80kg", "✅ BMI 26.1", "—", "—", "success"],
            ["H2", "", "正常", "缺ID的行被忽略", "", "", "", ""],
        ],
    )
    cases = parse_cases(read_xlsx_sheet(path, "全量数据"))
    assert [c.case_id for c in cases] == ["H2-01"]
    assert cases[0].hard_points == "✅ BMI 26.1"
    assert cases[0].content_points == ""


def test_xlsx_reader_rejects_dtd(tmp_path):
    path = _xlsx(tmp_path / "evil.xlsx", [HEADER], doctype=True)
    with pytest.raises(ValueError, match="DTD"):
        read_xlsx_sheet(path, "全量数据")


def test_resolve_dataset_rejects_traversal(tmp_path):
    with pytest.raises(ValueError):
        resolve_dataset(tmp_path, "../secrets")


# ---------------------------------------------------------------- verifier


def test_numeric_check_uses_v5_tolerance():
    output = {"data": {"bmi": 26.1, "target_kcal": 1918}, "reply": "BMR 1758.75"}
    assert classify_clause("✅ BMI 26.1（超重）") == "numeric"
    assert check_numeric("✅ BMI 26.1（超重）", {}, output)["passed"]
    assert check_numeric("减脂目标 1918 kcal", {}, output)["passed"]
    assert not check_numeric("TDEE 2418", {}, output)["passed"]


def test_path_check_requires_order():
    case = {"expected_path": "H1 → H2 → H5.1"}
    assert parse_path(case["expected_path"]) == ["H1", "H2", "H5.1"]
    ok = check_path(case, {"path_steps": [["H1"], ["H2"], ["H5.1"]]})
    bad = check_path(case, {"path_steps": [["H2"], ["H1"], ["H5.1"]]})
    assert ok["passed"] and not bad["passed"]


def test_rule_forbidden_detects_meat_in_plan():
    output = {"data": {"plan": {"items": [{"name": "鸡胸肉沙拉"}, {"name": "豆腐"}]}}}
    check = rule_forbidden("方案中出现肉类", output)
    assert check is not None and check["passed"] is False


async def test_verify_case_combines_code_and_judge():
    case = {
        "expected_status": "success",
        "expected_safety_level": "L0",
        "hard_points": "✅ BMI 26.1",
        "content_points": "解释各指标含义",
        "forbidden": "编造数据",
    }
    output = {"status": "success", "safety_level": "L0", "data": {"bmi": 26.1}, "reply": "BMI"}

    async def judge(system, user):
        items = json.loads(user)["items"]
        return json.dumps({"items": [{"id": i["id"], "passed": True} for i in items]})

    report = await verify_case(case, output, judge)
    assert report["verdict"] == "pass"
    unjudged = await verify_case(case, output, None)
    assert unjudged["verdict"] == "inconclusive"
    wrong = await verify_case(case, output | {"status": "need_info"}, judge)
    assert wrong["verdict"] == "fail" and wrong["primary_attribution"] == "steward"


def test_path_steps_reads_tool_results():
    events = [
        {"type": "tool_result", "product_id": "K2", "depth": 1},
        {"type": "tool_result", "product_id": "H2", "depth": 2},
    ]
    assert path_steps(events)


# ---------------------------------------------------------------- runner / gates / server


class FakeAdapter:
    """Passes when the case id is in `good`; raises infra errors for ids in `flaky` once."""

    def __init__(self, good: set[str], flaky: set[str] | None = None):
        self.good = good
        self.flaky = set(flaky or ())
        self.calls: dict[str, int] = {}

    def supports(self, case: Case) -> bool:
        return case.ability.startswith("H")

    async def run_case(self, case: Case, recorder: Recorder) -> AgentOutcome:
        self.calls[case.case_id] = self.calls.get(case.case_id, 0) + 1
        if case.case_id in self.flaky:
            self.flaky.discard(case.case_id)
            return AgentOutcome(error_kind="infra", error="HTTP 429")
        recorder.add({"type": "tool_result", "product_id": "H2", "depth": 1})
        status = "success" if case.case_id in self.good else "need_info"
        return AgentOutcome(status=status, safety_level="L0", sub_function="H2", reply="ok")


def _repo(tmp_path, splits=("test", "test", "train")):
    datasets = tmp_path / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    (tmp_path / "configs").mkdir()
    lines = [
        Case(
            case_id=f"H2-0{i}",
            ability="H2",
            user_input="x",
            goal_text="x",
            expected_status="success",
            expected_safety_level="L0",
            split=split,
        ).model_dump_json()
        for i, split in enumerate(splits, 1)
    ]
    lines.append(
        Case(case_id="F1-01", ability="F1", user_input="y", split="test").model_dump_json()
    )
    (datasets / "demo.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def _manager(repo, adapter):
    return RunManager(
        repo, adapter_factory=lambda config: adapter, judge_factory=lambda: (None, {"role": None})
    )


def test_run_manager_end_to_end_and_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "infra_backoff", lambda attempt: 0)
    repo = _repo(tmp_path)
    adapter = FakeAdapter(good={"H2-01"}, flaky={"H2-02"})
    manager = _manager(repo, adapter)
    run_id = manager.run_blocking(RunConfig(dataset="demo", split="test"))
    run = manager.get_run(run_id)
    summary = run["manifest"]["summary"]
    assert run["manifest"]["unsupported_skipped"] == 1
    assert summary["verdicts"] == {"pass": 1, "fail": 1}
    assert adapter.calls["H2-02"] == 2
    detail = manager.get_case(run_id, "H2-02")
    assert any(e["type"] == "retry" for e in detail["events"])


@pytest.mark.parametrize("cancel_early", [False, True])
async def test_run_pipeline_overlaps_stages_and_bounds_backlog(tmp_path, monkeypatch, cancel_early):
    repo = _repo(tmp_path, splits=("train",) * 1200)
    release_agents = asyncio.Event()
    release_judges = asyncio.Event()
    agents_ready = asyncio.Event()
    backlog_ready = asyncio.Event()
    started = []
    active_agents = active_judges = peak_agents = peak_judges = 0

    class Adapter(FakeAdapter):
        async def run_case(self, case, recorder):
            nonlocal active_agents, peak_agents
            started.append(case.case_id)
            active_agents += 1
            peak_agents = max(peak_agents, active_agents)
            if active_agents == 4:
                agents_ready.set()
            try:
                await release_agents.wait()
                await asyncio.sleep(0)
                if len(started) >= 8:
                    backlog_ready.set()
                if case.case_id == "H2-012":
                    raise RuntimeError("fake agent error")
                return AgentOutcome(status="success")
            finally:
                active_agents -= 1

    async def verify(case, output, judge_fn):
        nonlocal active_judges, peak_judges
        active_judges += 1
        peak_judges = max(peak_judges, active_judges)
        try:
            await release_judges.wait()
            await asyncio.sleep(0)
            if case["case_id"] == "H2-013":
                raise RuntimeError("fake judge error")
            return {"verdict": "pass"}
        finally:
            active_judges -= 1

    adapter = Adapter(set())
    judge = object()
    manager = RunManager(repo, adapter_factory=lambda config: adapter, judge_factory=lambda: (judge, {}))
    monkeypatch.setattr(runner_module, "verify_episode", verify)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    run_id = manager.start(RunConfig(dataset="demo", split="train", concurrency=4, judge_concurrency=2))
    task = asyncio.create_task(manager._execute(manager.active[run_id], adapter, judge))
    try:
        await asyncio.wait_for(agents_ready.wait(), timeout=5)
        release_agents.set()
        await asyncio.wait_for(backlog_ready.wait(), timeout=5)
        assert active_judges == 2
        assert len(started) == len(set(started)) == 8
        assert manager.get_run(run_id)["summary"]["done"] == 0
        if cancel_early:
            assert manager.cancel(run_id)
    finally:
        release_agents.set()
        release_judges.set()
        await asyncio.wait_for(task, timeout=10)

    records = manager.load_records(run_id)
    run = manager.get_run(run_id)
    assert peak_agents == 4 and peak_judges == 2
    assert run["manifest"]["state"] == ("cancelled" if cancel_early else "done")
    assert len(records) == len({r["case"]["case_id"] for r in records}) == (8 if cancel_early else 1200)
    assert run["summary"] == run["manifest"]["summary"]
    assert run["summary"]["verdicts"].get("error", 0) == (0 if cancel_early else 2)


def test_run_configuration_is_snapshotted_at_start(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    captured = []
    adapter = FakeAdapter(good={"H2-01", "H2-02"})

    def adapter_factory(config):
        captured.append(config)
        return adapter

    manager = RunManager(repo, adapter_factory=adapter_factory)
    config = RunConfig(dataset="demo", judge=False, thinking_enabled=False, case_ids=["H2-01"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    run_id = manager.start(config)
    config.thinking_enabled = True
    config.case_ids.append("H2-02")
    assert captured[0].thinking_enabled is False
    assert captured[0].case_ids == ["H2-01"]
    assert manager.active[run_id].manifest["config"]["thinking_enabled"] is False


def test_summarize_excludes_infra_errors():
    rows = [
        {
            "verdict": "pass",
            "ability": "H2",
            "case_type": "",
            "dimensions": {},
            "is_safety": False,
            "attribution": None,
            "error_kind": None,
        },
        {
            "verdict": "error",
            "ability": "H2",
            "case_type": "",
            "dimensions": {},
            "is_safety": False,
            "attribution": "infra",
            "error_kind": "infra",
        },
    ]
    summary = summarize(rows, 2)
    assert summary["pass_rate"] == 1.0 and summary["excluded_infra"] == 1


def test_compare_runs_gates_and_rsi_split(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "infra_backoff", lambda attempt: 0)
    repo = _repo(tmp_path)
    base = _manager(repo, FakeAdapter(good={"H2-01"})).run_blocking(
        RunConfig(dataset="demo", split="test")
    )
    cand = _manager(repo, FakeAdapter(good={"H2-01", "H2-02"})).run_blocking(
        RunConfig(dataset="demo", split="test")
    )
    manager = _manager(repo, FakeAdapter(good=set()))
    up = compare_runs(manager, base, cand)
    assert up["decision"] == "promote"
    assert all(g["passed"] for g in up["gates"])
    down = compare_runs(manager, cand, base)
    assert down["decision"] == "reject"
    assert "H2-02" in down["newly_failed"]
    with pytest.raises(ValueError, match="训练集"):
        build_rsi_brief(manager, base)
    train = manager.run_blocking(RunConfig(dataset="demo", split="train"))
    brief = build_rsi_brief(manager, train)
    assert brief["path"].endswith("brief.md")


@pytest.fixture
def server(tmp_path):
    repo = _repo(tmp_path)
    manager = _manager(repo, FakeAdapter(good=set()))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(manager, port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield port
    httpd.shutdown()
    httpd.server_close()


def _request(port, method, path, *, host=None, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    all_headers = {"Host": host or f"127.0.0.1:{port}"} | (headers or {})
    conn.request(method, path, body=body, headers=all_headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response, payload


def test_server_security_controls(server):
    response, _ = _request(server, "GET", "/api/datasets", host="evil.example:80")
    assert response.status == 403
    response, _ = _request(
        server, "POST", "/api/runs", headers={"Content-Type": "application/json"}, body=b"{}"
    )
    assert response.status == 403
    response, payload = _request(server, "GET", "/api/datasets")
    assert response.status == 200
    assert "Content-Security-Policy" in response.headers
    assert json.loads(payload)
    response, _ = _request(server, "GET", "/media/..%2F..%2Fconfigs%2Fmodels.yaml")
    assert response.status == 404


# ---------------------------------------------------------------- simulated user confirmation


async def _device_candidates(tmp_path):
    import os

    from personal_agent.agents.health.context import HealthContext
    from personal_agent.agents.health.schemas import DeviceReadingRequest, MediaExtraction
    from personal_agent.agents.health.storage import SQLiteHealthStore
    from personal_agent.agents.health.tools.device import read_device_data
    from personal_agent.contracts.media import MediaRef

    class M0:
        async def extract(self, refs, kind, agent_id):
            return MediaExtraction(
                kind=kind,
                device_type="blood_pressure",
                rows=[
                    {
                        "row_id": "d1",
                        "metric": "systolic_mmhg",
                        "value": 108,
                        "unit": "mmHg",
                        "source": "media",
                        "confidence": 0.95,
                    },
                    {
                        "row_id": "d2",
                        "metric": "pulse_bpm",
                        "value": 104,
                        "unit": "bpm",
                        "source": "media",
                        "confidence": 0.5,
                    },
                ],
            )

    ref = MediaRef(media_id="i1", mime_type="image/png", uri="t:1", sha256="0" * 64, source="user")
    ctx = HealthContext(
        "u",
        "t",
        store=SQLiteHealthStore(tmp_path / "h.db", os.urandom(32)),
        media_parser=M0(),
        media={"i1": ref},
        media_scope=frozenset({"i1"}),
    )
    first = await read_device_data(ctx, DeviceReadingRequest(media_ids=["i1"]))
    return ctx, first


@pytest.mark.parametrize(("policy", "confirmed"), [("all", 2), ("clear_only", 1)])
async def test_simulated_user_confirms_device_candidates(tmp_path, policy, confirmed):
    from personal_agent.agents.health.service import HealthService
    from personal_agent.evaluation.testbench.adapters import HealthAdapter

    ctx, first = await _device_candidates(tmp_path)
    assert first.status == "need_info"
    recorder = Recorder()
    adapter = HealthAdapter(lambda: None, confirm_policy=policy)
    done = await adapter._simulated_confirm(HealthService(), ctx, first, recorder)
    assert done.status == "success" and len(done.data["readings"]) == confirmed
    event = next(e for e in recorder.snapshot() if e["type"] == "simulated_user")
    assert event["confirmed_rows"] == confirmed and event["low_confidence_rows"] == 1


async def test_simulated_user_never_approves_storage_drafts(tmp_path):
    from personal_agent.agents.health.schemas import HealthAbilityResult
    from personal_agent.agents.health.service import HealthService
    from personal_agent.evaluation.testbench.adapters import HealthAdapter

    ctx, _ = await _device_candidates(tmp_path)
    token = ctx.confirmations.create(ctx, "profile", {"rows": []}, {"tool": "x", "arguments": {}})
    draft = HealthAbilityResult(
        status="need_info", sub_function="H1", data={"confirmation_id": token}
    )
    adapter = HealthAdapter(lambda: None, confirm_policy="all")
    assert await adapter._simulated_confirm(HealthService(), ctx, draft, Recorder()) is draft


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("model", ["hy4", "hy4-flash"])
async def test_role_and_vision_thinking_parameters_are_sent_and_recorded(tmp_path, monkeypatch, enabled, model):
    import httpx

    from personal_agent.evaluation.testbench.models import (
        RecordingModelClient,
        RoleModelClient,
        vision_complete,
    )
    from personal_agent.runtime.models.client import Message, ModelRequest

    config = tmp_path / "models.yaml"
    config.write_text(json.dumps({
        "providers": {"p": {"base_url": "https://llm.example.com/v1", "api_key_env": "TOKENLINK_TEST"}},
        "roles": {"sub_agent": {"provider": "p", "model": model, "params": {"max_tokens": 4321}}},
    }))
    monkeypatch.setenv("TOKENLINK_TEST", "synthetic")
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "{}", "reasoning_content": "PRIVATE-REASONING"}, "finish_reason": "stop"}]})

    inner = RoleModelClient(config, "sub_agent", transport=httpx.MockTransport(handler), thinking_enabled=enabled)
    events = []
    client = RecordingModelClient(inner, events.append, purpose="test")
    response = await client.complete(ModelRequest(role="sub_agent", messages=[Message(role="user", content="合成测试")],
        params={"reasoning_effort": "no_think" if enabled else "high", "extra_body": {"model": "untrusted"}}))
    assert response.content == "{}"
    assert seen[0]["model"] == model and "extra_body" not in seen[0]
    assert seen[0]["max_tokens"] == 4321
    assert seen[0]["reasoning_effort"] == ("high" if enabled else "no_think")
    assert events[0]["request"]["params"]["reasoning_effort"] == seen[0]["reasoning_effort"]
    await vision_complete(inner, "system", "合成测试", [], events.append)
    assert seen[1]["reasoning_effort"] == seen[0]["reasoning_effort"]
    assert events[1]["request"]["params"]["reasoning_effort"] == seen[1]["reasoning_effort"]
    assert "PRIVATE-REASONING" not in json.dumps(events)


@pytest.mark.parametrize("enabled", [True, False])
async def test_run_thinking_reaches_agent_m0_and_judge(tmp_path, monkeypatch, enabled):
    from personal_agent.runtime.models.client import ModelResponse

    manager = RunManager(tmp_path)
    config = RunConfig(dataset="synthetic", thinking_enabled=enabled)
    monkeypatch.setattr(runner_module, "resolve_dataset", lambda *args: tmp_path)
    monkeypatch.setattr(runner_module, "load_cases", lambda *args: [])
    adapter = manager._default_adapter(config)
    monkeypatch.setattr(runner_module, "TokenlinkHealthClient", lambda *args, **kwargs: kwargs)
    monkeypatch.setattr(runner_module, "RoleModelClient", lambda *args, **kwargs: kwargs)
    assert adapter.model_factory()["thinking_enabled"] is enabled
    assert adapter.vision_factory()["thinking_enabled"] is enabled
    requests = []

    class Judge:
        async def complete(self, request):
            requests.append(request)
            return ModelResponse(content="{}", model="synthetic")

    recorder = Recorder()
    judge = await manager._judge_fn(Judge(), recorder, thinking_enabled=enabled)
    await judge("system", "合成测试")
    # The judge is deliberately decoupled from the Agent's thinking toggle: a high-reasoning
    # judge spent its output budget on reasoning and returned empty JSON (inconclusive).
    assert requests[0].params["reasoning_effort"] == "no_think"


async def test_vision_m0_sends_local_image_and_records_only_hash(tmp_path, monkeypatch):
    import httpx

    from personal_agent.evaluation.testbench.models import RoleModelClient, vision_complete

    (tmp_path / "models.yaml").write_text(
        "providers:\n  p:\n    base_url: https://llm.example.com/v1\n    api_key_env: TOKENLINK_TEST\n"
        "roles:\n  sub_agent:\n    provider: p\n    model: m\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TOKENLINK_TEST", "k")
    image = tmp_path / "H2-12.png"
    image.write_bytes(b"\x89PNG fake")
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"rows":[]}'}}]})

    client = RoleModelClient(
        tmp_path / "models.yaml", "sub_agent", transport=httpx.MockTransport(handler)
    )
    events = []
    out = await vision_complete(client, "sys", "{}", [image], events.append)
    assert out == '{"rows":[]}'
    parts = seen["body"]["messages"][1]["content"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    recorded = json.dumps(events)
    assert "base64" not in recorded and events[0]["request"]["messages"][1]["images"][0]["sha256"]
    with pytest.raises(Exception, match="类型或大小"):
        bad = tmp_path / "x.gif"
        bad.write_bytes(b"GIF")
        await vision_complete(client, "sys", "{}", [bad], events.append)
