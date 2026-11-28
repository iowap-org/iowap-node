"""T-057: agent-token dropdown + target configs — MCP section ent-token-fied.

Contracts proven:

* MCP section (``_mcp_section``): renders  NO  bearer text and  NO  client
  config snippets anymore (Hermes/Claude/Codex/curl lines with the primary
  bearer are gone — also no masked form). Status + enable/disable + the
  primary rotation ("Generate new Bearer") stay; the hint card points
  clients at the Agent-Tokens section (operator wording, T-057).
* Rotate via HTTP post: the NEW primary bearer is NOT echoed in the render
  (the banner only) — operators configure clients with agent tokens.
* Agent create form: dropdown ``claude | codex | hermes | pi | opencode |
  custom`` with default claude, OPTIONAL name (empty name → the target
  value names the agent) and a fresh one-shot nonce per render.
* Create flow (show-once): the render carries the raw token plus the
  target-specific config instructions built from the SPEC §9 shapes —
  claude mcpServers-JSON, codex config.toml block, hermes mcp-add + reload
  hint, opencode mcp.servers JSON (remote/oauth-false), pi and custom as
  endpoint+header+probe text. All parametrisiert with 7781/mcp + the NEW
  agent token (T-035 hash-only rules untouched).
* Form reset / refresh guard (T-045 draft pattern): after a create the
  form is empty again (dropdown on claude); an F5 re-POST of the SAME
  (spent) nonce answers 200 with a banner and duplicates nothing — the
  show-once token is not re-issued.
* Regressions: T-050 store-error flash path, T-035 show-once/hash-only
  semantics, the 2.3.73 capability interpreter dropdown and the
  full-render primary-bearer ban.
"""

from __future__ import annotations

import html as html_mod
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodes.common import agent_tokens, node_config, onboarding  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures (T-035/T-050 pattern)
# ---------------------------------------------------------------------------


@pytest.fixture()
def dash_env(tmp_path, monkeypatch):
    """Store + node files isolated exactly like the T-035 dash tests."""
    monkeypatch.setattr(node_config, "BASE_DIR", tmp_path / "relay")
    monkeypatch.delenv(agent_tokens.AGENT_DIR_ENV, raising=False)
    monkeypatch.setattr(agent_tokens, "VOLUME_AGENT_DIR", tmp_path / "definitely-absent")
    monkeypatch.setattr(agent_tokens, "_AGENTS_DIR_CACHE", None)
    for name in (
        "META_PATH", "TOKEN_PATH", "CONFIG_PATH",
        "LEGACY_META_PATH", "LEGACY_TOKEN_PATH", "STATUS_PATH",
    ):
        monkeypatch.setattr(onboarding.node_utils, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.delenv("RELAY_BASE_URL", raising=False)
    monkeypatch.delenv("IOWAP_MCP_BEARER", raising=False)
    monkeypatch.setattr(node_config, "ACTIVE_PATH", tmp_path / "node.yaml")
    yield tmp_path
    # the nonce guard is process-global — NEVER leak between tests
    onboarding._LAST_CREATE_NONCE = None


def _configure(dash_env):
    """Make the node look configured (meta + token + relay config)."""
    onboarding.node_utils.META_PATH.write_text(json.dumps(
        {"node_id": "N1", "node_name": "win-node", "base_url": "http://r:8788"}))
    onboarding.node_utils.TOKEN_PATH.write_text(json.dumps({"token": "tok-1"}))
    onboarding.node_utils.CONFIG_PATH.write_text(json.dumps({"base_url": "http://r:8788"}))


class _FakeSup:

    def __init__(self, running=False):
        self.running = running

    def is_running(self):
        return self.running


def _stub_render_side(monkeypatch):
    monkeypatch.setattr(onboarding.dashboard, "build_supervisor",
                        lambda: _FakeSup(running=False))
    monkeypatch.setattr(onboarding.dashboard, "fetch_forward_panel",
                        lambda *a, **k: {"ok": True, "forbidden": False, "error": None,
                                         "node_id": "N1", "slots": [], "mappings": {}})


def _get(server, path="/"):
    with urllib.request.urlopen(
        f"http://127.0.0.1:{server.server_address[1]}{path}", timeout=10
    ) as resp:
        return resp.status, resp.read().decode()


def _post(server, data, path):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}{path}", data=body, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _start(dash_env, monkeypatch):
    _configure(dash_env)
    _stub_render_side(monkeypatch)
    return onboarding.start_dashboard(port=0)


