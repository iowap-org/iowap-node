"""Stable machine-readable JSON contract for ``iowap-cli --json`` (schema v1).

Every ``--json`` invocation prints exactly one JSON document on stdout:

    success:  {"v": 1, "ok": true,  "data": <payload>}
    error:    {"v": 1, "ok": false, "error": {"code": ..., "message": ...}}

``v`` is the schema version (``SCHEMA_VERSION``). Additive changes keep the
version; breaking shape changes bump it. Human-readable output (without
``--json``) is untouched, and logs/progress always go to stderr.
"""

from __future__ import annotations

import json
import sys
from typing import Any

SCHEMA_VERSION = 1

# Error codes (snake_case, stable):
#   invalid_argument  — local/argument validation failure (exit 2 for usage)
#   not_found         — relay answered 404 / unknown task, node, document
#   auth_error        — relay answered 401/403
#   relay_error       — any other relay HTTP rejection
#   network_error     — transport failure (connection refused, timeout)
#   internal_error    — unexpected exception


class CliUsageError(SystemExit):
    """Argument-parsing failure raised by ``CliParser.error()``.

    Subclasses ``SystemExit`` so callers that treat a usage error as
    "argparse exits" keep working; ``main()`` catches it first.
    """

    def __init__(self, message: str, usage: str = "", prog: str = "") -> None:
        super().__init__(2)
        self.message = message
        self.usage = usage
        self.prog = prog


class CliError(SystemExit):
    """Structured command failure for helpers that cannot return (args, code).

    ``main()`` renders it as the JSON error envelope in ``--json`` mode and
    as the plain message on stderr otherwise. Subclasses ``SystemExit`` so
    direct handler callers see the classic exit path; ``exit_code`` carries
    the process exit code while ``err_code`` is the contract error code.
    """

    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = 1,
        *,
        hint: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(exit_code)
        self.err_code = code
        self.message = message
        self.hint = hint
        self.http_status = http_status

    @property
    def exit_code(self) -> int:
        return int(self.code) if isinstance(self.code, int) else 1


def is_json(args: Any) -> bool:
    """True when the parsed Namespace asked for machine-readable output."""
    return bool(getattr(args, "json", False))


def emit_json(data: Any) -> None:
    """Print the v1 success envelope to stdout."""
    print(json.dumps({"v": SCHEMA_VERSION, "ok": True, "data": data}, default=str))


def error_envelope(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Build the v1 error envelope dict."""
    error: dict[str, Any] = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    if http_status is not None:
        error["http_status"] = http_status
    return {"v": SCHEMA_VERSION, "ok": False, "error": error}


def emit_error(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    http_status: int | None = None,
) -> None:
    """Print the v1 error envelope to stdout."""
    print(json.dumps(error_envelope(code, message, hint=hint, http_status=http_status), default=str))


def fail(
    args: Any,
    code: str,
    message: str,
    exit_code: int = 1,
    *,
    hint: str | None = None,
    http_status: int | None = None,
) -> int:
    """Report a command error and return ``exit_code``.

    In ``--json`` mode the structured envelope goes to stdout (nothing on
    stderr); in text mode the message goes to stderr as before.
    """
    if is_json(args):
        emit_error(code, message, hint=hint, http_status=http_status)
    else:
        print(message, file=sys.stderr)
        if hint:
            print(f"hint: {hint}", file=sys.stderr)
    return exit_code


def http_error_code(status: int) -> str:
    """Map an HTTP status to the contract's error code."""
    if status == 404:
        return "not_found"
    if status in (401, 403):
        return "auth_error"
    return "relay_error"


def normalize_stage_results(data: Any) -> Any:
    """Flatten one response-envelope layer out of ``stages[].result``.

    ``handler_runner`` passes conforming handler stdout verbatim as
    ``{"status": ..., "result": {...}, "error": ...}`` (plus ``_handler``
    debug info), which led to ``result.result`` nesting in task payloads.
    For ``task result`` / ``task wait`` JSON output the inner value is
    hoisted into ``stage["result"]``; the ``_handler`` debug dict lands in
    ``stage["handler"]``. Flat (legacy) results pass through unchanged.
    """
    if not isinstance(data, dict):
        return data
    stages = data.get("stages")
    if not isinstance(stages, list):
        return data
    out = dict(data)
    normalized = []
    for stage in stages:
        if not isinstance(stage, dict):
            normalized.append(stage)
            continue
        res = stage.get("result")
        is_envelope = isinstance(res, dict) and (
            "_handler" in res or {"status", "result", "error"} <= set(res)
        )
        if not is_envelope:
            normalized.append(stage)
            continue
        flat = {k: v for k, v in stage.items() if k != "result"}
        failed = res.get("status") == "error" or bool(res.get("error"))
        flat["result"] = None if failed else res.get("result")
        if failed and res.get("error") is not None:
            flat["result_error"] = res.get("error")
        handler = res.get("_handler")
        if isinstance(handler, dict):
            flat["handler"] = handler
        normalized.append(flat)
    out["stages"] = normalized
    return out
