"""T-054b: script files are UNVERSIONED — one file per capability.

Field evidence (Ronny, 28.11, dir listing 19:18): every capability edit
used to leave ANOTHER versioned script file behind (``systeminfo.1.py`` →
``systeminfo.1.1.py`` → ``systeminfo.1.1.1.py``) — the old save_script
collision suffix turned a re-upload into a new file and the capability
edit pointed the command at the newest suffix, so an exec BETWEEN two
edits searched a file that did not exist yet (file-does-not-exist 18:18,
file there 18:47).

Contract (Ronny-Entscheidung 28.11: „warum sollten die SCRIPTS versioniert
werden? Die Capabilities ja, die Scripte macht wenig Sinn"):

* Script upload + edit ALWAYS write ``<workspace>/bridge/scripts/<name>.<ext>``
  — the SAME file name, overwritten every time (fresh mtime, never a new
  file). The capability version bump stays purely relay-side
  (``node_capabilities.capability_version``); the script file name never
  carries a version.
* Migration (T-050 probe-once pattern, log-once, at the dashboard load):
  a versioned pile collapses to the UNVERSIONED name — the newest variant
  per base is copied to ``<base>.<ext>``, the variants are deleted and the
  providers.yaml entries whose command references a collapsed versioned
  file are re-pointed (load-mutate-dump, atomic). Files whose base
  capability is referenced NOWHERE in providers.yaml are never touched.
* After an edit the referenced file exists — an exec fired immediately
  after an edit can no longer run into a missing file (no exec gap).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodes.common import dashboard, node_config, node_utils


# ---------------------------------------------------------------------------
# fixtures (t030-family isolation)
# ---------------------------------------------------------------------------


@pytest.fixture()
def dash_env(tmp_path, monkeypatch):
    """Isolate every state path the dashboard touches (test_t030 fixture)."""
    for name in (
        "META_PATH", "TOKEN_PATH", "CONFIG_PATH",
        "LEGACY_META_PATH", "LEGACY_TOKEN_PATH", "STATUS_PATH",
    ):
        monkeypatch.setattr(node_utils, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(node_config, "ACTIVE_PATH", tmp_path / "node.yaml")
    monkeypatch.setattr(node_config, "BASE_DIR", tmp_path / "relay")
    monkeypatch.setenv("IOWAP_WORKSPACE_DIR", str(tmp_path / "workspace"))
    return tmp_path


@pytest.fixture(autouse=True)
def _fresh_collapse_state(monkeypatch):
    """The collapse is probe-once module state (T-050 pattern) — reset per
    test so every test exercises the migration path again."""
    dashboard.reset_scripts_collapse_state()
    yield
    dashboard.reset_scripts_collapse_state()


def _scripts(env):
    return dashboard.scripts_dir(env / "workspace")


def _provider_args(name: str, argv: list[str]) -> dict:
    return {
        "name": name, "type": "process", "command": argv,
        "version": "1.0.1", "max_parallel": 1, "cost": 1, "workspace": "bridge",
    }


def _write_providers(path, providers: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"providers": providers}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# upload + edit: the SAME file, overwritten
# ---------------------------------------------------------------------------


def test_save_script_second_upload_overwrites_same_file(dash_env):
    """Edit = re-upload: the same name is rewritten, never a new file."""
    ok, msg, stored = dashboard.save_script("cleanup.py", b"first", dash_env / "workspace")
    assert ok and stored == "cleanup.py"
    first = _scripts(dash_env) / "cleanup.py"
    first_mtime = first.stat().st_mtime
    time.sleep(0.01)
    ok, msg, stored = dashboard.save_script("cleanup.py", b"second", dash_env / "workspace")

    assert ok and stored == "cleanup.py", msg
    # exactly ONE file — no numeric sibling, content + mtime fresh
    assert sorted(p.name for p in _scripts(dash_env).iterdir()) == ["cleanup.py"]
    assert first.read_bytes() == b"second"
    assert first.stat().st_mtime > first_mtime


def test_exec_immediately_after_edit_finds_the_file(dash_env):
    """T-054b exec-gap regression: upload → create (argv from the form
    prefill) → every scripts-dir argv element of the entry points at a
    file that EXISTS right away — an exec fired between two edits can no
    longer search a version-suffixed file that is not there."""
    ok, msg, stored = dashboard.save_script("systeminfo.py", b"print(1)", dash_env / "workspace")
    assert ok
    fields = {
        "name": "systeminfo", "type": "process",
        "command": json.dumps(dashboard.script_command_argv(stored)),
        "publish": "true",
    }
    ok2, msg2 = dashboard.create_provider(fields)
    assert ok2, msg2
    entry = dashboard.find_provider("systeminfo")
    assert entry["workspace"] == "bridge"  # T-054 5a regression stays
    for element in entry["command"]:
        head, fname = dashboard._scripts_arg_file(element) or (None, None)
        if fname is None:
            continue
        assert "." not in fname.replace("systeminfo.py", ""), (
            f"versioned name leaked into the exec argv: {fname}"
        )
        assert (dashboard.scripts_dir(dash_env / "workspace") / fname).is_file(), (
            f"exec lag: {fname} missing right after the edit (T-054b regression)"
        )


# ---------------------------------------------------------------------------
# migration: the versioned pile collapses to the unversioned name
# ---------------------------------------------------------------------------


def test_migration_collapses_pile_and_repoints_providers(dash_env, caplog):
    """The 3-file field pile → 1 unversioned file + providers re-pointed."""
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.py").write_bytes(b"old-unversioned")
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    (scripts / "systeminfo.1.1.py").write_bytes(b"v11")
    (scripts / "systeminfo.1.1.1.py").write_bytes(b"v111")
    # the newest variant wins: the pile's mtimes are seeded deterministically
    # (systeminfo.1.1.1.py is the freshest variant, the plain file is stale)
    for name, mtime in (("systeminfo.1.py", 1000), ("systeminfo.1.1.py", 2000),
                        ("systeminfo.1.1.1.py", 3000), ("systeminfo.py", 900)):
        os.utime((scripts / name), (mtime, mtime))
    providers = [_provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.1.py"])]
    _write_providers(dashboard.providers_path(), providers)

    with caplog.at_level("INFO"):
        files, repoints = dashboard.collapse_versioned_scripts()

    assert files == 3  # .1 + .1.1 + .1.1.1 — the newest variant is the source
    assert repoints == 1
    # one file per capability: the unversioned name carries the NEWEST bytes
    assert sorted(p.name for p in scripts.iterdir()) == ["systeminfo.py"]
    assert (scripts / "systeminfo.py").read_bytes() == b"v111"
    # the unversioned write is temp+rename → fresh mtime (≥ the newest variant)
    assert (scripts / "systeminfo.py").stat().st_mtime >= 3000
    # providers.yaml re-pointed (load-mutate-dump)
    entries = dashboard.load_providers()
    assert entries[0]["command"] == ["python", "scripts\\systeminfo.py"]
    assert any("script files collapsed to unversioned names (3)" in r.message
               for r in caplog.records)


def test_migration_explicit_workspace_carries_the_providers_path(dash_env, monkeypatch):
    """API consistency: an explicit ``workspace`` also carries WHERE the
    providers.yaml lives — the image-side probe (no env, workspace=ws) must
    behave exactly like the dashboard-load path, never collapse a pile
    against an env-derived empty registry."""
    monkeypatch.delenv("IOWAP_WORKSPACE_DIR", raising=False)
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    os.utime(scripts / "systeminfo.1.py", (1000, 1000))
    (scripts / "systeminfo.1.1.py").write_bytes(b"v11")
    os.utime(scripts / "systeminfo.1.1.py", (2000, 2000))
    _write_providers((dash_env / "workspace") / "bridge" / "providers.yaml", [
        _provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.py"]),
    ])

    files, repoints = dashboard.collapse_versioned_scripts(dash_env / "workspace")

    assert (files, repoints) == (2, 1)
    assert sorted(p.name for p in scripts.iterdir()) == ["systeminfo.py"]
    assert (scripts / "systeminfo.py").read_bytes() == b"v11"


def test_migration_leaves_unreferenced_piles_untouched(dash_env):
    """A pile whose base capability is referenced NOWHERE stays as-is —
    the user's legit version-esque script names never get eaten."""
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "backup.1.ps1").write_bytes(b"keep-me")
    (scripts / "backup.1.1.ps1").write_bytes(b"keep-me-too")
    # an unrelated capability exists, but it does not reference scripts/backup
    providers = [_provider_args("weather", ["python", "scripts\\weather.py"])]
    _write_providers(dashboard.providers_path(), providers)

    files, repoints = dashboard.collapse_versioned_scripts()

    assert (files, repoints) == (0, 0)
    assert sorted(p.name for p in scripts.iterdir()) == [
        "backup.1.1.ps1", "backup.1.ps1",
    ]


