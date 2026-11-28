"""T-055 + T-056: command-shape validation + interpreter dropdown (one run).

Board 2026-11-28 (Ronny): the dockerlog showed an exec ``command`` arriving
as a STRINGIFIED string (the repr of a list — ``starting "['python'":
exec: executable not found in %PATH%``) whose 3 honest retries hit the same
dead end, and a feature wish: the script upload sets the interpreter
halbautomatisch per dropdown.

Contract:

* **A1 (T-055, node/save)** — the ``command`` field must produce a
  non-empty list-of-strings. A stringified-list rest-form (a bracket that
  is not valid JSON, a double-stringified JSON string, a bare
  quote-comma-quote element list) is rejected LOUDLY with a hint naming
  the escape hatches (individual fields / script upload). The valid
  bracket-JSON form stays the accepted prefill round-trip (T-054b/5a);
  nothing about a legitimate upload argv or a user-edited command changes.
* **B (T-056, form)** — the capability form carries an interpreter
  dropdown driven by the script extension (ps1 → powershell, bat/cmd →
  cmd /c, py → python, js/mjs → node; badges „inklusive im Windows-Image"
  vs. „installierbar (hint)"; .sh muted/dezent on the Windows flavor;
  .vbs/cscript not offered; unknown → manual) plus the T-054
  ``interpreter`` escape-hatch field. The dropdown is UX only — NO exec
  gate; the POSTed command text wins (round-trip-safe).

The daemon-side envelope lives in the bridge (0.3.11, Go suite).
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodes.common import dashboard, node_config, node_utils
from nodes.common import onboarding


# ---------------------------------------------------------------------------
# fixtures (t054b/t030-family isolation)
# ---------------------------------------------------------------------------


@pytest.fixture()
def dash_env(tmp_path, monkeypatch):
    for name in (
        "META_PATH", "TOKEN_PATH", "CONFIG_PATH",
        "LEGACY_META_PATH", "LEGACY_TOKEN_PATH", "STATUS_PATH",
    ):
        monkeypatch.setattr(node_utils, name, tmp_path / f"{name.lower()}.json")
    monkeypatch.setattr(node_config, "ACTIVE_PATH", tmp_path / "node.yaml")
    monkeypatch.setattr(node_config, "BASE_DIR", tmp_path / "relay")
    monkeypatch.setenv("IOWAP_WORKSPACE_DIR", str(tmp_path / "workspace"))
    return tmp_path


def _configure(env) -> None:
    node_utils.META_PATH.write_text(json.dumps(
        {"node_id": "N1", "node_name": "win-node", "base_url": "http://r:8788"}))
    node_utils.TOKEN_PATH.write_text(json.dumps({"token": "tok-1"}))
    node_utils.CONFIG_PATH.write_text(json.dumps({"base_url": "http://r:8788"}))


def _create(fields: dict) -> tuple[bool, str | list, list[dict] | None]:
    """create_provider + the resulting providers.yaml (or None untouched)."""
    ok, msg = dashboard.create_provider(dict(fields))
    return ok, msg, dashboard.load_providers() if ok else None


# ---------------------------------------------------------------------------
# A1 (T-055): the stringified-list rest-forms are rejected loudly
# ---------------------------------------------------------------------------


def test_create_rejects_stringified_repr_list_loud(dash_env):
    """The dockerlog shape: a Python repr of a list pasted into command."""
    ok, msg, entries = _create({
        "name": "script.systeminfo", "type": "process",
        "command": r"['python', 'scripts\systeminfo.py']",
    })
    assert not ok, entries
    # loud: the hint names the stringified shape AND both escape hatches
    assert "stringified list" in msg
    assert "script upload" in msg and "interpreter" in msg.lower()
    # nothing written
    assert not dashboard.providers_path().exists()


def test_create_rejects_double_stringified_json_string(dash_env):
    """A JSON LIST double-stringified (json.dumps(json.dumps(argv)))."""
    argv = ["python", "scripts\\tool.py"]
    double = json.dumps(json.dumps(argv))
    ok, msg, _ = _create({
        "name": "script.tool", "type": "process", "command": double,
    })
    assert not ok
    assert "stringified list" in msg


def test_create_rejects_bare_quoted_element_list(dash_env):
    """The bracketless quoted-element repr (transport stripped brackets)."""
    for shape in ('"a", "b"', "'a', 'b'"):
        ok, msg, _ = _create({
            "name": "script.tool", "type": "process", "command": shape,
        })
        assert not ok, shape
        assert "stringified list" in msg, shape


def test_create_rejects_unparsable_bracket_restform(dash_env):
    """A bracket that is neither valid JSON nor a program line."""
    ok, msg, _ = _create({
        "name": "script.tool", "type": "process", "command": "[python, tool.py]",
    })
    assert not ok
    assert "stringified list" in msg


def test_valid_bracket_json_argv_roundtrip_unchanged(dash_env):
    """The VALID bracket-JSON form stays accepted (T-054b/5a prefill)."""
    argv = ["cmd", "/c", "scripts\\tool.bat"]
    ok, msg, entries = _create({
        "name": "script.tool", "type": "process",
        "command": json.dumps(argv),
    })
    assert ok, msg
    assert entries[0]["command"] == argv


def test_update_rejects_stringified_command_writes_nothing(dash_env):
    """An edit carrying the mangled shape leaves the file byte-identical."""
    argv = ["python", "scripts\\tool.py"]
    ok, msg, entries = _create({
        "name": "script.tool", "type": "process", "command": json.dumps(argv),
    })
    assert ok, msg
    path = dashboard.providers_path()
    before = path.read_bytes()
    ok, err = dashboard.update_provider(
        "script.tool",
        {"name": "script.tool", "type": "process",
         "command": r"['python', 'scripts\tool.py']"},
    )
    assert not ok and "stringified list" in err
    assert path.read_bytes() == before  # byte-identical, no version bump


def test_plain_quoted_payload_command_accepted(dash_env):
    """Payload quoting on a program-first command stays legitimate."""
    ok, msg, entries = _create({
        "name": "script.tool", "type": "process",
        "command": r'python scripts\tool.py --arg "a, b"',
    })
    assert ok, msg
    assert entries[0]["command"] == ["python", "scripts\\tool.py", "--arg", "a, b"]


def test_command_as_actual_list_is_accepted(dash_env):
    """Programmatic arrivals carrying a real list-of-strings ride 1:1."""
    argv = ["powershell", "-ExecutionPolicy", "Bypass", "-File", "scripts\\x.ps1"]
    ok, msg, entries = _create({
        "name": "script.x", "type": "process", "command": argv,
    })
    assert ok, msg
    assert entries[0]["command"] == argv


# ---------------------------------------------------------------------------
# B (T-056): the extension → interpreter mapping
# ---------------------------------------------------------------------------


def test_interpreter_auto_fill_extension_matrix():
    """The four auto-fills + the muted/unknown states, launcher-consistent."""
    choices = dashboard.interpreter_choices()
    matrix = {
        ".ps1": (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"], "ps1"),
        ".bat": (["cmd", "/c"], "bat"),
        ".cmd": (["cmd", "/c"], "bat"),
        ".py": (["python"], "py"),
        ".js": (["node"], "js"),
        ".mjs": (["node"], "js"),
        ".sh": (["bash"], "sh"),
    }
    for ext, (launcher, key) in matrix.items():
        argv = dashboard.script_command_argv(f"tool{ext}")
        assert argv[: len(argv) - 1] == launcher, ext  # launcher = argv[:-1]
        assert argv[-1] == f"scripts\\tool{ext}" or ext == ".sh", ext
        choice = dashboard.interpreter_key_for_filename(f"tool{ext}")
        assert choice == key, ext
        assert choices[key]["argv"] == launcher, ext
    # the dropdown launcher IS the upload launcher (single source)
    assert choices["ps1"]["argv"] == dashboard.script_command_argv("tool.ps1")[:-1]
    # unknown → manual (direct relative path, no launcher)
    assert dashboard.interpreter_key_for_filename("tool.exe") == "manual"
    assert dashboard.script_command_argv("tool.exe") == ["scripts\\tool.exe"]
    # deprecated/absent → manual, no explicit launcher
    assert dashboard.interpreter_key_for_filename("tool.vbs") == "manual"
    assert "vbs" not in " ".join(choice.get("label", "") for choice in choices.values()).lower()


def test_choice_badges_bundled_vs_install():
    choices = dashboard.interpreter_choices()
    assert choices["ps1"]["badge"] == dashboard.BUNDLE_BADGE
    assert choices["bat"]["badge"] == dashboard.BUNDLE_BADGE
    assert choices["ps1"]["cls"] == "ok" and choices["bat"]["cls"] == "ok"
    for key in ("py", "js", "sh"):
        assert choices[key]["badge"] == dashboard.INSTALL_BADGE, key
        assert choices[key]["cls"] == "muted", key
    assert "winget install NodeJS" in choices["js"]["hint"]
    assert "Store" in choices["py"]["hint"]
    assert choices["sh"]["muted"] is True
    assert choices["sh"]["hint"]
    assert choices["manual"]["badge"] == ""


def test_js_mjs_upload_allowed_with_node_argv(dash_env):
    """T-056: .js/.mjs entered the script allowlist (node auto-fill)."""
    for name in ("tool.js", "worker.mjs"):
        ok, msg, stored = dashboard.save_script(name, b"console.log(1)")
        assert ok, msg
        assert stored == name
        assert dashboard.script_command_argv(name) == ["node", f"scripts\\{name}"]
        assert dashboard.interpreter_key_for_filename(name) == "js"


# ---------------------------------------------------------------------------
# B: the form (dropdown + badges + notes + T-054 interpreter field)
# ---------------------------------------------------------------------------


def test_capability_form_renders_interpreter_dropdown(dash_env):
    _configure(dash_env)
    html = onboarding._capability_form(None)
    assert "id='cap_interp'" in html
    assert "Manuell" in html  # the default choice
    assert "value='manual'" in html
    # the launcher options carry their argv
    assert "data-argv=" in html
    # badges render in the option labels
    assert dashboard.BUNDLE_BADGE in html
    assert dashboard.INSTALL_BADGE in html
    # .sh is dezent (disabled option), vbs/cscript are NOT offered
    sh_line = [line for line in html.splitlines() if "Shell (.sh)" in line]
    assert sh_line and "disabled" in sh_line[0]
    options_text = html.split("id='cap_interp'")[1].split("</select>")[0]
    assert "vbs" not in options_text.lower()
    assert "cscript" not in options_text.lower()
    # the T-054 escape hatch input is present
    assert "name='interpreter'" in html
    # hint + badge spans for the JS to drive
    assert "id='cap_interp_badge'" in html and "id='cap_interp_hint'" in html


def test_edit_form_prefills_interpreter_field_round_trip(dash_env):
    """A stored ``interpreter`` rides the edit prefill (round-trip-safe)."""
    entry = {
        "name": "script.tool", "type": "process",
        "command": ["python", "scripts\\tool.py"],
        "version": "1.0.0", "max_parallel": 1, "cost": 1,
        "interpreter": "C:/py/python.exe",
    }
    html = onboarding._capability_form(entry)
    assert "value='C:/py/python.exe'" in html
    # the stored command still round-trips as bracket-JSON (5a pin, the
    # quotes arrive HTML-escaped by the form serializer)
    assert onboarding._esc(json.dumps(["python", "scripts\\tool.py"])) in html


def test_create_update_carry_interpreter_field(dash_env):
    """The T-054 escape hatch rides the entry 1:1 (spec pass-through)."""
    argv = ["python", "scripts\\tool.py"]
    ok, msg, entries = _create({
        "name": "script.tool", "type": "process",
        "command": json.dumps(argv), "interpreter": "C:/py/python.exe",
    })
    assert ok, msg
    assert entries[0]["interpreter"] == "C:/py/python.exe"
    # update with the field again keeps it (form prefill round-trip)
    ok, msg = dashboard.update_provider(
        "script.tool",
        {"name": "script.tool", "type": "process",
         "command": json.dumps(argv), "interpreter": "C:/py/python36.exe"},
    )
    assert ok, msg
    entries = dashboard.load_providers()
    assert entries[0]["interpreter"] == "C:/py/python36.exe"
    # an empty interpreter field drops it (the form is the truth)
    ok, msg = dashboard.update_provider(
        "script.tool",
        {"name": "script.tool", "type": "process", "command": json.dumps(argv)},
    )
    assert ok, msg
    entries = dashboard.load_providers()
    assert "interpreter" not in entries[0]


def test_interpreter_rejects_newlines(dash_env):
    ok, msg, _ = _create({
        "name": "script.tool", "type": "process",
        "command": json.dumps(["python", "scripts\\tool.py"]),
        "interpreter": "multi\nline",
    })
    assert not ok
    assert "interpreter" in msg


def test_user_edit_wins_over_dropdown_state(dash_env):
    """The posted command text is the truth — no server-side re-write by
    any preset/dropdown state (the dropdown is client-side UX only).
    Regression: the T-054/5a scripts-dir heuristic stays untouched."""
    ok, msg, entries = _create({
        "name": "script.sysinfo", "type": "process",
        "command": "python scripts\\systeminfo.py --verbose",
    })
    assert ok, msg
    assert entries[0]["command"] == [
        "python", "scripts\\systeminfo.py", "--verbose",
    ]
    assert entries[0]["workspace"] == "bridge"  # 5a auto-heal untouched
    assert "interpreter" not in entries[0]      # no preset invented anything


# ---------------------------------------------------------------------------
# B: the upload response drives the dropdown (interpreter_key/launcher_len)
# ---------------------------------------------------------------------------


def _multipart(filename: str, content: bytes, boundary: str = "iowaptest") -> tuple[str, bytes]:
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", body


def _post_raw(server, path: str, content_type: str, body: bytes):
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}{path}", data=body, method="POST",
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


@pytest.mark.parametrize(("filename", "key", "launcher_len", "argv"), [
    ("cleanup.bat", "bat", 2, ["cmd", "/c", "scripts\\cleanup.bat"]),
    ("run.ps1", "ps1", 5, ["powershell", "-NoProfile", "-ExecutionPolicy",
                           "Bypass", "-File", "scripts\\run.ps1"]),
    ("tool.py", "py", 1, ["python", "scripts\\tool.py"]),
    ("tool.js", "js", 1, ["node", "scripts\\tool.js"]),
    ("worker.mjs", "js", 1, ["node", "scripts\\worker.mjs"]),
    ("binary.exe", "manual", 0, ["scripts\\binary.exe"]),
])
def test_upload_response_carries_interpreter_key(dash_env, filename, key, launcher_len, argv):
    _configure(dash_env)
    srv = onboarding.start_dashboard(port=0)
    try:
        ct, body = _multipart(filename, b"x")
        status, text = _post_raw(srv, "/caps/script-upload", ct, body)
        assert status == 200, text
        data = json.loads(text)
        assert data["ok"] is True
        assert data["interpreter_key"] == key
        assert data["launcher_len"] == launcher_len
        assert data["command"] == argv
    finally:
        onboarding.shutdown(srv)
