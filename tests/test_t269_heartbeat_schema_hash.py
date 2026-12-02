"""T-269: schema_hash in the heartbeat payload (publish-time base).

The server (T-274 P7, schema_check) warns at submit time when a payload
schema drifted from the published one — the BASE for that comparison is
the ``schema_hash`` the node package now sends. The canonical definition
(FROZEN): sha256 hexdigest over ``json.dumps(input_schema, sort_keys=True,
separators=(",", ":"), ensure_ascii=False).encode("utf-8")`` — dict
capability schemas only; a row without ``input_schema`` carries no hash
(mirror of the T-053 omit-falsy rule). One payload builder serves the
daemon heartbeats (replace mode), the merge-style one-shots and the
``node-cli heartbeat`` command, so all senders are pinned here.
"""

from __future__ import annotations

import argparse
import hashlib
import json

import httpx
import pytest

from nodes.common import node_cli, relay_client

META = {
    "node_id": "269NODE",
    "node_name": "heartbeat-schema-hash",
    "registration_secret": "rs_x",
    "base_url": "http://relay.test:8788",
}
CFG = {"base_url": None, "request_timeout": 5, "heartbeat_interval": 1}


# D. heartbeat schema_hash (T-269)
# ---------------------------------------------------------------------------


def _canonical_hash(schema: dict) -> str:
    return hashlib.sha256(
        json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def test_heartbeat_carries_schema_hash_for_dict_schema() -> None:
    client = relay_client.RelayClient(dict(META), dict(CFG))
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    payload = client._build_heartbeat_payload(
        [
            {"name": "cap.with_schema", "claimable": True, "input_schema": schema},
            {"name": "cap.without_schema", "claimable": True},
        ],
        {},
    )

    rows = {row["name"]: row for row in payload["capabilities"]}
    assert "input_schema" in rows["cap.with_schema"]
    assert rows["cap.with_schema"]["schema_hash"] == _canonical_hash(schema)
    assert "schema_hash" not in rows["cap.without_schema"]
    assert "input_schema" not in rows["cap.without_schema"]


def test_heartbeat_schema_hash_is_key_order_insensitive() -> None:
    client = relay_client.RelayClient(dict(META), dict(CFG))
    a = {"properties": {"x": {"type": "string"}}, "type": "object"}
    b = {"type": "object", "properties": {"x": {"type": "string"}}}
    payload = client._build_heartbeat_payload(
        [
            {"name": "ca", "input_schema": a},
            {"name": "cb", "input_schema": b},
        ],
        {},
    )
    rows = {row["name"]: row for row in payload["capabilities"]}
    assert rows["ca"]["schema_hash"] == rows["cb"]["schema_hash"]


def test_heartbeat_empty_schema_row_carries_neither_field() -> None:
    client = relay_client.RelayClient(dict(META), dict(CFG))
    payload = client._build_heartbeat_payload([{"name": "cap.empty", "input_schema": {}}], {})
    row = payload["capabilities"][0]
    assert "input_schema" not in row
    assert "schema_hash" not in row


def test_cli_heartbeat_one_shot_carries_schema_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict = {}

    def fake_post(self, path, body=None, *, timeout=None):
        calls["path"] = path
        calls["body"] = body
        return httpx.Response(
            200,
            json={"status": "ok"},
            request=httpx.Request("POST", "http://relay.test:8788" + path),
        )

    monkeypatch.setattr(relay_client.RelayClient, "_post_with_auth_retry", fake_post)
    schema = {"type": "object", "required": ["title"], "properties": {"title": {"type": "string"}}}
    monkeypatch.setattr(
        node_cli,
        "load_active_profile",
        lambda: [{"name": "cap.one.shot", "claimable": True, "input_schema": schema}],
    )
    # with_client builds the client from meta/config disk state hermetically.
    monkeypatch.setattr(node_cli, "load_meta", lambda: dict(META))
    monkeypatch.setattr(node_cli, "_effective_config", lambda: dict(CFG))

    rc = node_cli._cmd_heartbeat(argparse.Namespace(json=False, log_level="ERROR"))

    assert rc == 0
    assert calls["path"] == "/relay/v2/discovery/worker-heartbeat"
    rows = {row["name"]: row for row in calls["body"]["capabilities"]}
    assert rows["cap.one.shot"]["schema_hash"] == _canonical_hash(schema)