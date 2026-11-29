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
    "recovered": {"cleanup", "abort-cleanup"},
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


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _fixture_receipt(profile, receipt, kind, generation):
    if not isinstance(receipt, dict):
        return False
    expected = {
        "event": kind, "generation_id": generation, "version": profile["controller_version"],
        "tier": "local", **{field: profile[field] for field in (
            "operation_id", "environment_id", "gate_id", "capability", "route",
        )},
    }
    return (all(receipt.get(field) == value for field, value in expected.items())
            and type(receipt.get("sequence")) is int and receipt["sequence"] > 0
            and type(receipt.get("at")) in (int, float) and math.isfinite(receipt["at"]))


def _bound_result(manifest, profile, evidence, role, requested, outcome, event_revision):
    graph = _extensions(manifest, "e2e.composition")[0]["data"]
    unit_id = profile[f"{role}_unit_id"]
    selected = next(node for node in graph["units"] if node["unit_id"] == unit_id)
    unit = next(unit for unit in manifest["execution_units"] if unit["id"] == unit_id)
    saved = graph["state"].get("units", {}).get(unit_id, {})
    return (
        evidence.get("attempt_id") in saved.get("attempt_ids", [])
        and type(evidence.get("manifest_revision_consumed")) is int
        and evidence["manifest_revision_consumed"] < event_revision
        and all(evidence.get(field) == value for field, value in {
            "phase": "verify", "unit_id": unit_id, "system_id": unit["system_id"],
            "run_id": profile["run_id"], "journey_id": profile["journey_id"],
            "check_ids": selected["check_ids"], "inputs": requested, "outcome": outcome,
        }.items())
    )


def _phase_proof(manifest, profile, evidence, event, seen):
    phase = event["resilience_phase"]
    revision = event["manifest_revision_consumed"]
    if phase == "baseline":
        return (event.get("baseline_run_id") == profile["baseline_run_id"]
                and event.get("fixture_version") == profile["fixture_version"]
                and _text(event.get("baseline_order_id"))
                and _text(event.get("baseline_environment_id"))
                and event["baseline_environment_id"] != profile["environment_id"]
                and _text(event.get("controller_generation_id")))
    generation = seen["baseline"]["controller_generation_id"]
    if phase == "checkout":
        result = _evidence_ref(evidence, event.get("checkout_evidence_id"))
        order = event.get("order_id")
        return (_text(order) and order != seen["baseline"]["baseline_order_id"]
                and _bound_result(manifest, profile, result, "checkout", {}, "passed", revision)
                and result.get("outputs") == {"order_id": order})
    order = seen["checkout"]["order_id"]
    if phase == "activation-claimed":
        return (event.get("controller_generation_id") == generation and event.get("initial_state") == "healthy"
                and event.get("rollback_policy") == profile["rollback_policy"]
                and event["at"] < profile["activate_before"])
    if phase == "active":
        receipt = event.get("controller")
        return (_fixture_receipt(profile, receipt, "activated", generation)
                and receipt.get("state") == "unavailable"
                and type(receipt.get("lease_until")) in (int, float)
                and seen["activation-claimed"]["at"] <= receipt["at"] <= event["at"] < receipt["lease_until"]
                and receipt["at"] < profile["activate_before"]
                and receipt["lease_until"] <= receipt["at"] + profile["duration_seconds"]
                and receipt["lease_until"] < profile["restore_before"])
    if phase in {"outage-observed", "recovered"}:
        outage = phase == "outage-observed"
        result = _evidence_ref(evidence, event.get("lookup_evidence_id"))
        public = event.get("public_lookup")
        prior = seen["active"]["controller"] if outage else seen["rollback-verified"]["public_health"]
        status, outcome = (503, "retryable") if outage else (200, "passed")
        cutoff = prior["lease_until"] if outage else profile["recovery_before"]
        return ((_fixture_receipt(profile, public, "lookup", generation))
                and prior["sequence"] < public["sequence"] and prior["at"] <= public["at"] < cutoff
                and public["at"] <= event["at"]
                and public.get("gate_status") == public.get("status") == status and public.get("order_id") == order
                and (outage or (
                    public.get("confirmed_order_id") == order
                    and event.get("order_id") == order
                    and event.get("submissions") == [order]
                ))
                and _bound_result(manifest, profile, result, "lookup", {"order_id": order}, outcome, revision)
                and result.get("public_lookup") == public
                and result.get("dependency_evidence") == {profile["checkout_unit_id"]: seen["checkout"]["checkout_evidence_id"]})
    if phase == "restored":
        receipt = event.get("controller")
        prior = seen.get("outage-observed", {}).get("public_lookup") or seen.get("active", {}).get("controller", {})
        return (_fixture_receipt(profile, receipt, "restored", generation)
                and receipt.get("state") == "healthy"
                and receipt.get("reason") in ("explicit", "expired", "never-applied")
                and ("active" not in seen or receipt.get("reason") != "never-applied")
                and prior.get("sequence", 0) < receipt["sequence"]
                and seen["activation-claimed"]["at"] <= receipt["at"] <= min(event["at"], profile["restore_before"]))
    if phase == "rollback-verified":
        public = event.get("public_health")
        receipt = seen["restored"]["controller"]
        return (_fixture_receipt(profile, public, "health", generation)
                and public.get("gate_status") == public.get("status") == 200 and public.get("backend_ready") is True
                and "order_id" not in public and receipt["sequence"] < public["sequence"]
                and receipt["at"] <= public["at"] <= event["at"])

    refs = event.get("cleanup_evidence_refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
        return False
    graph = _extensions(manifest, "e2e.composition")[0]["data"]
    checkout = next(node for node in graph["units"] if node["unit_id"] == profile["checkout_unit_id"])
    proved_actions = set()
    for ref in refs:
        result = _evidence_ref(evidence, ref)
        action_id = result.get("action_id")
        if (action_id not in checkout["cleanup_refs"] or result.get("phase") != "cleanup"
                or result.get("run_id") != profile["run_id"] or result.get("unit_id") != profile["checkout_unit_id"]
                or result.get("outcome") != "passed" or result.get("inputs") != {"order_id": order}):
            return False
        proved_actions.add(action_id)
    return proved_actions == set(checkout["cleanup_refs"])


def _evidence_ref(evidence, ref):
    return evidence.get(ref, {}) if isinstance(ref, str) else {}


def _phase_errors(manifest, profile):
    state = profile["state"]
    evidence = {item["id"]: item for item in manifest["evidence"]}
    phases = []
    seen = {}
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
        if not _phase_proof(manifest, profile, evidence, item, seen):
            return [f"phase {phase} lacks its bound public or controller proof"]
        phases.append(phase)
        seen[phase] = item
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
    errors = _declaration_errors(manifest, profile) + _topology_errors(manifest, profile)
    if not errors:
        errors = _phase_errors(manifest, profile)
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
