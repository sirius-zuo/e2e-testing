"""Durable orchestration of selected Protocol 2 surface checks."""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import math
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

if __package__:
    from . import e2e_protocol as protocol
else:
    spec = importlib.util.spec_from_file_location(
        "_composition_protocol", Path(__file__).with_name("e2e_protocol.py")
    )
    protocol = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(protocol)


RESULT_BINDING = (
    "run_id", "journey_id", "unit_id", "system_id", "attempt_id",
    "manifest_revision_consumed", "check_ids", "inputs", "dependency_evidence",
)
PORT_TYPES = {"string": str, "integer": int, "boolean": bool}


def _by_id(manifest, collection):
    return {item["id"]: item for item in manifest[collection]}


def _graph(manifest):
    errors = protocol.validate_manifest(manifest)
    if not errors:
        errors = protocol.validate_run_policy(manifest)
    if errors:
        raise protocol.ProtocolError("invalid composition: " + "; ".join(errors))
    for entry in manifest["extensions"]:
        if entry["namespace"] == "e2e.composition":
            return entry["data"]
    raise protocol.ProtocolError("composition extension is required")


def _revision_save(path, manifest):
    return protocol.save_manifest(path, manifest, manifest["run"]["revision"])


def _authorized(manifest, unit, node, system, now):
    tier = system["target"]["tier"]
    if tier == "unspecified":
        return False
    if node["replay"] == "never" and (tier == "production" or not node["authorization_refs"]):
        return False
    if node["replay"] == "never":
        mutation = system["target"]["mutation_policy"]
        if not mutation["namespace_ref"] or unit["capability"] not in mutation["allowed_classes"]:
            return False
    if tier in {"staging", "production"} and not node["authorization_refs"]:
        return False
    for ref in node["authorization_refs"]:
        approval = _by_id(manifest, "authorizations").get(ref, {})
        if any(approval.get(key) != value for key, value in {
            "unit_id": unit["id"], "system_id": system["id"], "target_tier": tier,
            "capability": unit["capability"], "status": "approved",
        }.items()):
            return False
        try:
            expiration = datetime.fromisoformat(approval["expires_at"])
            if expiration.utcoffset() is None or expiration.timestamp() <= now:
                return False
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return False
    return True


def _action_approval(manifest, graph, node, unit, system, action_id, now):
    action = _by_id(manifest, "actions")[action_id]
    approval = action.get("authorization_ref")
    if (action.get("system_id") != system["id"] or action.get("execution_unit_id") != unit["id"]
            or graph["journey_id"] not in action["journey_ids"] or not isinstance(approval, str)):
        return None
    if _authorized(manifest, {**unit, "capability": action["capability"]},
                   {**node, "replay": "never", "authorization_refs": [approval]}, system, now):
        return approval
    return None


def _scope_digest(manifest, node, unit, system):
    checks = _by_id(manifest, "checks")
    actions = _by_id(manifest, "actions")
    extension = _by_id(manifest, "extensions").get(unit.get("extension_id"))
    meaningful = lambda record: {key: value for key, value in record.items() if key != "status"}
    snapshot = [
        system, meaningful(unit), node, extension,
        [meaningful(checks[key]) for key in node["check_ids"]],
        [{key: value for key, value in actions[action].items()
          if key not in {"status", "authorization_ref"}} for action in node["cleanup_refs"]],
    ]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _ancestor_scope_changed(manifest, graph, consumer_id):
    units = _by_id(manifest, "execution_units")
    systems = _by_id(manifest, "systems")
    attempts = _by_id(manifest, "attempts")
    records = graph["state"]["units"]
    nodes = {node["unit_id"]: node for node in graph["units"]}
    predecessors = {unit_id: [] for unit_id in nodes}
    for edge in graph["edges"]:
        predecessors[edge["successor"]].append(edge["predecessor"])
    remaining = list(predecessors[consumer_id])
    seen = set()
    while remaining:
        unit_id = remaining.pop()
        if unit_id in seen:
            continue
        seen.add(unit_id)
        state = records.get(unit_id, {})
        if state.get("status") != "passed":
            return True
        unit = units[unit_id]
        claim = attempts[state["attempt_ids"][-1]]
        if claim.get("scope_digest") != _scope_digest(manifest, nodes[unit_id], unit, systems[unit["system_id"]]):
            return True
        remaining.extend(predecessors[unit_id])
    return False


