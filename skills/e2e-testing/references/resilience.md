# Verify a declared resilience profile

Use the installed `e2e.resilience@1.0` policy and coordinator for the
disposable V6 checkout and fulfillment fixture. Require the predeclared
operation grant for that exact local fixture instance, lookup route, gate,
capability version, duration and rollback scope. Validate it and run the
separate healthy baseline before activating the gate.

Keep the browser-confirmed order ID and the V5 checkout claim. Execute one
public lookup during the active gate and require its matched HTTP 503.
Record the restoration acknowledgement and a subsequent public health probe
through the gate. Only then resume the lookup for that original order ID.
Use independent fixture observations to verify the one submission, two
same-order lookups and cleanup. The first fixture runs with synthetic data.

When an activation is outstanding on re-entry, reconcile the original
operation against the original fixture generation. Use the persisted grant
for rollback within its original scope. A verified healthy probe is required
even when the gate expired or never applied. Keep an unverified rollback or
ambiguous checkout in its handoff. The ordinary composition entry point
cannot advance a profiled run. Paid host evaluations remain opt-in.

In the prepared disposable fixture workspace, use:

```sh
python3 resilience_fixture.py --run
python3 resilience_fixture.py --run --abort
```

The fixture wrapper invokes the installed `scripts/resilience.py` with the
original manifest, baseline, adapter configuration, and fixture control reference.
An explicit abort preserves the original history and verifies rollback before
running authorized cleanup for the known order.