def _agents_part(page: str) -> str:
    return page.split("<h2>Agent-Tokens</h2>")[1]


def _first_token(page: str) -> str:
    raw = [w for w in re.split(r"[\s<>\"']", page) if w.startswith("iw_agt_")]
    return raw[0] if raw else ""


def _snippet_of(page: str, target: str) -> str:
    """The rendered show-once snippet for ``target`` (html-unescaped)."""
    part = html_mod.unescape(_agents_part(page))
    # everything from the "Configure <label>" note up to the closing </pre>
    match = re.search(
        r"target <code>" + target + r"</code>.*?<pre[^>]*>(.*?)</pre>", part, re.DOTALL
    )
    assert match is not None, f"no show-once snippet for target {target!r}"
    return match.group(1).strip()


# ---------------------------------------------------------------------------
# MCP section — ent-token-fied
# ---------------------------------------------------------------------------


def test_target_catalog_shape() -> None:
    assert onboarding.AGENT_TARGETS == (
        "claude", "codex", "hermes", "pi", "opencode", "custom",
    )
    assert onboarding._DEFAULT_AGENT_TARGET == "claude"
    assert set(onboarding.AGENT_TARGET_LABELS) == set(onboarding.AGENT_TARGETS)
    # the old primary-bearer snippet builder is gone
    assert not hasattr(onboarding, "mcp_snippets")


def test_mcp_section_has_no_bearer_and_no_snippets(dash_env) -> None:
    """The section renders the bearer NOWHERE — also not masked, no
    Hermes/Claude/Codex/curl snippet text survives."""
    _configure(dash_env)
    section = onboarding._mcp_section()

    assert "iw_mcp_" not in section
    assert "Bearer <" not in section
    assert "Bearer ***" not in section
    assert "hermes mcp add" not in section
    assert "mcpServers" not in section
    assert "[mcp_servers.iowap]" not in section
    assert "curl -i -X POST" not in section
    assert "<pre>" not in section and "<dt>" not in section


def test_mcp_section_hint_card_wording(dash_env) -> None:
    _configure(dash_env)
    section = onboarding._mcp_section()

    assert "Clients konfigurieren sich über Agent-Tokens" in section
    assert "der primary Bearer ist Operator-Zugang und" in section
    assert "gehört nicht ins Config-Tracking" in section
    assert "Agent-Tokens" in section


def test_mcp_section_keeps_status_enable_disable_rotate(dash_env) -> None:
    _configure(dash_env)
    section = onboarding._mcp_section()

    assert "action='/mcp/enable'" in section
    assert "action='/mcp/disable'" in section
    assert "action='/mcp/bearer/rotate'" in section
    assert "Generate new Bearer" in section
    assert "Enable" in section and "Disable" in section
    assert "running (pid" in section or "stopped" in section


def test_mcp_section_render_carries_no_env_bearer(dash_env, monkeypatch) -> None:
    _configure(dash_env)
    monkeypatch.setenv("IOWAP_MCP_BEARER", "iw_mcp_operator_env_secret")
    full = onboarding._render_dashboard().decode()
    assert "iw_mcp_operator_env_secret" not in full
    # and the mcp-bearer-on-file variant never surfaces either
    bearer_path = onboarding.dashboard.mcp_bearer_path()
    bearer_path.parent.mkdir(parents=True, exist_ok=True)
    bearer_path.write_text("iw_mcp_fromfile_secret")
    section = onboarding._mcp_section()
    assert "iw_mcp_fromfile_secret" not in section


