#!/usr/bin/env python3
"""node-daemon/iowap-daemon — SSE-driven reference daemon for IOWAP.

A sibling to ``poll_daemon.Daemon`` (the legacy claim/heartbeat polling
daemon) that replaces the polling claim loop with
an SSE event stream. Instead of asking the scheduler for work every N
seconds, the daemon subscribes to ``/relay/v2/events/stream`` and reacts
to ``stage_claimed`` and ``task_created`` events:

* ``task_created``  — a new task is pending; the daemon attempts to
  claim a stage for any capability it advertises.
* ``stage_claimed`` — a stage was claimed (possibly by another node);
  the daemon checks whether the capability matches one of its own and,
  if so, claims + executes it.

Backfill (T-c51219ee): ``task_created`` is a one-shot event, so a task
that became pending before the SSE connection existed — or that lost
its initial claim race — would stay ``pending`` forever. After every
successful SSE connect the daemon sweeps all claimable capabilities
once, and a periodic ticker (``backfill_interval``, default 60s,
``RELAY_BACKFILL_INTERVAL``) repeats the sweep as a safety net. The
sweep reuses the ``max_parallel``/``_in_flight`` guard from the event
handler; claims are idempotent (the server grants them atomically).

Capacity points (T-247): claims additionally respect a node-local
points budget. The T-246 atomic reserve checks BOTH admission axes in
one lock section before the claim POST — ``running_points + cost <=
budget`` (points axis) and the ``max_parallel`` in-flight count. A
top-level ``budget`` in the active YAML opts a node in; without it the
points axis is off (default-off).

Since T-250 the CLI carries no daemon code (``node-cli daemon …`` is
gone); the poll-mode twin lives in ``nodes.common.poll_daemon`` and is
reached via ``node-daemon``/``iowap-daemon`` ``--mode poll`` or its own
``python -m nodes.common.poll_daemon --daemon-internal`` self-spawn.
This module is the SSE entry point; ``status`` mode (T-250) prints the
mode-aware status across both pid files without starting anything.

Architecture (threads)::

    Thread 1: Heartbeat  — identical to node-cli daemon (every 30s)
    Thread 2: SSE client — event stream with automatic reconnect
    Thread 3: Claim/Execute/Complete — triggered from SSE events
    Thread 4: Backfill ticker — periodic claim sweep (T-c51219ee)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from nodes.common import bridge, daemon_channel, file_serve, poll_daemon
from nodes.common import artifact_hydration
from nodes.common import budget as budget_meter  # noqa: F401 — T-046 completion meter
from nodes.common.handler_runner import run_handler
from nodes.common.node_config import (
    capability_cost,
    current_profile_name,
    ensure_node_cli_stamp,
    invalidate_active_cache,
    load_active_budget,
    load_active_profile,
    load_forward_slots,
)
from nodes.common.node_utils import (
    BASE_DIR,
    STATUS_PATH,
    TOKEN_PATH,
    post_result_rescue_note,
    wait_for_relay_config,
    write_json_atomic,
)
from nodes.common.relay_client import RelayClient, _setup_logging

# ---------------------------------------------------------------------------
# Paths (mirrors node_cli.py)
# ---------------------------------------------------------------------------

PID_PATH = BASE_DIR / "node-daemon.pid"
LOG_PATH = BASE_DIR / "node-daemon.log"

# T-137b-Guard: the polling daemon's PID file. Both daemons must never run
# at the same time as the same node (token fight + task race).
_POLLING_PID_PATH = BASE_DIR / "node-cli.pid"


def _check_other_daemon(
    base_dir: Path | None = None,
    other_pid_path: Path | None = None,
    own_name: str = "node-daemon",
    other_name: str = "node-cli daemon",
) -> str | None:
    """Return an error message if the polling daemon is running, else None."""
    from nodes.common import node_utils as _nu

    pid_file = other_pid_path or (base_dir or BASE_DIR) / "node-cli.pid"
    pid = _nu.read_pid(pid_file)
    if pid is not None and _nu.pid_running(pid):
        return (
            f"{own_name} refuses to start: {other_name} is already running "
            f"(pid {pid}, {pid_file}). Stop it first — running both as the "
            f"same node causes token fights and duplicate claims (T-137b)."
        )
    return None

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log = logging.getLogger("node-daemon")


def _utcnow_str() -> str:
    return datetime.now(UTC).isoformat()


# Long-Run lease budget on the relay (T-154): an accepted stage stays
# alive for this long as long as progress notes keep resetting the TTL.
# A long_run handler process gets this budget AS A FLOOR (T-213): a
# capability profile may extend the budget via its ``timeout`` field —
# never shorten it below the lease budget.
_LONGRUN_HANDLER_TIMEOUT = 2 * 3600  # 2h


def _handler_timeout(cap: dict[str, Any]) -> int:
    """Return the subprocess timeout for a capability's handler.

    A ``long_run`` capability (archive/extract) must not be killed by the
    short per-stage timeout (default 300s) — the relay's Long-Run lease
    keeps the stage ``accepted`` for as long as progress notes keep
    arriving, so the handler gets at least the 2h lease budget (T-163).

    T-213: the capability profile's own ``timeout`` field RAISES that
    floor when it is larger (e.g. ``video.gen.ltx`` declares 10800s for
    multi-hour renders). The configured value can extend, never shorten,
    the lease budget — a too-short profile value cannot revive the
    per-stage kill the lease mechanism was built to prevent.
    """
    if cap.get("long_run"):
        try:
            cap_timeout = int(cap.get("timeout") or 0)
        except (TypeError, ValueError):
            cap_timeout = 0
        if cap_timeout > _LONGRUN_HANDLER_TIMEOUT:
            return cap_timeout
        return _LONGRUN_HANDLER_TIMEOUT
    return int(cap.get("timeout", 300))


# Event types the daemon is interested in.
_SUBSCRIBED_TYPES = "stage_claimed,task_created"

# Backfill (T-c51219ee): the daemon is purely SSE-event-driven and
# ``task_created`` is a one-shot event — a task that became pending
# before the SSE connection existed (daemon start, reload, network
# blip) or that lost its initial claim race never triggers another
# event and stays ``pending`` forever. Two safety nets fix this:
#
# * a claim sweep over every claimable capability right after a
#   successful SSE connect (``_consume_stream``), and
# * a periodic ticker that repeats the sweep every
#   ``backfill_interval`` seconds while connected.
#
# A claim attempt is idempotent and cheap (the server atomically
# grants the claim to the first requester; a null claim is a 204), so
# an extra sweep cannot hurt. Default: 60s (override via
# RELAY_BACKFILL_INTERVAL env or ``backfill_interval`` in
# relay_config.json; 0 disables the ticker).
_DEFAULT_BACKFILL_INTERVAL = 60


def _cfg_int(cfg: dict[str, Any], key: str, default: int) -> int:
    """Read an integer from cfg, falling back to ``default`` on garbage."""
    raw = cfg.get(key, default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        log.warning("ignoring invalid %s=%r — using %d", key, raw, default)
        return default


def _backfill_interval(cfg: dict[str, Any]) -> int:
    """Effective backfill sweep interval in seconds (0 = ticker off)."""
    env = os.environ.get("RELAY_BACKFILL_INTERVAL")
    if env is not None:
        try:
            return int(env)
        except ValueError:
            log.warning(
                "ignoring invalid RELAY_BACKFILL_INTERVAL=%r", env
            )
    return _cfg_int(cfg, "backfill_interval", _DEFAULT_BACKFILL_INTERVAL)

# Reconnect delay after a broken SSE connection.
_RECONNECT_DELAY = 5.0

# T-186: SSE timeouts — timeout=None disabled BOTH connect and read
# timeouts: with the server down, each reconnect attempt hung ~2min in
# SYN retransmits; after a hard server kill (no EOF) the connection
# became a TCP zombie and never reconnected. Read timeout is 3× the
# server's SSE ping interval (T-207 iowap-server, default 20s).
_SSE_CONNECT_TIMEOUT = 5.0
_SSE_READ_TIMEOUT = 60.0
_SSE_STREAM_TIMEOUT = httpx.Timeout(
    connect=_SSE_CONNECT_TIMEOUT,
    write=5.0,
    read=_SSE_READ_TIMEOUT,
    pool=5.0,
)


def _sse_stream_timeout() -> httpx.Timeout:
    """Build the SSE stream timeout at CALL time (T-242 CI finding).

    The import-time ``_SSE_STREAM_TIMEOUT`` snapshot baked ``read=60`` in;
    retuning ``_SSE_READ_TIMEOUT`` (ops env, tests monkeypatch it to 0.3
    in the behavioral proof) stayed inert — the silent-stream test then
    ended only via the outer wait_for CANCELLATION, which deadlocks the
    httpx/anyio teardown on Python 3.12 (aclose after cancel never
    unwinds; the CI 3.12 leg hung forever). Same values, rebuilt per
    attempt — and a read timeout ENDS the stream cleanly instead of a
    cancel hanging the pool close.
    """
    return httpx.Timeout(
        connect=_SSE_CONNECT_TIMEOUT,
        write=5.0,
        read=_SSE_READ_TIMEOUT,
        pool=5.0,
    )

# T-179 Task 5: the relay's 404 detail when a stage is already completed
# (iowap-server api/v2/scheduler.py, complete endpoint).
_ALREADY_COMPLETED_DETAIL = "not claimed by this node, or not in claimed status"


def _is_already_completed(exc: BaseException) -> bool:
    """Return True if ``exc`` is the relay's 404 'already completed' answer.

    Used by the ``complete_by_script`` opt-in (T-179 Task 5): when a
    handler script completes the stage itself, the daemon's fallback
    ``complete`` call is rejected with this exact 404 detail — that is a
    success, not a failure.
    """
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) != 404:
        return False
    try:
        detail = response.json().get("detail", "")
    except Exception:  # noqa: BLE001 — non-JSON body can never match
        return False
    return _ALREADY_COMPLETED_DETAIL in detail


def _daemon_label() -> str:
    """The ``daemon`` field of worker_status.json names the running surface.

    T-250 sunset (2.3.43): the legacy ``node-daemon`` console script is
    gone, and a ``python -m nodes.common.node_daemon`` run executes exactly
    the ``iowap-daemon`` entry code — so every invocation (console script
    or module) labels ``iowap-daemon``. Any other value would name a
    binary that no longer exists."""
    return "iowap-daemon"


class SseDaemon:
    """SSE-driven daemon: heartbeat thread + SSE event loop + execution.

    Mirrors ``poll_daemon.Daemon`` (the moved ``node_cli.Daemon``, T-250)
    for the heartbeat and stage-execution logic but replaces the polling
    claim loop with an SSE client that reacts to ``stage_claimed`` /
    ``task_created`` events.
    """

    def __init__(self, client: RelayClient, cfg: dict[str, Any]) -> None:
        self.client = client
        self.cfg = cfg
        self._stop_event = threading.Event()
        self._sse_thread: threading.Thread | None = None
        self._hb_thread: threading.Thread | None = None
        # T-185: quiescence window. SET = normal operation, CLEAR = a
        # credential-maintenance window is open: the SSE loop drops its
        # active connection (the server sends no keepalive —
        # core/events.py) and holds reconnects; the heartbeat thread is
        # the window owner and pauses itself while rotating.
        self._quiesce = threading.Event()
        self._quiesce.set()
        # T-177: last server probe result (health/ready/metrics), written by
        # the probe thread and merged into the status file by _write_status.
        self.server_probe: dict[str, Any] = {"ok": False, "error": "probe pending"}
        self._probe_thread: threading.Thread | None = None
        self._in_flight: dict[str, int] = {}
        # T-247: sum of reserved admission points across all in-flight
        # stages — incremented with the reserve-time cost in the atomic
        # reserve, decremented on every release (_release_reservation).
        self._in_flight_points = 0
        self._lock = threading.Lock()
        self._started_at = datetime.now(UTC)
        self.tasks_completed = 0
        self.tasks_failed = 0
        self.last_heartbeat_status = "unknown"
        # T-003: the bridge manifest poller thread (started by run()).
        self._bridge_thread: threading.Thread | None = None
        # T-026: the daemon.json watcher thread (started by run()).
        self._daemon_channel_thread: threading.Thread | None = None
        # T-060 mirror: per-task failure counter so the daemon stops
        # reclaiming stages for a task whose handler keeps failing.
        self._failed_tasks: dict[str, int] = {}
        # Backfill ticker (T-c51219ee): periodic claim sweep while the
        # SSE stream is connected. Started once by the first successful
        # SSE connect; the sweep itself must NOT fire while the ticker
        # thread races a live stream on another thread — therefore the
        # ticker is armed only from the SSE thread.
        self._backfill_thread: threading.Thread | None = None
        self._backfill_armed = threading.Event()
        # T-244: set by the stage runner when a stage completes — the
        # backfill sweep runs immediately instead of on the next tick
        # (queued work must not wait out the sweep interval).
        self._claim_wake = threading.Event()
        # T-245: capability hint for the woken sweep (the completed
        # stage's capability) — None = post-complete sweep claims only
        # the hint; broadside stays the periodic/fallback path.
        self._claim_hint: str | None = None

    # -- signal handling ---------------------------------------------------

    def _install_signal_handlers(self) -> None:
        signal.signal(signal.SIGTERM, self._on_term)
        signal.signal(signal.SIGINT, self._on_term)
        signal.signal(signal.SIGHUP, self._on_hup)

    def _on_term(self, *_: Any) -> None:
        log.info("received shutdown signal, stopping node-daemon …")
        self._stop_event.set()

    def _on_hup(self, *_: Any) -> None:
        log.info("received SIGHUP, invalidating capability cache")
        invalidate_active_cache()

    # -- status file -------------------------------------------------------

    def _write_status(self, error: str | None = None) -> None:
        # T-237: the profile load used to be the first unguarded statement —
        # a broken active profile raised CapabilityValidationError straight
        # into the heartbeat thread (the call site sits OUTSIDE the loop's
        # try) and out of the startup path. The thread died silently, the
        # process lived on, the node went offline at the relay and the
        # status file kept reporting the stale last tick. Now: degrade —
        # empty capabilities + the profile error in the status snapshot.
        profile_error: str | None = None
        try:
            caps = load_active_profile()
        except Exception as exc:
            log.exception("active profile load failed while writing status")
            caps = []
            profile_error = f"active profile invalid: {exc}"
        # T-108: loop detection — when the daemon is stuck in an auth
        # error loop (backoff > 0 + 401/403), we enrich the error string
        # and mark the status as degraded. The core logic lives in the
        # shared RelayClient (applies to both daemons).
        backoff = self.client._current_backoff()
        auth_loop = backoff > 0 and "401" in (error or "")
        if auth_loop:
            error = (error or "") + " | AUTH-LOOP: token invalid — check the token file or restart the daemon"
        if profile_error:
            error = f"{error} | {profile_error}" if error else profile_error
        status = {
            "pid": os.getpid(),
            "node_id": self.client.meta.get("node_id"),
            "daemon": _daemon_label(),
            "started_at": self._started_at.isoformat(),
            "last_heartbeat": _utcnow_str(),
            "heartbeat_status": self.last_heartbeat_status,
            "active_profile": current_profile_name(),
            "token_present": bool(self.client.token),
            "capabilities": [
                {"name": c["name"], "claimable": c.get("claimable", False)} for c in caps
            ],
            "in_flight": dict(self._in_flight),
            "tasks_completed": self.tasks_completed,
            "tasks_failed": self.tasks_failed,
            "failed_tasks": dict(self._failed_tasks),
            "error": error,
            "auth_loop": auth_loop,
            "auth_backoff_seconds": backoff,
            "server": self.server_probe,
        }
        try:
            write_json_atomic(STATUS_PATH, status)
        except OSError as exc:
            log.warning("could not write status file: %s", exc)

    # -- heartbeat thread --------------------------------------------------

    def _heartbeat_loop(self) -> None:
        """Heartbeat loop, identical to node-cli daemon."""
        interval = self.cfg["heartbeat_interval"]
        while not self._stop_event.is_set():
            error: str | None = None
            try:
                # T-182/T-183: fixed-interval credential maintenance with
                # claims paused. T-185: the rotation runs inside a
                # quiescence window (SSE dropped + reconnects held) and
                # ONLY when a rotation is actually due — an idle window on
                # every 8 s tick would drop SSE for nothing.
                if self.client.maintenance_due():
                    self._run_maintenance_window()
                caps = load_active_profile()
                forward_slots = load_forward_slots()
                with self._lock:
                    inflight = dict(self._in_flight)
                hb = self.client.heartbeat(caps, inflight, forward_slots=forward_slots)
                self.last_heartbeat_status = hb.get("status", "ok")
                log.info("heartbeat %s", self.last_heartbeat_status)
            except httpx.HTTPStatusError as exc:
                error = f"http {exc.response.status_code}"
                log.error("heartbeat http error %s", error)
            except Exception as exc:  # noqa: BLE001 — daemon must survive
                error = str(exc)
                log.error("heartbeat error: %s", exc)
            try:
                # T-237: the status snapshot itself must never take this
                # thread down — a failing write is logged with traceback
                # and the loop continues with the next tick.
                self._write_status(error=error)
            except Exception:
                log.exception("status file write failed")
            # T-108: back off after repeated auth failures (handled
            # centrally in the RelayClient). SSE reconnect stays separate
            # via _RECONNECT_DELAY because it covers different error
            # causes.
            sleep_interval = interval + self.client._current_backoff()
            for _ in range(max(1, int(sleep_interval))):
                if self._stop_event.is_set():
                    return
                time.sleep(1)

    def _run_maintenance_window(self) -> None:
        """Open the quiescence window around one maintenance tick (T-185).

        Window owner = the heartbeat thread. While the window is open the
        SSE loop cancels its active stream and holds reconnects, so the
        rotation never runs against a live connection presenting the old
        token. The window ALWAYS re-opens (finally), even on failure —
        a wedged daemon must not outlive one bad tick.
        """
        log.info("maintenance window open — dropping SSE, pausing rotation")
        self._quiesce.clear()
        try:
            self.client.run_credential_maintenance()
        except Exception as exc:  # noqa: BLE001 — the window must always close
            log.error("maintenance window: rotation failed: %s", exc)
        finally:
            self._quiesce.set()
            log.info("maintenance window closed — connections rebuilt with fresh token")

    def _start_heartbeat_thread(self) -> None:
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name="heartbeat"
        )
        self._hb_thread.start()

    # -- T-177: server probe thread -------------------------------------------

    def _probe_loop(self) -> None:
        """Probe relay /health + /ready + /metrics on a fixed cadence.

        Mirror of the node-cli daemon probe loop: own daemon thread so a
        hanging HTTP call can never stall heartbeats or the SSE loop.
        Failures are recorded (never raised): the next tick retries.
        30 s cadence → worst-case server-outage visibility latency is
        probe + telemetry interval (~90 s end-to-end).
        """
        interval = 30
        while not self._stop_event.is_set():
            try:
                self.server_probe = self.client.probe_server()
            except Exception as exc:  # noqa: BLE001 — probe must survive
                log.warning("server probe failed: %s", exc)
                self.server_probe = {"ok": False, "error": str(exc)}
            for _ in range(interval):
                if self._stop_event.is_set():
                    return
                time.sleep(1)

    def _start_probe_thread(self) -> None:
        self._probe_thread = threading.Thread(
            target=self._probe_loop, daemon=True, name="server-probe"
        )
        self._probe_thread.start()

    # -- SSE client --------------------------------------------------------

    def _stream_url(self) -> str:
        node_id = self.client.meta.get("node_id", "")
        return (
            f"{self.client.base_url}/relay/v2/events/stream"
            f"?node={node_id}&types={_SUBSCRIBED_TYPES}"
        )

    def _sse_loop(self) -> None:
        """Run the asyncio SSE client until ``_stop_event`` is set.

        The SSE client is async (httpx streaming), but the daemon is
        synchronous/threaded, so we run it inside ``asyncio.run`` in this
        dedicated thread.
        """
        try:
            asyncio.run(self._sse_loop_async())
        except Exception as exc:  # noqa: BLE001 — daemon must survive
            log.error("SSE loop crashed: %s", exc)

    async def _sse_loop_async(self) -> None:
        url = self._stream_url()
        async with httpx.AsyncClient() as http:
            while not self._stop_event.is_set():
                # T-185: while a maintenance window is open, hold the loop —
                # no connection attempt presents a token about to rotate.
                await self._wait_until_normal()
                if self._stop_event.is_set():
                    return
                # T-184: rebuild the auth header on EVERY attempt. A token
                # rotation (credential maintenance) must not leave the SSE
                # loop presenting a stale snapshot forever — that caused a
                # permanent 401 reconnect cycle (2026-09-13).
                headers = {"Authorization": f"Bearer {self.client.token}"}
                consume = asyncio.ensure_future(
                    self._consume_stream(http, url, headers)
                )
                watch = asyncio.ensure_future(self._watch_quiesce())
                try:
                    await asyncio.wait(
                        {consume, watch}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    # T-185: if the window opened (or we are stopping), the
                    # active stream is cancelled — the server sends no
                    # keepalive, so quiescence must drop it actively.
                    for task in (consume, watch):
                        if not task.done():
                            task.cancel()
                    # Await both so nothing is left dangling; swallow every
                    # outcome — a consume error is handled below, a cancel
                    # is expected here.
                    for task in (consume, watch):
                        try:
                            await task
                        except BaseException as task_exc:  # noqa: BLE001 — cleanup only
                            log.debug("SSE task cleanup: %r", task_exc)
                exc = (
                    consume.exception()
                    if consume.done() and not consume.cancelled()
                    else None
                )
                if exc is not None:
                    log.warning("SSE connection error: %s", exc)
                if (
                    watch.done()
                    and not watch.cancelled()
                    and not watch.exception()
                ):
                    log.info("quiescence window: SSE connection dropped")
                if self._stop_event.is_set():
                    return
                if not self._quiesce.is_set():
                    # Window still open: hold (no reconnect attempts).
                    continue
                # Wait before reconnecting, but stay responsive to stop.
                log.info("SSE reconnecting in %.0fs …", _RECONNECT_DELAY)
                for _ in range(int(_RECONNECT_DELAY * 10)):
                    if self._stop_event.is_set():
                        return
                    await asyncio.sleep(0.1)

    async def _wait_until_normal(self) -> None:
        """Block until the quiescence window closes (T-185)."""
        while not self._quiesce.is_set() and not self._stop_event.is_set():
            await asyncio.sleep(0.05)

    async def _watch_quiesce(self) -> None:
        """Return when a maintenance window opens (T-185)."""
        while self._quiesce.is_set() and not self._stop_event.is_set():
            await asyncio.sleep(0.05)

    async def _consume_stream(
        self,
        http: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> None:
        async with http.stream(
            "GET", url, headers=headers, timeout=_sse_stream_timeout()
        ) as resp:
            resp.raise_for_status()
            log.info("SSE connected to %s", url)
            # Backfill (T-c51219ee): every successful SSE connect first
            # sweeps already-pending work — one-shot ``task_created``
            # events that fired before this connection exist can never
            # arrive anymore. Best-effort: a sweep error must not kill
            # the stream. Also arms the periodic claim ticker exactly
            # once (this runs in the SSE thread).
            try:
                self._on_sse_connected()
            except Exception as exc:  # noqa: BLE001 — stream must survive
                log.warning("SSE connect backfill failed: %s", exc)
            buffer: list[str] = []
            async for line in resp.aiter_lines():
                if self._stop_event.is_set():
                    return
                if line == "":
                    event = self._parse_sse(buffer)
                    buffer = []
                    if event is not None:
                        self._on_event(event)
                else:
                    buffer.append(line)

    @staticmethod
    def _parse_sse(lines: list[str]) -> dict[str, Any] | None:
        """Parse a single SSE message (one blank-line-delimited block)."""
        event_type = "message"
        data: str | None = None
        for line in lines:
            if line.startswith("event: "):
                event_type = line[7:].strip()
            elif line.startswith("data: "):
                data = line[6:]
        if data is None:
            return None
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            payload = {"raw": data}
        return {"type": event_type, "data": payload}

    # -- event handling ----------------------------------------------------

    def _on_event(self, event: dict[str, Any]) -> None:
        """Dispatch an SSE event to the appropriate handler.

        Runs synchronously in the SSE thread. Stage execution may block,
        which pauses event consumption for its duration — this mirrors
        the sequential contract of ``node-cli daemon`` (see spec §15.2)
        and is intentional: max_parallel is enforced via ``_in_flight``.
        """
        event_type = event.get("type")
        # T-245: the server's SSE ``data`` line carries the FULL event
        # envelope ``{"type", "timestamp", "payload"}`` — the real
        # payload sits one level deeper. The historical reader passed
        # the envelope itself down, which killed ``stage_claimed`` (no
        # capability seen) and capped ``task_created`` cap-blind.
        data = event.get("data")
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            payload = data["payload"]
        elif isinstance(data, dict):
            payload = data
        else:
            payload = {}
        if event_type == "stage_claimed":
            self._handle_stage_claimed(payload)
        elif event_type == "task_created":
            self._handle_task_created(payload)
        # Other event types are ignored (the stream is already filtered
        # server-side, but be defensive).

    def _handle_stage_claimed(self, payload: dict[str, Any]) -> None:
        """A stage was claimed somewhere in the cluster.

        If the capability matches one this node advertises, attempt to
        claim (and execute) it. The server atomically grants the claim
        to the first requester, so a race with another node is safe —
        the claim simply returns nothing.
        """
        capability = payload.get("capability")
        if not capability:
            return
        if not self._advertises_capability(capability):
            return
        self._try_claim_and_run(capability)

    def _handle_task_created(self, payload: dict[str, Any]) -> None:
        """A new task was created. T-245: with ``capabilities`` in the
        payload (server-enriched), claim exactly those — the advertised
        ∩ claimable ∩ capacity subset. IMPORTANT T-246 note: a fully
        occupied wanted capability is NOT a broadside trigger (the
        broadside would hammer every capability; remaining stages
        arrive via their own events or the periodic tick). Broadside
        happens ONLY for payloads without the field (old server)."""
        wanted = payload.get("capabilities")
        if isinstance(wanted, list) and wanted:
            self._targeted_claim_sweep(wanted)
            return
        self._backfill_sweep()

    def _targeted_claim_sweep(self, wanted: list[str]) -> bool:
        """T-245: one claim attempt per wanted capability that this node
        advertises, is claimable for, and has capacity on. Returns True
        if at least one claim was attempted (then the broadside pauses)."""
        did_any = False
        for cap_name in wanted:
            if not isinstance(cap_name, str):
                continue
            if not self._advertises_capability(cap_name):
                continue
            cap = self._find_capability(cap_name)
            if cap is None or not cap.get("claimable", False):
                continue
            with self._lock:
                inflight = self._in_flight.get(cap_name, 0)
            if inflight >= int(cap.get("max_parallel", 1)):
                continue
            self._try_claim_and_run(cap_name)
            did_any = True
        return did_any

    def _wake_sweep(self) -> None:
        """The sweep the wake runs: hint-cap only (T-244/245); broadside
        when no hint is set (wake without completion context)."""
        with self._lock:
            hint = self._claim_hint
            self._claim_hint = None
        if hint:
            self._targeted_claim_sweep([hint])
            return
        self._backfill_sweep()

    # -- backfill (T-c51219ee) ----------------------------------------------

    def _on_sse_connected(self) -> None:
        """First reaction after a successful SSE connect.

        Runs in the SSE thread (called from ``_consume_stream`` before
        any event is consumed). Two jobs:

        1. Immediately sweep for already-pending work — a task created
           before this connection will never re-emit its one-shot
           ``task_created`` event.
        2. Arm the periodic backfill ticker (exactly once per daemon
           lifetime); the ticker repeats the sweep so tasks that became
           pending mid-run without an event (claim-race loss, event
           hole) are still picked up.
        """
        self._backfill_sweep()
        self._arm_backfill_ticker()

    def _backfill_sweep(self) -> None:
        """One claim attempt per claimable capability.

        Same contract as the ``task_created`` handler: respects
        ``max_parallel`` via the ``_in_flight`` counters (stage
        execution is sequential in the SSE thread — never claim more
        than the capability can run) and lets the server decide
        atomically whether a stage exists (a null claim is a cheap
        204).
        """
        caps = load_active_profile()
        for cap in caps:
            if not cap.get("claimable", False):
                continue
            name = cap["name"]
            with self._lock:
                inflight = self._in_flight.get(name, 0)
            if inflight >= int(cap.get("max_parallel", 1)):
                continue
            self._try_claim_and_run(name)

    def _arm_backfill_ticker(self) -> None:
        """Start the periodic backfill ticker thread (once)."""
        if self._backfill_armed.is_set():
            return
        self._backfill_armed.set()
        interval = _backfill_interval(self.cfg)
        if interval <= 0:
            log.info("backfill ticker disabled (backfill_interval=%d)", interval)
            return
        self._backfill_thread = threading.Thread(
            target=self._backfill_ticker_loop,
            daemon=True,
            name="backfill-ticker",
        )
        self._backfill_thread.start()
        log.info(
            "backfill ticker armed (every %ds) — catches tasks that became "
            "pending without a task_created event",
            interval,
        )

    def _backfill_ticker_loop(self) -> None:
        """Repeat the claim sweep every ``backfill_interval`` seconds.

        Pure safety net for the live-connection case: while the SSE
        stream is up, ``task_created`` events normally trigger claims;
        the ticker only rescues tasks that were missed (claim race,
        event hole, dropped event). Stops with the daemon.
        T-244: additionally wakes early whenever a stage completes —
        T-245: the woken sweep claims the completion hint only; the
        periodic tick keeps the broadside sweep as the safety net.
        """
        interval = _backfill_interval(self.cfg)
        while not self._stop_event.is_set():
            # Sleep in wake-aware slices so shutdown stays responsive
            # and a completed stage triggers the sweep instantly.
            for _ in range(max(1, interval)):
                if self._stop_event.is_set():
                    return
                if self._claim_wake.wait(1):
                    self._claim_wake.clear()
                    break
            if self._stop_event.is_set():
                return
            try:
                self._wake_sweep()
            except Exception as exc:  # noqa: BLE001 — ticker must survive
                log.warning("backfill sweep failed: %s", exc)

    # -- T-244: post-completion work check --------------------------------

    def _wake_backfill(self, cap_hint: str | None = None) -> None:
        """Wake the sweep after a completed stage.

        T-245: ``cap_hint`` is the completed stage's capability — the
        woken sweep (``_wake_sweep``) claims ONLY the hint, the
        remaining capabilities arrive via their own ``task_created``
        events (backlog) or the periodic tick. Broadside happens only
        when no valid hint is set.

        If the backfill ticker thread is running, the event makes it
        sweep immediately. If the ticker was disabled
        (``backfill_interval=0``), a one-shot sweep thread takes the
        check — the post-completion guarantee must not depend on the
        ticker configuration. Requires an SSE-connect context
        (``_backfill_armed``): every stage run originates from the
        stream or the ticker, so a daemon that never connected has
        nothing to wake.
        """
        self._claim_wake.set()
        if cap_hint:
            with self._lock:
                self._claim_hint = cap_hint
        if not self._backfill_armed.is_set():
            return
        if self._backfill_thread is not None and self._backfill_thread.is_alive():
            return
        threading.Thread(
            target=self._one_shot_sweep,
            daemon=True,
            name="post-complete-sweep",
        ).start()

    def _one_shot_sweep(self) -> None:
        if self._stop_event.is_set():
            return
        try:
            self._wake_sweep()
        except Exception as exc:  # noqa: BLE001 — sweep must survive
            log.warning("post-complete sweep failed: %s", exc)

    def _release_reservation(self, capability: str, cost: int) -> None:
        """Release a T-246 slot reserve together with its T-247 points.

        ``cost`` is the reserve-time admission cost of the capability —
        captured by whoever reserved, so a profile reload between reserve
        and release (which may reprice the capability) cannot skew the
        ledger. Floors at 0 like the count release used to.
        """
        with self._lock:
            self._in_flight[capability] = max(
                0, self._in_flight.get(capability, 1) - 1
            )
            self._in_flight_points = max(0, self._in_flight_points - cost)

    def _try_claim_and_run(self, capability: str) -> None:
        """T-246: atomic slot reserve BEFORE the claim POST.

        Claim paths run on SEVERAL threads (wake sweeps, one-shot
        sweeps, SSE backlog) — checking ``in_flight`` separately from
        the HTTP POST left a race window where two callers both saw a
        free slot and claimed past ``max_parallel`` (measured live:
        two hermes-test stages claimed in the same second at
        max_parallel=1). Reserve = check + increment in one lock
        section; every non-run exit releases the slot, the run exit
        releases it in the ``_run_stage`` finally.

        T-247: the reserve is the admission gate for BOTH axes —
        ``in_flight < max_parallel`` AND (when the node declares a
        ``budget``) ``_in_flight_points + cost <= budget``. The ledger
        add uses the reserve-time cost so a later profile reload can't
        corrupt the accounting.
        """
        max_retries = int(self.cfg.get("max_retries", 2))
        cap = self._find_capability(capability)
        if cap is None:
            # T-246: claiming a stage for an unknown capability used to
            # drop it after the POST (lease waste) — don't claim at all.
            log.warning("unknown capability %s — no claim attempted", capability)
            return
        limit = int(cap.get("max_parallel", 1))
        # T-247: capture both admission axes BEFORE the lock — neither
        # read needs it (capability_cost is pure, the budget is a fresh
        # disk read) and the decision itself stays atomic under the lock.
        cost = capability_cost(cap)
        budget = load_active_budget()
        with self._lock:
            inflight = self._in_flight.get(capability, 0)
            if inflight >= limit:
                return
            # T-247: the points axis — admit only when the reserved
            # points plus this capability's cost stay at/below the node
            # budget. No budget → axis off (default-off). Refusal here
            # releases nothing (nothing was reserved yet) and skips the
            # claim POST entirely.
            if budget is not None and self._in_flight_points + cost > budget:
                log.info(
                    "claim %s refused: %d points in use + cost %d exceeds budget %d",
                    capability,
                    self._in_flight_points,
                    cost,
                    budget,
                )
                return
            self._in_flight[capability] = inflight + 1
            self._in_flight_points += cost
        try:
            stage = self.client.claim(capability)
        except Exception as exc:  # noqa: BLE001 — never crash the SSE loop
            self._release_reservation(capability, cost)
            log.error("claim %s failed: %s", capability, exc)
            return
        if stage is None:
            self._release_reservation(capability, cost)
            return
        task_id = str(stage.get("task_id") or "")
        with self._lock:
            failures = self._failed_tasks.get(task_id, 0)
        if task_id and failures >= max_retries:
            self._release_reservation(capability, cost)
            log.warning(
                "skipping stage %s for task %s — %d failures >= max_retries %d",
                stage.get("stage_id"), task_id, failures, max_retries,
            )
            return
        # T-154: if the capability declares long_run, signal the relay
        # immediately so the stage is switched to `accepted` and the
        # 2h lease starts (instead of the 300s claim timeout killing it).
        if task_id and cap.get("long_run"):
            try:
                self.client.add_task_note(
                    task_id,
                    f"long-running {capability} started",
                    kind="longrun",
                )
            except Exception as exc:  # noqa: BLE001 — best-effort; never block the claim
                log.warning("longrun note failed for %s: %s", task_id, exc)
        self._run_stage(cap, stage)

    # -- claim/execute/complete (mirrors node-cli daemon) ------------------

    def _run_stage(self, cap: dict[str, Any], stage: dict[str, Any]) -> None:
        name = cap["name"]
        stage_id = stage.get("stage_id")
        task_id = stage.get("task_id")
        log.info("claimed %s stage %s (task %s)", name, stage_id, task_id)
        # T-247: the run exit releases the T-246 reserve together with
        # the points reserved for THIS cap dict (same object that the
        # claim path reserved from, therefore the same cost).
        cost = capability_cost(cap)
        try:
            context = {
                "RELAY_STAGE_ID": str(stage_id or ""),
                "RELAY_TASK_ID": str(task_id or ""),
                "RELAY_CAPABILITY": name,
                "RELAY_NODE_ID": str(self.client.meta.get("node_id", "")),
                "RELAY_BASE_URL": self.client.base_url,
                "RELAY_TOKEN_FILE": str(TOKEN_PATH),
            }
            if cap.get("bridge"):
                # T-003: a bridge capability forwards to the provider
                # (POST /v1/exec/<name>) instead of running a local
                # handler. Terminal errors return an error envelope
                # (reported via the fail endpoint below); retryable errors
                # raise BridgeRetryableError → the generic execution-error
                # path reports fail_stage(retryable=True) — the stage is
                # released at once instead of waiting for the claim TTL
                # to requeue it. Input hydration (T-051) happens inside
                # execute_bridge_task.
                result = bridge.execute_bridge_task(self.client, cap, stage)
            else:
                # T-051: input hydration BEFORE the local exec — artifact
                # refs in the stage payload (T-179 envelope) download into
                # the node workspace and the payload fields rewrite to
                # workspace-relative paths; the handler never sees an id.
                # An unowned ref fails the stage honestly (terminal) —
                # tagged in_band: no exit context exists, the fail branch
                # must report retryable=False (T-268).
                hydrated, hydro_error = artifact_hydration.hydrate_stage_params(
                    self.client,
                    stage.get("payload"),
                    str(task_id or ""),
                    artifact_hydration.resolve_workspace(),
                )
                if hydro_error is not None:
                    result = {
                        "status": "error",
                        "error": hydro_error,
                        "_handler": {"origin": "in_band"},
                    }
                else:
                    stage["payload"] = hydrated
                    result = run_handler(
                        cap.get("handler", ""),
                        stage,
                        context=context,
                        # T-154/T-163: a long_run capability must not be killed by
                        # the short per-stage timeout (default 300s). The relay's
                        # Long-Run lease keeps the stage `accepted` for up to 2h as
                        # long as progress notes keep arriving, so the handler
                        # process gets the same 2h budget. Without this, a big
                        # archive/extract is killed mid-run and the stage is
                        # re-claimed to start over.
                        timeout=_handler_timeout(cap),
                    )
            try:
                error_value = result.get("error")
                if error_value is not None:
                    # T-268: a non-null error VALUE (T-238 gate) reaches the
                    # scheduler via the FAIL endpoint instead of /complete —
                    # complete() delivered failures with status="completed",
                    # so stage status `failed` was unreachable from handler
                    # errors and the retry budget never applied.
                    # Ronny 2026-12-02 (DECISIONS.md): the runner's origin
                    # tag decides — out_of_band kills (non-zero exit,
                    # timeout, output cap) are retryable, exit-0 verdicts
                    # (conforming error envelope, legacy bare error dict,
                    # normalize failures, unowned-ref hydration) are
                    # terminal (no re-run: side-effect argument).
                    origin = result.get("_handler")
                    retryable = isinstance(origin, dict) and (
                        origin.get("origin") == "out_of_band"
                    )
                    error_text = (
                        error_value
                        if isinstance(error_value, str)
                        else str(error_value)
                    )
                    reported = False
                    try:
                        self.client.fail_stage(
                            str(stage_id),
                            error_text,
                            retryable=retryable,
                            result=result,
                        )
                        reported = True
                    except Exception as fail_exc:  # noqa: BLE001
                        # Same 404 rescue as complete (T-001c-c): the stage
                        # may already be gone server-side (expired /
                        # complete_by_script opt-in beat us) — the result
                        # rides a task note instead of being dropped, and
                        # the SSE stage thread never crashes on the report
                        # (T-237/T-185 thread-hardening rules).
                        fail_resp = getattr(fail_exc, "response", None)
                        if (
                            getattr(fail_resp, "status_code", None) == 404
                            and task_id
                        ):
                            fail_saved = post_result_rescue_note(
                                self.client,
                                str(task_id),
                                str(stage_id),
                                result,
                                reason=str(fail_exc),
                            )
                            if fail_saved:
                                log.info(
                                    "stage %s fail rejected (404) — result rescued as note",
                                    stage_id,
                                )
                        log.error(
                            "failed to report stage failure for %s: %s",
                            stage_id,
                            fail_exc,
                        )
                    with self._lock:
                        # T-238: the failure count stays value-based —
                        # counted exactly once per failing stage whether
                        # or not the POST reached the server. The claim
                        # loop's _failed_tasks >= max_retries skip stays
                        # unchanged (re-claim-storm guard on THIS node;
                        # other nodes follow the released stage — fleet
                        # retry).
                        self.tasks_failed += 1
                        if task_id is not None:
                            self._failed_tasks[str(task_id)] = (
                                self._failed_tasks.get(str(task_id), 0) + 1
                            )
                    if reported:
                        log.info(
                            "reported stage %s as failed (retryable=%s)",
                            stage_id,
                            retryable,
                        )
                else:
                    self.client.complete(str(task_id), str(stage_id), result)
                    with self._lock:
                        # T-238: a completed envelope ("error": null or no
                        # error key) is a completion — the fail branch above
                        # fires only for a non-null error VALUE.
                        self.tasks_completed += 1
                        # T-046: budget meter at the completion site (see
                        # poll_daemon._run_stage — bridge caps with cost>0).
                        budget_meter.record_stage_cost(cap, cost)
                        # T-051: bind the pushed artifacts to the task's
                        # submitter — ownership starts AT completion (the
                        # chained-flow win; best effort, never raises).
                        artifact_hydration.record_result_artifacts(
                            result, str(task_id or "")
                        )
                    log.info("completed stage %s", stage_id)
            except Exception as exc:  # noqa: BLE001
                # T-179 task 5: complete_by_script — when the handler
                # script completed the stage itself, the relay answers
                # with the 404 "not claimed" detail. With opt-in that
                # counts as success, not as failure.
                script_complete = bool((cap.get("config") or {}).get(
                    "complete_by_script"
                ))
                if script_complete and _is_already_completed(exc):
                    with self._lock:
                        self.tasks_completed += 1
                        # T-046: a script-completed stage IS a completed
                        # capability task (T-179 opt-in) — it meters too.
                        budget_meter.record_stage_cost(cap, cost)
                    # T-051: the script-completed stage IS a completed
                    # task — the artifacts its result declares bind to
                    # the submitter as well (best effort, never raises).
                    artifact_hydration.record_result_artifacts(
                        result, str(task_id or "")
                    )
                    log.info(
                        "stage %s already completed by script — counted as done",
                        stage_id,
                    )
                    return
                # T-001c-c: a 404 means the stage is gone server-side
                # (expired/re-queued/failed while the handler ran). The
                # handler DID work — rescue the result as a task note
                # instead of dropping it. Non-404 failures stay retryable.
                response = getattr(exc, "response", None)
                if (
                    getattr(response, "status_code", None) == 404
                    and task_id
                ):
                    saved = post_result_rescue_note(
                        self.client,
                        str(task_id),
                        str(stage_id),
                        result,
                        reason=str(exc),
                    )
                    if saved:
                        log.info(
                            "stage %s complete rejected (404) — result rescued as note",
                            stage_id,
                        )
                with self._lock:
                    self.tasks_failed += 1
                    if task_id is not None:
                        self._failed_tasks[str(task_id)] = (
                            self._failed_tasks.get(str(task_id), 0) + 1
                        )
                log.error("failed to report result for stage %s: %s", stage_id, exc)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.tasks_failed += 1
                if task_id is not None:
                    self._failed_tasks[str(task_id)] = (
                        self._failed_tasks.get(str(task_id), 0) + 1
                    )
            # T-268: an execution exception (bridge provider down —
            # including retryable ones — a died hydration, anything that
            # raised before a result existed) has no exit context →
            # out-of-band by definition: release the stage via the fail
            # endpoint instead of waiting for the claim TTL to requeue it
            # (same outcome, faster and honest). Best-effort POST in its
            # own try/except — a transport problem here must never kill
            # the SSE stage thread (T-237/T-185 hardening rules).
            try:
                self.client.fail_stage(str(stage_id), str(exc), retryable=True)
            except Exception as fail_exc:  # noqa: BLE001
                log.warning(
                    "fail report for stage %s failed: %s", stage_id, fail_exc
                )
            log.error("stage %s execution failed: %s", stage_id, exc)
        finally:
            self._release_reservation(name, cost)
            # T-244/T-245: the completed stage may leave queued work
            # behind — check immediately, hinted to this capability.
            self._wake_backfill(name)

    # -- capability helpers ------------------------------------------------

    def _advertises_capability(self, name: str) -> bool:
        return self._find_capability(name) is not None

    def _find_capability(self, name: str) -> dict[str, Any] | None:
        # T-052 claim-eligibility consolidation: the merged view can
        # carry ONE capability twice — the baked file entry (claimable
        # False, the wire/compose representation) and the bridge
        # registry copy (claimable True, the claim routing from the
        # manifest poll). Picking blindly the first match made the
        # targeted task_created sweep see the non-claimable baked copy
        # and skip the claim attempt — owner-pinned tasks stayed
        # pending. A claimable match wins; for a single-copy name this
        # is exactly the old first-match behaviour.
        first: dict[str, Any] | None = None
        for cap in load_active_profile():
            if cap.get("name") != name:
                continue
            if cap.get("claimable"):
                return cap
            if first is None:
                first = cap
        return first

    # -- lifecycle ---------------------------------------------------------

    def run(self) -> None:
        self._install_signal_handlers()
        log.info(
            "node-daemon starting for node %s (base_url=%s)",
            self.client.meta.get("node_id"),
            self.client.base_url,
        )
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        # T-226: keep the node_cli_path stamp in the active profile — after
        # a host reboot or a wheel redeploy the running interpreter's cli
        # script is the truth consumers resolve their node-cli from.
        ensure_node_cli_stamp()
        # T-185: refresh the registration secret synchronously BEFORE any
        # connection thread starts — the very first heartbeat/SSE request
        # presents fresh credentials (no startup 401 race). Non-fatal on
        # failure: rs stays due and the next maintenance window retries.
        try:
            self.client.refresh_registration_secret()
            log.info("startup: registration secret refreshed before connections")
        except Exception as exc:  # noqa: BLE001 — startup must survive
            log.warning("startup rs refresh failed: %s", exc)
        try:
            # T-237: the startup snapshot must not abort the daemon start
            # (a broken active profile used to raise through here).
            self._write_status()
        except Exception:
            log.exception("startup status write failed")
        self._start_heartbeat_thread()
        self._start_probe_thread()
        # T-003: bridge manifest poller — its own thread next to the
        # heartbeat (pull model, SPEC §4); idles cheaply when the node
        # has no ``bridge:`` config.
        self._bridge_thread = bridge.start_poller(self._stop_event)
        # T-026: adopt <workspace>/bridge/daemon.json (the daemon's reverse
        # workspace channel) into the node.yaml bridge block — own thread,
        # next to the bridge poller; no-op while the channel file is absent.
        self._daemon_channel_thread = daemon_channel.start_watcher(self._stop_event)
        # T-166 (F1): ephemeral file serve inside the daemon — the CLI
        # process dies after the stdout envelope, the serve endpoint must
        # survive. Bind errors (port in use) = WARNING, the node keeps
        # running without serve (hp put bridge then reports the F5 error
        # instead of crashing).
        try:
            file_serve.set_on_exhausted(
                lambda route_path: file_serve.unregister_after_transfer(
                    self.client, route_path
                )
            )
            file_serve.start_serve_thread()
            log.info(
                "ephemeral file serve listening on %s:%d",
                file_serve.serve_host(),
                file_serve.serve_port(),
            )
        except (OSError, RuntimeError) as exc:
            log.warning("ephemeral file serve unavailable: %s", exc)
        self._sse_thread = threading.Thread(
            target=self._sse_loop, daemon=True, name="sse"
        )
        self._sse_thread.start()
        try:
            while not self._stop_event.is_set():
                time.sleep(0.5)
        finally:
            self._stop_event.set()
            if self._sse_thread and self._sse_thread.is_alive():
                self._sse_thread.join(timeout=5)
            if self._hb_thread and self._hb_thread.is_alive():
                self._hb_thread.join(timeout=5)
            # Backfill ticker (T-c51219ee): exits on _stop_event; join it
            # so a mid-sweep claim does not outlive the shutdown log line.
            if self._backfill_thread and self._backfill_thread.is_alive():
                self._backfill_thread.join(timeout=5)
            # T-003: the bridge poller exits with the stop event; join it
            # so no manifest poll outlives the shutdown log line.
            if self._bridge_thread and self._bridge_thread.is_alive():
                self._bridge_thread.join(timeout=5)
            # T-026: the daemon.json watcher exits with the stop event.
            if self._daemon_channel_thread and self._daemon_channel_thread.is_alive():
                self._daemon_channel_thread.join(timeout=5)
            try:
                self._write_status()
            except Exception:
                log.exception("final status write failed")
            log.info("node-daemon stopped")

    def stop(self) -> None:
        """Request a graceful shutdown from outside the process."""
        self._stop_event.set()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

_MODE_CHOICES = ("sse", "poll")


class _SingleModeAction(argparse.Action):
    """T-250: refuse a contradictory request at parse time.

    ``--mode`` given more than once (or a future config/env duplicate) means
    both daemon modes were requested for one process — that can never be
    honoured (separate pid files, separate loops, token fights), so the
    start fails closed: loud error, exit != 0, no process, no pid file.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        # NB: argparse prefab-fills the default ("sse") into the namespace
        # before actions run — so occurrences of the flag, not the value,
        # must be counted here.
        if getattr(namespace, "_mode_seen", False):
            parser.error(
                f"{option_string or '--mode'} given more than once — one "
                "process runs exactly one mode (sse|poll), refusing to "
                "start (fail-closed)."
            )
        namespace._mode_seen = True
        setattr(namespace, self.dest, values)


