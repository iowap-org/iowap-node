"""T-268: the node fail-path — handler errors reach the scheduler AS failures.

Before this change both daemons delivered EVERY handler result via
``client.complete(...)`` (status ``completed``): a conforming error
envelope, a legacy bare error dict, a normalize failure and a killed
handler (non-zero exit, timeout, output-cap kill) all landed as
``completed`` — the scheduler never saw the failure, retries only
happened by local T-238 counting plus claim-TTL expiry, and the stage
status ``failed`` was unreachable from handler errors.

Ronny-Decision 2026-12-02 (DECISIONS.md), classifier core rule: THE
EXIT CODE DECIDES — ``exit_code == 0`` → ``in_band`` (terminal fail, no
re-run: side-effect argument), otherwise ``out_of_band`` (kills: non-zero
exit, timeout, output cap — retry budget applies). The runner therefore
tags every result dict ``result["_handler"]["origin"]`` and the daemons
route a non-null error VALUE (T-238 value semantics untouched) through
``relay_client.fail_stage``: ``{"error": str, "retryable": bool,
"result": dict|null}`` on ``POST /relay/v2/scheduler/stages/{stage_id}/fail``
(retryable → release to pending until budget, else terminal fail).
"""

from __future__ import annotations

import sys

import httpx
import pytest

from nodes.common import (
    artifact_hydration,
    bridge,
    handler_runner,
    node_daemon,
    poll_daemon,
    relay_client,
)

META = {
    "node_id": "268NODE",
    "node_name": "fail-path",
    "registration_secret": "rs_x",
    "base_url": "http://relay.test:8788",
}
CFG = {"base_url": None, "request_timeout": 5, "heartbeat_interval": 1}

CAP = {"name": "probe.echo", "handler": "/bin/true", "claimable": True}
BRIDGE_CAP = {"name": "host.probe", "claimable": True, "bridge": True, "bridge_name": "probe"}
STAGE = {"stage_id": "stg-1", "task_id": "task-1", "capability": "probe.echo", "payload": {}}

IN_BAND_ENVELOPE = {
    "status": "error",
    "error": "conforming in-band failure",
    "_handler": {"origin": "in_band"},
}
OUT_OF_BAND_ENVELOPE = {
    "status": "error",
    "error": "handler exited with code 3",
    "_handler": {"origin": "out_of_band"},
}


# ---------------------------------------------------------------------------
# shared fakes
# ---------------------------------------------------------------------------


class RecordingClient:
    """Complete/fail_stage sink: records every report, raises nothing."""

    def __init__(self) -> None:
        self.meta = {"node_id": "268NODE"}
        self.base_url = "http://relay.test:8788"
        self.completed: list[tuple] = []
        self.failed: list[dict] = []
        self.notes: list[tuple] = []

    def complete(self, task_id, stage_id, result):
        self.completed.append((task_id, stage_id, result))
        return {"status": "ok"}

    def fail_stage(self, stage_id, error, *, retryable, result=None):
        self.failed.append(
            {
                "stage_id": stage_id,
                "error": error,
                "retryable": retryable,
                "result": result,
            }
        )
        return {"status": "failed"}

    def add_task_note(self, task_id, message, kind="info"):
        self.notes.append((task_id, message, kind))
        return {"ok": True}


def _daemon(kind: str, client: RecordingClient):
    if kind == "poll":
        return poll_daemon.Daemon(client, {"claim_interval": 1, "max_retries": 2})
    return node_daemon.SseDaemon(client, {"max_retries": 2})


def _http_404() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://relay.test:8788/relay/v2/scheduler/stages/stg-1/fail")
    return httpx.HTTPStatusError(
        "Client error '404 Not Found'",
        request=request,
        response=httpx.Response(404, json={"detail": "stage unknown"}, request=request),
    )


def _http_500() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://relay.test:8788/relay/v2/scheduler/stages/stg-1/fail")
    return httpx.HTTPStatusError(
        "Server error '500",
        request=request,
        response=httpx.Response(500, json={"detail": "boom"}, request=request),
    )


# ---------------------------------------------------------------------------
# A. handler_runner origin tag
# ---------------------------------------------------------------------------


def _run(tmp_path, script: str, *, timeout: int = 30) -> dict:
    script_path = tmp_path / "_t268_probe_handler.py"
    script_path.write_text(script, encoding="utf-8")
    return handler_runner.run_handler(
        f"{sys.executable} {script_path}", dict(STAGE), context={}, timeout=timeout
    )


def test_runner_error_envelope_exit0_is_in_band(tmp_path) -> None:
    result = _run(tmp_path, 'import json,sys\nprint(json.dumps({"status": "error", "error": "boom"}))\n')
    assert result["error"] == "boom"
    assert result["_handler"]["origin"] == "in_band"


def test_runner_bare_error_dict_exit0_is_in_band(tmp_path) -> None:
    result = _run(tmp_path, 'import json,sys\nprint(json.dumps({"error": "legacy boom"}))\n')
    assert result["error"] == "legacy boom"
    assert result["_handler"]["origin"] == "in_band"


