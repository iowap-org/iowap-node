#!/usr/bin/env python3
"""T-269: contract-E2E for the T-268 node fail-path — OPT-IN, never a CI gate.

Automates the external review's sandbox run as a repeatable script. It
boots a REAL relay server (sibling iowap-server checkout, its own venv,
hermetic HOME + SQLite default, free TCP port), registers and approves a
REAL node, publishes two capabilities through the regular replace-mode
worker-heartbeat, submits tasks and drives the claimed stages through
``poll_daemon._run_stage`` — the exact production branch under test:

  1. OUT-OF-BAND: handler exits 1 every run → the daemon reports
     fail_stage(retryable=True) → the server releases the stage until the
     retry budget is exhausted → stage AND task end ``failed``. The run
     counter proves the retry actually happened (>= 2 executions).
  2. IN-BAND: handler exits 0 WITH a conforming error envelope →
     fail_stage(retryable=False) → stage/task fail TERMINALLY. The run
     counter pins the Ronny side-effect argument: EXACTLY one execution,
     no re-run.

Run (binds ports and spawns processes — that is why --yes exists):

    cd /home/felix/projects/iowap-node && env -u PYTHONPATH .venv/bin/python \
        tools/contract_e2e.py --yes

Requirements: the sibling server checkout (default
``../iowap-server``; override with ``--server-dir`` or
``IOWAP_CONTRACT_SERVER_DIR``) shipping its own ``.venv`` whose python
boots ``main.py``. The server's T-268 fail endpoint
(``POST /relay/v2/scheduler/stages/{stage_id}/fail``) must exist — the
tool fails loud with diagnostics when it doesn't (it is NOT a unit test
and ships no stubs).

Exit code 0 = both contracts held; 1 = assertion/flow failure
(diagnostics + server log tail printed); 2 = usage error.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Hermetic env BEFORE any nodes.common import: the node package resolves
# META_PATH/TOKEN_PATH under $HOME and the server takes its paths from
# RELAY_* vars + $HOME (SQLite default). This sandbox must never touch
# the operator's ~/.relay.
_HOME = tempfile.mkdtemp(prefix="iowap-contract-e2e-home-")
os.environ["HOME"] = _HOME

_RELAY_SESSION_SECRET = "0f" * 32  # 64 chars, test-only literal (deterministic)
_MASTER_SEED = "iowap-contract-e2e-master-seed-2026"  # test-only literal
_BASE = "http://127.0.0.1:{}"


def _log(msg: str) -> None:
    print(f"[e2e] {msg}", flush=True)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_health(base: str, timeout_s: float = 60.0) -> None:
    import httpx

    deadline = time.monotonic() + timeout_s
    last = "no response"
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base}/health", timeout=3.0)
            if r.status_code == 200:
                _log(f"server /health ok: base={base}")
                return
            last = f"/health → {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = f"/health → {exc}"
        time.sleep(0.5)
    raise RuntimeError(f"relay server did not come up ({last})")


def relay_boot_argv(server_dir: Path) -> list[str]:
    """Console-script boot preferred; -m module fallback keeps it working
    when the wheel entry point is absent (both are single-module imports,
    unlike `python main.py`, whose __main__ re-import collides with the
    T-271 singleton lock guard)."""
    relay_exec = server_dir / ".venv" / "bin" / "relay-server"
    server_python = server_dir / ".venv" / "bin" / "python"
    if relay_exec.exists():
        return [str(relay_exec)]
    _log(f"{relay_exec} missing — booting via {server_python} -m relay_server.main")
    return [str(server_python), "-m", "relay_server.main"]


def _read_counter(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0


def _task_view(client, task_id: str) -> dict:
    import httpx

    r = httpx.get(
        f"{client.base_url}/relay/v2/scheduler/tasks/{task_id}",
        headers={"Authorization": f"Bearer {client.token}"},
        timeout=15.0,
    )
    r.raise_for_status()
    return r.json()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--yes", action="store_true", help="Run for real (binds a port, spawns processes).")
    parser.add_argument(
        "--server-dir",
        default=os.environ.get("IOWAP_CONTRACT_SERVER_DIR", str(REPO_ROOT.parent / "iowap-server")),
        help="Path to the iowap-server checkout (its .venv boots the relay).",
    )
    args = parser.parse_args(argv)
    if not args.yes:
        print(__doc__)
        print("\nAborting: passing --yes is mandatory (the script binds a TCP port and spawns processes).")
        return 2

    import httpx  # noqa: F401 — used in helpers below, imported after env setup

    server_dir = Path(args.server_dir).resolve()
    server_python = server_dir / ".venv" / "bin" / "python"
    server_main = server_dir / "main.py"
    if not server_python.exists() or not server_main.exists():
        print(
            f"Aborting: relay server checkout not usable at {server_dir} "
            f"(need {server_main} + {server_python}; pass --server-dir)."
        )
        return 2

    problems: list[str] = []
    run_dir = Path(tempfile.mkdtemp(prefix="iowap-contract-e2e-run-"))
    server_log = run_dir / "relay-server.log"

    # --- node-side sandbox paths (written after HOME switch) ------------
    oo_counter = run_dir / "oo-executions"
    ib_counter = run_dir / "ib-executions"
    ib_script = run_dir / "ib_error_handler.py"
    ib_script.write_text(
        "import json\n"
        "from pathlib import Path\n"
        f"p = Path(r'{ib_counter}')\n"
        "with p.open('a', encoding='utf-8') as f:\n"
        "    f.write('x')\n"
        "print(json.dumps({'status': 'error', 'error': 'in-band boom (conforming error envelope)'}))\n",
        encoding="utf-8",
    )

    sys.path.insert(0, str(REPO_ROOT))  # repo tree wins over the installed wheel
    # Imports AFTER the HOME switch: node_utils resolves ~/.relay paths
    # from the (import-time) environment.
    from nodes.common.node_utils import save_token  # noqa: E402
    from nodes.common.poll_daemon import Daemon  # noqa: E402
    from nodes.common.relay_client import RelayClient  # noqa: E402

    port = _free_port()
    base = _BASE.format(port)
    env = dict(os.environ)
    env.update(
        {
            "HOME": _HOME,
            "RELAY_HOST": "127.0.0.1",
            "RELAY_PORT": str(port),
            "RELAY_DB_PATH": str(run_dir / "server.db"),
            "RELAY_ARTIFACTS_DIR": str(run_dir / "artifacts"),
            "RELAY_CHUNKED_UPLOADS_DIR": str(run_dir / "chunks"),
            "RELAY_CONFIG_PATH": str(run_dir / "config.yaml"),
            "RELAY_SESSION_SECRET": _RELAY_SESSION_SECRET,
            "RELAY_MASTER_SEED": _MASTER_SEED,
            "RELAY_ENABLE_MDNS": "false",
        }
    )

    meta = {"node_id": "", "node_name": "contract-e2e-node", "base_url": base}
    cfg = {"base_url": None, "request_timeout": 20.0, "heartbeat_interval": 1, "task_timeout": 120}
    # The client is built AFTER register persisted its token into the
    # hermetic HOME — RelayClient.__init__ hard-exits into registration
    # recovery when no token file exists (by design; real nodes always
    # carry one). `client` below is always bound inside the try flow.
    client = None
    proc = None
    try:
        # ---- 0. pre-boot: pin the master seed (register-admin needs the
        # seeded row; the uvicorn lifespan does not seed it itself). With
        # RELAY_MASTER_SEED set the seed row IS our test literal — accept
        # both "created" (exit 0) and "already exists" (exit 1).
        pre = subprocess.run(  # noqa: S603 — fixed argv, operator-provided dir
            [*relay_boot_argv(server_dir), "admin", "init-master"],
            cwd=str(server_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        _log(f"init-master pre-boot: rc={pre.returncode}")

        # ---- 1. relay-server subprocess --------------------------------
        # Boot through the installed console script: `python main.py` runs
        # the root main.py as __main__ AND gets re-imported as the
        # relay_server.main module by uvicorn's import-string, and the
        # T-271 singleton lock then conflicts with its own second module
        # instance. `relay-server` is the sanctioned single-module boot.
        relay_argv = relay_boot_argv(server_dir) + ["server"]
        with server_log.open("wb") as logf:
            proc = subprocess.Popen(  # noqa: S603 — fixed argv, operator-provided dir
                relay_argv + ["--host", "127.0.0.1", "--port", str(port)],
                cwd=str(server_dir),
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
            )
        try:
            _wait_health(base)
        except Exception:
            _log("server failed to boot — log tail:")
            if server_log.exists():
                print("\n".join(server_log.read_text(errors="replace").splitlines()[-40:]))
            return 1

        # ---- 2. register + admin-seed approve --------------------------
        r = httpx.post(f"{base}/relay/v2/auth/register", json={"node_name": "contract-e2e-node", "capabilities": []}, timeout=20)
        r.raise_for_status()
        reg = r.json()
        # Persist like the real register flow — RelayClient.__init__ loads
        # ~/.relay/token.json and otherwise hard-exits into recovery.
        save_token(reg["token"], expires_at=reg.get("expires_at"))
        meta["node_id"] = reg["node_id"]
        client = RelayClient(dict(meta), dict(cfg))
        _log(f"node registered: id={reg['node_id']} status={reg['status']}")

        r = httpx.post(
            f"{base}/relay/v2/auth/register-admin",
            json={"node_name": "contract-e2e-admin", "bootstrap_secret": _MASTER_SEED, "capabilities": []},
            timeout=20,
        )
        r.raise_for_status()
        admin = r.json()
        _log("admin node registered via master seed")

        r = httpx.post(
            f"{base}/relay/v2/admin/nodes/{reg['node_id']}/approve",
            headers={"Authorization": f"Bearer {admin['token']}"},
            json={},
            timeout=20,
        )
        r.raise_for_status()
        approval = r.json()
        # The runtime token replaces the pending one — exactly the
        # real approve flow's persistence step.
        save_token(approval["token"], expires_at=approval.get("expires_at"))
        client.token = approval["token"]
        client.token_expires_at = approval.get("expires_at")
        _log("worker node approved")

        # ---- 3. publish capabilities (T-269 schema_hash rides along) ---
        schema = {"type": "object", "required": ["operation"], "properties": {"operation": {"type": "string"}}}
        cap_oo = {
            "name": "contract.oo_exit1",
            "version": "1.0.0",
            "type": "script",
            "claimable": True,
            "max_parallel": 1,
            "handler": f"echo x >> {oo_counter}; exit 1",
            "input_schema": schema,
        }
        cap_ib = {
            "name": "contract.ib_error0",
            "version": "1.0.0",
            "type": "script",
            "claimable": True,
            "max_parallel": 1,
            "handler": f"{sys.executable} {ib_script}",
            "input_schema": schema,
        }
        client.heartbeat([cap_oo, cap_ib], {})
        _log("worker-heartbeat published both capabilities (schema_hash included)")

        daemon = Daemon(client, {"claim_interval": 1, "max_retries": 50})

        def _drive(case: str, cap: dict, task_id: str, timeout_s: float) -> dict:
            """Claim-and-run loop feeding every claimed stage through the
            production branch (poll_daemon._run_stage)."""
            end = time.monotonic() + timeout_s
            view: dict = {}
            while time.monotonic() < end:
                stage = client.claim(cap["name"])
                if stage is not None:
                    daemon._run_stage(dict(cap), dict(stage))
                try:
                    view = _task_view(client, task_id)
                    tstat = view.get("task", {}).get("status", "")
                    stages = view.get("stages", [])
                    if tstat in ("completed", "failed", "cancelled"):
                        _log(f"[{case}] task terminal: {tstat}; stage={stages and stages[0].get('status')}")
                        return view
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"[{case}] task view failed: {exc}")
                    view = {}
                time.sleep(0.4)
            _log(f"[{case}] TIMEOUT waiting for terminal status (last view: {view!r:.600s})")
            return view

        # ---- 4a. OUT-OF-BAND: exit 1 every run --------------------------
        r = client.submit_simple_task(cap_oo["name"], {"operation": "probe"})
        oo_view = _drive("oo", cap_oo, r["task_id"], timeout_s=120)
        oo_runs = _read_counter(oo_counter)
        oo_stage = (oo_view.get("stages") or [{}])[0].get("status")
        oo_task = (oo_view.get("task") or {}).get("status")
        if oo_runs < 2:
            problems.append(f"out-of-band: handler ran {oo_runs}x — no retry happened (budget/release broken?)")
        if oo_stage != "failed":
            problems.append(f"out-of-band: stage status {oo_stage!r} != 'failed'")
        if oo_task != "failed":
            problems.append(f"out-of-band: task status {oo_task!r} != 'failed'")
        _log(f"out-of-band result: stage={oo_stage} task={oo_task} executions={oo_runs}")

        # ---- 4b. IN-BAND: exit 0 + conforming error envelope ------------
        r = client.submit_simple_task(cap_ib["name"], {"operation": "probe"})
        ib_view = _drive("ib", cap_ib, r["task_id"], timeout_s=40)
        ib_runs = _read_counter(ib_counter)
        ib_stage = (ib_view.get("stages") or [{}])[0].get("status")
        ib_task = (ib_view.get("task") or {}).get("status")
        if ib_runs != 1:
            problems.append(
                f"in-band: handler ran {ib_runs}x — a terminal verdict MUST NOT be re-run (side-effect argument)"
            )
        if ib_stage != "failed":
            problems.append(f"in-band: stage status {ib_stage!r} != 'failed' (was the fail endpoint hit at all?)")
        if ib_task != "failed":
            problems.append(f"in-band: task status {ib_task!r} != 'failed'")
        _log(f"in-band result: stage={ib_stage} task={ib_task} executions={ib_runs}")

    except Exception as exc:  # noqa: BLE001 — the tool reports honestly, never hangs silently
        problems.append(f"flow error: {exc!r}")
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            shutil.rmtree(run_dir, ignore_errors=True)
            shutil.rmtree(_HOME, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass

    if problems:
        print("\nCONTRACT-E2E FAILED — findings:")
        for p_ in problems:
            print(f"  - {p_}")
        if server_log.exists():
            print("\nrelay-server log tail:")
            print("\n".join(server_log.read_text(errors="replace").splitlines()[-40:]))
        return 1

    print("\nCONTRACT-E2E PASS — out-of-band retry→failed budget AND in-band terminal no-rerun hold against the real relay.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