def test_migration_is_probe_once_and_log_once(dash_env, caplog):
    """T-050 pattern: the collapse runs ONCE per process — the second call
    is a zero-cost no-op and never logs again."""
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    os.utime(scripts / "systeminfo.1.py", (1000, 1000))
    (scripts / "systeminfo.1.1.py").write_bytes(b"v11")
    os.utime(scripts / "systeminfo.1.1.py", (2000, 2000))
    providers = [_provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.py"])]
    _write_providers(dashboard.providers_path(), providers)

    with caplog.at_level("INFO"):
        first = dashboard.collapse_versioned_scripts()
        second = dashboard.collapse_versioned_scripts()

    assert first == (2, 1)
    assert second == (0, 0)
    assert sorted(p.name for p in scripts.iterdir()) == ["systeminfo.py"]
    # log-once: exactly one collapse line despite two calls
    assert len([r for r in caplog.records
                if "script files collapsed to unversioned names" in r.message]) == 1


def test_dashboard_load_runs_the_migration(dash_env, monkeypatch):
    """The GET / (dashboard load) is the probe point: one render collapses
    the pile, re-points providers.yaml and the SECOND render is a no-op."""
    monkeypatch.setattr(dashboard, "mcp_bearer_path", lambda: dash_env / "mcp_bearer")
    monkeypatch.setattr(dashboard, "mcp_pid_path", lambda: dash_env / "mcp.pid")
    monkeypatch.setattr(dashboard, "mcp_log_path", lambda: dash_env / "mcp.log")
    monkeypatch.setattr(node_config, "ACTIVE_PATH", dash_env / "node.yaml")
    monkeypatch.setattr(node_config, "BASE_DIR", dash_env / "relay")
    monkeypatch.setattr(dashboard, "fetch_forward_panel", lambda *a, **k: {
        "ok": False, "forbidden": True, "error": None, "node_id": "N1",
        "slots": [], "mappings": {},
    })
    node_utils.META_PATH.write_text(json.dumps(
        {"node_id": "N1", "node_name": "win-node", "base_url": "http://r:8788"}))
    node_utils.TOKEN_PATH.write_text(json.dumps({"token": "tok-1"}))
    node_utils.CONFIG_PATH.write_text(json.dumps({"base_url": "http://r:8788"}))
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    os.utime(scripts / "systeminfo.1.py", (1000, 1000))
    (scripts / "systeminfo.1.1.py").write_bytes(b"v11")
    os.utime(scripts / "systeminfo.1.1.py", (2000, 2000))
    _write_providers(dashboard.providers_path(), [
        _provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.py"]),
    ])

    import urllib.request
    from nodes.common import onboarding as _onb
    srv = _onb.start_dashboard(port=0)
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{srv.server_address[1]}/", timeout=10
        ) as resp:
            html = resp.read().decode()
    finally:
        _onb.shutdown(srv)

    assert sorted(p.name for p in scripts.iterdir()) == ["systeminfo.py"]
    assert (scripts / "systeminfo.py").read_bytes() == b"v11"
    entries = dashboard.load_providers()
    assert entries[0]["command"] == ["python", "scripts\\systeminfo.py"]
    assert "systeminfo" in html  # the capability table still renders


