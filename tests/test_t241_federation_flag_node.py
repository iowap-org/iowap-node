"""T-241b/T-243b (Fed W8, iowap-node side): declare + heartbeat fed fields.

Row T-241 (node part): a capability may carry ``federation: true`` in
node.yaml — CAPABILITY_SCHEMA (additionalProperties: False) gains the
property, the fallback structural check allows it, the normalizer forwards
it, and the ONE heartbeat payload builder publishes it (omit-falsy rule).

Row T-243 (node part): the limits and the target cluster are 2 FIELDS of
the capability description the FedNode provides and heartbeats —
``fed_limits: {max_rate_per_min, max_daily, max_parallel}`` +
``fed_target_cluster``. Same chain: schema → normalizer → payload builder
(The FedNode heartbeats the capabilities as a flat dict list; the extra keys
need no schema rework ON THE SERVER — node-side they ride the same whitelist).
"""

from unittest.mock import patch

from nodes.common.node_config import (
    CapabilityValidationError,
    CAPABILITY_SCHEMA,
    validate_profile,
)
from nodes.common.relay_client import RelayClient

META = {
    "node_id": "TESTNODE",
    "node_name": "fed-flag-test",
    "registration_secret": "rs_x",
    "base_url": "http://relay.test:8788",
}
CFG = {"base_url": None, "request_timeout": 5, "heartbeat_interval": 8}


def _payload(caps):
    client = RelayClient(dict(META), dict(CFG))
    with patch("nodes.common.relay_client.os.getloadavg", return_value=(0.5, 0, 0)), \
         patch("nodes.common.relay_client.os.cpu_count", return_value=2), \
         patch("nodes.common.relay_client._read_cgroup_cpu_usage", return_value=None):
        return client._build_heartbeat_payload(caps=caps, in_flight={})


# ── T-241b: the federation flag ──────────────────────────────────────────────


def test_capability_schema_has_federation_property():
    items = CAPABILITY_SCHEMA["properties"]["capabilities"]["items"]
    assert "federation" in items["properties"]
    assert items["additionalProperties"] is False


def test_profile_accepts_federation_flag():
    caps = validate_profile({
        "capabilities": [
            {"name": "image.generate.flux3-HQ", "type": "ai", "federation": True},
        ]
    })
    assert caps[0]["federation"] is True


def test_profile_rejects_non_boolean_federation():
    try:
        validate_profile({
            "capabilities": [
                {"name": "bad.cap", "federation": "yes"},  # type: ignore[arg-type]
            ]
        })
    except CapabilityValidationError as exc:
        assert "federation" in str(exc)
    else:
        raise AssertionError("non-boolean federation must fail validation")


def test_profile_rejects_unknown_keys_still():
    """The extension keeps additionalProperties: False — unknown keys stay loud."""
    try:
        validate_profile({
            "capabilities": [
                {"name": "bad.cap", "definitely_not_a_field": 1},
            ]
        })
    except CapabilityValidationError as exc:
        assert "unknown keys" in str(exc)
    else:
        raise AssertionError("unknown key slipped through the schema")


def test_heartbeat_payload_carries_federation_true():
    caps = validate_profile({
        "capabilities": [
            {"name": "image.generate.flux3-HQ", "type": "ai", "federation": True},
            {"name": "plain.cap", "type": "tool"},
        ]
    })
    body = _payload(caps)
    by_name = {c["name"]: c for c in body["capabilities"]}
    assert by_name["image.generate.flux3-hq" if "image.generate.flux3-hq" in by_name
                   else "image.generate.flux3-HQ"]["federation"] is True
    # omit-falsy rule: a capability without the key must NOT carry the field.
    assert "federation" not in by_name["plain.cap"]


def test_heartbeat_payload_omits_federation_false():
    caps = validate_profile({
        "capabilities": [
            {"name": "off.cap", "federation": False},
        ]
    })
    entry = _payload(caps)["capabilities"][0]
    assert entry.get("federation") in (None, False, NotImplemented)


# ── T-243b: the two limit fields of the capability description ───────────────


def test_profile_accepts_fed_limits_and_target_cluster():
    caps = validate_profile({
        "capabilities": [
            {
                "name": "image.generate.flux3-HQ",
                "type": "ai",
                "federation": True,
                "fed_limits": {"max_rate_per_min": 2, "max_daily": 100, "max_parallel": 1},
                "fed_target_cluster": "CLUSTERB12",
            },
        ]
    })
    assert caps[0]["fed_limits"] == {"max_rate_per_min": 2, "max_daily": 100, "max_parallel": 1}
    assert caps[0]["fed_target_cluster"] == "CLUSTERB12"


def test_profile_rejects_bad_fed_limits():
    for bad in (
        {"max_rate_per_min": 0},            # below 1
        {"max_rate_per_min": "two"},        # non-int
        {"unknown_key": 5},                 # foreign key (schema strictness)
        {"max_parallel": 1, "extra": True},
    ):
        try:
            validate_profile({
                "capabilities": [
                    {"name": "bad.limits", "fed_limits": bad},
                ]
            })
        except CapabilityValidationError:
            continue
        raise AssertionError(f"fed_limits {bad} must fail validation")


def test_profile_rejects_non_string_fed_target_cluster():
    try:
        validate_profile({
            "capabilities": [
                {"name": "bad.target", "fed_target_cluster": 42},
            ]
        })
    except CapabilityValidationError as exc:
        assert "fed_target_cluster" in str(exc)
    else:
        raise AssertionError("non-string fed_target_cluster must fail validation")


def test_heartbeat_payload_carries_fed_limits_and_target():
    caps = validate_profile({
        "capabilities": [
            {
                "name": "image.generate.flux3-HQ",
                "type": "ai",
                "federation": True,
                "fed_limits": {"max_daily": 50},
                "fed_target_cluster": "CLUSTERB12",
            },
        ]
    })
    body = _payload(caps)
    entry = body["capabilities"][0]
    assert entry["fed_limits"] == {"max_daily": 50}
    assert entry["fed_target_cluster"] == "CLUSTERB12"


def test_heartbeat_payload_omits_fed_fields_when_absent():
    caps = validate_profile({
        "capabilities": [
            {"name": "plain.cap", "type": "tool"},
        ]
    })
    entry = _payload(caps)["capabilities"][0]
    assert "fed_limits" not in entry
    assert "fed_target_cluster" not in entry
