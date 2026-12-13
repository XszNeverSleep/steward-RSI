import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from personal_agent.cli import testbench_app
from personal_agent.cli.testbench_app import restart_handler
from personal_agent.evaluation.testbench.runner import RunManager
from personal_agent.evaluation.testbench.server import make_handler


def _extension(active=None, running=None):
    return SimpleNamespace(
        manager=SimpleNamespace(active=active if active is not None else {}),
        optimizer=SimpleNamespace(running=running),
        close=lambda: None,
    )


def test_restart_requires_confirmation_and_an_idle_engine(monkeypatch):
    scheduled, console = [], []
    extension = _extension()
    handler = restart_handler(
        extension, schedule=scheduled.append,
        restart_console=lambda: console.append("console") or "restarting",
    )

    with pytest.raises(ValueError, match="确认"):
        handler({})
    extension.manager.active["20261213-000000-abcdef"] = object()
    with pytest.raises(ValueError, match="评测在运行"):
        handler({"confirm": True})
    extension.manager.active.clear()
    extension.optimizer.running = "t-abcdef12"
    with pytest.raises(ValueError, match="Optimizer"):
        handler({"confirm": True})
    extension.optimizer.running = None
    assert console == []  # nothing is restarted while the engine is busy

    response = handler({"confirm": True})
    assert response["restarting"] is True and response["console"] == "restarting"
    assert console == ["console"]  # the console is asked first, then this process re-execs
    assert len(scheduled) == 1

    called = []
    monkeypatch.setattr(testbench_app, "_reexec", called.append)
    scheduled[0]()
    assert called == [extension]


def test_restart_reports_an_unreachable_console_without_blocking_the_testbench():
    scheduled = []
    extension = _extension()
    handler = restart_handler(
        extension, schedule=scheduled.append, restart_console=lambda: "unavailable (URLError)",
    )
    response = handler({"confirm": True})
    assert response["restarting"] is True and response["console"] == "unavailable (URLError)"
    assert len(scheduled) == 1


def _post(port, body, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/api/restart", body=json.dumps(body),
                     headers={"Content-Type": "application/json", "X-Testbench": "1",
                              "Host": f"127.0.0.1:{port}", **headers})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_restart_route_requires_same_origin_and_a_local_engine(tmp_path):
    manager = RunManager(tmp_path, runs_root=tmp_path / "runs")
    calls = []

    def restart(body):
        calls.append(body)
        return {"restarting": True, "pid": 1}

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(manager, port, restart=restart)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        assert _post(port, {"confirm": True}, {})[0] == 403
        status, payload = _post(port, {"confirm": True}, {"Origin": f"http://127.0.0.1:{port}"})
        assert status == 200 and json.loads(payload) == {"restarting": True, "pid": 1}
        assert calls == [{"confirm": True}]
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=5)


def test_restart_route_is_absent_without_a_composition_root(tmp_path):
    manager = RunManager(tmp_path, runs_root=tmp_path / "runs")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(manager, port)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        status, payload = _post(port, {"confirm": True}, {"Origin": f"http://127.0.0.1:{port}"})
        assert status == 404 and "不支持重启" in json.loads(payload)["error"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=5)