def test_edit_version_bump_stays_relay_side_and_never_touches_scripts(dash_env):
    """The capability edit keeps its T-036 auto-bump (relay-side version),
    the script FILE NAME is untouched: edit without re-upload → no new
    script file, same command. With re-upload → the command re-points to
    the SAME unversioned name."""
    ok, msg, stored = dashboard.save_script("systeminfo.py", b"v1", dash_env / "workspace")
    assert ok
    ok, msg = dashboard.create_provider({
        "name": "systeminfo", "type": "process",
        "command": json.dumps(dashboard.script_command_argv(stored)),
        "publish": "true",
    })
    assert ok, msg
    before = sorted(p.name for p in _scripts(dash_env).iterdir())

    ok, msg = dashboard.update_provider("systeminfo", {
        "name": "systeminfo", "type": "process",
        "command": json.dumps(dashboard.script_command_argv("systeminfo.py")),
        "summary": "edited",
    })
    assert ok, msg
    entry = dashboard.find_provider("systeminfo")
    assert entry["version"] == "1.0.1"  # T-036 auto-bump (1.0.0→1.0.1), relay-side only
    # the script dir gained NO file — the edit overwrites the one file
    assert sorted(p.name for p in _scripts(dash_env).iterdir()) == before == ["systeminfo.py"]
    assert entry["command"] == ["python", "scripts\\systeminfo.py"]
    assert entry["workspace"] == "bridge"  # T-054 5a heuristic survives


