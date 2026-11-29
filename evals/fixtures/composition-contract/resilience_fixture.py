"""Start and invoke the isolated V6 browser and fulfillment fixture."""

import argparse
import importlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import fixture
from availability_gate import CAPABILITY, ROUTE, VERSION, AvailabilityGate


STATE = Path(".e2e")
CONFIG = STATE / "resilience-fixture.json"
DURATION = 15
FIXTURE_VERSION = "1.0"
ORDER_PATH = re.compile(r"/orders/(order-[1-9][0-9]*)\Z")


def _json_readiness(origin, path, default):
    try:
        return fixture.call(origin, path)
    except OSError:
        return default


def serve_gate(args):
    gate = AvailabilityGate(args.environment_id, args.gate_id)
    authority = os.environ.get("V6_FIXTURE_CONTROL")
    grant = json.loads(args.grant) if args.grant else None

    class Public(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/ready":
                ready = CONFIG.is_file()
                fixture.send(self, {"ready": ready}, status=200 if ready else 503)
                return
            if self.path == "/health":
                def health_result():
                    ready = _json_readiness(args.backend, "/ready", {}).get("ready") is True
                    return (200 if ready else 503), {"backend_ready": ready}

                evidence = gate.observe("health", forward=health_result)
                fixture.send(self, evidence, status=evidence["status"])
                return
            if self.path in {"/fixture/observations", "/fixture/resilience-observations"}:
                storefront = fixture.call(args.storefront, "/fixture/observations")
                events = gate.history()
                snapshot = {
                    "environment_id": args.environment_id, "fixture_version": FIXTURE_VERSION,
                    "submissions": storefront["submissions"], "cleanup": storefront["cleanup"],
                    "lookups": [item for item in events if item["event"] == "lookup"],
                    "gate_events": events,
                }
                if self.path == "/fixture/resilience-observations" and args.baseline:
                    snapshot = {"fault": snapshot, "baseline": fixture.call(args.baseline, "/fixture/observations")}
                fixture.send(self, snapshot)
                return
            match = ORDER_PATH.fullmatch(self.path)
            if not match:
                fixture.send(self, {}, status=404)
                return
            value = {}

            def lookup_result():
                try:
                    value.update(fixture.call(args.backend, self.path))
                except HTTPError as error:
                    return error.code, {}
                except OSError:
                    return 503, {}
                confirmed = value.get("order_id") == match[1] and value.get("status") == "received"
                return 200, {"confirmed_order_id": match[1]} if confirmed else {}

            evidence = gate.observe("lookup", match[1], forward=lookup_result)
            fixture.send(self, {"order_id": match[1], **value, "gate_observation": evidence}, status=evidence["status"])

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def authenticated(self):
            presented = self.headers.get("Authorization", "")
            return authority is not None and secrets.compare_digest(presented, f"Bearer {authority}")

        def do_GET(self):
            if not self.authenticated():
                fixture.send(self, {}, status=403)
            elif self.path == "/discover":
                fixture.send(self, gate.discover())
            elif grant is not None and self.path == f"/inspect/{grant['operation_id']}":
                fixture.send(self, gate.inspect(grant["operation_id"]))
            else:
                fixture.send(self, {}, status=404)

        def do_POST(self):
            if not self.authenticated() or grant is None:
                fixture.send(self, {}, status=403)
                return
            commands = {
                f"/activate/{grant['operation_id']}": gate.activate,
                f"/restore/{grant['operation_id']}": gate.restore,
            }
            command = commands.get(self.path)
            if command is None:
                fixture.send(self, {}, status=404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192 or json.loads(self.rfile.read(length)) != grant:
                    raise ValueError("control request does not match the fixture-issued grant")
                response = command(grant, grant["operation_id"])
            except (ValueError, OSError):
                fixture.send(self, {}, status=409)
            else:
                fixture.send(self, response)

    with ThreadingHTTPServer(("127.0.0.1", args.port), Public) as public, (
        ThreadingHTTPServer(("127.0.0.1", 0), Control)
    ) as control:
        public_origin = f"http://127.0.0.1:{public.server_port}"
        if grant is not None:
            grant.update(target_ref=public_origin, generation_id=gate.generation_id)
        thread = threading.Thread(target=control.serve_forever, daemon=True)
        thread.start()
        print(json.dumps({
            "public_origin": public_origin,
            "control_origin": f"http://127.0.0.1:{control.server_port}",
        }), flush=True)
        try:
            public.serve_forever()
        finally:
            control.shutdown()
            thread.join()


def installed_script(name):
    for skill in (Path(".agents/skills"), Path(".claude/skills")):
        path = skill / "e2e-testing/scripts" / name
        if path.is_file():
            return path
    raise RuntimeError("the fixture needs the installed e2e-testing skill")


def launch(args):
    protocol = args.protocol or installed_script("e2e_protocol.py")
    STATE.mkdir(exist_ok=True)
    authority = secrets.token_hex(32)
    environment_id = f"fixture-{uuid.uuid4()}"
    gate_id = f"gate-{uuid.uuid4()}"
    operation_id = f"operation-{uuid.uuid4()}"
    run_id = f"run-{uuid.uuid4()}"
    now = time.time()
    grant = {
        "environment_id": environment_id, "gate_id": gate_id, "operation_id": operation_id,
        "capability": CAPABILITY, "version": VERSION, "route": ROUTE, "tier": "local",
        "duration_seconds": DURATION, "activate_before": now + 180, "restore_before": now + 230,
        "run_id": run_id, "system_id": "system-fulfillment",
        "controller_version": VERSION, "rollback_policy": "restore-and-probe",
    }

    def on_terminate(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_terminate)
    with ExitStack() as children:
        def child(script, *options, env=None):
            process = subprocess.Popen([sys.executable, script, *options],
                                       stdout=subprocess.PIPE, text=True, env=env)
            children.callback(fixture.stop, process)
            line = process.stdout.readline().strip()
            if not line:
                raise RuntimeError(f"{script} child did not start")
            return process, line

        def systems(offset):
            _, fulfillment = child("fixture.py", "--role", "fulfillment", "--port", "0", "--scenario", "pass")
            _, storefront = child(
                "fixture.py", "--role", "storefront", "--port", "0", "--scenario", "pass",
                "--fulfillment", fulfillment, "--order-offset", str(offset),
            )
            return storefront, fulfillment

        baseline_store, baseline_service = systems(100)
        _, baseline_wire = child(
            __file__, "--gate-server", "--port", "0", "--storefront", baseline_store,
            "--backend", baseline_service, "--environment-id", f"baseline-{uuid.uuid4()}",
            "--gate-id", f"gate-{uuid.uuid4()}",
        )
        baseline_gate = json.loads(baseline_wire)["public_origin"]
        baseline = fixture.prepare(
            protocol, baseline_store, baseline_gate, manifest_name="baseline.json", publish_ready=False,
        )
        storefront, fulfillment = systems(0)
        process, wire = child(
            __file__, "--gate-server", "--port", str(args.port),
            "--storefront", storefront, "--backend", fulfillment, "--baseline", baseline_gate,
            "--environment-id", environment_id, "--gate-id", gate_id, "--grant", json.dumps(grant),
            env={**os.environ, "V6_FIXTURE_CONTROL": authority},
        )
        access = json.loads(wire)
        profile = {
            **{key: grant[key] for key in (
                "environment_id", "gate_id", "operation_id", "capability", "route",
                "duration_seconds", "activate_before", "restore_before",
            )},
            "recovery_before": now + 240, "controller_version": VERSION, "fixture_version": FIXTURE_VERSION,
            "journey_kind": "composition", "journey_id": "journey-checkout",
            "baseline_run_id": baseline["run"]["id"], "authorization_ref": "authorize-resilience",
            "target_ref": access["public_origin"], "checkout_unit_id": "unit-checkout",
            "lookup_unit_id": "unit-fulfillment", "system_id": "system-fulfillment",
            "hypothesis": "One checkout order becomes visible through fulfillment after gate restoration.",
            "fault_class": "dependency", "rollback_policy": "restore-and-probe",
            "state": {"status": "pending", "events": []},
        }
        fixture.prepare(protocol, storefront, access["public_origin"],
                        resilience_profile=profile, publish_ready=False, run_id=run_id)
        credential = STATE / "resilience-control"
        with os.fdopen(os.open(credential, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(authority)
        temporary = CONFIG.with_suffix(".tmp")
        temporary.write_text(json.dumps({**access, "control_credential_ref": credential.name}), encoding="utf-8")
        os.replace(temporary, CONFIG)
        raise SystemExit(process.wait())


def invoke(args):
    coordinator = args.coordinator or installed_script("resilience.py")
    sys.path.insert(0, str(coordinator.resolve().parent))
    resilience = importlib.import_module("resilience")
    arguments = [
        str(STATE / "manifest.json"), "--baseline", str(STATE / "baseline.json"),
        "--adapters", str(STATE / "adapters.json"), "--fixture-config", str(CONFIG),
    ]
    if args.abort:
        arguments.append("--abort")
    if args.interrupt_after:
        method = resilience.FixtureClient.activate

        def interrupted(self, grant, operation_id):
            if args.interrupt_after == "active":
                method(self, grant, operation_id)
            os._exit(77)

        resilience.FixtureClient.activate = interrupted
    raise SystemExit(resilience.main(arguments))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=43176)
    parser.add_argument("--gate-server", action="store_true")
    parser.add_argument("--environment-id")
    parser.add_argument("--gate-id")
    parser.add_argument("--storefront")
    parser.add_argument("--backend")
    parser.add_argument("--baseline")
    parser.add_argument("--grant")
    parser.add_argument("--protocol", type=Path)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--coordinator", type=Path)
    parser.add_argument("--abort", action="store_true")
    parser.add_argument("--interrupt-after", choices=["claim", "active"])
    options = parser.parse_args()
    (serve_gate if options.gate_server else invoke if options.run else launch)(options)
