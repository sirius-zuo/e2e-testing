import copy
import tempfile
import unittest
from pathlib import Path

from protocol.v2.e2e_protocol import ProtocolError, load_manifest, new_manifest, save_manifest


def composition_manifest():
    manifest = new_manifest("/fixture", mode="verify")
    manifest["run"]["attempt_budget"]["verification"] = 3
    storefront = manifest["systems"][0]
    storefront["primary_surface"] = "web"
    storefront["boundary"].update(status="declared", public_interfaces=[{"kind": "web", "evidence_ids": []}])
    fulfillment = copy.deepcopy(storefront)
    fulfillment.update(id="system-fulfillment", primary_surface="service")
    fulfillment["boundary"]["public_interfaces"] = [{"kind": "rest", "evidence_ids": []}]
    manifest["systems"].append(fulfillment)
    manifest["journeys"] = [{"id": "journey-checkout", "system_id": storefront["id"]}]
    manifest["execution_units"] = [
        {"id": "unit-checkout", "system_id": storefront["id"], "surface": "web", "capability": "checkout"},
        {"id": "unit-lookup", "system_id": fulfillment["id"], "surface": "service", "capability": "lookup"},
    ]
    manifest["checks"] = [
        {"id": "check-checkout", "journey_id": "journey-checkout", "execution_unit_id": "unit-checkout"},
        {"id": "check-lookup", "journey_id": "journey-checkout", "execution_unit_id": "unit-lookup"},
    ]
    graph = {
        "journey_id": "journey-checkout",
        "units": [
            {"unit_id": "unit-checkout", "check_ids": ["check-checkout"], "inputs": [], "outputs": [{"name": "order_id", "type": "string"}], "replay": "never", "attempt_limit": 1, "authorization_refs": [], "cleanup_refs": []},
            {"unit_id": "unit-lookup", "check_ids": ["check-lookup"], "inputs": [{"name": "order_id", "type": "string"}], "outputs": [], "replay": "read-only-timeout", "attempt_limit": 2, "authorization_refs": [], "cleanup_refs": []},
        ],
        "edges": [{"predecessor": "unit-checkout", "successor": "unit-lookup", "bindings": [{"output": "order_id", "input": "order_id"}]}],
        "max_parallel": 1,
        "state": {},
    }
    manifest["extensions"] = [{
        "id": "extension-composition", "namespace": "e2e.composition",
        "version": "1.0", "owner": "e2e-testing", "data": graph,
    }]
    return manifest


class CompositionPolicyTests(unittest.TestCase):
    def save(self, manifest):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            saved = save_manifest(path, manifest, None)
            self.assertEqual(load_manifest(path), saved)
            return saved

    def test_saves_cross_system_and_same_system_topologies(self):
        manifest = composition_manifest()
        self.assertEqual(self.save(manifest)["run"]["revision"], 1)
        manifest["systems"].pop()
        manifest["execution_units"][1]["system_id"] = "system-primary"
        self.assertEqual(self.save(manifest)["run"]["revision"], 1)

    def test_recognizes_all_four_surface_kinds(self):
        for surface in ("web", "service", "mobile", "desktop"):
            with self.subTest(surface=surface):
                manifest = composition_manifest()
                manifest["execution_units"][1]["surface"] = surface
                manifest["systems"][1]["primary_surface"] = surface
                self.assertEqual(self.save(manifest)["execution_units"][1]["surface"], surface)

    def test_atomic_policy_still_disallows_multiple_systems(self):
        manifest = composition_manifest()
        manifest["extensions"] = []
        with self.assertRaisesRegex(ProtocolError, "exactly one system"):
            self.save(manifest)

    def test_rejects_unsupported_composition_version(self):
        manifest = composition_manifest()
        manifest["extensions"][0]["version"] = "2.0"
        with self.assertRaisesRegex(ProtocolError, "composition"):
            self.save(manifest)

    def test_rejects_invalid_graph(self):
        for problem in ("cycle", "type", "duplicate", "binding", "foreign", "boundary"):
            with self.subTest(problem=problem):
                manifest = composition_manifest()
                graph = manifest["extensions"][0]["data"]
                if problem == "cycle":
                    graph["edges"].append({"predecessor": "unit-lookup", "successor": "unit-checkout", "bindings": []})
                elif problem == "type":
                    graph["units"][1]["inputs"][0]["type"] = "integer"
                elif problem == "duplicate":
                    graph["units"].append(copy.deepcopy(graph["units"][0]))
                elif problem == "binding":
                    graph["edges"][0]["bindings"] *= 2
                elif problem == "foreign":
                    manifest["journeys"].append({"id": "journey-other", "system_id": "system-primary"})
                    manifest["checks"][1]["journey_id"] = "journey-other"
                else:
                    manifest["systems"][1]["boundary"]["public_interfaces"] = []
                with self.assertRaisesRegex(ProtocolError, "composition"):
                    self.save(manifest)
