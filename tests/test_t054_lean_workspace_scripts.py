"""T-054 (LEAN) Zusatz 5 (Ronny 28.11, Screenshot-Feldtest): script
capabilities must RUN in the ``bridge`` workspace subdir.

Ronny's systeminfo entry pointed at the uploaded
``workspace/bridge/scripts/systeminfo.1.1.py`` while the daemon execs
process commands with cwd = workspace ROOT — the CWD mismatch made
``python scripts\\systeminfo.1.1.py`` fail although the script exists
(the manual run inside ``workspace\\bridge\\scripts\\`` proves it). The
fix is split in two halves:

* node-side (this file): every create/edit whose command addresses
  ``scripts\\…``/``scripts/…`` automatically carries ``workspace: bridge``
  (unless an explicit workspace is supplied — the Go side scopes the exec
  cwd to ``workspace root + spec.workspace``, self-creating, and unknown
  spec keys prove the legacy-exe tolerance pattern);
* the Go side needs no new code: ``workspace`` is an existing
  providers.yaml field and the T-044 specInstantiate path decodes and
  applies it (TestExecSpecWorkspaceSubdirScopesExecCwd on the bridge
  side; pre-0.3.7 daemons tolerate unknown body keys per
  TestExecLegacyToleratesUnknownBodyKeys).

The upload flow (``script_command_argv`` → create form prefill) rides
through the same validator, so uploaded script caps always land
workspace: bridge. The edit path heals an existing un-scoped entry:
the dashboard edit rebuilds the entry via the validator and re-derives
workspace: bridge from the (unchanged) scripts command.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodes.common import dashboard, node_config, node_utils


@pytest.fixture()
def dash_env(tmp_path, monkeypatch):
    """Isolate every state path the dashboard touches (same fixture as T-036)."""
    for name in (
        "META_PATH", "TOKEN_PATH", "CONFIG_PATH",
        "LEGACY_META_PATH", "LEGACY_TOKEN_PATH", "STATUS_PATH",
    ):
        monkeypatch.setattr(node_utils, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(node_config, "ACTIVE_PATH", tmp_path / "node.yaml")
    monkeypatch.setattr(node_config, "BASE_DIR", tmp_path / "relay")
    monkeypatch.setenv("IOWAP_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.delenv("RELAY_BASE_URL", raising=False)
    return tmp_path


def _entry(dash_env) -> dict:
    text = dashboard.providers_path().read_text()
    return yaml.safe_load(text)["providers"][0]


# ── create flow ─────────────────────────────────────────────────────────────


def test_create_scripts_command_writes_workspace_bridge(dash_env):
    for command in (
        "python scripts\\systeminfo.1.1.py",    # Ronny's Windows form
        "python scripts/systeminfo.1.1.py",     # POSIX form
        json_command(["cmd", "/c", "scripts\\tool.bat"]),       # upload argv (.bat)
        json_command(["powershell", "-File", "scripts\\tool.ps1"]),
    ):
        path = dashboard.providers_path()
        if path.exists():
            path.unlink()
        ok, msg = dashboard.create_provider({
            "name": "a.cap", "type": "process", "command": command,
        })
        assert ok, msg
        entry = _entry(dash_env)
        assert entry["workspace"] == "bridge"
        assert any("scripts" in el for el in entry["command"])


def json_command(argv: list) -> str:
    """The form's bracket-JSON command shape (prefill serialization)."""
    return json.dumps(argv)


def test_create_from_upload_argv_sets_bridge(dash_env):
    """The full upload flow: script_command_argv output → create → bridge."""
    argv = dashboard.script_command_argv("tool.py")
    assert argv == ["python", "scripts\\tool.py"]
    ok, msg = dashboard.create_provider({
        "name": "script.tool", "type": "process", "command": json_command(argv),
    })
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "bridge"


def test_create_without_scripts_reference_stays_workspaceless(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process",
        "command": "systeminfo --verbose",  # no scripts/ reference
    })
    assert ok, msg
    assert "workspace" not in _entry(dash_env)


@pytest.mark.parametrize(
    "payload",
    [
        {"workspace": "../escape"},
        {"workspace": "/abs"},
        {"workspace": "C:/evil"},
        {"workspace": "a/../b"},
        {"workspace": "has space"},
    ],
)
def test_create_unsafe_workspace_rejected_writes_nothing(dash_env, payload):
    fields = {"name": "bad.cap", "type": "process",
              "command": "python scripts\\x.py", **payload}
    ok, msg = dashboard.create_provider(fields)
    assert not ok, f"expected rejection for {payload}"
    assert "workspace" in msg
    assert not dashboard.providers_path().exists(), "failed validation writes nothing"


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_create_blank_workspace_means_auto_bridge(dash_env, raw):
    fields = {"name": "a.cap", "type": "process",
              "command": "python scripts\\x.py"}
    if raw is not None:
        fields["workspace"] = raw
    ok, msg = dashboard.create_provider(fields)
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "bridge"


def test_create_explicit_workspace_is_honored_over_auto_bridge(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process",
        "command": "python scripts\\x.py",
        "workspace": "custom",
    })
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "custom"


