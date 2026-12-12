"""T-270 P2-Batch fixes (review 2026-12-12, wheel-v2.3.76):

Section 1 — P2-03 / ID-IOWAP-03 (env whitelist): ``handler_runner._build_env``
must not inherit the full daemon environment. Restricted default =
``PATH``/``HOME``/``LANG`` + every ``IOWAP_*``/``RELAY_*`` key, extended
per capability via ``config.handler_env_keys`` (the opt-out list). The
six ``RELAY_*`` context keys are overlaid afterwards unchanged.

Section 2 — P2-02 / ID-IOWAP-02 (poll/SSE divergence): with
``config.complete_by_script`` set, a relay 404 carrying the
"not claimed by this node, or not in claimed status" detail counts as a
COMPLETION in the poll daemon too (SSE behavior since T-179 Task 5).
Without the flag the 404 stays a failure (T-001c-c rescue note +
failure counting) exactly as before.
"""
from __future__ import annotations

import os
import sys
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from nodes.common import handler_runner, node_config, node_daemon, node_utils, poll_daemon

# ---------------------------------------------------------------------------
# Section 1: P2-03 env whitelist
# ---------------------------------------------------------------------------


def _no_caps() -> list:
    """Stub loader: no profile entries (default restricted)."""
    return []

_STAGE = {
    "stage_id": "s_t270",
    "task_id": "t_t270",
    "capability": "chat-t270",
    "payload": {},
}

_CONTEXT = {
    "RELAY_STAGE_ID": "s_t270",
    "RELAY_TASK_ID": "t_t270",
    "RELAY_CAPABILITY": "chat-t270",
    "RELAY_NODE_ID": "node-1",
    "RELAY_BASE_URL": "http://relay.test:8788",
    "RELAY_TOKEN_FILE": "/tmp/t270.token",
}

_RESTRICTED_BASE = {
    "PATH": "/usr/bin",
    "HOME": "/home/handler-test",
    "LANG": "en_US.UTF-8",
}


def _hermetic_env(monkeypatch: Any) -> None:
    """Pin the process env to the controlled minimum (revert-safe)."""
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in _RESTRICTED_BASE.items():
        monkeypatch.setenv(key, value)


