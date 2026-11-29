import copy
import tempfile
import unittest
from pathlib import Path

from protocol.v2.e2e_protocol import ProtocolError, save_manifest, validate_manifest
from tests.test_composition_policy import composition_manifest


def resilience_manifest():
    manifest = composition_manifest()
    target = manifest["systems"][1]["target"]
    target.update(tier="local", endpoint_refs=["http://127.0.0.1:43176"])
    profile = {
        "journey_kind": "composition", "journey_id": "journey-checkout",
        "run_id": manifest["run"]["id"], "baseline_run_id": "run-baseline",
        "fixture_version": "1.0", "environment_id": "fixture-run", "gate_id": "fixture-gate",
        "operation_id": "operation-outage", "authorization_ref": "authorize-outage",
        "target_ref": target["endpoint_refs"][0], "checkout_unit_id": "unit-checkout",
        "lookup_unit_id": "unit-lookup", "system_id": "system-fulfillment",
        "hypothesis": "Fulfillment recovers for the one submitted order.",
        "fault_class": "dependency", "capability": "fulfillment-availability",
        "controller_version": "1.0", "route": "fulfillment-order-read",
        "duration_seconds": 8, "activate_before": 105, "restore_before": 130,
        "recovery_before": 140, "rollback_policy": "restore-and-probe",
        "state": {"status": "pending", "events": []},
    }
    manifest["extensions"].append({
        "id": "extension-resilience", "namespace": "e2e.resilience", "version": "1.0",
        "owner": "e2e-testing", "data": profile,
    })
    manifest["authorizations"] = [{
        **{key: profile[key] for key in (
            "environment_id", "gate_id", "operation_id", "capability", "route",
            "duration_seconds", "activate_before", "restore_before", "run_id",
            "target_ref", "system_id", "controller_version",
        )},
        "id": "authorize-outage", "tier": "local", "status": "approved",
        "rollback_policy": "restore-and-probe",
    }]
    return manifest


def append_event(manifest, phase, *, at=100):
    profile = manifest["extensions"][-1]["data"]
    entry = {
        "id": f"evidence-{phase}", "resilience_phase": phase, "at": at,
        "manifest_revision_consumed": manifest["run"]["revision"],
        **{key: profile[key] for key in (
            "operation_id", "environment_id", "gate_id", "capability", "controller_version",
            "run_id", "journey_id",
        )},
    }
    manifest["evidence"].append(entry)
    profile["state"]["events"].append(entry["id"])
    profile["state"]["status"] = "running"


class ResiliencePolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "manifest.json"

    def test_typed_profile_and_declared_fault_classes(self):
        manifest = resilience_manifest()
        for fault in ("node", "process", "network", "dependency", "resource-pressure"):
            candidate = copy.deepcopy(manifest)
            candidate["extensions"][-1]["data"]["fault_class"] = fault
            self.assertEqual(validate_manifest(candidate), [], fault)
        manifest["extensions"][-1]["data"]["fault_class"] = "unknown"
        self.assertTrue(validate_manifest(manifest))

    def test_default_store_requires_exact_target_capability_and_grant(self):
        save_manifest(self.path, resilience_manifest(), None)
        for field, value in (
            ("controller_version", "2.0"), ("target_ref", "http://127.0.0.1:9999"),
            ("duration_seconds", 31), ("capability", "arbitrary"),
            ("authorization_ref", "wrong"), ("route", "checkout"),
        ):
            candidate = resilience_manifest()
            candidate["extensions"][-1]["data"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ProtocolError, "resilience|duration_seconds is above maximum"):
                save_manifest(self.path.with_name(field), candidate, None)
        candidate = resilience_manifest()
        candidate["systems"][1]["target"]["tier"] = "production"
        with self.assertRaisesRegex(ProtocolError, "resilience"):
            save_manifest(self.path.with_name("prod"), candidate, None)

    def test_rejects_forged_success_and_out_of_order_phase(self):
        for phase in ("restored", None):
            candidate = resilience_manifest()
            if phase:
                append_event(candidate, phase)
            else:
                candidate["extensions"][-1]["data"]["state"]["status"] = "verified"
            with self.subTest(phase=phase), self.assertRaisesRegex(ProtocolError, "resilience"):
                save_manifest(self.path, candidate, None)

    def test_profile_cannot_be_removed_or_rearmed_after_baseline(self):
        manifest = save_manifest(self.path, resilience_manifest(), None)
        append_event(manifest, "baseline")
        manifest["evidence"][-1].update(
            baseline_run_id="run-baseline", baseline_order_id="order-baseline",
            baseline_environment_id="baseline-fixture", fixture_version="1.0",
            controller_generation_id="generation-test",
        )
        manifest = save_manifest(self.path, manifest, manifest["run"]["revision"])
        for change in ("remove", "reset"):
            candidate = copy.deepcopy(manifest)
            if change == "remove":
                candidate["extensions"].pop()
            else:
                candidate["extensions"][-1]["data"]["state"] = {"status": "pending", "events": []}
            with self.subTest(change=change), self.assertRaisesRegex(ProtocolError, "resilience"):
                save_manifest(self.path, candidate, candidate["run"]["revision"])
