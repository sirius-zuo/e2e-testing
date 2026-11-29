import importlib.util
import unittest
from pathlib import Path


FIXTURE = Path(__file__).resolve().parents[1] / "evals/fixtures/composition-contract"


def gate_class():
    spec = importlib.util.spec_from_file_location("fixture_availability_gate", FIXTURE / "availability_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.AvailabilityGate


class AvailabilityGateTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.grant = {
            "environment_id": "env-a", "gate_id": "gate-a", "operation_id": "fault-a",
            "tier": "local", "capability": "fulfillment-availability", "version": "1.0",
            "route": "fulfillment-order-read", "duration_seconds": 8,
            "activate_before": 105, "restore_before": 130,
        }

    def gate(self, environment="env-a"):
        gate = gate_class()(environment, "gate-a", clock=lambda: self.now)
        if environment == self.grant["environment_id"]:
            self.grant["generation_id"] = gate.discover()["generation_id"]
        return gate

    def test_explicit_restore_retains_identity_and_history(self):
        gate = self.gate()
        self.assertTrue(gate.discover()["healthy"])
        active = gate.activate(self.grant, "fault-a")
        self.assertEqual(active, gate.activate(self.grant, "fault-a"))
        lookup = gate.observe("lookup", "order-1")
        receipt = gate.restore(self.grant, "fault-a")
        probe = gate.observe("health")
        self.assertEqual((lookup["status"], probe["status"]), (503, 200))
        self.assertEqual((lookup["order_id"], receipt["operation_id"]), ("order-1", "fault-a"))
        self.assertEqual((receipt["environment_id"], receipt["reason"]), ("env-a", "explicit"))
        self.assertLess(active["sequence"], lookup["sequence"])
        self.assertLess(lookup["sequence"], receipt["sequence"])
        self.assertLess(receipt["sequence"], probe["sequence"])
        self.assertEqual(receipt, gate.restore(self.grant, "fault-a"))
        self.assertEqual(sum(event["event"] == "activated" for event in gate.history()), 1)

    def test_noop_restore_retires_operation_before_late_apply(self):
        gate = self.gate()
        self.assertEqual(gate.restore(self.grant, "fault-a")["reason"], "never-applied")
        with self.assertRaises(ValueError):
            gate.activate(self.grant, "fault-a")
        self.assertEqual(gate.observe("lookup", "order-1")["status"], 200)

    def test_expiry_keeps_record_and_allows_rollback_after_activation_grant_expires(self):
        gate = self.gate()
        gate.activate(self.grant, "fault-a")
        self.now = 110
        self.assertEqual(gate.observe("health")["status"], 200)
        self.assertEqual(gate.inspect("fault-a")["reason"], "expired")
        self.assertEqual(gate.restore(self.grant, "fault-a")["reason"], "expired")
        with self.assertRaises(ValueError):
            gate.activate(self.grant, "fault-a")

    def test_wrong_scope_excessive_duration_and_replacement_cannot_disrupt(self):
        for field, value in (
            ("tier", "production"), ("route", "checkout"), ("version", "2.0"),
            ("duration_seconds", 500), ("operation_id", "fault-other"),
            ("gate_id", "gate-other"), ("restore_before", 103),
        ):
            with self.subTest(field=field):
                gate = self.gate()
                with self.assertRaises(ValueError):
                    gate.activate({**self.grant, field: value}, "fault-a")
                self.assertTrue(gate.discover()["healthy"])
        with self.assertRaises(ValueError):
            self.gate("replacement").restore(self.grant, "fault-a")

    def test_lease_is_exclusive_and_foreign_restore_is_denied(self):
        gate = self.gate()
        gate.activate(self.grant, "fault-a")
        other = {**self.grant, "operation_id": "fault-b"}
        with self.assertRaises(ValueError):
            gate.activate(other, "fault-b")
        with self.assertRaises(ValueError):
            gate.restore(other, "fault-b")
        self.assertEqual(gate.observe("health")["status"], 503)

    def test_public_health_accounts_for_backend_readiness(self):
        gate = self.gate()
        record = gate.observe("health", forward=lambda: (503, {"backend_ready": False}))
        self.assertEqual((record["status"], record["gate_status"], record["backend_ready"]), (503, 200, False))
        self.assertEqual(gate.history(), [record])
