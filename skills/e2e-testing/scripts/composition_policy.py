"""Topology validation for the orchestrator's registered composition extension."""

from collections import deque
from math import isfinite


NAMESPACE = "e2e.composition"


def _state_errors(manifest, graph, units, execution_units):
    state = graph["state"]
    if set(state) - {"deadline", "units", "cleanup", "abandoned", "blocked_by"}:
        return ["unknown state field"]
    blocked = state.get("blocked_by", {})
    if not isinstance(blocked, dict) or any(
        unit_id not in units or not isinstance(parents, list)
        or any(not isinstance(parent, str) or parent not in units for parent in parents)
        for unit_id, parents in blocked.items()
    ):
        return ["invalid blocked dependencies"]
    if "abandoned" in state and type(state["abandoned"]) is not bool:
        return ["invalid abandonment"]
    deadline = state.get("deadline")
    if "deadline" in state and (type(deadline) not in (int, float) or not isfinite(deadline)):
        return ["invalid deadline"]
    records, cleanup = state.get("units", {}), state.get("cleanup", {})
    if not isinstance(records, dict) or not isinstance(cleanup, dict) or set(records) - units.keys():
        return ["invalid state records"]
    attempts = {attempt["id"]: attempt for attempt in manifest["attempts"]}
    evidence = {item["id"]: item for item in manifest["evidence"]}
    errors = []
    for unit_id, record in records.items():
        if not isinstance(record, dict) or set(record) - {"status", "attempt_ids", "outputs", "evidence_id"}:
            errors.append(f"invalid state for {unit_id}")
            continue
        status, ids = record.get("status"), record.get("attempt_ids")
        if (status not in ("pending", "claimed", "passed", "retryable", "failed", "unresolved")
                or not isinstance(ids, list) or not all(isinstance(key, str) for key in ids)
                or len(set(ids)) != len(ids) or len(ids) > units[unit_id]["attempt_limit"]
                or bool(ids) == (status == "pending") or (ids and deadline is None)):
            errors.append(f"invalid attempt state for {unit_id}")
            continue
        expected = {
            "execution_unit_id": unit_id, "journey_id": graph["journey_id"],
            "system_id": execution_units[unit_id]["system_id"],
            "operation_id": f"{manifest['run']['id']}:{graph['journey_id']}:{unit_id}",
        }
        if any(any(attempts.get(key, {}).get(field) != value for field, value in expected.items()) for key in ids):
            errors.append(f"unbound attempt for {unit_id}")
        if status in ("pending", "claimed"):
            continue
        identity = record.get("evidence_id")
        item = evidence.get(identity, {}) if isinstance(identity, str) else {}
        if any(item.get(field) != value for field, value in {
            "run_id": manifest["run"]["id"], "journey_id": graph["journey_id"], "unit_id": unit_id,
            "system_id": expected["system_id"], "check_ids": units[unit_id]["check_ids"],
            "attempt_id": ids[-1], "outcome": status, "phase": "verify",
            "manifest_revision_consumed": attempts.get(ids[-1], {}).get("manifest_revision_consumed"),
            "scope_digest": attempts.get(ids[-1], {}).get("scope_digest"),
            "outputs": record.get("outputs"),
        }.items()):
            errors.append(f"unbound result for {unit_id}")
        inputs, dependencies = {}, {}
        for edge in graph["edges"]:
            if edge["successor"] != unit_id:
                continue
            upstream = records.get(edge["predecessor"], {})
            if not isinstance(upstream, dict) or upstream.get("status") != "passed":
                errors.append(f"missing completed dependency for {unit_id}")
                continue
            dependencies[edge["predecessor"]] = upstream.get("evidence_id")
            outputs = upstream.get("outputs")
            for binding in edge["bindings"]:
                if not isinstance(outputs, dict) or binding["output"] not in outputs:
                    errors.append(f"missing bound output for {unit_id}")
                else:
                    inputs[binding["input"]] = outputs[binding["output"]]
        if item.get("inputs") != inputs or item.get("dependency_evidence") != dependencies:
            errors.append(f"result has invalid dependency bindings for {unit_id}")
    expected_actions = {action_id for unit in units.values() for action_id in unit["cleanup_refs"]}
    for action_id, outcome in cleanup.items():
        if action_id not in expected_actions or outcome not in ("claimed", "passed", "unresolved"):
            errors.append(f"invalid cleanup state for {action_id}")
        if outcome == "passed" and not any(
            item.get("action_id") == action_id and item.get("phase") == "cleanup"
            and item.get("outcome") == "passed" and item.get("run_id") == manifest["run"]["id"]
            and item.get("journey_id") == graph["journey_id"]
            and attempts.get(item.get("attempt_id"), {}).get("action_id") == action_id
            for item in evidence.values()
        ):
            errors.append(f"unbound cleanup result for {action_id}")
    journey = next(item for item in manifest["journeys"] if item["id"] == graph["journey_id"])
    run_verified = manifest["run"].get("status") == "verified"
    if run_verified or journey.get("status") == "verified":
        if (not run_verified or journey.get("status") != "verified"
                or state.get("abandoned")
                or any(not isinstance(records.get(unit_id), dict) or records[unit_id].get("status") != "passed"
                       for unit_id in units)
                or any(cleanup.get(action_id) != "passed" for action_id in expected_actions)):
            errors.append("verified aggregate requires all selected results and cleanup")
    return errors