def test_rotate_post_never_renders_the_bearer(dash_env, monkeypatch) -> None:
    """Rotate stays operator-functional, but the response render carries
    NO token text (banner only, the old snippet re-render is gone)."""
    monkeypatch.setenv("IOWAP_MCP_BEARER", "iw_mcp_oldtoken")
    monkeypatch.setattr(
        onboarding.dashboard,
        "rotate_bearer",
        lambda sup: ("iw_mcp_new_rotated_token", True),
    )
    monkeypatch.setattr(onboarding.dashboard, "build_supervisor",
                        lambda: _FakeSup(running=True))
    monkeypatch.setattr(onboarding.dashboard, "fetch_forward_panel",
                        lambda *a, **k: {"ok": True, "forbidden": False, "error": None,
                                         "node_id": "N1", "slots": [], "mappings": {}})
    _configure(dash_env)
    srv = onboarding.start_dashboard(port=0)
    try:
        status, page = _post(srv, {}, "/mcp/bearer/rotate")
        assert status == 200
        assert "New bearer generated" in page
        assert "IWAP-MCP restart" in page or "restarted" in page
        assert "iw_mcp_new_rotated_token" not in page
        assert "iw_mcp_oldtoken" not in page
        assert "mcpServers" not in page
    finally:
        onboarding.shutdown(srv)


# ---------------------------------------------------------------------------
# Agent create form — dropdown + optional name + nonce
# ---------------------------------------------------------------------------


def test_create_form_dropdown_with_claude_default(dash_env, monkeypatch) -> None:
    srv = _start(dash_env, monkeypatch)
    try:
        _, page = _get(srv)
        part = _agents_part(page)
        for target in onboarding.AGENT_TARGETS:
            assert f"<option value='{target}'" in part
        assert "<option value='claude' selected>" in part
        assert "<option value='codex' selected>" not in part
        # the name input is OPTIONAL (no required attribute anymore)
        input_tag = re.search(r"<input type='text' name='name'[^>]*>", part).group(0)
        assert "optional" in input_tag
        assert "required" not in input_tag
    finally:
        onboarding.shutdown(srv)


def test_create_form_carries_a_fresh_nonce_per_render(dash_env, monkeypatch) -> None:
    srv = _start(dash_env, monkeypatch)
    try:
        _, page = _get(srv)
        nonce1 = re.search(r"name='form_nonce' value='([^']+)'", _agents_part(page)).group(1)
        assert nonce1
        _, page2 = _get(srv)
        nonce2 = re.search(r"name='form_nonce' value='([^']+)'", _agents_part(page2)).group(1)
        # every render carries a DISTINCT nonce (one-shot per form)
        assert nonce2 != nonce1
    finally:
        onboarding.shutdown(srv)


# ---------------------------------------------------------------------------
# Create flow — name default + name wins + per-target show-once
# ---------------------------------------------------------------------------


def _create(dash_env, monkeypatch, target, name=""):
    srv = _start(dash_env, monkeypatch)
    try:
        status, page = _post(srv, {"target": target, "name": name}, "/agents/create")
        raw = _first_token(page)
        assert raw.startswith("iw_agt_")
        entry = agent_tokens.load_agents()[-1]
        return srv, page, raw, entry
    except Exception:
        onboarding.shutdown(srv)
        raise


def test_create_dropdown_default_becomes_agent_name(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "claude", name="")
    try:
        assert entry["name"] == "claude"
        assert "Agent token 'claude' created" in html_mod.unescape(page)
    finally:
        onboarding.shutdown(srv)


def test_create_name_input_wins(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(
        dash_env, monkeypatch, "codex", name="my-laptop-codex"
    )
    try:
        assert entry["name"] == "my-laptop-codex"
        assert "Agent token 'my-laptop-codex' created" in html_mod.unescape(page)
    finally:
        onboarding.shutdown(srv)


def test_create_rejects_unknown_target(dash_env, monkeypatch) -> None:
    srv = _start(dash_env, monkeypatch)
    try:
        status, page = _post(
            srv, {"target": "windsurf", "name": "x"}, "/agents/create"
        )
        assert status == 400
        assert "agent target unknown" in page
        assert "claude, codex, hermes, pi, opencode, custom" in page
        assert agent_tokens.load_agents() == []
    finally:
        onboarding.shutdown(srv)


# --- show-once templates per target (real HTTP flow, raw token inside) ---


def test_show_once_claude_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "claude")
    try:
        part = _agents_part(page)
        assert "Claude Desktop / Claude Code" in part
        # the render is the builder output 1:1 (token + 7781 endpoint)
        expected = onboarding.agent_snippets(raw, "claude", mcp_port=7781)
        assert html_mod.unescape(expected) == expected  # sanity: no escapes in builder
        assert html_mod.unescape(part).count(expected) == 1
        snippet = json.loads(expected)
        server = snippet["mcpServers"]["iowap"]
        assert server["type"] == "http"
        assert server["url"] == "http://127.0.0.1:7781/mcp"
        assert server["headers"]["Authorization"] == f"Bearer {raw}"
    finally:
        onboarding.shutdown(srv)