def _scope(manifest, graph, node, attempt_id, revision):
    unit = _by_id(manifest, "execution_units")[node["unit_id"]]
    system = _by_id(manifest, "systems")[unit["system_id"]]
    state = graph["state"]["units"]
    inputs, sources = {}, {}
    for edge in graph["edges"]:
        if edge["successor"] == unit["id"]:
            origin = state[edge["predecessor"]]
            sources[edge["predecessor"]] = origin["evidence_id"]
            for binding in edge["bindings"]:
                inputs[binding["input"]] = origin["outputs"][binding["output"]]
    return {
        "run_id": manifest["run"]["id"], "journey_id": graph["journey_id"],
        "unit_id": unit["id"], "system_id": system["id"], "attempt_id": attempt_id,
        "manifest_revision_consumed": revision, "check_ids": node["check_ids"],
        "surface": unit["surface"], "capability": unit["capability"],
        "system": system, "inputs": inputs, "dependency_evidence": sources,
        "checks": [_by_id(manifest, "checks")[check_id] for check_id in node["check_ids"]],
        "authorization_refs": node["authorization_refs"],
        "authorizations": [_by_id(manifest, "authorizations")[ref] for ref in node["authorization_refs"]],
        "surface_extension": _by_id(manifest, "extensions").get(unit.get("extension_id")),
        "scope_digest": _scope_digest(manifest, node, unit, system),
        "deadline": graph["state"]["deadline"],
    }


def _resources(manifest, unit, system):
    target = system["target"]
    resources = {("system", system["id"])}
    resources.update(("endpoint", ref) for ref in target["endpoint_refs"])
    if not target["endpoint_refs"]:
        resources.add(("scope", "undeclared-endpoint"))
    if (namespace := target["mutation_policy"].get("namespace_ref")):
        resources.add(("mutation", namespace))
    if (session := unit.get("session_ref")):
        resources.add(("session", session))
    if unit["surface"] in {"desktop", "mobile"}:
        extension = _by_id(manifest, "extensions").get(unit.get("extension_id"), {})
        profiles = extension.get("data", {}).get("lifecycle_profiles", [])
        field = "session_id" if unit["surface"] == "desktop" else "target_id"
        declared = {profile[field] for profile in profiles
                    if profile.get("execution_unit_id") == unit["id"] and profile.get(field)}
        if not declared:
            resources.add(("scope", "unresolved-isolation"))
        resources.update(("session" if field == "session_id" else "device", ref) for ref in declared)
    return resources


def _handoff(manifest, graph, unit_id, reason):
    identity = f"handoff-{graph['journey_id']}-{unit_id}-{reason}"
    if identity not in _by_id(manifest, "handoffs"):
        manifest["handoffs"].append({
            "id": identity, "journey_ids": [graph["journey_id"]],
            "execution_unit_id": unit_id, "reason": reason,
        })


def _outcome(request, result, node, accepted_outage):
    if not isinstance(result, dict) or any(result.get(key) != request[key] for key in RESULT_BINDING):
        return "unresolved", {}, "result binding mismatch"
    observation = result.get("observation")
    if not isinstance(observation, str) or not observation.strip():
        return "unresolved", {}, "missing observation"
    if result.get("outcome") == "timeout" and node["replay"] == "read-only-timeout":
        return "retryable", {}, observation
    if result.get("outcome") == "unavailable" and accepted_outage:
        return "retryable", {}, observation
    if result.get("outcome") != "passed":
        return ("unresolved" if node["replay"] == "never" else "failed"), {}, observation
    outputs = result.get("outputs")
    declared = {port["name"]: PORT_TYPES[port["type"]] for port in node["outputs"]}
    if not isinstance(outputs, dict) or set(outputs) != set(declared) or any(
        type(outputs[key]) is not kind or (kind is str and not outputs[key].strip())
        for key, kind in declared.items()
    ):
        return "unresolved", {}, "missing or invalid declared output"
    return "passed", outputs, observation


def _dispatch(dispatch, request):
    try:
        return dispatch(copy.deepcopy(request))
    except Exception:
        return None