def test_build_env_restricted_default(monkeypatch: Any) -> None:
    # daemon-env secrets (review examples: GH tokens, ssh agent socket)
    # never reach the handler; base keys + the RELAY_* overlay survive.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")
    monkeypatch.setenv("GH_TOKEN", "gh-cli-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.secret")
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")
    monkeypatch.setattr(node_config, "load_active_profile", _no_caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert env == {
        **_RESTRICTED_BASE,
        **{key: str(value) for key, value in _CONTEXT.items()},
    }


def test_build_env_prefix_passthrough(monkeypatch: Any) -> None:
    # IOWAP_*/RELAY_* keys from the daemon env are documented levers —
    # they pass through.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("IOWAP_T270_MARKER", "iowap-lever")
    monkeypatch.setenv("RELAY_T270_MARK", "relay-lever")
    monkeypatch.setattr(node_config, "load_active_profile", _no_caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert env["IOWAP_T270_MARKER"] == "iowap-lever"
    assert env["RELAY_T270_MARK"] == "relay-lever"


def test_build_env_relay_overlay_wins_over_inherited(monkeypatch: Any) -> None:
    # the explicit context overlay keeps winning over an inherited
    # RELAY_* daemon-env value (pre-existing behaviour, unchanged).
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("RELAY_BASE_URL", "http://daemon-env:1")
    monkeypatch.setattr(node_config, "load_active_profile", _no_caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert env["RELAY_BASE_URL"] == "http://relay.test:8788"


def test_build_env_missing_context_key_is_empty_string(monkeypatch: Any) -> None:
    # missing context values stay "" so handlers can rely on the keys.
    _hermetic_env(monkeypatch)
    monkeypatch.setattr(node_config, "load_active_profile", _no_caps)
    context = {
        key: value for key, value in _CONTEXT.items() if key != "RELAY_TOKEN_FILE"
    }
    env = handler_runner._build_env(dict(_STAGE), context)
    assert env["RELAY_TOKEN_FILE"] == ""


def test_build_env_handler_env_keys_passthrough(monkeypatch: Any) -> None:
    # config.handler_env_keys opts a capability into extra keys — only
    # those keys, only when the daemon env actually defines them; junk
    # entries (empty string, non-str) are ignored without crashing.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")
    caps = [
        {
            "name": "chat-t270",
            "config": {"handler_env_keys": ["MY_TOOL_TOKEN", "", 42]},
        }
    ]
    monkeypatch.setattr(node_config, "load_active_profile", lambda: caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert env["MY_TOOL_TOKEN"] == "tool-secret"


def test_build_env_handler_env_keys_resolve_via_context_name(monkeypatch: Any) -> None:
    # the capability name resolves from the context first (both daemons
    # always set RELAY_CAPABILITY there) — a stage without "capability"
    # still reaches its configured passthrough list.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")
    caps = [
        {"name": "chat-t270", "config": {"handler_env_keys": ["MY_TOOL_TOKEN"]}}
    ]
    monkeypatch.setattr(node_config, "load_active_profile", lambda: caps)
    stage = {key: value for key, value in _STAGE.items() if key != "capability"}
    env = handler_runner._build_env(stage, dict(_CONTEXT))
    assert env["MY_TOOL_TOKEN"] == "tool-secret"


def test_build_env_other_capability_gets_no_optin(monkeypatch: Any) -> None:
    # the opt-in list is per capability — another capability's list
    # never widens this handler's env.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")
    caps = [
        {"name": "other-t270", "config": {"handler_env_keys": ["MY_TOOL_TOKEN"]}}
    ]
    monkeypatch.setattr(node_config, "load_active_profile", lambda: caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert "MY_TOOL_TOKEN" not in env


def test_build_env_profile_lookup_failure_stays_restricted(monkeypatch: Any) -> None:
    # a config hiccup (unreadable profile) must not crash the stage —
    # the env degrades to the restricted default.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")

    def _boom() -> list:
        raise RuntimeError("profile unreadable")

    monkeypatch.setattr(node_config, "load_active_profile", _boom)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert "MY_TOOL_TOKEN" not in env
    assert env["PATH"] == "/usr/bin"
    assert env["RELAY_STAGE_ID"] == "s_t270"


def test_build_env_non_list_handler_env_keys_ignored(monkeypatch: Any) -> None:
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-secret")
    caps = [
        {"name": "chat-t270", "config": {"handler_env_keys": {"MY_TOOL_TOKEN": 1}}}
    ]
    monkeypatch.setattr(node_config, "load_active_profile", lambda: caps)
    env = handler_runner._build_env(dict(_STAGE), dict(_CONTEXT))
    assert "MY_TOOL_TOKEN" not in env


def test_run_handler_subprocess_env_is_restricted(
    tmp_path: Any, monkeypatch: Any
) -> None:
    # end-to-end through the real subprocess: a secret in the daemon env
    # never appears in the child's environment without an opt-in; the
    # declared opt-in and PATH do.
    _hermetic_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "gh-subprocess-secret")
    monkeypatch.setenv("MY_TOOL_TOKEN", "tool-optin-value")
    caps = [
        {"name": "chat-t270", "config": {"handler_env_keys": ["MY_TOOL_TOKEN"]}}
    ]
    monkeypatch.setattr(node_config, "load_active_profile", lambda: caps)
    script = tmp_path / "_t270_probe.py"
    script.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'status': 'completed', 'result': {"
        "'github': os.environ.get('GITHUB_TOKEN'),"
        "'tool_optin': os.environ.get('MY_TOOL_TOKEN'),"
        "'path': os.environ.get('PATH')}}))\n",
        encoding="utf-8",
    )
    result = handler_runner.run_handler(
        f"{sys.executable} {script}",
        dict(_STAGE),
        context=dict(_CONTEXT),
        timeout=30,
    )
    assert result["status"] == "completed"
    assert result["result"]["github"] is None  # no full-env inheritance
    assert result["result"]["tool_optin"] == "tool-optin-value"
    assert result["result"]["path"] == "/usr/bin"


# ---------------------------------------------------------------------------
# Section 2: P2-02 poll/SSE rescue parity
# ---------------------------------------------------------------------------

_ALREADY_DETAIL = "stage s1 not claimed by this node, or not in claimed status"


class ScriptComplete404(Exception):
    """Exception with the httpx error surface ``is_already_completed`` reads."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.response = httpx.Response(status, json={"detail": detail})


class _Client:
    """complete() configurable per test; note channel records calls."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.meta = {"node_id": "t270node"}
        self.base_url = "http://relay.test:8788"
        self.complete_exc = exc
        self.notes: list[tuple] = []

    def complete(self, task_id, stage_id, result):
        if self.complete_exc is not None:
            raise self.complete_exc
        return {"status": "ok"}

    def add_task_note(self, task_id, message, kind="info"):
        self.notes.append((task_id, message, kind))
        return {"ok": True}


def _daemon(kind: str, client: _Client):
    if kind == "poll":
        return poll_daemon.Daemon(client, {"claim_interval": 1, "max_retries": 2})
    return node_daemon.SseDaemon(client, {"max_retries": 2})


def _cap(config: dict | None = None) -> dict:
    return {"name": "chat-t270", "handler": "chat.py", "config": config or {}}


def _stage() -> dict:
    return {"stage_id": "s1", "task_id": "t1", "payload": {}}


def _stub_run_handler(monkeypatch: Any) -> None:
    """Replace run_handler in BOTH daemon modules (imported names)."""
    runner = MagicMock(return_value={"result": "ok"})
    monkeypatch.setattr(poll_daemon, "run_handler", runner)
    monkeypatch.setattr(node_daemon, "run_handler", runner)


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_script_complete_404_counts_as_done(
    kind: str, monkeypatch: Any
) -> None:
    # T-179 Task 5 parity (T-270): both daemons count the relay's
    # "already completed" 404 as a completion for complete_by_script
    # capabilities — the poll daemon previously counted it as aFAILURE
    # and starved the task via its per-task retry budget.
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(404, _ALREADY_DETAIL))
    daemon = _daemon(kind, client)
    daemon._run_stage(_cap({"complete_by_script": True}), _stage())
    assert daemon.tasks_completed == 1
    assert daemon.tasks_failed == 0
    assert daemon._failed_tasks == {}
    assert client.notes == []  # no rescue note — clean completion


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_without_flag_404_stays_failure_with_rescue_note(
    kind: str, monkeypatch: Any
) -> None:
    # regression guard: without the opt-in the exact same 404 keeps the
    # T-001c-c semantics — failure count + rescue note as before.
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(404, _ALREADY_DETAIL))
    daemon = _daemon(kind, client)
    daemon._run_stage(_cap(), _stage())
    assert daemon.tasks_failed == 1
    assert daemon._failed_tasks == {"t1": 1}
    assert client.notes and client.notes[0][0] == "t1"


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_flag_without_pattern_404_stays_failure(
    kind: str, monkeypatch: Any
) -> None:
    # only the EXACT relay detail counts as done — a plain 404
    # ("stage not found") stays an honest failure even with the flag.
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(404, "stage not found"))
    daemon = _daemon(kind, client)
    daemon._run_stage(_cap({"complete_by_script": True}), _stage())
    assert daemon.tasks_failed == 1
    assert daemon.tasks_completed == 0


@pytest.mark.parametrize("kind", ["poll", "sse"])
def test_flag_non_404_stays_failure(kind: str, monkeypatch: Any) -> None:
    # a 500 (or any other failure) never counts as done, flag or not.
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(500, _ALREADY_DETAIL))
    daemon = _daemon(kind, client)
    daemon._run_stage(_cap({"complete_by_script": True}), _stage())
    assert daemon.tasks_failed == 1
    assert daemon.tasks_completed == 0