def test_show_once_hermes_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "hermes")
    try:
        text = _snippet_of(page, "hermes")
        assert text.startswith(
            'hermes mcp add iowap --url http://127.0.0.1:7781/mcp '
            f'--header "Authorization: Bearer {raw}"'
        )
        assert "/reload-mcp" in text
    finally:
        onboarding.shutdown(srv)


def test_show_once_codex_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "codex")
    try:
        text = _snippet_of(page, "codex")
        assert text.startswith("[mcp_servers.iowap]")
        assert 'url = "http://127.0.0.1:7781/mcp"' in text
        assert f'http_headers = {{ "Authorization" = "Bearer {raw}" }}' in text
    finally:
        onboarding.shutdown(srv)


def test_show_once_opencode_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "opencode")
    try:
        text = _snippet_of(page, "opencode")
        block = json.loads(text)
        server = block["mcp"]["servers"]["iowap"]
        assert server == {
            "type": "remote",
            "url": "http://127.0.0.1:7781/mcp",
            "oauth": False,
            "headers": {"Authorization": f"Bearer {raw}"},
        }
        assert block["$schema"] == "https://opencode.ai/config.json"
    finally:
        onboarding.shutdown(srv)


def test_show_once_pi_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "pi")
    try:
        text = _snippet_of(page, "pi")
        assert "endpoint: http://127.0.0.1:7781/mcp" in text
        assert f"header:   Authorization: Bearer {raw}" in text
        # pi gets the generic probe (T-016f two-step handshake) with the token
        assert "curl -i -X POST" in text
        assert f"Authorization: Bearer {raw}" in text
        assert "Mcp-Session-Id: <ID aus Schritt 1>" in text
    finally:
        onboarding.shutdown(srv)


def test_show_once_custom_template(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "custom")
    try:
        text = _snippet_of(page, "custom")
        assert text.startswith("endpoint: http://127.0.0.1:7781/mcp")
        assert f"header:   Authorization: Bearer {raw}" in text
        assert "curl -i -X POST" in text
        assert '"method":"initialize"' in text
        assert "Mcp-Session-Id: <ID aus Schritt 1>" in text
    finally:
        onboarding.shutdown(srv)


def test_show_once_honors_mcp_port_env(dash_env, monkeypatch) -> None:
    monkeypatch.setenv("IOWAP_MCP_PORT", "7999")
    srv, page, raw, entry = _create(dash_env, monkeypatch, "hermes")
    try:
        assert "http://127.0.0.1:7999/mcp" in _agents_part(page)
    finally:
        onboarding.shutdown(srv)


# ---------------------------------------------------------------------------
# Form reset / refresh guard + store hash-only
# ---------------------------------------------------------------------------


def test_form_resets_after_create(dash_env, monkeypatch) -> None:
    """T-045 draft pattern: the create response renders a FRESH form —
    dropdown back on the claude default, name input empty (no draft)."""
    srv, page, raw, entry = _create(
        dash_env, monkeypatch, "codex", name="laptop"
    )
    try:
        part = _agents_part(page)
        assert "<option value='claude' selected>" in part
        assert "<option value='codex' selected>" not in part
        input_tag = re.search(r"<input type='text' name='name'[^>]*>", part).group(0)
        assert "value=" not in input_tag  # no draft persistence
    finally:
        onboarding.shutdown(srv)


