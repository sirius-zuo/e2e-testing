"""Semantic and durable-state validation for the fixture resilience profile."""

import math
from urllib.parse import urlsplit


NAMESPACE = "e2e.resilience"
CAPABILITY = "fulfillment-availability"
FIXTURE_VERSION = "1.0"
IDENTITY_FIELDS = (
    "operation_id", "environment_id", "gate_id", "capability",
    "controller_version", "run_id", "journey_id",
)
GRANT_FIELDS = (
    "environment_id", "gate_id", "operation_id", "capability", "route",
    "duration_seconds", "activate_before", "restore_before", "run_id",
    "target_ref", "system_id", "controller_version", "rollback_policy",
)
VERIFIED_PHASES = (
    "baseline", "checkout", "activation-claimed", "active", "outage-observed",
    "restored", "rollback-verified", "recovered", "cleanup",
)
NEXT_PHASES = {
    None: {"baseline"},
    "baseline": {"checkout"},
    "checkout": {"activation-claimed"},
    "activation-claimed": {"active", "restored"},
    "active": {"outage-observed", "restored"},
    "outage-observed": {"restored"},
    "restored": {"rollback-verified"},
    "rollback-verified": {"recovered", "abort-cleanup"},
    "recovered": {"cleanup"},
}


def _extensions(manifest, namespace):
    return [item for item in manifest["extensions"] if item["namespace"] == namespace]


def _valid_origin(value):
    try:
        origin = urlsplit(value)
        return (origin.scheme == "http" and origin.hostname == "127.0.0.1"
                and origin.port is not None and 0 < origin.port <= 65535
                and origin.netloc == f"127.0.0.1:{origin.port}"
                and not (origin.path or origin.fragment or origin.query))
    except ValueError:
        return False


def _declaration_errors(manifest, profile):
    errors = []
    if (profile["run_id"] != manifest["run"]["id"] or profile["baseline_run_id"] == profile["run_id"]
            or not any(item["id"] == profile["journey_id"] for item in manifest["journeys"])):
        errors.append("run, baseline or journey is unbound")
    if (profile["fault_class"], profile["capability"], profile["controller_version"], profile["route"],
        profile["fixture_version"]) != (
        "dependency", CAPABILITY, "1.0", "fulfillment-order-read", FIXTURE_VERSION
    ):
        errors.append("controller capability, route or version is unsupported")
    bounds = [profile[name] for name in ("activate_before", "restore_before", "recovery_before")]
    if not all(math.isfinite(value) for value in bounds) or not bounds[0] < bounds[1] <= bounds[2]:
        errors.append("activation, rollback and recovery bounds are invalid")
    system = next((item for item in manifest["systems"] if item["id"] == profile["system_id"]), {})
    target = system.get("target", {})
    if (target.get("tier") != "local" or target.get("endpoint_refs") != [profile["target_ref"]]
            or not _valid_origin(profile["target_ref"])):
        errors.append("target does not match the isolated local fixture origin")
    approval = next((item for item in manifest["authorizations"]
                     if item["id"] == profile["authorization_ref"]), {})
    if (approval.get("status") != "approved" or approval.get("tier") != "local"
            or any(approval.get(key) != profile[key] for key in GRANT_FIELDS)):
        errors.append("missing exact operation and rollback grant")
    return errors


def _topology_errors(manifest, profile):
    if profile["journey_kind"] != "composition":
        if profile["state"]["events"] or profile["state"]["status"] != "pending":
            return ["atomic profile execution is unavailable"]
        return []
    graphs = _extensions(manifest, "e2e.composition")
    if len(graphs) != 1 or graphs[0]["data"]["journey_id"] != profile["journey_id"]:
        return ["profile does not select the existing composition journey"]
    graph = graphs[0]["data"]
    units = {item["id"]: item for item in manifest["execution_units"]}
    nodes = {item["unit_id"]: item for item in graph["units"]}
    checkout, lookup = profile["checkout_unit_id"], profile["lookup_unit_id"]
    if (checkout not in nodes or lookup not in nodes
            or units[checkout]["surface"] != "web" or units[lookup]["surface"] != "service"
            or units[lookup]["system_id"] != profile["system_id"]
            or units[checkout]["system_id"] == units[lookup]["system_id"]
            or nodes[checkout]["replay"] != "never" or nodes[lookup]["replay"] != "read-only-timeout"):
        return ["checkout and lookup do not match the composed fixture boundaries"]
    if set(nodes) != {checkout, lookup} or graph["edges"] != [{
        "predecessor": checkout, "successor": lookup,
        "bindings": [{"input": "order_id", "output": "order_id"}],
    }]:
        return ["first controller requires the checkout to same-order lookup graph"]
    return []


def _phase_errors(manifest, profile):
    state = profile["state"]
    evidence = {item["id"]: item for item in manifest["evidence"]}
    phases = []
    previous_at = previous_revision = -1
    for evidence_id in state["events"]:
        item = evidence.get(evidence_id, {})
        phase = item.get("resilience_phase")
        at, revision = item.get("at"), item.get("manifest_revision_consumed")
        if (not isinstance(phase, str) or phase not in NEXT_PHASES.get(phases[-1] if phases else None, ())
                or any(item.get(key) != profile[key] for key in IDENTITY_FIELDS)
                or type(at) not in (int, float) or not math.isfinite(at) or at < previous_at
                or type(revision) is not int or not previous_revision < revision < manifest["run"]["revision"]):
            return ["phase evidence is missing, out of order or belongs to another operation"]
        phases.append(phase)
        previous_at, previous_revision = at, revision
    if state["status"] == "pending" and phases:
        return ["pending profile already contains phase evidence"]
    if state["status"] == "verified" and (tuple(phases) != VERIFIED_PHASES or manifest["run"]["status"] != "verified"):
        return ["verified profile requires every ordered phase and verified composition"]
    if state["status"] == "aborted" and "activation-claimed" in phases and "rollback-verified" not in phases:
        return ["claimed operation cannot close as aborted before rollback verification"]
    return []


def validate_resilience_policy(manifest):
    profiles = _extensions(manifest, NAMESPACE)
    if len(profiles) != 1:
        return ["resilience: one profile is required per run"]
    profile = profiles[0]["data"]
    errors = _declaration_errors(manifest, profile) + _topology_errors(manifest, profile) + _phase_errors(manifest, profile)
    return [f"resilience: {error}" for error in errors]


def validate_resilience_update(existing, candidate):
    old_profiles = _extensions(existing, NAMESPACE)
    if not old_profiles or not old_profiles[0]["data"]["state"]["events"]:
        return []
    new_profiles = _extensions(candidate, NAMESPACE)
    old = old_profiles[0]
    if len(new_profiles) != 1 or {k: v for k, v in new_profiles[0].items() if k != "data"} != {
        k: v for k, v in old.items() if k != "data"
    }:
        return ["resilience: a started profile cannot be removed or replaced"]
    before, after = old["data"], new_profiles[0]["data"]
    before_state, after_state = before["state"], after["state"]
    if ({k: v for k, v in before.items() if k != "state"} != {k: v for k, v in after.items() if k != "state"}
            or after_state["events"][:len(before_state["events"])] != before_state["events"]):
        return ["resilience: profile scope and phase evidence are immutable once started"]
    if before_state["status"] in {"verified", "aborted", "failed"} and after_state != before_state:
        return ["resilience: terminal profile cannot be rearmed"]
    if (before_state.get("terminal_intent") is not None
            and after_state.get("terminal_intent") != before_state["terminal_intent"]):
        return ["resilience: terminal intent cannot be cleared or changed"]
    return []
