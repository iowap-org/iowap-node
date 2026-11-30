"""T-058: dashboard ownership split — the wheel ships no UI.

Contract (DEC iowap-universal-node T-058):

* ``nodes.common.onboarding`` and ``nodes.common.dashboard`` are NOT part
  of the ``iowap-node`` wheel: the capability-store write side lives on as
  ``nodes.common.capability_store`` (shared infra of dashboard, MCP and
  CLI mutation paths), the UI server itself is universal-node flavour
  property and travels with the ``iowap-universal-node`` image.
* The daemons resolve the UI through the ``iowap.node_ui`` entry-point
  group — without a plugin the wait stays headless (T-011 blank-start
  idle loop, no server, no port).
* No framework module may import ``nodes.common.onboarding`` anymore.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from nodes.common import node_utils

REPO_NODES_DIR = Path(__file__).resolve().parent.parent / "nodes"


def _spec(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


# ---------------------------------------------------------------------------
# Wheel content: no UI modules, store renamed
# ---------------------------------------------------------------------------


def test_wheel_carries_no_onboarding_module():
    assert not _spec("nodes.common.onboarding")


def test_wheel_carries_no_dashboard_module():
    assert not _spec("nodes.common.dashboard")


def test_store_lives_on_as_capability_store():
    assert _spec("nodes.common.capability_store")
    from nodes.common import capability_store

    for name in (
        "load_providers",
        "find_provider",
        "create_provider",
        "update_provider",
        "delete_provider",
        "set_capability_published",
        "set_auto_publish",
        "is_published",
        "reload_daemons",
        "save_script",
        "collapse_versioned_scripts",
        "generate_bearer",
        "rotate_bearer",
        "current_bearer",
        "McpSupervisor",
        "build_supervisor",
    ):
        assert hasattr(capability_store, name), f"capability_store missing {name}"


def test_no_framework_module_imports_onboarding():
    """Source-scan contract: the framework tree carries zero onboarding imports."""
    probe = subprocess.run(
        [
            "grep", "-rn", "-E",
            r"nodes\.common\.onboarding|\bimport onboarding\b|^\s*onboarding,$",
            str(REPO_NODES_DIR),
        ],
        capture_output=True,
        text=True,
    )
    hits = [line for line in probe.stdout.splitlines() if line.strip()]
    assert hits == [], f"framework still imports onboarding: {hits[:5]}"


# ---------------------------------------------------------------------------
# The iowap.node_ui entry-point hook (maybe_start_node_ui / maybe_stop_node_ui)
# ---------------------------------------------------------------------------


class _FakeUI:
    """Entry-point stand-in with the onboarding server contract."""

    def __init__(self) -> None:
        self.started = 0
        self.server = object()
        self.stopped: list[object] = []

    def start_dashboard(self, *, host: str = "0.0.0.0", port=None):
        self.started += 1
        return self.server

    def shutdown(self, server):  # noqa: ANN001 — plugin contract, loose types
        self.stopped.append(server)
        self.started -= 1


def _setup_eps(monkeypatch: pytest.MonkeyPatch, plugins: list[_FakeUI]) -> None:
    eps = []
    for ui in plugins:
        ep = mock.Mock()
        ep.load.return_value = ui
        eps.append(ep)
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: eps if kwargs.get("group") == "iowap.node_ui" else [],
    )


def test_hook_without_plugin_serves_nothing(monkeypatch):
    _setup_eps(monkeypatch, [])
    server = node_utils.maybe_start_node_ui()
    assert server is None


def test_hook_starts_plugin_ui_and_stops_it(monkeypatch):
    ui = _FakeUI()
    _setup_eps(monkeypatch, [ui])
    server = node_utils.maybe_start_node_ui()
    assert server is ui.server
    assert ui.started == 1
    node_utils.maybe_stop_node_ui(server)
    assert ui.stopped == [ui.server]


def test_hook_best_effort_plugin_error_serves_nothing(monkeypatch):
    ep = mock.Mock()
    ep.load.side_effect = RuntimeError("plugin broken")
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: [ep] if kwargs.get("group") == "iowap.node_ui" else [],
    )
    # a broken plugin must never break the idle loop — None, no raise
    assert node_utils.maybe_start_node_ui() is None


def test_hook_best_effort_stop_survives_plugins_without_shutdown(monkeypatch):
    ep = mock.Mock()
    ep.load.return_value = object()  # no shutdown attr
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **kwargs: [ep] if kwargs.get("group") == "iowap.node_ui" else [],
    )
    # must not raise — best-effort teardown
    node_utils.maybe_stop_node_ui(object())


# ---------------------------------------------------------------------------
# wait_for_relay_config rides the hook (headless without a plugin)
# ---------------------------------------------------------------------------


def test_wait_ready_path_starts_ui_via_hook(monkeypatch, tmp_path):
    ui = _FakeUI()
    _setup_eps(monkeypatch, [ui])
    fake_conf = {"server": {"base_url": "http://127.0.0.1:8788"}}
    monkeypatch.setattr(node_utils, "relay_config_ready", lambda: fake_conf)
    result = node_utils.wait_for_relay_config(serve_dashboard=True)
    assert result == fake_conf
    assert ui.started == 1


def test_wait_returns_config_even_headless(monkeypatch, tmp_path):
    """Without a plugin, serve_dashboard=True degrades to the plain wait (T-011)."""
    _setup_eps(monkeypatch, [])
    fake_conf = {"server": {"base_url": "http://127.0.0.1:8788"}}
    monkeypatch.setattr(node_utils, "relay_config_ready", lambda: fake_conf)
    assert node_utils.wait_for_relay_config(serve_dashboard=True) == fake_conf