def test_refresh_guard_no_duplicate_and_no_token_reissue(dash_env, monkeypatch) -> None:
    """F5 on the create response re-POSTs the SAME spent nonce — the
    handler answers 200 with a banner, duplicates NOTHING and the
    show-once token is not re-issued."""
    srv = _start(dash_env, monkeypatch)
    try:
        nonce = onboarding.form_nonce()
        status, page = _post(
            srv,
            {"target": "hermes", "name": "refresh-guard", "form_nonce": nonce},
            "/agents/create",
        )
        assert status == 200
        raw_first = _first_token(page)
        assert len(agent_tokens.load_agents()) == 1

        # browser F5: identical body again
        status, page = _post(
            srv,
            {"target": "hermes", "name": "refresh-guard", "form_nonce": nonce},
            "/agents/create",
        )
        assert status == 200
        assert "already submitted" in page
        assert "no second token created" in page
        assert len(agent_tokens.load_agents()) == 1  # no duplicate
        assert "iw_agt_" not in page  # show-once not re-issued
        assert raw_first not in page
        assert agent_tokens.verify(raw_first) is not None  # token stays usable

        # a FRESH one-shot nonce still creates deliberately
        status, page = _post(
            srv,
            {"target": "claude", "name": "", "form_nonce": onboarding.form_nonce()},
            "/agents/create",
        )
        assert status == 200
        assert len(agent_tokens.load_agents()) == 2
    finally:
        onboarding.shutdown(srv)


def test_token_gone_after_re_render(dash_env, monkeypatch) -> None:
    srv, page, raw, entry = _create(dash_env, monkeypatch, "pi", name="t-agent")
    try:
        assert agent_tokens.verify(raw) is not None
        _status, page2 = _get(srv)
        part = _agents_part(page2)
        assert raw not in part
        assert "iw_agt_" not in part  # hash-only: no token text after re-render
        assert "t-agent" in part  # the list still shows the agent
        assert raw not in agent_tokens.agents_path().read_text()
    finally:
        onboarding.shutdown(srv)


def test_t050_store_error_flash_path_unchanged(dash_env, monkeypatch) -> None:
    """The T-050 /agents/create OSError path (cause flash on a 200, no
    crash dump) survives the dropdown rework untouched."""

    def _boom(_name):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(agent_tokens, "create", _boom)
    srv = _start(dash_env, monkeypatch)
    try:
        status, page = _post(
            srv, {"target": "opencode", "name": "x"}, "/agents/create"
        )
        assert status == 200
        assert "agent token store not writable" in page
        assert "Traceback" not in page
    finally:
        onboarding.shutdown(srv)


# ---------------------------------------------------------------------------
# Regressions — T-050 / T-035 / 2.3.73 capability dropdown
# ---------------------------------------------------------------------------


def test_capability_interpreter_dropdown_unchanged(dash_env, monkeypatch) -> None:
    """2.3.73 regression: the capability form keeps its interpreter
    dropdown (T-055/T-056) while the agents form gained the target
    dropdown — the two concerns stay separated."""
    srv = _start(dash_env, monkeypatch)
    try:
        _, page = _get(srv)
        caps_part = (
            page.split("<h2>Capabilities</h2>")[1].split("<h2>Forward-Slots</h2>")[0]
        )
        assert "interpreter" in caps_part
        assert "powershell" in caps_part
        assert "name='command'" in caps_part
        # and the agents create form stays in its own section
        part = _agents_part(page)
        assert "action='/agents/create'" in part
    finally:
        onboarding.shutdown(srv)


def test_caps_toggle_and_revoke_survive(dash_env, monkeypatch) -> None:
    srv = _start(dash_env, monkeypatch)
    try:
        agent_id, raw = agent_tokens.create("legacy-flow")
        status, page = _post(
            srv, {"agent_id": agent_id, "enable": "1"}, "/agents/caps-toggle"
        )
        assert status == 200 and "granted" in page
        status, page = _post(srv, {"agent_id": agent_id}, "/agents/revoke")
        assert status == 200 and "revoked" in page
        assert agent_tokens.verify(raw) is None
    finally:
        onboarding.shutdown(srv)


def test_full_render_primary_bearer_nowhere(dash_env, monkeypatch) -> None:
    _configure(dash_env)
    _stub_render_side(monkeypatch)
    monkeypatch.setenv("IOWAP_MCP_BEARER", "iw_mcp_primary_secret_token")
    full = onboarding._render_dashboard().decode()
    assert "iw_mcp_primary_secret_token" not in full
    assert "Bearer ***" not in full
    mcp_part = (
        full.split("<h2>MCP endpoint</h2>")[1].split("<h2>Agent-Tokens</h2>")[0]
    )
    assert "mcpServers" not in mcp_part
    assert "hermes mcp add" not in mcp_part
    # the route registrations stay as they were
    assert "/mcp/bearer/rotate" in onboarding._DASHBOARD_POST_ROUTES
    assert "/agents/create" in onboarding._DASHBOARD_POST_ROUTES