def _finish_unit(manifest, graph, node, request, result, stale=False, accept_lookup=None):
    public_lookup = None
    if not stale and accept_lookup is not None and isinstance(result, dict):
        public_lookup = accept_lookup(request, result)
        if public_lookup is None:
            result = {**result, "outcome": "failed", "observation": "profile lookup evidence did not match its phase"}
    status, outputs, observation = (
        ("unresolved", {}, "selected scope changed during dispatch")
        if stale else _outcome(request, result, node, public_lookup is not None and public_lookup["status"] == 503)
    )
    state = graph["state"]["units"][node["unit_id"]]
    identity = f"evidence-{request['attempt_id']}"
    reported = result.get("outcome") if isinstance(result, dict) else None
    details = {"reported_outcome": reported} if status == "unresolved" and reported in ("passed", "failed", "timeout") else {}
    manifest["evidence"].append({
        "id": identity, **{key: request[key] for key in RESULT_BINDING},
        **details, "scope_digest": request["scope_digest"],
        "surface": request["surface"], "phase": "verify", "outcome": status,
        "observation": observation, "outputs": outputs,
        "reconciled_revision": manifest["run"]["revision"],
        **({"public_lookup": public_lookup} if public_lookup is not None else {}),
    })
    state.update(status=status, outputs=outputs, evidence_id=identity)
    if status == "passed":
        _by_id(manifest, "execution_units")[node["unit_id"]]["status"] = "verified"
        for check_id in node["check_ids"]:
            _by_id(manifest, "checks")[check_id]["status"] = "passed"
    elif status != "retryable":
        _handoff(manifest, graph, node["unit_id"], status)


def run_composition(path, dispatch, *, clock=None, abandon=False, _profile_step=None, _accept_lookup=None) -> dict:
    """Run one invocation, stopping retries at the next resume boundary."""
    path = Path(path)
    clock = clock or time.time
    with protocol._manifest_lock(path.with_name(path.name + ".composition")):
        return _run(path, dispatch, clock, abandon, _profile_step, _accept_lookup)


def _profile_selection(manifest, step, abandon):
    extensions = [entry["data"] for entry in manifest["extensions"] if entry["namespace"] == "e2e.resilience"]
    if not extensions and step is None:
        return None
    if len(extensions) != 1 or step is None:
        raise protocol.ProtocolError("resilience run requires the resilience coordinator")
    profile = extensions[0]
    evidence = _by_id(manifest, "evidence")
    phases = [evidence[ref]["resilience_phase"] for ref in profile["state"]["events"]]
    prior = phases[-1] if phases else None
    expected = {
        "checkout": "baseline", "outage": "active",
        "recovery": "rollback-verified", "cleanup": "recovered",
    }
    if step == "abort":
        if not abandon or ("activation-claimed" in phases and "rollback-verified" not in phases):
            raise protocol.ProtocolError("resilience abort requires rollback before composition cleanup")
    elif abandon or step not in expected or prior != expected[step]:
        raise protocol.ProtocolError("resilience dispatch is outside its durable phase")
    if step == "checkout":
        return {profile["checkout_unit_id"]}
    if step in {"outage", "recovery"}:
        return {profile["lookup_unit_id"]}
    return set()


def _cleanup(path, manifest, graph, dispatch, clock):
    states = graph["state"]["units"]
    records = graph["state"].setdefault("cleanup", {})
    actions = _by_id(manifest, "actions")
    units = _by_id(manifest, "execution_units")
    systems = _by_id(manifest, "systems")
    for node in graph["units"]:
        unit_id = node["unit_id"]
        if states[unit_id]["status"] != "passed":
            continue
        for action_id in node["cleanup_refs"]:
            if records.get(action_id) == "passed":
                continue
            if action_id in records:
                _handoff(manifest, graph, unit_id, "cleanup-unresolved")
                return manifest, "handoff-required"
            action = actions[action_id]
            unit = units[unit_id]
            system = systems[unit["system_id"]]
            approval = _action_approval(manifest, graph, node, unit, system, action_id, clock())
            if approval is None:
                _handoff(manifest, graph, unit_id, "cleanup-authorization-required")
                return manifest, "needs-authorization"
            request = _scope(
                manifest, graph, node, f"attempt-{uuid.uuid4()}", manifest["run"]["revision"] + 1
            )
            request.update(
                action_id=action_id, capability=action["capability"],
                inputs=states[unit_id]["outputs"], authorization_refs=[approval],
                authorizations=[_by_id(manifest, "authorizations")[approval]],
            )
            request.pop("deadline")
            records[action_id] = "claimed"
            manifest["attempts"].append({
                "id": request["attempt_id"], "execution_unit_id": unit_id,
                "journey_id": graph["journey_id"], "system_id": system["id"],
                "action_id": action_id, "phase": "cleanup",
                "manifest_revision_consumed": request["manifest_revision_consumed"],
            })
            manifest = _revision_save(path, manifest)
            result = _dispatch(dispatch, request)
            graph = _graph(manifest)
            records = graph["state"]["cleanup"]
            states = graph["state"]["units"]
            observation = result.get("observation") if isinstance(result, dict) else None
            passed = bool(
                isinstance(observation, str) and observation.strip()
                and result.get("action_id") == action_id and result.get("outcome") == "passed"
                and all(result.get(key) == request[key] for key in RESULT_BINDING)
            )
            records[action_id] = "passed" if passed else "unresolved"
            manifest["evidence"].append({
                "id": f"evidence-{request['attempt_id']}",
                **{key: request[key] for key in RESULT_BINDING},
                "phase": "cleanup", "action_id": action_id,
                "outcome": records[action_id], "observation": observation or "cleanup result unavailable",
            })
            if not passed:
                _handoff(manifest, graph, unit_id, "cleanup-unresolved")
            manifest = _revision_save(path, manifest)
            graph = _graph(manifest)
            records = graph["state"]["cleanup"]
            states = graph["state"]["units"]
            if not passed:
                return manifest, "handoff-required"
    return manifest, "verified"


