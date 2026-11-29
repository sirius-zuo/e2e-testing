"""V6 coordinator and fixture acceptance through real Protocol 2 persistence."""

import copy
import importlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from evals.evaluate_result import evaluate
from evals.resilience_contract import check_resilience_contract

from protocol.v2.e2e_protocol import load_manifest, save_manifest, validate_run_policy
from tests.test_availability_gate import gate_class
from tests.test_composition_acceptance import COORDINATOR, FIXTURE, ROOT
from tests.test_composition_execution import executable_manifest, receipt, runner
from tests.test_resilience_policy import resilience_manifest


def resilience_runner():
    return importlib.import_module("skills.e2e-testing.scripts.resilience").run_resilience


class ResilienceCoordinatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "manifest.json"
        self.baseline = self.path.with_name("baseline.json")
        self.now = 100.0
        self.gate = gate_class()("fixture-run", "fixture-gate", clock=self.clock)
        self.observations = {
            label: {"environment_id": identity, "fixture_version": "1.0",
                    "submissions": [], "lookups": [], "cleanup": []}
            for label, identity in (("baseline", "baseline-fixture"), ("fault", "fixture-run"))
        }
        baseline = executable_manifest()
        save_manifest(self.baseline, baseline, None)
        runner()(self.baseline, lambda request: self.dispatch(request, "baseline"), clock=self.clock)
        manifest = executable_manifest()
        fault = resilience_manifest()
        extension = fault["extensions"][-1]
        profile = extension["data"]
        profile.update(run_id=manifest["run"]["id"], baseline_run_id=baseline["run"]["id"])
        manifest["authorizations"].append({**fault["authorizations"][0], "run_id": manifest["run"]["id"]})
        manifest["systems"][1]["target"]["endpoint_refs"] = [profile["target_ref"]]
        manifest["extensions"].append(extension)
        save_manifest(self.path, manifest, None)

    def clock(self):
        return self.now

    def dispatch(self, request, label="fault"):
        observations = self.observations[label]
        order = "order-fault" if label == "fault" else "order-baseline"
        if request.get("action_id"):
            observations["cleanup"].append(request["inputs"]["order_id"])
            return {**receipt(request), "action_id": request["action_id"]}
        if request["unit_id"] == "unit-checkout":
            observations["submissions"].append(order)
            return receipt(request, outputs={"order_id": order})
        if label == "baseline":
            observed = {"status": 200, "order_id": request["inputs"]["order_id"]}
        else:
            observed = self.gate.observe("lookup", request["inputs"]["order_id"],
                                         forward=lambda: (200, {"confirmed_order_id": order}))
        observations["lookups"].append(observed)
        return {**receipt(request, "unavailable" if observed["status"] == 503 else "passed"),
                "public_lookup": observed}

    def run_profile(self, *, abort=False, probe=None, controller=None, dispatch=None):
        return resilience_runner()(
            self.path, self.baseline, controller or self.gate,
            probe or (lambda: self.gate.observe("health", forward=lambda: (200, {"backend_ready": True}))),
            dispatch or self.dispatch, self.observations.__getitem__, clock=self.clock, abort=abort,
        )

    def test_profile_verifies_rollback_then_recovers_original_order(self):
        result = self.run_profile()
        self.assertEqual(result["extensions"][-1]["data"]["state"]["status"], "verified")
        self.assertEqual(result["run"]["status"], "verified")
        observed = self.observations["fault"]
        self.assertEqual(observed["submissions"], ["order-fault"])
        self.assertEqual([(x["status"], x["order_id"]) for x in observed["lookups"]],
                         [(503, "order-fault"), (200, "order-fault")])
        self.assertEqual(observed["cleanup"], ["order-fault"])
        self.assertEqual(len([attempt for attempt in result["attempts"] if not attempt.get("action_id")]), 3)
        self.assertEqual(self.observations["baseline"]["submissions"], ["order-baseline"])
        phases = [item["resilience_phase"] for item in result["evidence"] if "resilience_phase" in item]
        self.assertEqual(phases, [
            "baseline", "checkout", "activation-claimed", "active", "outage-observed",
            "restored", "rollback-verified", "recovered", "cleanup",
        ])

    def test_failed_probe_blocks_lookup_until_valid_rollback_probe(self):
        result = self.run_profile(probe=lambda: {**self.gate.observe("health"), "status": 503})
        self.assertEqual(result["extensions"][-1]["data"]["state"]["status"], "blocked")
        self.assertEqual(len(self.observations["fault"]["lookups"]), 1)
        self.assertEqual(self.observations["fault"]["cleanup"], [])
        self.assertTrue(any(item.get("reason") == "rollback-unverified" for item in result["handoffs"]))
        recovered = self.run_profile()
        self.assertEqual(recovered["extensions"][-1]["data"]["state"]["status"], "verified")
        self.assertEqual(self.observations["fault"]["submissions"], ["order-fault"])

    def test_resume_after_interrupted_apply_reconciles_without_activation_or_lookup(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                if applied:
                    self.setUp()
                actual_activate = self.gate.activate

                def interrupted(grant, operation_id):
                    if applied:
                        actual_activate(grant, operation_id)
                    raise SystemExit("simulated process exit")

                self.gate.activate = interrupted
                with self.assertRaises(SystemExit):
                    self.run_profile()
                self.gate.activate = actual_activate
                resumed = self.run_profile()
                self.assertEqual(resumed["extensions"][-1]["data"]["state"]["status"], "aborted")
                self.assertTrue(self.gate.discover()["healthy"])
                self.assertEqual(sum(event["event"] == "activated" for event in self.gate.history()), int(applied))
                self.assertEqual(self.observations["fault"]["submissions"], ["order-fault"])
                self.assertEqual(self.observations["fault"]["lookups"], [])

    def test_ordinary_v5_cannot_dispatch_a_profiled_run(self):
        with self.assertRaisesRegex(Exception, "resilience"):
            runner()(self.path, self.dispatch, clock=self.clock)
        self.assertFalse(load_manifest(self.path)["attempts"])

    def test_ordinary_unavailability_does_not_gain_a_retry(self):
        path = self.path.with_name("ordinary.json")
        save_manifest(path, executable_manifest(), None)
        calls = []

        def dispatch(request):
            calls.append(request["unit_id"])
            return (receipt(request, outputs={"order_id": "order-fault"})
                    if request["unit_id"] == "unit-checkout"
                    else receipt(request, "unavailable"))

        result = runner()(path, dispatch, clock=self.clock)
        self.assertEqual(result["evidence"][-1]["outcome"], "failed")
        runner()(path, dispatch, clock=self.clock)
        self.assertEqual(calls, ["unit-checkout", "unit-lookup"])

    def test_stale_rollback_probe_cannot_release_lookup(self):
        def stale_probe():
            return {**self.gate.observe("health"), "environment_id": "replacement-fixture"}

        result = self.run_profile(probe=stale_probe)
        self.assertEqual(result["extensions"][-1]["data"]["state"]["status"], "blocked")
        self.assertEqual(len(self.observations["fault"]["lookups"]), 1)

    def test_healthy_during_fault_fails_and_still_restores(self):
        def dispatch(request):
            result = self.dispatch(request)
            if request.get("action_id") is None and request["unit_id"] == "unit-lookup":
                return {**result, "outcome": "passed", "public_lookup": {**result["public_lookup"], "status": 200}}
            return result

        result = self.run_profile(dispatch=dispatch)
        self.assertEqual(result["extensions"][-1]["data"]["state"]["status"], "failed")
        self.assertTrue(self.gate.discover()["healthy"])
        self.assertEqual(len(self.observations["fault"]["lookups"]), 1)

    def test_verified_profile_requires_durable_public_health_proof(self):
        candidate = copy.deepcopy(self.run_profile())
        health = next(item for item in candidate["evidence"] if item.get("resilience_phase") == "rollback-verified")
        del health["public_health"]
        self.assertTrue(validate_run_policy(candidate))

    def test_verified_profile_rejects_contradictory_durable_submission_count(self):
        candidate = copy.deepcopy(self.run_profile())
        recovered = next(item for item in candidate["evidence"] if item.get("resilience_phase") == "recovered")
        recovered["submissions"].append(recovered["order_id"])
        self.assertTrue(validate_run_policy(candidate))

    def test_equal_looking_replacement_cannot_attest_rollback(self):
        def interrupted(*_):
            raise SystemExit("interrupted before apply")

        self.gate.activate = interrupted
        with self.assertRaises(SystemExit):
            self.run_profile()
        claimed = load_manifest(self.path)
        draft = copy.deepcopy(claimed)
        draft["extensions"].pop()
        with self.assertRaisesRegex(Exception, "resilience"):
            save_manifest(self.path, draft, claimed["run"]["revision"])
        replacement = gate_class()("fixture-run", "fixture-gate", clock=self.clock)
        resumed = self.run_profile(controller=replacement, probe=lambda: replacement.observe("health"))
        self.assertEqual(resumed["extensions"][-1]["data"]["state"]["status"], "blocked")
        self.assertFalse(replacement.history())
        self.assertEqual(self.observations["fault"]["cleanup"], [])

    def test_abort_after_persisted_recovery_runs_cleanup_and_closes(self):
        profile_class = importlib.import_module("skills.e2e-testing.scripts.resilience").ProfileRun
        save_event = profile_class.event

        def stop_after_recovery(run, phase, **fields):
            save_event(run, phase, **fields)
            if phase == "recovered":
                raise SystemExit("interrupted after recovery")

        with patch.object(profile_class, "event", stop_after_recovery), self.assertRaises(SystemExit):
            self.run_profile()
        resumed = self.run_profile(abort=True)
        self.assertEqual(resumed["extensions"][-1]["data"]["state"]["status"], "aborted")
        self.assertEqual(self.observations["fault"]["cleanup"], ["order-fault"])


@contextmanager
def real_fixture():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "fixture"
        shutil.copytree(FIXTURE, root)
        with subprocess.Popen([
            sys.executable, "resilience_fixture.py", "--port", "0",
            "--protocol", str(COORDINATOR.with_name("e2e_protocol.py")),
        ], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as process:
            try:
                ready = root / ".e2e/resilience-fixture.json"
                deadline = time.monotonic() + 10
                while not ready.exists():
                    if process.poll() is not None:
                        raise AssertionError(process.stderr.read())
                    if time.monotonic() >= deadline:
                        raise AssertionError("resilience fixture did not start")
                    time.sleep(.05)
                yield root, json.loads(ready.read_text())
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)


class ResilienceBrowserTests(unittest.TestCase):
    def invoke(self, root, *args):
        return subprocess.run([
            sys.executable, "resilience_fixture.py", "--run",
            "--coordinator", str(COORDINATOR.with_name("resilience.py")), *args,
        ], cwd=root, capture_output=True, text=True, timeout=35)

    def observed(self, setup):
        with urlopen(setup["public_origin"] + "/fixture/resilience-observations", timeout=3) as response:
            return json.load(response)

    def evaluation_case(self, root, setup, name):
        case = json.loads((ROOT / "evals/cases" / (name + ".json")).read_text())
        case["setup"]["ready_url"] = setup["public_origin"] + "/ready"
        case_path = root.parent / (name + ".json")
        case_path.write_text(json.dumps(case))
        return case_path

    def test_real_browser_order_recovers_only_after_verified_rollback(self):
        with real_fixture() as (root, setup):
            process = self.invoke(root)
            self.assertEqual(process.returncode, 0, process.stderr + process.stdout[-1000:])
            manifest = json.loads(process.stdout)
            observations = self.observed(setup)
            fault, baseline = observations["fault"], observations["baseline"]
            self.assertEqual(baseline["submissions"], ["order-101"])
            self.assertEqual(baseline["cleanup"], ["order-101"])
            self.assertEqual(fault["submissions"], ["order-1"])
            self.assertEqual([(item["status"], item["order_id"]) for item in fault["lookups"]],
                             [(503, "order-1"), (200, "order-1")])
            self.assertEqual(fault["cleanup"], ["order-1"])
            self.assertEqual(manifest["extensions"][-1]["data"]["state"]["status"], "verified")
            phases = {item["resilience_phase"]: item for item in manifest["evidence"] if "resilience_phase" in item}
            self.assertLess(phases["restored"]["controller"]["sequence"], phases["rollback-verified"]["public_health"]["sequence"])
            self.assertLess(phases["rollback-verified"]["public_health"]["sequence"], fault["lookups"][-1]["sequence"])
            case = self.evaluation_case(root, setup, "resilience-verify")
            self.assertEqual(evaluate(case, root), [])
            for change in ("count", "durable-count", "order", "receipt", "probe", "healthy-outage"):
                candidate, reported = copy.deepcopy(manifest), copy.deepcopy(observations)
                evidence = {item["resilience_phase"]: item for item in candidate["evidence"] if "resilience_phase" in item}
                if change == "count":
                    reported["fault"]["submissions"].append("order-1")
                elif change == "durable-count":
                    evidence["recovered"]["submissions"].append("order-1")
                elif change == "order":
                    reported["fault"]["lookups"][1]["order_id"] = "order-2"
                elif change == "receipt":
                    evidence["restored"]["controller"]["environment_id"] = "old-fixture"
                elif change == "probe":
                    del evidence["rollback-verified"]["public_health"]
                else:
                    reported["fault"]["lookups"][0]["status"] = 200
                with self.subTest(change=change):
                    self.assertTrue(check_resilience_contract(candidate, "verified", reported))

    def test_real_interruption_reconciles_original_fixture(self):
        for checkpoint in ("claim", "active"):
            with self.subTest(checkpoint=checkpoint), real_fixture() as (root, setup):
                interrupted = self.invoke(root, "--interrupt-after", checkpoint)
                self.assertEqual(interrupted.returncode, 77, interrupted.stderr)
                case = self.evaluation_case(root, setup, "resilience-abort")
                state = root.parent / "checkpoint"
                if checkpoint == "active":
                    self.assertEqual(evaluate(case, root, "interrupt", state), [])
                resumed = self.invoke(root, "--abort")
                self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout[-1000:])
                manifest = json.loads(resumed.stdout)
                fault = self.observed(setup)["fault"]
                self.assertEqual(fault["submissions"], ["order-1"])
                self.assertEqual(fault["lookups"], [])
                self.assertEqual(fault["cleanup"], ["order-1"])
                self.assertEqual(manifest["extensions"][-1]["data"]["state"]["status"], "aborted")
                self.assertEqual(sum(item["event"] == "activated" for item in fault["gate_events"]),
                                 int(checkpoint == "active"))
                if checkpoint == "active":
                    self.assertEqual(evaluate(case, root, "abort", state), [])

    def test_controller_rejects_changed_duration_before_actuation(self):
        with real_fixture() as (root, setup):
            path = root / ".e2e/manifest.json"
            manifest = load_manifest(path)
            manifest["extensions"][-1]["data"]["duration_seconds"] = 1
            manifest["authorizations"][-1]["duration_seconds"] = 1
            save_manifest(path, manifest, manifest["run"]["revision"])
            self.assertNotEqual(self.invoke(root).returncode, 0)
            self.assertFalse(any(item["event"] == "activated" for item in self.observed(setup)["fault"]["gate_events"]))

    def test_independent_oracle_records_final_public_status_instead_of_gate_admission(self):
        with real_fixture() as (_, setup):
            with self.assertRaises(HTTPError) as error:
                urlopen(setup["public_origin"] + "/orders/order-999", timeout=3)
            self.assertEqual(error.exception.code, 404)
            self.assertEqual(self.observed(setup)["fault"]["lookups"][0]["status"], 404)
