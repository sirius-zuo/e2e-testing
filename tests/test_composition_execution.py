import importlib
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from protocol.v2.e2e_protocol import ProtocolError, load_manifest, save_manifest
from tests.test_composition_policy import composition_manifest


def runner():
    return importlib.import_module("skills.e2e-testing.scripts.composition").run_composition


def executable_manifest():
    manifest = composition_manifest()
    for system in manifest["systems"]:
        system["target"]["tier"] = "local"
    graph = manifest["extensions"][0]["data"]
    checkout = graph["units"][0]
    checkout["authorization_refs"] = ["authorize-checkout"]
    checkout["cleanup_refs"] = ["cleanup-order"]
    manifest["systems"][0]["target"]["mutation_policy"] = {
        "namespace_ref": "order-fixture", "allowed_classes": ["checkout", "remove-synthetic-order"],
    }
    manifest["authorizations"] = [{
        "id": "authorize-checkout", "system_id": "system-primary", "unit_id": "unit-checkout",
        "capability": "checkout", "status": "approved", "target_tier": "local",
        "expires_at": "2026-12-01T00:00:00Z",
    }, {
        "id": "authorize-cleanup", "system_id": "system-primary", "unit_id": "unit-checkout",
        "capability": "remove-synthetic-order", "status": "approved", "target_tier": "local",
        "expires_at": "2026-12-01T00:00:00Z",
    }]
    manifest["actions"] = [{
        "id": "cleanup-order", "capability": "remove-synthetic-order",
        "journey_ids": ["journey-checkout"], "system_id": "system-primary",
        "execution_unit_id": "unit-checkout", "authorization_ref": "authorize-cleanup",
    }]
    return manifest


def receipt(request, outcome="passed", outputs=None):
    return {
        **{key: request[key] for key in (
            "run_id", "journey_id", "unit_id", "system_id", "attempt_id",
            "manifest_revision_consumed", "check_ids", "inputs", "dependency_evidence",
        )},
        "outcome": outcome,
        "outputs": outputs or {},
        "observation": "Fixture observed the declared result",
    }


class CompositionExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "manifest.json"
        self.now = 1795824000.0

    def execute(self, dispatch, **options):
        explicit_cleanup = options.pop("explicit_cleanup", False)

        def scoped_dispatch(request):
            if request.get("action_id") and not explicit_cleanup:
                return {**receipt(request), "action_id": request["action_id"]}
            return dispatch(request)

        return runner()(self.path, scoped_dispatch, clock=lambda: self.now, **options)

    def test_resume_only_retries_lookup_with_saved_order(self):
        save_manifest(self.path, executable_manifest(), None)
        calls = []

        def dispatch(request):
            calls.append((request["unit_id"], request["inputs"]))
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return receipt(request, "timeout" if len(calls) == 2 else "passed")

        first = self.execute(dispatch)
        self.assertEqual(first["run"]["status"], "handoff-required")
        self.assertEqual(first["execution_units"][0]["status"], "verified")
        self.assertEqual(first, load_manifest(self.path))
        resumed = self.execute(dispatch)
        self.assertEqual(resumed["run"]["status"], "verified")
        self.assertEqual(calls, [
            ("unit-checkout", {}), ("unit-lookup", {"order_id": "order-42"}),
            ("unit-lookup", {"order_id": "order-42"}),
        ])
        self.assertEqual(len({attempt["id"] for attempt in resumed["attempts"] if not attempt.get("action_id")}), 3)

    def test_interrupted_checkout_cannot_be_dispatched_again(self):
        save_manifest(self.path, executable_manifest(), None)

        def interrupted(request):
            self.assertEqual(request["unit_id"], "unit-checkout")
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.execute(interrupted)
        resumed = self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))
        self.assertEqual(resumed["run"]["status"], "handoff-required")
        self.assertTrue(resumed["handoffs"])

    def test_foreign_result_cannot_release_checkout_dependency(self):
        save_manifest(self.path, executable_manifest(), None)

        def dispatch(request):
            self.assertEqual(request["unit_id"], "unit-checkout")
            return {**receipt(request, outputs={"order_id": "order-42"}), "run_id": "run-foreign"}

        self.assertNotEqual(self.execute(dispatch)["run"]["status"], "verified")
        self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))

    def test_expired_authorization_blocks_submission(self):
        manifest = executable_manifest()
        manifest["authorizations"][0]["expires_at"] = "2026-11-27T00:00:00Z"
        save_manifest(self.path, manifest, None)
        result = self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))
        self.assertEqual(result["run"]["status"], "needs-authorization")

    def test_shared_budget_does_not_reset_on_resume(self):
        manifest = executable_manifest()
        manifest["run"]["attempt_budget"]["verification"] = 2
        save_manifest(self.path, manifest, None)

        def dispatch(request):
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return receipt(request, "timeout")

        self.execute(dispatch)
        result = self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))
        self.assertEqual(result["run"]["status"], "blocked")

    def test_cleanup_waits_for_lookup_then_runs_once(self):
        manifest = executable_manifest()
        save_manifest(self.path, manifest, None)
        calls = []

        def dispatch(request):
            calls.append((request["unit_id"], request.get("action_id")))
            if request.get("action_id"):
                self.assertEqual(request["inputs"], {"order_id": "order-42"})
                self.assertEqual([item["id"] for item in request["authorizations"]], ["authorize-cleanup"])
                return {**receipt(request), "action_id": "cleanup-order"}
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return receipt(request, "timeout" if len(calls) == 2 else "passed")

        self.assertEqual(self.execute(dispatch, explicit_cleanup=True)["run"]["status"], "handoff-required")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.execute(dispatch, explicit_cleanup=True)["run"]["status"], "verified")
        self.assertEqual(calls, [
            ("unit-checkout", None), ("unit-lookup", None), ("unit-lookup", None),
            ("unit-checkout", "cleanup-order"),
        ])
        self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))

        for failed_cleanup in (False, True):
            with self.subTest(failed_cleanup=failed_cleanup):
                other = self.path.with_name(f"abandon-{failed_cleanup}.json")
                save_manifest(other, manifest, None)
                calls.clear()
                runner()(other, dispatch, clock=lambda: self.now)
                cleanup_calls = []

                def cleanup_only(request):
                    cleanup_calls.append(request.get("action_id"))
                    return {**receipt(request, "failed" if failed_cleanup else "passed"),
                            "action_id": "cleanup-order"}

                result = runner()(other, cleanup_only, clock=lambda: self.now, abandon=True)
                self.assertEqual(result["run"]["status"], "handoff-required" if failed_cleanup else "blocked")
                runner()(other, cleanup_only, clock=lambda: self.now)
                self.assertEqual(cleanup_calls, ["cleanup-order"])

    def test_resetting_claim_does_not_permit_second_submission(self):
        save_manifest(self.path, executable_manifest(), None)

        def interrupted(request):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.execute(interrupted)
        candidate = load_manifest(self.path)
        candidate["extensions"][0]["data"]["state"] = {}
        with self.assertRaisesRegex(ProtocolError, "composition"):
            save_manifest(self.path, candidate, candidate["run"]["revision"])
        self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))

    def test_deadline_includes_time_between_invocations(self):
        manifest = executable_manifest()
        manifest["run"]["attempt_budget"]["wall_clock_seconds"] = 10
        save_manifest(self.path, manifest, None)

        def dispatch(request):
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return receipt(request, "timeout")

        self.execute(dispatch)
        self.now += 11
        result = self.execute(lambda request: self.fail(f"unexpected dispatch: {request}"))
        self.assertEqual(result["run"]["status"], "blocked")

    def test_parallel_results_commit_across_revisions(self):
        manifest = executable_manifest()
        graph = manifest["extensions"][0]["data"]
        graph["max_parallel"] = 2
        graph["edges"].clear()
        graph["units"][1]["inputs"].clear()
        for system in manifest["systems"]:
            system["target"]["endpoint_refs"] = [system["id"]]
        save_manifest(self.path, manifest, None)
        barrier = threading.Barrier(2)

        def dispatch(request):
            barrier.wait(timeout=3)
            outputs = {"order_id": "order-42"} if request["unit_id"] == "unit-checkout" else {}
            return receipt(request, outputs=outputs)

        result = self.execute(dispatch)
        self.assertEqual(result["run"]["status"], "verified")
        evidence = result["evidence"]
        self.assertEqual(evidence[0]["manifest_revision_consumed"], evidence[1]["manifest_revision_consumed"])
        self.assertGreater(evidence[1]["reconciled_revision"], evidence[1]["manifest_revision_consumed"])

    def test_distinct_systems_sharing_endpoint_serialize(self):
        manifest = executable_manifest()
        graph = manifest["extensions"][0]["data"]
        graph["max_parallel"] = 2
        graph["edges"].clear()
        graph["units"][1]["inputs"].clear()
        for system in manifest["systems"]:
            system["target"]["endpoint_refs"] = ["shared-endpoint"]
        save_manifest(self.path, manifest, None)

        def dispatch(request):
            outputs = {"order_id": "order-42"} if request["unit_id"] == "unit-checkout" else {}
            return receipt(request, outputs=outputs)

        result = self.execute(dispatch)
        self.assertEqual(result["run"]["status"], "verified")
        revisions = [item["manifest_revision_consumed"] for item in result["attempts"]]
        self.assertLess(revisions[0], revisions[1])

    def test_rejects_result_after_approval_changes(self):
        save_manifest(self.path, executable_manifest(), None)

        def dispatch(request):
            self.assertEqual(request["unit_id"], "unit-checkout")
            changed = load_manifest(self.path)
            changed["authorizations"][0]["status"] = "revoked"
            save_manifest(self.path, changed, changed["run"]["revision"])
            return receipt(request, outputs={"order_id": "order-42"})

        result = self.execute(dispatch)
        self.assertEqual(result["run"]["status"], "handoff-required")
        self.assertNotEqual(result["execution_units"][0].get("status"), "verified")
        self.assertEqual(result["evidence"][-1]["outcome"], "unresolved")
        self.assertEqual(result["evidence"][-1]["reported_outcome"], "passed")

    def test_cannot_seed_completed_checkout_without_bound_evidence(self):
        manifest = executable_manifest()
        manifest["extensions"][0]["data"]["state"] = {
            "deadline": self.now + 60,
            "units": {"unit-checkout": {
                "status": "passed", "attempt_ids": ["attempt-fake"],
                "evidence_id": "evidence-fake", "outputs": {"order_id": "order-fake"},
            }},
        }
        with self.assertRaisesRegex(ProtocolError, "composition"):
            save_manifest(self.path, manifest, None)

    def test_portable_cli_exposes_resume_and_adapter_configuration(self):
        result = subprocess.run([
            sys.executable, "-I", "skills/e2e-testing/scripts/composition.py", "--help",
        ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--adapters", result.stdout)
        self.assertIn("--abandon", result.stdout)

    def test_selected_mobile_and_desktop_units_receive_only_bound_inputs(self):
        for surface in ("mobile", "desktop"):
            with self.subTest(surface=surface):
                manifest = executable_manifest()
                manifest["execution_units"][1]["surface"] = surface
                manifest["systems"][1]["primary_surface"] = surface
                path = self.path.with_name(surface + ".json")
                save_manifest(path, manifest, None)
                dispatched = []

                def dispatch(request):
                    if request.get("action_id"):
                        return {**receipt(request), "action_id": request["action_id"]}
                    dispatched.append((request["surface"], request["check_ids"], request["inputs"]))
                    outputs = {"order_id": "order-42"} if request["surface"] == "web" else {}
                    return receipt(request, outputs=outputs)

                self.assertEqual(runner()(path, dispatch, clock=lambda: self.now)["run"]["status"], "verified")
                self.assertEqual(dispatched, [
                    ("web", ["check-checkout"], {}),
                    (surface, ["check-lookup"], {"order_id": "order-42"}),
                ])

    def test_resume_refuses_changed_checkout_target(self):
        save_manifest(self.path, executable_manifest(), None)

        def dispatch(request):
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return receipt(request, "timeout")

        self.execute(dispatch)
        changed = load_manifest(self.path)
        changed["systems"][0]["target"]["endpoint_refs"] = ["replacement-endpoint"]
        save_manifest(self.path, changed, changed["run"]["revision"])
        calls = []
        result = self.execute(lambda request: calls.append(request), explicit_cleanup=True)
        self.assertEqual(calls, [])
        self.assertEqual(result["run"]["status"], "handoff-required")

    def test_inflight_lookup_cannot_pass_after_checkout_target_changes(self):
        save_manifest(self.path, executable_manifest(), None)
        calls = []

        def dispatch(request):
            calls.append(request["unit_id"])
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            changed = load_manifest(self.path)
            changed["systems"][0]["target"]["endpoint_refs"] = ["replacement-endpoint"]
            save_manifest(self.path, changed, changed["run"]["revision"])
            return receipt(request)

        result = self.execute(dispatch, explicit_cleanup=True)
        self.assertEqual(calls, ["unit-checkout", "unit-lookup"])
        self.assertEqual(result["execution_units"][0]["status"], "verified")
        self.assertNotEqual(result["execution_units"][1].get("status"), "verified")
        self.assertEqual(result["evidence"][-1]["reported_outcome"], "passed")
        self.assertEqual(result["evidence"][-1]["outcome"], "unresolved")

    def test_mutation_requires_declared_namespace_and_capability(self):
        manifest = executable_manifest()
        manifest["systems"][0]["target"]["mutation_policy"] = {"namespace_ref": None, "allowed_classes": []}
        save_manifest(self.path, manifest, None)
        calls = []
        result = self.execute(lambda request: calls.append(request))
        self.assertEqual(calls, [])
        self.assertEqual(result["run"]["status"], "needs-authorization")

    def test_lookup_receipt_cannot_substitute_another_order(self):
        save_manifest(self.path, executable_manifest(), None)

        def dispatch(request):
            if request["unit_id"] == "unit-checkout":
                return receipt(request, outputs={"order_id": "order-42"})
            return {**receipt(request), "inputs": {"order_id": "order-other"}}

        self.assertEqual(self.execute(dispatch)["run"]["status"], "handoff-required")

    def test_verified_run_label_requires_selected_evidence_and_cleanup(self):
        manifest = executable_manifest()
        manifest["run"]["status"] = "verified"
        with self.assertRaisesRegex(ProtocolError, "composition"):
            save_manifest(self.path, manifest, None)

    def test_shared_desktop_session_in_surface_profile_conflicts(self):
        resources = importlib.import_module(runner().__module__)._resources
        manifest = executable_manifest()
        first, second = manifest["execution_units"]
        systems = manifest["systems"]
        for unit, system in zip((first, second), systems, strict=True):
            unit["surface"] = "desktop"
            system["target"]["endpoint_refs"] = [system["id"]]
            manifest["extensions"].append({
                "id": unit["id"] + "-desktop", "namespace": "e2e.desktop",
                "data": {"lifecycle_profiles": [{"execution_unit_id": unit["id"], "session_id": "session-shared"}]},
            })
            unit["extension_id"] = unit["id"] + "-desktop"
        self.assertIn(("session", "session-shared"), resources(manifest, first, systems[0]) & resources(manifest, second, systems[1]))