def _run(path, dispatch, clock, abandon, profile_step, accept_lookup):
    manifest = protocol.load_manifest(path)
    graph = _graph(manifest)
    selected = _profile_selection(manifest, profile_step, abandon)
    if manifest["run"]["mode"] != "verify":
        raise protocol.ProtocolError("composition requires verify mode")
    units = graph["units"]
    attempted_here = set()
    while True:
        graph = _graph(manifest)
        run = manifest["run"]
        state = graph["state"]
        states = state.setdefault("units", {})
        for node in units:
            states.setdefault(node["unit_id"], {"status": "pending", "attempt_ids": []})
        if abandon:
            state["abandoned"] = True
        issued = sum(len(record["attempt_ids"]) for record in states.values())
        now = clock()
        remaining = run["attempt_budget"]["verification"] - issued
        expired = now >= state.get("deadline", float("inf"))
        batch = []
        authorization_blocked = False
        budget_blocked = False
        busy = set()
        scope_changed = False
        for node in units:
            unit_id = node["unit_id"]
            unit = _by_id(manifest, "execution_units")[unit_id]
            system = _by_id(manifest, "systems")[unit["system_id"]]
            if states[unit_id]["status"] in {"claimed", "unresolved"}:
                busy.update(_resources(manifest, unit, system))
            if states[unit_id]["status"] in {"passed", "retryable"}:
                previous = _by_id(manifest, "attempts")[states[unit_id]["attempt_ids"][-1]]
                if previous.get("scope_digest") != _scope_digest(manifest, node, unit, system):
                    _handoff(manifest, graph, unit_id, "saved-scope-changed")
                    scope_changed = True
        if scope_changed:
            run["status"] = "handoff-required"
            _by_id(manifest, "journeys")[graph["journey_id"]]["status"] = run["status"]
            return _revision_save(path, manifest)
        if run["status"] == "verified":
            return manifest
        for node in () if state.get("abandoned") else units:
            unit_id = node["unit_id"]
            record = states[unit_id]
            if selected is not None and unit_id not in selected:
                continue
            if record["status"] == "claimed":
                _handoff(manifest, graph, unit_id, "unresolved")
            if unit_id in attempted_here or record["status"] not in {"pending", "retryable"}:
                continue
            if any(states[edge["predecessor"]]["status"] != "passed"
                   for edge in graph["edges"] if edge["successor"] == unit_id):
                continue
            if expired or remaining <= 0 or len(record["attempt_ids"]) >= node["attempt_limit"]:
                budget_blocked = True
                continue
            unit = _by_id(manifest, "execution_units")[unit_id]
            system = _by_id(manifest, "systems")[unit["system_id"]]
            if (not _authorized(manifest, unit, node, system, now)
                    or (node["replay"] == "never" and (
                        not node["cleanup_refs"] or any(
                            _action_approval(manifest, graph, node, unit, system, ref, now) is None
                            for ref in node["cleanup_refs"]
                        )
                    ))):
                authorization_blocked = True
                _handoff(manifest, graph, unit_id, "authorization-required")
                continue
            resources = _resources(manifest, unit, system)
            unknown = ("scope", "unresolved-isolation")
            if busy & resources or (busy and (unknown in busy or unknown in resources)):
                continue
            busy.update(resources)
            attempt_id = f"attempt-{uuid.uuid4()}"
            state.setdefault("deadline", now + run["attempt_budget"]["wall_clock_seconds"])
            request = _scope(manifest, graph, node, attempt_id, run["revision"] + 1)
            record["status"] = "claimed"
            record["attempt_ids"].append(attempt_id)
            manifest["attempts"].append({
                "id": attempt_id, "execution_unit_id": unit_id,
                "journey_id": graph["journey_id"], "system_id": system["id"],
                "operation_id": f"{run['id']}:{graph['journey_id']}:{unit_id}",
                "scope_digest": request["scope_digest"],
                "manifest_revision_consumed": request["manifest_revision_consumed"],
            })
            batch.append((node, request))
            attempted_here.add(unit_id)
            remaining -= 1
            if len(batch) >= graph["max_parallel"]:
                break
        if not batch:
            blocked = {}
            for edge in graph["edges"]:
                if states[edge["predecessor"]]["status"] != "passed":
                    blocked.setdefault(edge["successor"], []).append(edge["predecessor"])
            state["blocked_by"] = blocked
            if state.get("abandoned") or (
                profile_step in (None, "cleanup") and all(record["status"] == "passed" for record in states.values())
            ):
                manifest, outcome = _cleanup(path, manifest, graph, dispatch, clock)
                graph = _graph(manifest)
                run = manifest["run"]
                if graph["state"].get("abandoned") and outcome == "verified":
                    outcome = "blocked"
            elif authorization_blocked:
                outcome = "needs-authorization"
            elif budget_blocked:
                outcome = "blocked"
            else:
                outcome = "handoff-required"
            run["status"] = outcome
            _by_id(manifest, "journeys")[graph["journey_id"]]["status"] = outcome
            return _revision_save(path, manifest)
        run["status"] = "verifying"
        manifest = _revision_save(path, manifest)
        if len(batch) == 1:
            results = [_dispatch(dispatch, batch[0][1])]
        else:
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                results = list(pool.map(lambda item: _dispatch(dispatch, item[1]), batch))
        for (node, request), result in zip(batch, results, strict=True):
            manifest = protocol.load_manifest(path)
            graph = _graph(manifest)
            current_node = next((item for item in graph["units"] if item["unit_id"] == request["unit_id"]), None)
            current_state = graph["state"].get("units", {}).get(request["unit_id"], {})
            if (current_node != node or current_state.get("status") != "claimed"
                    or current_state.get("attempt_ids", [])[-1:] != [request["attempt_id"]]):
                reported = result.get("outcome") if isinstance(result, dict) else None
                manifest["evidence"].append({
                    "id": f"diagnostic-{request['attempt_id']}",
                    **{key: request[key] for key in RESULT_BINDING},
                    "phase": "diagnostic", "reason": "claim changed during dispatch",
                    "reported_outcome": reported if reported in ("passed", "failed", "timeout") else "unknown",
                })
                manifest = _revision_save(path, manifest)
                continue
            stale = (
                _ancestor_scope_changed(manifest, graph, request["unit_id"])
                or _scope(manifest, graph, node, request["attempt_id"], request["manifest_revision_consumed"]) != request
            )
            _finish_unit(manifest, graph, node, request, result, stale, accept_lookup)
            manifest = _revision_save(path, manifest)


