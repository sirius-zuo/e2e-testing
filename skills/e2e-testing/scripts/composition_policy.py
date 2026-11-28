"""Topology validation for the orchestrator's registered composition extension."""

from collections import deque


NAMESPACE = "e2e.composition"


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
    return [f"composition: {error}" for error in errors]
