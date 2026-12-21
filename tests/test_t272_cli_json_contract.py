"""Schema v1 JSON contract for ``iowap-cli --json`` output.

Covers: global flag placement (before/after subcommands), structured JSON
errors (runtime + argparse usage), stdout purity while progress goes to
stderr, the v1 success envelope, and flattening of handler response
envelopes out of ``stages[].result``.
"""

from __future__ import annotations

import argparse
import json

import pytest

from nodes.common import node_cli
from nodes.common.cli import cli_task
from nodes.common.cli.json_contract import SCHEMA_VERSION, normalize_stage_results


def _parse(argv):
    return node_cli.build_parser("iowap-cli").parse_args(argv)


# ---------------------------------------------------------------------------
# Global flag placement
# ---------------------------------------------------------------------------


def test_global_json_flag_accepted_before_and_after_subcommand():
    assert _parse(["--json", "task", "list"]).json is True
    assert _parse(["task", "list", "--json"]).json is True
    assert _parse(["task", "--json", "list"]).json is True
    assert _parse(["task", "list"]).json is False
    assert _parse(["--json", "task", "list", "--json"]).json is True


def test_log_level_flag_accepted_after_subcommand():
    assert _parse(["node", "list", "--log-level", "DEBUG"]).log_level == "DEBUG"
    assert _parse(["--log-level", "WARNING", "node", "list"]).log_level == "WARNING"


def test_json_flag_after_deep_subcommand():
    args = _parse(["capabilities", "create", "--name", "x", "--json"])
    assert args.json is True and args.name == "x"


# ---------------------------------------------------------------------------
# Usage errors
# ---------------------------------------------------------------------------


def test_usage_error_json_mode_prints_error_envelope(capsys):
    rc = node_cli.main(["task", "list", "--bogus", "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    payload = json.loads(captured.out)
    assert payload["v"] == SCHEMA_VERSION and payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"
    assert "unrecognized arguments" in payload["error"]["message"]
    assert "usage:" in captured.err


def test_usage_error_text_mode_still_exits(capsys):
    with pytest.raises(SystemExit) as exc:
        node_cli.main(["task", "list", "--bogus"])
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Success envelope via the real entry point
# ---------------------------------------------------------------------------


def test_status_json_outputs_v1_envelope(monkeypatch, tmp_path, capsys):
    status_file = tmp_path / "worker_status.json"
    status_file.write_text(json.dumps({"heartbeat_status": "ok"}), encoding="utf-8")
    monkeypatch.setattr(node_cli, "STATUS_PATH", status_file)

    rc = node_cli.main(["status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "v": SCHEMA_VERSION,
        "ok": True,
        "data": {"heartbeat_status": "ok"},
    }


def test_status_json_flag_before_subcommand_same_envelope(monkeypatch, tmp_path, capsys):
    status_file = tmp_path / "worker_status.json"
    status_file.write_text(json.dumps({"heartbeat_status": "ok"}), encoding="utf-8")
    monkeypatch.setattr(node_cli, "STATUS_PATH", status_file)

    rc = node_cli.main(["--json", "status"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["v"] == SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Runtime error envelope
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, data):
        self._data = data

    def get_task(self, task_id):
        return self._data


def _args(**kw):
    base = {"json": True, "task_id": "task_x"}
    base.update(kw)
    return argparse.Namespace(**base)


def test_task_result_uses_v1_envelope_and_flattens_stage_result(capsys):
    data = {
        "task": {"task_id": "task_x", "status": "completed"},
        "stages": [
            {
                "stage_id": "s1",
                "status": "completed",
                "result": {
                    "status": "ok",
                    "result": {"answer": 42},
                    "_handler": {"exit_code": 0, "stderr": ""},
                },
            }
        ],
    }
    rc = cli_task._cmd_task_result(_FakeClient(data), _args())  # type: ignore[arg-type]
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["v"] == SCHEMA_VERSION and payload["ok"] is True
    stage = payload["data"]["stages"][0]
    assert stage["result"] == {"answer": 42}
    assert stage["handler"]["exit_code"] == 0


def test_task_result_error_is_json_envelope_without_stderr(capsys):
    rc = cli_task._cmd_task_result(
        _FakeClient({"error": "not found"}), _args()
    )  # type: ignore[arg-type]
    assert rc == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_found"
    assert "not found" in payload["error"]["message"]
    assert captured.err == ""


def test_task_wait_json_keeps_stdout_pure(monkeypatch, capsys):
    class _Seq:
        def __init__(self):
            self.calls = 0

        def get_task(self, task_id):
            self.calls += 1
            if self.calls == 1:
                return {
                    "task": {"task_id": "task_x", "status": "running"},
                    "stages": [{"status": "pending"}],
                    "notes": [],
                }
            return {
                "task": {"task_id": "task_x", "status": "completed"},
                "stages": [{"status": "completed", "result": {"a": 1}}],
                "notes": [],
            }

    monkeypatch.setattr(cli_task.time, "sleep", lambda s: None)
    rc = cli_task._cmd_task_wait(_Seq(), _args(interval=1))  # type: ignore[arg-type]
    captured = capsys.readouterr()
    assert rc == 0
    assert "⏳" in captured.err
    payload = json.loads(captured.out)  # exactly one JSON document
    assert payload["ok"] is True
    assert payload["data"]["stages"][0]["result"] == {"a": 1}


# ---------------------------------------------------------------------------
# normalize_stage_results
# ---------------------------------------------------------------------------


def test_normalize_stage_results_passes_flat_legacy_results_through():
    data = {"stages": [{"status": "completed", "result": {"plain": True}}]}
    assert normalize_stage_results(data) == data


def test_normalize_stage_results_marks_error_envelopes():
    data = {
        "stages": [
            {
                "status": "completed",
                "result": {
                    "status": "error",
                    "result": None,
                    "error": "boom",
                    "_handler": {"exit_code": 1},
                },
            }
        ]
    }
    out = normalize_stage_results(data)
    stage = out["stages"][0]
    assert stage["result"] is None
    assert stage["result_error"] == "boom"
    assert stage["handler"]["exit_code"] == 1
    assert set(stage) == {"status", "result", "result_error", "handler"}
