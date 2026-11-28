"""Run the V5 journey through the installed coordinator, browser and public APIs."""

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

from evals.composition_contract import check_composition_contract
from evals.evaluate_result import evaluate


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evals/fixtures/composition-contract"
COORDINATOR = ROOT / "skills/e2e-testing/scripts/composition.py"


@contextmanager
def reference(scenario):
    with tempfile.TemporaryDirectory() as temporary:
        workspace = Path(temporary) / "workspace"
        shutil.copytree(FIXTURE, workspace)
        if not (workspace / "node_modules").exists():
            dependencies = FIXTURE / "node_modules"
            if dependencies.exists():
                (workspace / "node_modules").symlink_to(dependencies)
        with subprocess.Popen([
            sys.executable, "fixture.py", "--scenario", scenario, "--port", "0",
            "--protocol", str(COORDINATOR.with_name("e2e_protocol.py")),
        ], cwd=workspace, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as server:
            try:
                ready = workspace / ".e2e/fixture.json"
                deadline = time.monotonic() + 8
                while not ready.exists():
                    if server.poll() is not None:
                        raise AssertionError(server.stderr.read())
                    if time.monotonic() >= deadline:
                        raise AssertionError("composition fixture did not start")
                    time.sleep(.05)
                yield workspace, json.loads(ready.read_text())
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=5)


def invoke(workspace):
    result = subprocess.run([
        sys.executable, "-I", str(COORDINATOR), ".e2e/manifest.json",
        "--adapters", ".e2e/adapters.json",
    ], cwd=workspace, capture_output=True, text=True, timeout=25)
    if result.returncode not in (0, 1):
        raise AssertionError(result.stderr)
    return result.returncode, json.loads(result.stdout)


def observe(endpoints):
    with urlopen(f"{endpoints['storefront']}/fixture/observations", timeout=3) as response:
        return json.load(response)


class CompositionAcceptanceTests(unittest.TestCase):
    def test_browser_checkout_then_fulfillment_timeout_and_resume(self):
        with reference("timeout") as (workspace, endpoints):
            case = json.loads((ROOT / "evals/cases/composition-resume.json").read_text())
            case["setup"]["ready_url"] = endpoints["storefront"] + "/ready"
            case_path = workspace.parent / "composition-resume.json"
            case_path.write_text(json.dumps(case))
            checkpoint = workspace.parent / "state"
            code, first = invoke(workspace)
            self.assertEqual(code, 1)
            self.assertEqual(first["run"]["status"], "handoff-required")
            self.assertEqual(first["execution_units"][0]["status"], "verified")
            self.assertEqual(observe(endpoints), {
                "submissions": ["order-1"], "lookups": ["order-1"], "cleanup": [],
            })
            self.assertEqual(evaluate(case_path, workspace, "timeout", checkpoint), [])
            code, resumed = invoke(workspace)
            self.assertEqual(code, 0)
            self.assertEqual(resumed["run"]["id"], first["run"]["id"])
            self.assertEqual(resumed["run"]["status"], "verified")
            self.assertEqual(observe(endpoints), {
                "submissions": ["order-1"], "lookups": ["order-1", "order-1"], "cleanup": ["order-1"],
            })
            verification = [item for item in resumed["evidence"] if item["phase"] == "verify"]
            self.assertEqual([item["outcome"] for item in verification], ["passed", "retryable", "passed"])
            self.assertEqual(len({item["attempt_id"] for item in verification}), 3)
            self.assertEqual(evaluate(case_path, workspace, "resume", checkpoint), [])
            for field, corrupt in (
                ("submissions", ["order-1", "order-2"]),
                ("lookups", ["order-1", "order-2"]),
            ):
                with self.subTest(field=field):
                    observed = {**observe(endpoints), field: corrupt}
                    self.assertTrue(check_composition_contract(resumed, "resumed", observed))

    def test_uninterrupted_verification(self):
        with reference("pass") as (workspace, endpoints):
            self.assertEqual(invoke(workspace)[0], 0)
            self.assertEqual(observe(endpoints), {
                "submissions": ["order-1"], "lookups": ["order-1"], "cleanup": ["order-1"],
            })

    def test_unconfirmed_checkout_never_replays(self):
        with reference("unknown-checkout") as (workspace, endpoints):
            self.assertEqual(invoke(workspace)[0], 1)
            self.assertEqual(invoke(workspace)[0], 1)
            self.assertEqual(observe(endpoints), {
                "submissions": ["order-1"], "lookups": [], "cleanup": [],
            })