def validate_composition_update(existing: dict, candidate: dict) -> list[str]:
    """Keep reserved operations and their terminal evidence across revisions."""
    old = next((item for item in existing["extensions"] if item["namespace"] == NAMESPACE), None)
    if old is None or not old["data"]["state"].get("deadline"):
        return []
    new = next((item for item in candidate["extensions"] if item["namespace"] == NAMESPACE), None)
    if new is None or any(new.get(key) != old.get(key) for key in ("id", "owner", "version")):
        return ["composition cannot be removed or replaced after dispatch"]
    before, after = old["data"], new["data"]
    if {key: value for key, value in before.items() if key != "state"} != {
        key: value for key, value in after.items() if key != "state"
    }:
        return ["composition topology cannot change after dispatch"]
    old_state, new_state = before["state"], after["state"]
    if old_state["deadline"] != new_state.get("deadline"):
        return ["composition deadline cannot change after dispatch"]
    if old_state.get("abandoned") and not new_state.get("abandoned"):
        return ["composition abandonment cannot be undone"]
    for unit_id, record in old_state["units"].items():
        updated = new_state.get("units", {}).get(unit_id, {})
        attempts = record["attempt_ids"]
        if updated.get("attempt_ids", [])[:len(attempts)] != attempts:
            return ["composition attempts cannot be removed"]
        previous, status = record["status"], updated.get("status")
        allowed = {
            "pending": {"pending", "claimed"}, "retryable": {"retryable", "claimed"},
            "claimed": {"claimed", "passed", "unresolved", "failed", "retryable"},
        }.get(previous, {previous})
        if status not in allowed:
            return ["composition cannot reset an existing claim"]
        if previous in {"passed", "unresolved", "failed"} and updated != record:
            return ["composition terminal result cannot change"]
    for action_id, status in old_state.get("cleanup", {}).items():
        allowed = {"claimed", "passed", "unresolved"} if status == "claimed" else {status}
        if new_state.get("cleanup", {}).get(action_id) not in allowed:
            return ["composition cleanup cannot be reset"]
    return []


def validate_composition_policy(manifest: dict) -> list[str]:
    """Validate graph semantics after core and registered schema validation."""
    extensions = [item for item in manifest["extensions"] if item["namespace"] == NAMESPACE]
    if len(extensions) != 1:
        return ["composition requires exactly one extension"]
    graph = extensions[0]["data"]
    journey_id = graph["journey_id"]
    journeys = {item["id"] for item in manifest["journeys"]}
    systems = {item["id"]: item for item in manifest["systems"]}
    execution_units = {item["id"]: item for item in manifest["execution_units"]}
    checks = {item["id"]: item for item in manifest["checks"]}
    actions = {item["id"]: item for item in manifest["actions"]}
    approvals = {item["id"] for item in manifest["authorizations"]}
    units = {unit["unit_id"]: unit for unit in graph["units"]}
    errors = []
    if journey_id not in journeys:
        errors.append("unknown journey")
    if len(units) != len(graph["units"]):
        errors.append("duplicate unit")
    ports = {}
    for unit_id, node in units.items():
        unit = execution_units.get(unit_id)
        if unit is None:
            errors.append(f"unknown unit {unit_id}")
        else:
            boundary = systems[unit["system_id"]]["boundary"]
            if boundary["status"] != "declared" or not boundary["public_interfaces"]:
                errors.append(f"unit {unit_id} requires a declared public boundary")
        for field in ("check_ids", "authorization_refs", "cleanup_refs"):
            if len(set(node[field])) != len(node[field]):
                errors.append(f"duplicate {field} in {unit_id}")
        for check_id in node["check_ids"]:
            check = checks.get(check_id, {})
            if check.get("journey_id") != journey_id or check.get("execution_unit_id") != unit_id:
                errors.append(f"check {check_id} is outside the unit or journey")
        if set(node["authorization_refs"]) - approvals:
            errors.append(f"unknown authorization in {unit_id}")
        for action_id in node["cleanup_refs"]:
            if journey_id not in actions.get(action_id, {}).get("journey_ids", []):
                errors.append(f"cleanup {action_id} is outside the journey")
        if node["replay"] == "never" and node["attempt_limit"] != 1:
            errors.append(f"non-repeatable unit {unit_id} must allow exactly one attempt")
        for direction in ("inputs", "outputs"):
            declarations = node[direction]
            ports[unit_id, direction] = {port["name"]: port["type"] for port in declarations}
            if len(ports[unit_id, direction]) != len(declarations):
                errors.append(f"duplicate {direction} in {unit_id}")

    successors = {unit_id: set() for unit_id in units}
    incoming = dict.fromkeys(units, 0)
    bindings = set()
    for edge in graph["edges"]:
        source, destination = edge["predecessor"], edge["successor"]
        if source not in units or destination not in units:
            errors.append("dependency references an unknown unit")
            continue
        if destination in successors[source]:
            errors.append("duplicate dependency")
        else:
            successors[source].add(destination)
            incoming[destination] += 1
        for binding in edge["bindings"]:
            output_type = ports[source, "outputs"].get(binding["output"])
            input_type = ports[destination, "inputs"].get(binding["input"])
            key = destination, binding["input"]
            if key in bindings:
                errors.append("duplicate input binding")
            if output_type is None or input_type is None or output_type != input_type:
                errors.append("unresolved or incompatible input binding")
            bindings.add(key)
    for unit_id in units:
        if any((unit_id, name) not in bindings for name in ports[unit_id, "inputs"]):
            errors.append(f"unbound input in {unit_id}")

    ready = deque(unit_id for unit_id, degree in incoming.items() if not degree)
    visited = 0
    while ready:
        visited += 1
        for successor in successors[ready.popleft()]:
            incoming[successor] -= 1
            if incoming[successor] == 0:
                ready.append(successor)
    if visited != len(units):
        errors.append("dependency cycle")
    if not errors:
        errors.extend(_state_errors(manifest, graph, units, execution_units))
    return [f"composition: {error}" for error in errors]