def _parser_prog() -> str:
    """usage prog = invoked binary name (argv[0] basename, fallback
    'node-daemon'). T-250 rebrand: `iowap-daemon --help` must sight
    `usage: iowap-daemon …` while the legacy `node-daemon` shim keeps
    showing `node-daemon` — same entry point, argv[0] decides."""
    argv0 = sys.argv[0] if sys.argv and sys.argv[0] else ""
    return os.path.basename(argv0) or "node-daemon"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_parser_prog(),
        description=(
            "IOWAP node daemon: 'sse' mode (default, SSE-driven) or "
            "'poll' mode (legacy claim/heartbeat polling daemon)."
        ),
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Log level (DEBUG/INFO/WARNING/ERROR). Default: env RELAY_LOG_LEVEL or INFO.",
    )
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground (default). Kept for parity with node-cli.",
    )
    parser.add_argument(
        "status",
        nargs="?",
        default=None,
        choices=("status",),
        help=(
            "'status' — print the mode-aware daemon status (pid/mode "
            "across both pid files: SSE node-daemon.pid + poll "
            "node-cli.pid) and exit. Read-only, no relay client."
        ),
    )
    parser.add_argument(
        "--status",
        dest="status_flag",
        action="store_true",
        help="Flag form of the 'status' mode (same output, same exit code).",
    )
    parser.add_argument(
        "--mode",
        action=_SingleModeAction,
        default="sse",
        choices=_MODE_CHOICES,
        help=(
            "Daemon mode (T-250): 'sse' (default — unchanged SSE-driven "
            "behaviour) or 'poll' (legacy claim/heartbeat polling daemon, "
            "pid node-cli.pid). Requesting both modes fails closed."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.log_level)
    # T-250: status mode (argv `status` or `--status`) — mode-aware daemon
    # status across BOTH pid files (SSE node-daemon.pid + poll
    # node-cli.pid). The logic lives in poll_daemon._daemon_status (single
    # source of truth, no duplication); only local files are read, so the
    # branch short-circuits before any relay client is built. Exit 0 when a
    # daemon is running, 1 otherwise — mirror of the pre-T-250
    # `node-cli daemon status` contract.
    if args.status is not None or args.status_flag:
        return poll_daemon._daemon_status(
            argparse.Namespace(log_level=args.log_level)
        )
    # T-011 blank start: without a relay configuration the daemon idles
    # (no crash, no relay traffic) until the node is registered — the
    # idle loop re-checks on config-file appearance and on SIGHUP
    # (`iowap-cli reload`). SIGTERM/SIGINT end the idle cleanly.
    # T-017: while blank, the idle loop serves the node-side onboarding
    # UI (port 7783) so registration happens in the container itself.
    ready = wait_for_relay_config(poll_seconds=2.0, serve_dashboard=True)
    if ready is None:
        return 0
    meta, cfg = ready
    try:
        client = RelayClient(meta, cfg)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1
    # T-250: --mode poll hands the pre-built client over to the moved
    # polling daemon (pid node-cli.pid, own T-137b guard). Everything
    # below this branch is the unchanged SSE path.
    if args.mode == "poll":
        return poll_daemon.start_poll_daemon(
            client, cfg, own_name="node-daemon --mode poll"
        )
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    # T-137b-Guard: refuse to start while the polling daemon is running.
    conflict = _check_other_daemon(base_dir=BASE_DIR)
    if conflict:
        print(conflict, file=sys.stderr)
        return 1
    PID_PATH.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    try:
        SseDaemon(client, cfg).run()
    finally:
        PID_PATH.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())