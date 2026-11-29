"""A bounded availability switch for one disposable fulfillment fixture."""

import math
import threading
import time
import uuid


CAPABILITY = "fulfillment-availability"
VERSION = "1.0"
ROUTE = "fulfillment-order-read"
MAX_DURATION_SECONDS = 30


class AvailabilityGate:
    """Own the lease and observations for one fixture generation."""

    def __init__(self, environment_id, gate_id, *, clock=time.time):
        self.environment_id = environment_id
        self.gate_id = gate_id
        self.generation_id = f"generation-{uuid.uuid4()}"
        self.clock = clock
        self._lock = threading.Lock()
        self._operations = {}
        self._activation = None
        self._latest = None
        self._events = []

    def _identity(self):
        return {
            "environment_id": self.environment_id, "gate_id": self.gate_id,
            "generation_id": self.generation_id,
            "tier": "local", "capability": CAPABILITY, "version": VERSION,
            "route": ROUTE,
        }

    def _record(self, operation_id, event, now, **details):
        record = {
            **self._identity(), "operation_id": operation_id, "event": event,
            "sequence": len(self._events) + 1, "at": now, **details,
        }
        self._events.append(record)
        return record

    def _expire(self, now):
        if self._activation is None:
            return
        entry = self._operations[self._activation]
        if now >= entry["activation"]["lease_until"]:
            self._close(self._activation, entry, "expired", now)

    def _close(self, operation_id, entry, reason, now):
        receipt = self._record(operation_id, "restored", now, state="healthy", reason=reason)
        entry["restoration"] = receipt
        self._activation = None
        self._latest = operation_id
        return receipt

    def _validate(self, grant, operation_id):
        expected = {**self._identity(), "operation_id": operation_id}
        if not isinstance(operation_id, str) or not operation_id or not isinstance(grant, dict):
            raise ValueError("missing fixture operation grant")
        if any(grant.get(key) != value for key, value in expected.items()):
            raise ValueError("fixture operation grant does not match target or scope")
        duration = grant.get("duration_seconds")
        activate_before = grant.get("activate_before")
        restore_before = grant.get("restore_before")
        if (type(duration) is not int or not 0 < duration <= MAX_DURATION_SECONDS
                or not all(type(value) in (int, float) and math.isfinite(value)
                           for value in (activate_before, restore_before))
                or activate_before >= restore_before):
            raise ValueError("fixture operation grant has invalid bounds")
        return {**expected, "duration_seconds": duration, "activate_before": activate_before,
                "restore_before": restore_before}

    def discover(self):
        with self._lock:
            self._expire(self.clock())
            return {**self._identity(), "max_duration_seconds": MAX_DURATION_SECONDS,
                    "healthy": self._activation is None}

    def inspect(self, operation_id):
        with self._lock:
            self._expire(self.clock())
            entry = self._operations.get(operation_id)
            if entry is None:
                return None
            return (entry.get("restoration") or entry["activation"]).copy()

    def activate(self, grant, operation_id):
        scope = self._validate(grant, operation_id)
        with self._lock:
            now = self.clock()
            self._expire(now)
            entry = self._operations.get(operation_id)
            if entry is not None:
                if entry["grant"] != scope or "restoration" in entry:
                    raise ValueError("fixture operation already closed or scope changed")
                return entry["activation"].copy()
            lease_until = now + scope["duration_seconds"]
            if (self._activation is not None or now >= scope["activate_before"]
                    or lease_until >= scope["restore_before"]):
                raise ValueError("fixture activation conflicts with an active lease or its bounds")
            receipt = self._record(operation_id, "activated", now, state="unavailable", lease_until=lease_until)
            self._operations[operation_id] = {"grant": scope, "activation": receipt}
            self._activation = self._latest = operation_id
            return receipt.copy()

    def restore(self, grant, operation_id):
        scope = self._validate(grant, operation_id)
        with self._lock:
            now = self.clock()
            self._expire(now)
            entry = self._operations.get(operation_id)
            if entry is not None and entry["grant"] != scope:
                raise ValueError("fixture restoration scope changed")
            if entry is not None and "restoration" in entry:
                return entry["restoration"].copy()
            if now >= scope["restore_before"] or self._activation not in (None, operation_id):
                raise ValueError("fixture restoration is outside its bounds or active lease")
            if entry is None:
                entry = self._operations[operation_id] = {"grant": scope}
                reason = "never-applied"
            else:
                reason = "explicit"
            return self._close(operation_id, entry, reason, now).copy()

    def observe(self, kind, order_id=None, *, forward=None):
        if (kind == "lookup" and not isinstance(order_id, str)) or (
            kind == "health" and order_id is not None
        ) or kind not in ("lookup", "health"):
            raise ValueError("unsupported fixture observation")
        with self._lock:
            now = self.clock()
            self._expire(now)
            gate_status = 503 if self._activation is not None else 200
            status, public = forward() if gate_status == 200 and forward is not None else (gate_status, {})
            details = {**public, "status": status, "gate_status": gate_status}
            if kind == "lookup":
                details["order_id"] = order_id
            return self._record(self._latest, kind, now, **details).copy()

    def history(self):
        with self._lock:
            self._expire(self.clock())
            return [event.copy() for event in self._events]
