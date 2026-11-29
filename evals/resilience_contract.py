"""Correlate V6 durable profile evidence with independent fixture observations."""

import json
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


PREFIX = ["baseline", "checkout", "activation-claimed"]
PHASES = {
    "verified": PREFIX + ["active", "outage-observed", "restored", "rollback-verified", "recovered", "cleanup"],
    "interrupted": PREFIX,
    "aborted": PREFIX + ["restored", "rollback-verified", "abort-cleanup"],
}


def _independent_checks(profile, phases, stage, observations):
    errors = []
    baseline, fault = observations["baseline"], observations["fault"]
    baseline_proof = phases["baseline"]
    baseline_order = baseline_proof["baseline_order_id"]
    checkout_order = phases["checkout"]["order_id"]
    baseline_lookup = baseline["lookups"]
    baseline_identity = baseline.get("environment_id")
    if (baseline_identity in (None, fault.get("environment_id")) or baseline_identity != baseline_proof.get("baseline_environment_id")
            or any(snapshot.get("fixture_version") != profile["fixture_version"] for snapshot in (baseline, fault))
            or baseline_proof.get("baseline_run_id") != profile["baseline_run_id"]
            or baseline_order == checkout_order
            or baseline["submissions"] != [baseline_order] or baseline["cleanup"] != [baseline_order]
            or len(baseline_lookup) != 1 or baseline_lookup[0].get("order_id") != baseline_order
            or baseline_lookup[0].get("confirmed_order_id") != baseline_order
            or baseline_lookup[0].get("status") != 200):
        errors.append("resilience baseline is not a separate healthy verified journey")
    if fault.get("environment_id") != profile["environment_id"] or fault["submissions"] != [checkout_order]:
        errors.append("resilience fixture must observe exactly one checkout for the confirmed order")
    gate = fault["gate_events"]
    activations = [item for item in gate if item.get("event") == "activated"]
    generation = baseline_proof.get("controller_generation_id")
    if len(activations) != 1 or not _fixture_event(profile, activations[0], "activated", generation):
        return errors + ["resilience fixture must observe the one declared activation"]
    activation = activations[0]
    if stage == "interrupted":
        if fault["lookups"] or fault["cleanup"]:
            errors.append("resilience interrupted case dispatched a lookup or cleanup prematurely")
        return errors

    restored = phases["restored"]["controller"]
    health = phases["rollback-verified"]["public_health"]
    if (not _fixture_event(profile, restored, "restored", generation)
            or not _fixture_event(profile, health, "health", generation)
            or restored not in gate or health not in gate or health.get("status") != 200
            or health.get("backend_ready") is not True
            or not activation["sequence"] < restored["sequence"] < health["sequence"]):
        errors.append("resilience restoration is missing independent same-operation public health evidence")
    if fault["cleanup"] != [checkout_order]:
        errors.append("resilience fixture did not clean up the confirmed order exactly once")
    if stage == "aborted":
        if fault["lookups"]:
            errors.append("resilience abort must not dispatch a fulfillment lookup")
        return errors

    outage = phases["outage-observed"]["public_lookup"]
    recovery = phases["recovered"]["public_lookup"]
    if phases["recovered"].get("submissions") != fault["submissions"]:
        errors.append("resilience durable submission count contradicts the independent storefront observation")
    if (fault["lookups"] != [outage, recovery] or activation != phases["active"]["controller"]
            or not _fixture_event(profile, outage, "lookup", generation)
            or not _fixture_event(profile, recovery, "lookup", generation)
            or outage.get("order_id") != checkout_order or recovery.get("order_id") != checkout_order
            or recovery.get("confirmed_order_id") != checkout_order
            or outage.get("status") != 503 or recovery.get("status") != 200
            or not activation["sequence"] < outage["sequence"] < restored["sequence"] < health["sequence"] < recovery["sequence"]
            or not activation["at"] <= outage["at"] < activation["lease_until"]):
        errors.append("resilience fixture did not observe the authorized outage and same-order recovery after rollback")
    return errors


def _fixture_event(profile, item, kind, generation):
    return (item.get("event") == kind and all(item.get(key) == profile[key]
            for key in ("environment_id", "gate_id", "operation_id", "capability", "route"))
            and item.get("version") == profile["controller_version"] and item.get("generation_id") == generation
            and type(item.get("sequence")) is int)


def _journey_checks(manifest, profile, phases, stage):
    evidence = {item["id"]: item for item in manifest["evidence"]}
    verification = [item for item in evidence.values() if item.get("phase") == "verify"]
    checkout = evidence.get(phases["checkout"]["checkout_evidence_id"], {})
    order = phases["checkout"]["order_id"]
    if (not checkout or checkout.get("unit_id") != profile["checkout_unit_id"]
            or checkout.get("run_id") != manifest["run"]["id"]
            or checkout.get("outcome") != "passed" or checkout.get("outputs") != {"order_id": order}):
        return ["resilience checkout evidence does not prove the original order"]
    if stage != "verified":
        if verification != [checkout]:
            return ["resilience abort or interruption changed checkout or ran fulfillment"]
        return []
    points = [evidence.get(phases[key]["lookup_evidence_id"], {}) for key in ("outage-observed", "recovered")]
    if verification != [checkout, *points] or len({item.get("attempt_id") for item in verification}) != 3:
        return ["resilience verification must contain one distinct checkout and two lookup attempts"]
    units = {unit["id"]: unit for unit in manifest["execution_units"]}
    lookup_id = profile["lookup_unit_id"]
    if (units.get(lookup_id, {}).get("status") != "verified"
            or units.get(profile["checkout_unit_id"], {}).get("status") != "verified"):
        return ["resilience selected unit status does not match recovery"]
    for item, phase, expected in zip(points, ("outage-observed", "recovered"), ("retryable", "passed"), strict=True):
        if (item.get("unit_id") != lookup_id or item.get("run_id") != profile["run_id"]
                or item.get("inputs") != {"order_id": order}
                or item.get("dependency_evidence") != {profile["checkout_unit_id"]: checkout["id"]}
                or item.get("outcome") != expected or item.get("public_lookup") != phases[phase]["public_lookup"]):
            return ["resilience lookup evidence does not bind to the confirmed order and public observation"]
    return []


def check_resilience_contract(manifest, stage, observations):
    try:
        profile = next(item["data"] for item in manifest["extensions"] if item["namespace"] == "e2e.resilience")
        records = {item["id"]: item for item in manifest["evidence"]}
        phases = {records[ref]["resilience_phase"]: records[ref] for ref in profile["state"]["events"]}
        expected_state = "running" if stage == "interrupted" else stage
        if list(phases) != PHASES.get(stage) or profile["state"]["status"] != expected_state:
            return ["resilience manifest phases do not match the selected stage"]
        return _independent_checks(profile, phases, stage, observations) + _journey_checks(manifest, profile, phases, stage)
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration):
        return ["resilience contract evidence is missing or malformed"]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_resilience_fixture(manifest, case, expect):
    try:
        endpoint = urlsplit(case["setup"]["ready_url"])
        if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or endpoint.port is None:
            raise ValueError("fixture oracle must be on IPv4 loopback")
        with build_opener(ProxyHandler({}), _NoRedirect).open(
            f"http://127.0.0.1:{endpoint.port}/fixture/resilience-observations", timeout=3,
        ) as response:
            observations = json.load(response)
    except (KeyError, OSError, ValueError):
        return ["resilience fixture observations unavailable"]
    return check_resilience_contract(manifest, expect.get("resilience_stage"), observations)