def test_runner_invalid_json_exit0_is_in_band(tmp_path) -> None:
    result = _run(tmp_path, 'print("not json at all")\n')
    assert result["error"].startswith("handler stdout is not valid JSON")
    assert result["_handler"]["origin"] == "in_band"


def test_runner_empty_stdout_exit0_is_in_band(tmp_path) -> None:
    result = _run(tmp_path, "print()\n")
    assert result["_handler"]["origin"] == "in_band"


def test_runner_normalize_failure_invalid_status_exit0_is_in_band(tmp_path) -> None:
    result = _run(tmp_path, 'import json,sys\nprint(json.dumps({"status": "weird"}))\n')
    assert "invalid status" in result["error"]
    assert result["_handler"]["origin"] == "in_band"


def test_runner_completed_envelope_exit0_is_in_band(tmp_path) -> None:
    result = _run(
        tmp_path,
        'import json,sys\nprint(json.dumps({"status": "completed", "result": {"answer": "ok"}}))\n',
    )
    assert result["status"] == "completed"
    assert result["_handler"]["origin"] == "in_band"
    assert result["_handler"]["exit_code"] == 0


def test_runner_nonzero_exit_is_out_of_band(tmp_path) -> None:
    result = _run(tmp_path, 'import sys\nprint("boom", file=sys.stderr)\nsys.exit(3)\n')
    assert result["error"] == "handler exited with code 3"
    assert result["_handler"]["origin"] == "out_of_band"


def test_runner_timeout_is_out_of_band(tmp_path) -> None:
    result = _run(tmp_path, "import time\ntime.sleep(5)\n", timeout=1)
    assert result["error"] == "handler timeout after 1s"
    assert result["_handler"]["origin"] == "out_of_band"


def test_runner_output_cap_kill_is_out_of_band(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handler_runner, "MAX_HANDLER_STDOUT_BYTES", 1024)
    result = _run(tmp_path, "import sys\nsys.stdout.write('x' * 200000)\n")
    assert "size limit" in result["error"]
    assert result["_handler"]["origin"] == "out_of_band"


