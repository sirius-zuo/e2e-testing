"""Run the declared V6 checkout profile using its disposable fixture controller."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import uuid
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from . import composition
else:
    import composition


protocol = composition.protocol
policy = protocol._load_sibling("resilience_policy")
CONTROLLER_ERRORS = (OSError, ValueError)


class ProfileRun:
    def __init__(self, path, baseline_path, controller, probe, dispatch, observe, clock):
        self.path = Path(path)
        self.baseline_path = Path(baseline_path)
        self.controller = controller
        self.probe = probe
        self.dispatch = dispatch
        self.observe = observe
        self.clock = clock
        self.reload(protocol.load_manifest(self.path))

    def reload(self, manifest):
        errors = protocol.validate_manifest(manifest)
        if not errors:
            errors = protocol.validate_run_policy(manifest)
        if errors:
            raise protocol.ProtocolError("invalid resilience manifest: " + "; ".join(errors))
        entries = [item["data"] for item in manifest["extensions"] if item["namespace"] == policy.NAMESPACE]
        if len(entries) != 1 or entries[0]["journey_kind"] != "composition" or manifest["run"]["mode"] != "verify":
            raise protocol.ProtocolError("resilience requires a declared composition in verify mode")
        self.manifest, self.profile = manifest, entries[0]
        self.state = self.profile["state"]
        evidence = composition._by_id(manifest, "evidence")
        self.events = {evidence[key]["resilience_phase"]: evidence[key] for key in self.state["events"]}

    def save(self):
        self.reload(protocol.save_manifest(self.path, self.manifest, self.manifest["run"]["revision"]))
        return self.manifest

    def event(self, phase, **details):
        identity = f"evidence-resilience-{uuid.uuid4()}"
        self.manifest["evidence"].append({
            "id": identity, "resilience_phase": phase,
            **{field: self.profile[field] for field in policy.IDENTITY_FIELDS},
            "at": self.clock(), "manifest_revision_consumed": self.manifest["run"]["revision"],
            **details,
        })
        self.state["events"].append(identity)
        self.state["status"] = "running"
        self.save()

    def terminal_intent(self, intent):
        if "terminal_intent" not in self.state:
            self.state["terminal_intent"] = intent
            self.save()

    def handoff(self, reason, revise=True):
        handoff_id = f"handoff-resilience-{self.profile['operation_id']}-{reason}"
        if handoff_id not in composition._by_id(self.manifest, "handoffs"):
            self.manifest["handoffs"].append({
                "id": handoff_id, "journey_ids": [self.profile["journey_id"]],
                "execution_unit_id": self.profile["lookup_unit_id"], "reason": reason,
            })
        if revise:
            self.state["status"] = "blocked"
        return self.save()

    def end(self, status):
        self.state["status"] = status
        return self.save()

    def matches(self, observation, *, operation=True):
        fields = {
            "environment_id": self.profile["environment_id"], "gate_id": self.profile["gate_id"],
            "tier": "local", "capability": self.profile["capability"],
            "version": self.profile["controller_version"], "route": self.profile["route"],
        }
        if operation:
            fields["operation_id"] = self.profile["operation_id"]
        if "baseline" in self.events:
            fields["generation_id"] = self.events["baseline"]["controller_generation_id"]
        return isinstance(observation, dict) and all(observation.get(key) == value for key, value in fields.items())

    def bound(self, event, expected, after=0):
        return (
            self.matches(event) and event.get("event") == expected
            and type(event.get("sequence")) is int and event["sequence"] > after
            and type(event.get("at")) in (int, float) and math.isfinite(event["at"])
        )

    def grant(self):
        result = {key: self.profile[key] for key in policy.GRANT_FIELDS}
        return {**result, "tier": "local", "version": self.profile["controller_version"],
                "generation_id": self.events["baseline"]["controller_generation_id"]}

    def composition(self, step, accept=None, abandon=False):
        self.reload(composition.run_composition(
            self.path, self.dispatch, clock=self.clock,
            abandon=abandon, _profile_step=step, _accept_lookup=accept,
        ))

    def selected_evidence(self, role):
        graph = next(item["data"] for item in self.manifest["extensions"] if item["namespace"] == "e2e.composition")
        unit_id = self.profile[f"{role}_unit_id"]
        record = graph["state"].get("units", {}).get(unit_id, {})
        return composition._by_id(self.manifest, "evidence").get(record.get("evidence_id"), {})

    def baseline(self, controller_generation_id):
        baseline = protocol.load_manifest(self.baseline_path)
        errors = protocol.validate_manifest(baseline)
        if not errors:
            errors = protocol.validate_run_policy(baseline)
        if (errors or baseline["run"]["id"] != self.profile["baseline_run_id"]
                or baseline["run"]["status"] != "verified"
                or any(item["namespace"] == policy.NAMESPACE for item in baseline["extensions"])):
            return False
        graphs = [item["data"] for item in baseline["extensions"] if item["namespace"] == "e2e.composition"]
        observations = self.observe("baseline")
        submissions = observations.get("submissions", [])
        if (len(graphs) != 1 or graphs[0]["journey_id"] != self.profile["journey_id"]
                or observations.get("fixture_version") != self.profile["fixture_version"]
                or observations.get("environment_id") in (None, self.profile["environment_id"])
                or len(submissions) != 1 or observations.get("cleanup") != submissions):
            return False
        order = submissions[0]
        checkout = [item for item in baseline["evidence"]
                    if item.get("phase") == "verify" and item.get("unit_id") == self.profile["checkout_unit_id"]]
        lookups = [item for item in baseline["evidence"]
                   if item.get("phase") == "verify" and item.get("unit_id") == self.profile["lookup_unit_id"]]
        public = observations.get("lookups", [])
        if not (len(checkout) == len(lookups) == len(public) == 1
                and checkout[0].get("outputs") == {"order_id": order}
                and lookups[0].get("inputs") == {"order_id": order}
                and public[0].get("order_id") == order and public[0].get("status") == 200):
            return False
        self.event("baseline", baseline_run_id=baseline["run"]["id"], baseline_order_id=order,
                   baseline_environment_id=observations["environment_id"], fixture_version=observations["fixture_version"],
                   controller_generation_id=controller_generation_id)
        return True

    def accept_lookup(self, request, result, expected_status, after, before=None, since=None):
        evidence = result.get("public_lookup")
        if (not self.bound(evidence, "lookup", after)
                or evidence.get("status") != expected_status
                or evidence.get("order_id") != request["inputs"].get("order_id")
                or evidence.get("order_id") != self.events["checkout"]["order_id"]
                or result.get("outcome") != ("unavailable" if expected_status == 503 else "passed")
                or evidence.get("gate_status") != expected_status
                or (expected_status == 200 and evidence.get("confirmed_order_id") != evidence.get("order_id"))
                or (before is not None and evidence["at"] >= before)
                or (since is not None and evidence["at"] < since)):
            return None
        return evidence

    def restore(self):
        try:
            if not self.matches(self.controller.discover(), operation=False):
                return False
            if ("restored" in self.events
                    and self.controller.inspect(self.profile["operation_id"]) != self.events["restored"]["controller"]):
                return False
        except CONTROLLER_ERRORS:
            return False
        if "restored" not in self.events:
            try:
                receipt = self.controller.restore(self.grant(), self.profile["operation_id"])
            except CONTROLLER_ERRORS:
                return False
            previous = self.events.get("outage-observed", self.events.get("active", {}))
            previous_public = previous.get("public_lookup", previous.get("controller", {}))
            if (not self.bound(receipt, "restored", previous_public.get("sequence", 0))
                    or receipt.get("state") != "healthy"
                    or receipt.get("reason") not in {"explicit", "expired", "never-applied"}
                    or ("active" in self.events and receipt.get("reason") == "never-applied")
                    or receipt["at"] > self.clock() or receipt["at"] > self.profile["restore_before"]):
                return False
            self.event("restored", controller=receipt)
        if "rollback-verified" not in self.events:
            restored = self.events["restored"]["controller"]
            try:
                observed = self.probe()
            except CONTROLLER_ERRORS:
                return False
            if (not self.bound(observed, "health", restored["sequence"])
                    or observed.get("status") != 200 or not restored["at"] <= observed["at"] <= self.clock()
                    or observed.get("gate_status") != 200 or observed.get("backend_ready") is not True
                    or "order_id" in observed):
                return False
            self.event("rollback-verified", public_health=observed)
        return True

    def activate(self):
        if self.clock() >= self.profile["activate_before"]:
            return False
        self.event("activation-claimed", initial_state="healthy", rollback_policy=self.profile["rollback_policy"],
                   controller_generation_id=self.events["baseline"]["controller_generation_id"])
        try:
            receipt = self.controller.activate(self.grant(), self.profile["operation_id"])
        except CONTROLLER_ERRORS:
            return False
        lease = receipt.get("lease_until") if isinstance(receipt, dict) else None
        if (not self.bound(receipt, "activated") or receipt.get("state") != "unavailable"
                or type(lease) not in (int, float) or not math.isfinite(lease)
                or not self.events["activation-claimed"]["at"] <= receipt["at"] <= self.clock() < lease
                or receipt["at"] >= self.profile["activate_before"]
                or lease > receipt["at"] + self.profile["duration_seconds"]
                or lease >= self.profile["restore_before"]):
            return False
        self.event("active", controller=receipt)
        self.composition("outage", lambda request, result: self.accept_lookup(
            request, result, 503, receipt["sequence"], lease, receipt["at"],
        ))
        evidence = self.selected_evidence("lookup")
        if evidence.get("outcome") != "retryable" or "public_lookup" not in evidence:
            return False
        self.event("outage-observed", lookup_evidence_id=evidence["id"], public_lookup=evidence["public_lookup"])
        return True

    def abort(self):
        if "checkout" in self.events and "activation-claimed" in self.events:
            if not self.restore():
                return self.handoff("rollback-unverified")
            if "cleanup" in self.events:
                return self.end("aborted")
            self.composition("abort", abandon=True)
            cleanup = [item for item in self.manifest["evidence"] if item.get("phase") == "cleanup"]
            if not cleanup or any(item.get("outcome") != "passed" for item in cleanup):
                return self.handoff("abort-cleanup-unverified")
            if "abort-cleanup" not in self.events:
                self.event("abort-cleanup", cleanup_evidence_refs=[item["id"] for item in cleanup])
        elif "checkout" in self.events:
            self.composition("abort", abandon=True)
        return self.end("failed" if self.state.get("terminal_intent") == "fail" else "aborted")

    def execute(self, abort):
        if self.state["status"] in {"aborted", "failed", "verified"}:
            return self.manifest
        if abort or ("activation-claimed" in self.events and "outage-observed" not in self.events):
            self.terminal_intent("abort")
        if self.state.get("terminal_intent"):
            return self.abort()
        if "activation-claimed" not in self.events:
            try:
                discovered = self.controller.discover()
                healthy = (self.matches(discovered, operation=False) and discovered.get("healthy") is True
                           and isinstance(discovered.get("generation_id"), str) and discovered["generation_id"]
                           and type(discovered.get("max_duration_seconds")) is int
                           and discovered["max_duration_seconds"] >= self.profile["duration_seconds"])
                if not healthy:
                    return self.handoff("controller-unavailable-or-out-of-scope")
                if "baseline" not in self.events and not self.baseline(discovered["generation_id"]):
                    return self.handoff("baseline-unverified")
            except CONTROLLER_ERRORS:
                return self.handoff("baseline-or-controller-unavailable")
            if "checkout" not in self.events:
                self.composition("checkout")
                checkout = self.selected_evidence("checkout")
                order = checkout.get("outputs", {}).get("order_id")
                if checkout.get("outcome") != "passed" or not order:
                    return self.handoff("checkout-unconfirmed")
                self.event("checkout", checkout_evidence_id=checkout["id"], order_id=order)
            if not self.activate():
                self.terminal_intent("fail")
                return self.abort()
        if not self.restore():
            return self.handoff("rollback-unverified")
        if "recovered" not in self.events:
            if self.clock() >= self.profile["recovery_before"]:
                return self.handoff("recovery-deadline-exceeded")
            probe = self.events["rollback-verified"]["public_health"]
            self.composition("recovery", lambda request, result: self.accept_lookup(
                request, result, 200, probe["sequence"], self.profile["recovery_before"], probe["at"],
            ))
            evidence = self.selected_evidence("lookup")
            if evidence.get("outcome") != "passed" or "public_lookup" not in evidence:
                return self.handoff("fulfillment-recovery-unverified")
            order = self.events["checkout"]["order_id"]
            observed = self.observe("fault")
            if (observed.get("environment_id") != self.profile["environment_id"] or
                    observed.get("submissions") != [order] or
                    observed.get("lookups") != [self.events["outage-observed"]["public_lookup"], evidence["public_lookup"]]):
                return self.handoff("fixture-observations-do-not-match")
            self.event("recovered", lookup_evidence_id=evidence["id"], public_lookup=evidence["public_lookup"],
                       order_id=order, submissions=observed["submissions"])
        if "cleanup" not in self.events:
            self.composition("cleanup")
            order = self.events["checkout"]["order_id"]
            observed = self.observe("fault")
            if self.manifest["run"]["status"] != "verified" or observed.get("cleanup") != [order]:
                return self.handoff("cleanup-unverified")
            self.event("cleanup", order_id=order, cleanup_evidence_refs=[
                item["id"] for item in self.manifest["evidence"] if item.get("phase") == "cleanup"
            ])
        return self.end("verified")


def run_resilience(path, baseline_path, controller, probe, dispatch, observe, *, abort=False, clock=None) -> dict:
    path = Path(path)
    with protocol._manifest_lock(path.with_name(path.name + ".resilience")):
        run = ProfileRun(path, baseline_path, controller, probe, dispatch, observe, clock or time.time)
        try:
            return run.execute(abort)
        except KeyboardInterrupt:
            run.reload(protocol.load_manifest(path))
            run.terminal_intent("abort")
            run.abort()
            raise


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FixtureClient:
    """Use the fixture-owned control channel and its separate public boundary."""

    def __init__(self, config_path, profile):
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or set(config) != {
            "public_origin", "control_origin", "control_credential_ref",
        }:
            raise ValueError("invalid disposable fixture configuration")
        self.public_origin = config["public_origin"]
        self.control_origin = config["control_origin"]
        if (self.public_origin != profile["target_ref"] or not policy._valid_origin(self.public_origin)
                or not policy._valid_origin(self.control_origin) or self.public_origin == self.control_origin):
            raise ValueError("fixture control and public origins must be distinct, local and in scope")
        ref = config["control_credential_ref"]
        if not isinstance(ref, str) or not ref or ref != Path(ref).name:
            raise ValueError("invalid control credential reference")
        credential = (config_path.parent / ref).resolve()
        if credential.parent != config_path.parent.resolve():
            raise ValueError("control credential must stay in the fixture state directory")
        self._authority = credential.read_text(encoding="utf-8").strip()
        if not self._authority:
            raise ValueError("control credential is empty")
        self.profile = profile
        self._opener = build_opener(ProxyHandler({}), _NoRedirect)

    def _request(self, path, *, control=False, method="GET", payload=None):
        origin = self.control_origin if control else self.public_origin
        headers = {"Authorization": f"Bearer {self._authority}"} if control else {}
        body = None if payload is None else json.dumps(payload).encode()
        with self._opener.open(Request(origin + path, data=body, headers=headers, method=method), timeout=3) as response:
            return json.load(response)

    def discover(self):
        return self._request("/discover", control=True)

    def _control(self, action, grant, operation_id):
        if (operation_id != self.profile["operation_id"]
                or any(grant.get(key) != self.profile[key] for key in policy.GRANT_FIELDS)):
            raise ValueError("controller operation is outside the original grant")
        return self._request(f"/{action}/{operation_id}", control=True, method="POST", payload=grant)

    def activate(self, grant, operation_id):
        return self._control("activate", grant, operation_id)

    def inspect(self, operation_id):
        if operation_id != self.profile["operation_id"]:
            raise ValueError("controller operation is outside the original grant")
        return self._request(f"/inspect/{operation_id}", control=True)

    def restore(self, grant, operation_id):
        return self._control("restore", grant, operation_id)

    def probe(self):
        return self._request("/health")

    def observe(self, label):
        return self._request("/fixture/resilience-observations")[label]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="saved Protocol 2 profile manifest")
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--adapters", type=Path, required=True)
    parser.add_argument("--fixture-config", type=Path, required=True)
    parser.add_argument("--abort", action="store_true", help="reconcile the claimed operation and restore")
    args = parser.parse_args(argv)
    try:
        manifest = protocol.load_manifest(args.manifest)
        errors = protocol.validate_manifest(manifest) or protocol.validate_run_policy(manifest)
        if errors:
            raise protocol.ProtocolError("invalid resilience manifest: " + "; ".join(errors))
        profile = next((item["data"] for item in manifest["extensions"] if item["namespace"] == policy.NAMESPACE), None)
        if profile is None or profile["journey_kind"] != "composition":
            raise protocol.ProtocolError("a declared fixture composition profile is required")
        client = FixtureClient(args.fixture_config.resolve(), profile)
        dispatch = composition._command_dispatcher(args.adapters.resolve())
        if not args.abort and not profile["state"]["events"] and profile["state"]["status"] in {"pending", "blocked"}:
            baseline = protocol.load_manifest(args.baseline)
            if baseline["run"]["id"] != profile["baseline_run_id"]:
                raise protocol.ProtocolError("baseline run does not match the profile")
            composition.run_composition(args.baseline, dispatch)
        final = run_resilience(
            args.manifest, args.baseline, client, client.probe, dispatch, client.observe, abort=args.abort,
        )
    except (OSError, ValueError, protocol.ProtocolError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(final, sort_keys=True))
    state = next(item["data"]["state"] for item in final["extensions"] if item["namespace"] == policy.NAMESPACE)
    return 0 if state["status"] in {"verified", "aborted"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
