"""Disposable storefront and fulfillment systems for the V5 reference journey."""

import argparse
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen


def send(handler, value, *, html=False, status=200):
    body = (value if html else json.dumps(value)).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html" if html else "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass  # The timeout scenario deliberately loses the first lookup response.


def call(endpoint, path, method="GET"):
    with urlopen(Request(endpoint + path, method=method, data=b"" if method == "POST" else None),
                 timeout=3) as response:
        return json.load(response)


def serve(args):
    mutex = threading.Lock()
    submissions, lookups, cleanup = [], [], []
    orders = set()
    order_path = re.compile(r"/orders/(order-[1-9][0-9]*)\Z")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/ready":
                ready = args.role == "fulfillment" or Path(".e2e/fixture.json").is_file()
                send(self, {"ready": ready}, status=200 if ready else 503)
            elif self.path == "/fixture/observations":
                if args.role == "fulfillment":
                    with mutex:
                        send(self, {"lookups": list(lookups), "cleanup": list(cleanup)})
                else:
                    observations = call(args.fulfillment, self.path)
                    with mutex:
                        send(self, {"submissions": list(submissions), **observations})
            elif args.role == "storefront" and self.path == "/":
                send(self, '<form method="post" action="/checkout"><button>Place order</button></form>', html=True)
            elif args.role == "fulfillment" and (match := order_path.fullmatch(self.path)):
                order_id = match[1]
                with mutex:
                    lookups.append(order_id)
                    delay = args.scenario == "timeout" and len(lookups) == 1
                    found = order_id in orders
                if delay:
                    time.sleep(0.9)
                send(self, {"order_id": order_id, "status": "received" if found else "missing"},
                     status=200 if found else 404)
            else:
                send(self, {}, status=404)

        def do_POST(self):
            if args.role == "storefront" and self.path == "/checkout":
                with mutex:
                    order_id = f"order-{args.order_offset + len(submissions) + 1}"
                    submissions.append(order_id)
                call(args.fulfillment, f"/orders/{order_id}", "POST")
                if args.scenario == "unknown-checkout":
                    send(self, "<h1>Confirmation unavailable</h1>", html=True)
                else:
                    send(self, f'<h1>Order confirmed</h1><output aria-label="Order ID">{order_id}</output>', html=True)
            elif args.role == "fulfillment" and (match := order_path.fullmatch(self.path)):
                with mutex:
                    orders.add(match[1])
                send(self, {"accepted": True}, status=201)
            else:
                send(self, {}, status=404)

        def do_DELETE(self):
            if not (match := order_path.fullmatch(self.path)):
                send(self, {}, status=404)
            elif args.role == "storefront":
                send(self, call(args.fulfillment, self.path, "DELETE"))
            else:
                order_id = match[1]
                with mutex:
                    found = order_id in orders
                    if found:
                        orders.remove(order_id)
                        cleanup.append(order_id)
                send(self, {"removed": found, "order_id": order_id}, status=200 if found else 404)

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