def _command_dispatcher(config_path):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("adapter configuration must be an object")
    for key, entry in config.items():
        if (not isinstance(entry, dict) or set(entry) != {"surface", "command", "timeout_seconds"}
                or entry["surface"] not in protocol.SURFACES
                or not isinstance(entry["command"], list) or not entry["command"]
                or not all(isinstance(arg, str) and arg for arg in entry["command"])
                or type(entry["timeout_seconds"]) not in (int, float)
                or not math.isfinite(entry["timeout_seconds"]) or entry["timeout_seconds"] <= 0):
            raise ValueError(f"invalid adapter configuration for {key}")

    def dispatch(request):
        key = request.get("action_id", request["unit_id"])
        entry = config.get(key)
        if entry is None or entry["surface"] != request["surface"]:
            return None
        timeout = entry["timeout_seconds"]
        if "deadline" in request:
            timeout = min(timeout, request["deadline"] - time.time())
            if timeout <= 0:
                return None
        try:
            completed = subprocess.run(
                entry["command"], input=json.dumps(request), text=True, capture_output=True,
                cwd=config_path.parent, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                **{key: request[key] for key in RESULT_BINDING},
                "outcome": "timeout", "observation": "selected adapter exceeded its deadline",
            }
        if completed.returncode:
            return None
        return json.loads(completed.stdout)

    return dispatch


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="saved Protocol 2 manifest")
    parser.add_argument("--adapters", type=Path, required=True, help="trusted local selected-check adapter config")
    parser.add_argument("--abandon", action="store_true", help="stop dispatch and perform authorized cleanup")
    args = parser.parse_args(argv)
    try:
        result = run_composition(args.manifest, _command_dispatcher(args.adapters.resolve()), abandon=args.abandon)
    except (OSError, ValueError, protocol.ProtocolError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["run"]["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