def test_runner_spawn_failure_is_out_of_band(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_oserror(*_a, **_k):
        raise OSError("cannot spawn")

    monkeypatch.setattr(handler_runner.subprocess, "Popen", _raise_oserror)
    result = _run(tmp_path, "whatever\n")
    assert result["error"].startswith("handler failed to start")
    assert result["_handler"]["origin"] == "out_of_band"


# ---------------------------------------------------------------------------
# B. relay_client.fail_stage
# ---------------------------------------------------------------------------


def _client(monkeypatch: pytest.MonkeyPatch, response: httpx.Response):
    calls: dict = {}
    client = relay_client.RelayClient(dict(META), dict(CFG))

    def fake_post(self, path, body=None, *, timeout=None):
        calls["path"] = path
        calls["body"] = body
        calls["timeout"] = timeout
        return response

    monkeypatch.setattr(relay_client.RelayClient, "_post_with_auth_retry", fake_post)
    return client, calls


def _resp(status: int, payload: dict) -> httpx.Response:
    request = httpx.Request("POST", "http://relay.test:8788/relay/v2/scheduler/stages/stg-9/fail")
    return httpx.Response(status, json=payload, request=request)


def test_fail_stage_posts_endpoint_with_brief_body(monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls = _client(monkeypatch, _resp(200, {"stage_id": "stg-9", "status": "failed"}))

    data = client.fail_stage("stg-9", "handler exited with code 3", retryable=True, result=None)

    assert data == {"stage_id": "stg-9", "status": "failed"}
    assert calls["path"] == "/relay/v2/scheduler/stages/stg-9/fail"
    assert calls["body"] == {"error": "handler exited with code 3", "retryable": True, "result": None}


def test_fail_stage_carries_result_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls = _client(monkeypatch, _resp(200, {"status": "failed"}))
    envelope = dict(IN_BAND_ENVELOPE)

    client.fail_stage("stg-9", "conforming in-band failure", retryable=False, result=envelope)

    assert calls["body"] == {
        "error": "conforming in-band failure",
        "retryable": False,
        "result": envelope,
    }


def test_fail_stage_uses_task_timeout_like_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    client, calls = _client(monkeypatch, _resp(200, {"status": "failed"}))
    client.fail_stage("stg-9", "boom", retryable=True)
    assert calls["timeout"] == 600  # cfg.get("task_timeout", 600) — same fallback as complete()


def test_fail_stage_raises_http_errors_like_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _calls = _client(monkeypatch, _resp(404, {"detail": "stage unknown"}))
    with pytest.raises(httpx.HTTPStatusError):
        client.fail_stage("stg-9", "boom", retryable=True)


# ---------------------------------------------------------------------------
# C. daemon branches — local handler path
# ---------------------------------------------------------------------------


def _stub_run_handler(monkeypatch: pytest.MonkeyPatch, envelope: dict) -> None:
    monkeypatch.setattr(poll_daemon, "run_handler", lambda *a, **k: dict(envelope))
    monkeypatch.setattr(node_daemon, "run_handler", lambda *a, **k: dict(envelope))


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_out_of_band_error_fails_not_completes(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_run_handler(monkeypatch, OUT_OF_BAND_ENVELOPE)
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.completed == [], "error results must never reach /complete"
    assert len(client.failed) == 1
    report = client.failed[0]
    assert report["stage_id"] == "stg-1"
    assert report["error"] == "handler exited with code 3"
    assert report["retryable"] is True
    assert report["result"]["_handler"]["origin"] == "out_of_band"
    # T-238 counting unchanged: one failure, per-task budget +1.
    assert daemon.tasks_failed == 1
    assert daemon.tasks_completed == 0
    assert daemon._failed_tasks == {"task-1": 1}


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_in_band_error_fails_terminal(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_run_handler(monkeypatch, IN_BAND_ENVELOPE)
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.completed == []
    assert client.failed[0]["retryable"] is False
    assert daemon.tasks_failed == 1


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_bare_error_without_origin_is_terminal(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    # Legacy bare dict with a non-null error: no exit context tag → in-band
    # semantics (terminal) — the Ronny classifier maps it through in_band.
    _stub_run_handler(monkeypatch, {"status": "error", "error": "legacy bare boom"})
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.failed[0]["retryable"] is False
    assert daemon.tasks_failed == 1
    assert daemon._failed_tasks == {"task-1": 1}


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_hydro_error_is_terminal_in_band(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        artifact_hydration,
        "hydrate_stage_params",
        lambda *a, **k: (None, "artifact 'a1' not available for this submitter"),
    )
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.completed == []
    report = client.failed[0]
    assert report["retryable"] is False
    assert report["error"] == "artifact 'a1' not available for this submitter"
    assert report["result"]["_handler"]["origin"] == "in_band"
    assert daemon.tasks_failed == 1
    assert daemon.tasks_completed == 0


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_no_error_completes_exactly_like_before(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    envelope = {"status": "completed", "result": {"ok": True}, "error": None}
    _stub_run_handler(monkeypatch, envelope)
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.failed == [], "success must never hit the fail endpoint"
    assert len(client.completed) == 1
    assert client.completed[0][0] == "task-1"
    assert client.completed[0][1] == "stg-1"
    assert client.completed[0][2] == envelope
    assert daemon.tasks_completed == 1
    assert daemon.tasks_failed == 0
    assert daemon._failed_tasks == {}


# ---------------------------------------------------------------------------
# C. daemon branches — bridge path + execution exceptions
# ---------------------------------------------------------------------------


def _raise(exc: BaseException):
    def _throw(*_a, **_k):
        raise exc

    return _throw


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_bridge_retryable_error_fails_retryable(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bridge,
        "execute_bridge_task",
        _raise(bridge.BridgeRetryableError("bridge exec probe: ECONNRESET: down")),
    )
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(BRIDGE_CAP), dict(STAGE))

    assert client.completed == []
    report = client.failed[0]
    assert report["retryable"] is True
    assert "bridge exec probe" in report["error"]
    assert report["result"] is None
    # T-238 counting stays: the outer-except path counts the failure.
    assert daemon.tasks_failed == 1
    assert daemon._failed_tasks == {"task-1": 1}


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_generic_execution_error_fails_retryable(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(poll_daemon, "run_handler", _raise(RuntimeError("hydration exploded")))
    monkeypatch.setattr(node_daemon, "run_handler", _raise(RuntimeError("hydration exploded")))
    client = RecordingClient()
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.completed == []
    report = client.failed[0]
    assert report["retryable"] is True
    assert "hydration exploded" in report["error"]
    assert daemon.tasks_failed == 1


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_fail_404_rescues_result_as_note(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_run_handler(monkeypatch, OUT_OF_BAND_ENVELOPE)
    client = RecordingClient()
    client.fail_stage = _raise(_http_404())  # type: ignore[method-assign]
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert len(client.notes) == 1, "the stage was gone server-side — rescue the result as a note"
    task_id, message, kind_arg = client.notes[0]
    assert task_id == "task-1"
    assert "[result-rescue]" in message
    assert kind_arg == "info"
    # never crash: counting still happened exactly once
    assert daemon.tasks_failed == 1
    assert daemon._failed_tasks == {"task-1": 1}


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_daemon_fail_non404_calls_no_note(kind, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_run_handler(monkeypatch, OUT_OF_BAND_ENVELOPE)
    client = RecordingClient()
    client.fail_stage = _raise(_http_500())  # type: ignore[method-assign]
    daemon = _daemon(kind, client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert client.notes == []
    assert daemon.tasks_failed == 1


def test_daemon_fail_post_transport_error_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_run_handler(monkeypatch, OUT_OF_BAND_ENVELOPE)
    client = RecordingClient()
    client.fail_stage = _raise(httpx.ConnectError("net down"))  # type: ignore[method-assign]
    daemon = _daemon("poll", client)

    daemon._run_stage(dict(CAP), dict(STAGE))

    assert daemon.tasks_failed == 1
    assert "task-1" in daemon._failed_tasks


# ---------------------------------------------------------------------------
