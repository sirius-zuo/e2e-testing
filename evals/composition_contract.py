"""Verify V5 host results against evidence and independently observed fixture actions."""

import json
from urllib.parse import urlsplit
from urllib.request import urlopen


def check_composition_contract(manifest, stage, observations):
    timelines = {
        "verified": [("unit-checkout", "passed"), ("unit-fulfillment", "passed")],
        "timeout": [("unit-checkout", "passed"), ("unit-fulfillment", "retryable")],
        "resumed": [("unit-checkout", "passed"), ("unit-fulfillment", "retryable"), ("unit-fulfillment", "passed")],
    }
    if stage not in timelines:
        return ["invalid composition evaluation stage"]
    graph = next((item["data"] for item in manifest["extensions"] if item["namespace"] == "e2e.composition"), None)
    if graph is None or graph["journey_id"] != "journey-checkout":
        return ["composition journey is missing"]
    evidence = [item for item in manifest["evidence"] if item.get("phase") == "verify"]
    if [(item.get("unit_id"), item.get("outcome")) for item in evidence] != timelines[stage]:
        return ["composition execution evidence does not match the selected timeline"]
    errors = []
    attempts = {item["id"]: item for item in manifest["attempts"]}
    units = {item["id"]: item for item in manifest["execution_units"]}
    systems = {item["id"]: item for item in manifest["systems"]}
    if any(unit_id not in units for unit_id in ("unit-checkout", "unit-fulfillment")):
        return ["composition checkout or fulfillment unit is missing"]
    checkout, fulfillment = units["unit-checkout"], units["unit-fulfillment"]
    if (checkout["surface"] != "web" or fulfillment["surface"] != "service"
            or checkout["system_id"] == fulfillment["system_id"]):
        errors.append("composition must bind web checkout and public service fulfillment in two systems")
    order_id = evidence[0].get("outputs", {}).get("order_id")
    if not isinstance(order_id, str) or not order_id:
        return errors + ["composition checkout evidence lacks the observed order ID"]
    verification_attempts = [item.get("attempt_id") for item in evidence]
    if len(set(verification_attempts)) != len(verification_attempts):
        errors.append("composition reused an attempt")
    revision = manifest["run"]["revision"]
    for i, item in enumerate(evidence):
        unit_id, _ = timelines[stage][i]
        system_id = units[unit_id]["system_id"]
        attempt = attempts.get(verification_attempts[i], {})
        consumed = item.get("manifest_revision_consumed")
        check = "check-checkout" if i == 0 else "check-fulfillment"
        if (item.get("run_id") != manifest["run"]["id"] or item.get("journey_id") != graph["journey_id"]
                or item.get("system_id") != system_id or item.get("surface") != units[unit_id]["surface"]
                or item.get("check_ids") != [check] or attempt.get("execution_unit_id") != unit_id
                or attempt.get("system_id") != system_id or type(consumed) is not int
                or not 0 < consumed < revision or consumed != attempt.get("manifest_revision_consumed")):
            errors.append(f"composition attempt is unbound for {unit_id}")
        if i and (item.get("inputs") != {"order_id": order_id}
                  or item.get("dependency_evidence") != {"unit-checkout": evidence[0]["id"]}):
            errors.append("composition lookup is not bound to the saved checkout confirmation")
    if not any(interface["kind"] == "rest" for interface in systems[fulfillment["system_id"]]["boundary"]["public_interfaces"]):
        errors.append("composition fulfillment public REST boundary is missing")
    cleanup = [item for item in manifest["evidence"] if item.get("phase") == "cleanup"]
    expected_cleanup = [] if stage == "timeout" else ["cleanup-order"]
    if [item.get("action_id") for item in cleanup if item.get("outcome") == "passed"] != expected_cleanup or len(cleanup) != len(expected_cleanup):
        errors.append("composition cleanup evidence differs from expected outcome")
    if checkout.get("status") != "verified" or (fulfillment.get("status") == "verified") != (stage != "timeout"):
        errors.append("composition per-unit status does not preserve partial progress")
    if observations != {
        "submissions": [order_id],
        "lookups": [order_id] * (2 if stage == "resumed" else 1),
        "cleanup": [] if stage == "timeout" else [order_id],
    }:
        errors.append("composition server observed duplicate submission, wrong lookup, or missing cleanup")
    return errors


def check_composition_fixture(manifest, case, expect):
    try:
        endpoint = urlsplit(case["setup"]["ready_url"])
        if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or endpoint.port is None:
            raise ValueError("fixture oracle must be on IPv4 loopback")
        with urlopen(f"http://127.0.0.1:{endpoint.port}/fixture/observations", timeout=3) as response:
            observations = json.load(response)
    except (KeyError, OSError, ValueError):
        return ["composition fixture observations unavailable"]
    return check_composition_contract(manifest, expect.get("composition_stage"), observations)
