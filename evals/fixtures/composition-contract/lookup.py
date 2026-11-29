"""Verify a declared order through the public fixture API."""

import json
import re
import sys
from urllib.request import Request, urlopen
from urllib.error import HTTPError


request = json.load(sys.stdin)
order_id = request["inputs"]["order_id"]
if not re.fullmatch(r"order-[1-9][0-9]*", order_id):
    raise ValueError("invalid fixture order")
action_id = request.get("action_id")
if action_id == "cleanup-order":
    method, label = "DELETE", "Synthetic order removed"
elif action_id is None and request["check_ids"] == ["check-fulfillment"] and request["surface"] == "service":
    method, label = "GET", "Fulfillment public API received the order"
else:
    raise ValueError("unexpected fixture check scope")
result = {key: request[key] for key in (
    "run_id", "journey_id", "unit_id", "system_id", "attempt_id", "manifest_revision_consumed", "check_ids",
    "inputs", "dependency_evidence",
)}
if action_id:
    result["action_id"] = action_id
origin = request["system"]["target"]["endpoint_refs"][0]
try:
    with urlopen(Request(f"{origin}/orders/{order_id}", method=method), timeout=0.35 if method == "GET" else 3) as response:
        data = json.load(response)
    expected = data.get("removed") is True if method == "DELETE" else data.get("status") == "received"
    if data.get("order_id") == order_id and expected:
        result.update(outcome="passed", observation=label, outputs={})
        if method == "GET" and "gate_observation" in data:
            result["public_lookup"] = data["gate_observation"]
    else:
        result.update(outcome="failed", observation="Public response did not confirm the selected order", outputs={})
except TimeoutError:
    result.update(outcome="timeout", observation="Public order lookup timed out", outputs={})
except HTTPError as error:
    if error.code != 503 or method != "GET":
        raise
    with error:
        data = json.load(error)
    result.update(outcome="unavailable", observation="Public order lookup returned HTTP 503", outputs={})
    if data.get("order_id") == order_id:
        result["public_lookup"] = data.get("gate_observation")
print(json.dumps(result))