def test_migration_deletion_never_escapes_the_scripts_dir(dash_env):
    """Traversal safety for the delete pass: everything is derived from the
    listdir of the scripts dir — no name from outside can ever be deleted
    or written outside it."""
    workspace = dash_env / "workspace"
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    os.utime(scripts / "systeminfo.1.py", (1000, 1000))
    (scripts / "systeminfo.1.1.py").write_bytes(b"v11")
    os.utime(scripts / "systeminfo.1.1.py", (2000, 2000))
    (scripts / "systeminfo.py").write_bytes(b"plain")
    os.utime(scripts / "systeminfo.py", (800, 800))
    _write_providers(dashboard.providers_path(), [
        _provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.py"]),
    ])
    bridge_dir = workspace / "bridge"
    bridge_siblings = sorted(p.name for p in bridge_dir.iterdir())
    parent_ids = {p.name for p in workspace.iterdir()}

    dashboard.collapse_versioned_scripts()

    # everything collapsed INSIDE scripts/; nothing escaped the bridge dir
    assert sorted(p.name for p in bridge_dir.iterdir()) == bridge_siblings
    assert {p.name for p in workspace.iterdir()} == parent_ids
    assert (scripts / "systeminfo.py").is_file()


def test_migration_repoints_dangling_versioned_reference(dash_env):
    """The exec-gap shape: the command references a versioned name whose
    file never existed yet — after the group collapse the arg lands on the
    unversioned name and a (simulated) exec finds the file."""
    scripts = _scripts(dash_env)
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "systeminfo.1.py").write_bytes(b"v1")
    os.utime(scripts / "systeminfo.1.py", (1000, 1000))
    # the referenced .1.1.py does NOT exist on disk (the 18:18 state)
    providers = [_provider_args("systeminfo", ["python", "scripts\\systeminfo.1.1.py"])]
    _write_providers(dashboard.providers_path(), providers)

    files, repoints = dashboard.collapse_versioned_scripts()

    assert files == 1
    assert repoints == 1
    entries = dashboard.load_providers()
    assert entries[0]["command"] == ["python", "scripts\\systeminfo.py"]
    target = scripts / "systeminfo.py"
    assert target.is_file() and target.read_bytes() == b"v1"