def test_shared_helper_is_single_copy() -> None:
    # one implementation: node_daemon keeps its historical alias, the
    # poll daemon routes through the node_utils helper (T-270).
    assert node_daemon._is_already_completed is node_utils.is_already_completed
    assert node_utils.ALREADY_COMPLETED_DETAIL == (
        "not claimed by this node, or not in claimed status"
    )


def test_helper_matches_404_pattern_and_rejects_other_answers() -> None:
    assert node_utils.is_already_completed(ScriptComplete404(404, _ALREADY_DETAIL))
    assert not node_utils.is_already_completed(
        ScriptComplete404(404, "stage not found")
    )
    assert not node_utils.is_already_completed(
        ScriptComplete404(409, _ALREADY_DETAIL)
    )
    assert not node_utils.is_already_completed(ValueError("boom"))


def test_poll_rescue_releases_in_flight_slot(monkeypatch: Any) -> None:
    # the poll rescue returns through the _run_stage finally — the
    # T-247 reservation must be released and the claim loop woken.
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(404, _ALREADY_DETAIL))
    daemon = poll_daemon.Daemon(client, {"claim_interval": 1})
    daemon._run_stage(_cap({"complete_by_script": True}), _stage())
    assert daemon.in_flight == {"chat-t270": 0}  # released (clamped to 0)
    assert daemon.in_flight_points == 0
    assert daemon._claim_wake.is_set()


def test_poll_rescue_meters_like_sse(monkeypatch: Any) -> None:
    # T-046 parity: the poll rescue branch meters exactly like the SSE
    # daemon's (record_stage_cost(cap, cost) — the meter's own
    # bridge-only gate lives inside budget.record_stage_cost).
    calls: list[tuple] = []

    class MeterStub:
        @staticmethod
        def record_stage_cost(cap: Any, cost: Any) -> int | None:
            calls.append((cap, cost))
            return None

    monkeypatch.setattr(poll_daemon, "budget_meter", MeterStub)
    _stub_run_handler(monkeypatch)
    client = _Client(ScriptComplete404(404, _ALREADY_DETAIL))
    daemon = poll_daemon.Daemon(client, {"claim_interval": 1})
    cap = _cap({"complete_by_script": True})
    daemon._run_stage(cap, _stage())
    assert daemon.tasks_completed == 1
    assert len(calls) == 1 and calls[0][0] is cap