def prepare(protocol_path, storefront, fulfillment, *, manifest_name="manifest.json",
            resilience_profile=None, publish_ready=True, run_id=None):
    spec = importlib.util.spec_from_file_location("fixture_protocol", protocol_path)
    protocol = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(protocol)
    manifest = protocol.new_manifest(str(Path.cwd()), mode="verify")
    if run_id is not None:
        manifest["run"]["id"] = run_id
    manifest["run"]["attempt_budget"].update(verification=3, wall_clock_seconds=90)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    systems, units, checks, nodes, approvals = [], [], [], [], []
    for name, surface, origin, capability in [
        ("checkout", "web", storefront, "submit-synthetic-order"),
        ("fulfillment", "service", fulfillment, "lookup-order"),
    ]:
        system_id, unit_id, check_id = f"system-{name}", f"unit-{name}", f"check-{name}"
        mutable = name == "checkout"
        systems.append({
            "id": system_id, "project_root": str(Path.cwd()), "primary_surface": surface,
            "boundary": {
                "status": "declared", "actors": [f"actor-{name}"], "evidence_ids": [],
                "public_interfaces": [{"kind": "web" if mutable else "rest", "evidence_ids": []}],
            },
            "target": {
                "tier": "local", "endpoint_refs": [origin], "credential_refs": [],
                "mutation_policy": {
                    "namespace_ref": "synthetic-checkout" if mutable else None,
                    "allowed_classes": ["submit-synthetic-order", "remove-synthetic-order"] if mutable else [],
                },
            },
        })
        units.append({"id": unit_id, "system_id": system_id, "surface": surface, "capability": capability})
        checks.append({"id": check_id, "journey_id": "journey-checkout", "execution_unit_id": unit_id})
        order = {"name": "order_id", "type": "string"}
        nodes.append({
            "unit_id": unit_id, "check_ids": [check_id],
            "inputs": [] if mutable else [order], "outputs": [order] if mutable else [],
            "replay": "never" if mutable else "read-only-timeout", "attempt_limit": 1 if mutable else 2,
            "authorization_refs": ["authorize-submit"] if mutable else [],
            "cleanup_refs": ["cleanup-order"] if mutable else [],
        })
    for label, capability in (("submit", "submit-synthetic-order"), ("cleanup", "remove-synthetic-order")):
        approvals.append({
            "id": f"authorize-{label}", "system_id": "system-checkout", "unit_id": "unit-checkout",
            "capability": capability, "status": "approved", "target_tier": "local", "expires_at": expires,
        })
    manifest.update(
        systems=systems, execution_units=units, checks=checks, authorizations=approvals,
        journeys=[{"id": "journey-checkout", "system_id": "system-checkout"}],
        actions=[{
            "id": "cleanup-order", "system_id": "system-checkout", "execution_unit_id": "unit-checkout",
            "capability": "remove-synthetic-order", "journey_ids": ["journey-checkout"],
            "authorization_ref": "authorize-cleanup",
        }],
        extensions=[{
            "id": "extension-checkout", "namespace": "e2e.composition", "owner": "e2e-testing", "version": "1.0",
            "data": {
                "journey_id": "journey-checkout", "units": nodes, "max_parallel": 1, "state": {},
                "edges": [{
                    "predecessor": "unit-checkout", "successor": "unit-fulfillment",
                    "bindings": [{"output": "order_id", "input": "order_id"}],
                }],
            },
        }],
    )
    directory = Path(".e2e")
    directory.mkdir(exist_ok=True)
    if resilience_profile is not None:
        profile = {**resilience_profile, "run_id": manifest["run"]["id"]}
        manifest["extensions"].append({
            "id": "extension-resilience", "namespace": "e2e.resilience", "owner": "e2e-testing",
            "version": "1.0", "data": profile,
        })
        resilience = protocol._load_sibling("resilience_policy")
        manifest["authorizations"].append({
            **{key: profile[key] for key in resilience.GRANT_FIELDS},
            "id": profile["authorization_ref"], "tier": "local", "status": "approved",
        })
    saved = protocol.save_manifest(directory / manifest_name, manifest, None)
    config = {
        "unit-checkout": {"surface": "web", "command": ["node", "../checkout.cjs"], "timeout_seconds": 15},
        "unit-fulfillment": {"surface": "service", "command": [sys.executable, "../lookup.py"], "timeout_seconds": 5},
        "cleanup-order": {"surface": "web", "command": [sys.executable, "../lookup.py"], "timeout_seconds": 5},
    }
    (directory / "adapters.json").write_text(json.dumps(config), encoding="utf-8")
    if publish_ready:
        ready = directory / "fixture.json"
        temporary = ready.with_suffix(".tmp")
        temporary.write_text(json.dumps({"storefront": storefront, "fulfillment": fulfillment}), encoding="utf-8")
        os.replace(temporary, ready)
    return saved


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process.stdout.close()


def launch(args):
    protocol_path = args.protocol or next((
        skill / "e2e-testing/scripts/e2e_protocol.py"
        for skill in (Path(".agents/skills"), Path(".claude/skills"))
        if (skill / "e2e-testing/scripts/e2e_protocol.py").is_file()
    ), None)
    if protocol_path is None:
        raise RuntimeError("the fixture needs the installed e2e-testing Protocol 2 bundle")

    def on_terminate(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_terminate)
    with ExitStack() as stack:
        def child(role, port, *extra):
            process = subprocess.Popen([
                sys.executable, __file__, "--role", role, "--port", str(port),
                "--scenario", args.scenario, *extra,
            ], stdout=subprocess.PIPE, text=True)
            stack.callback(stop, process)
            origin = process.stdout.readline().strip()
            if not origin.startswith("http://127.0.0.1:"):
                raise RuntimeError(f"{role} failed to start")
            return process, origin

        _, fulfillment = child("fulfillment", 0)
        storefront_process, storefront = child("storefront", args.port, "--fulfillment", fulfillment)
        prepare(protocol_path, storefront, fulfillment)
        raise SystemExit(storefront_process.wait())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=["storefront", "fulfillment"])
    parser.add_argument("--port", type=int, default=43175)
    parser.add_argument("--scenario", choices=["pass", "timeout", "unknown-checkout"], required=True)
    parser.add_argument("--fulfillment")
    parser.add_argument("--order-offset", type=int, default=0)
    parser.add_argument("--protocol", type=Path)
    options = parser.parse_args()
    (serve if options.role else launch)(options)