def test_create_explicit_workspace_is_honored_for_non_scripts_too(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process",
        "command": "systeminfo", "workspace": "reporting",
    })
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "reporting"


# ── edit path ───────────────────────────────────────────────────────────────


def test_edit_heals_unscoped_scripts_entry_to_bridge(dash_env):
    """Ronny's existing systeminfo entry: next edit writes workspace: bridge."""
    ok, msg = dashboard.create_provider({
        "name": "host.systeminfo", "type": "process",
        "command": "python scripts\\systeminfo.1.1.py",
    })
    assert ok, msg
    # simulate the pre-fix entry lacking the field (hand-edited file)
    path = dashboard.providers_path()
    raw = yaml.safe_load(path.read_text())
    del raw["providers"][0]["workspace"]
    path.write_text(yaml.safe_dump(raw))
    assert "workspace" not in _entry(dash_env)

    # the edit form posts the bracket-JSON prefill of the stored command
    stored = yaml.safe_load(path.read_text())["providers"][0]
    ok, msg = dashboard.update_provider(
        "host.systeminfo",
        {"name": "host.systeminfo", "type": "process",
         "command": json_command(stored["command"])},
    )
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "bridge"


def test_edit_preserves_explicit_workspace_via_prefill(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process",
        "command": "python scripts\\x.py", "workspace": "custom",
    })
    assert ok, msg
    stored = yaml.safe_load(dashboard.providers_path().read_text())["providers"][0]
    ok, msg = dashboard.update_provider(
        "a.cap",
        {"name": "a.cap", "type": "process",
         "command": json_command(stored["command"]), "workspace": "custom"},
    )
    assert ok, msg
    assert _entry(dash_env)["workspace"] == "custom"


def test_edit_bad_workspace_writes_nothing(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process", "command": "run x",
    })
    assert ok, msg
    before = dashboard.providers_path().read_text()
    ok, msg = dashboard.update_provider(
        "a.cap",
        {"name": "a.cap", "type": "process", "command": "run x",
         "workspace": "../escape"},
    )
    assert not ok
    assert "workspace" in msg
    assert dashboard.providers_path().read_text() == before


def test_edit_version_bumps_still_apply(dash_env):
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process", "command": "run x",
    })
    assert ok, msg
    ok, msg = dashboard.update_provider(
        "a.cap", {"name": "a.cap", "type": "process",
                  "command": "python scripts\\x.py"},
    )
    assert ok, msg
    entry = _entry(dash_env)
    assert entry["version"] == "1.0.1"  # the edit bumped as usual
    assert entry["workspace"] == "bridge"


# ── helpers ─────────────────────────────────────────────────────────────────


def test_references_scripts_dir_shapes():
    assert dashboard._references_scripts_dir(["python", "scripts\\x.py"])
    assert dashboard._references_scripts_dir(["python", "scripts/x.py"])
    assert dashboard._references_scripts_dir(["sub", "scripts/run.py"])
    assert dashboard._references_scripts_dir(["echo", "hello"]) is False
    assert dashboard._references_scripts_dir(["myscripts/run.py"]) is False  # anchor: my…/ is not the scripts dir
    assert dashboard._references_scripts_dir(["scripts/run.py"])


def test_safe_rel_workspace_shapes():
    assert dashboard._safe_rel_workspace("bridge")
    assert dashboard._safe_rel_workspace("a/b")
    assert dashboard._safe_rel_workspace("my-cap.1")
    assert not dashboard._safe_rel_workspace("")
    assert not dashboard._safe_rel_workspace("../escape")
    assert not dashboard._safe_rel_workspace("/abs")
    assert not dashboard._safe_rel_workspace("C:\\evil")
    assert not dashboard._safe_rel_workspace("C:/evil")
    assert not dashboard._safe_rel_workspace("a/../b")
    assert not dashboard._safe_rel_workspace("has space")


# ── dashboard form carries the workspace field ──────────────────────────────


def test_capability_form_has_workspace_input_with_prefill():
    from nodes.common import onboarding

    # create form: empty workspace input present
    html = onboarding._capability_form(None)
    assert "name='workspace'" in html
    # edit prefill: the stored value round-trips (name readonly + prefill)
    entry = {"name": "a.cap", "type": "process",
             "command": ["python", "scripts\\x.py"], "workspace": "bridge"}
    html = onboarding._capability_form(entry)
    assert 'value=\'bridge\'' in html
    assert "name='workspace'" in html
    # the upload note names the auto-bridge semantics (dead wording gone)
    assert "bridge" in html


def test_spec_shaped_entry_carrying_workspace_is_valid(dash_env):
    """The providers.yaml → spec 1:1 contract: workspace rides through."""
    ok, msg = dashboard.create_provider({
        "name": "a.cap", "type": "process",
        "command": "python scripts\\x.py",
    })
    assert ok, msg
    entry = _entry(dash_env)
    assert entry["workspace"] == "bridge"
    # the exact pass-through discipline of bridge_spec_for: dict(entry)
    spec = dict(entry)
    assert spec["workspace"] == "bridge"
    json.dumps(spec)  # the exec body is JSON — this must serialize
