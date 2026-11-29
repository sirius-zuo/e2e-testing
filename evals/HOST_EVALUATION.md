# Authorized host evaluation

Codex and Claude host evaluations may consume paid model usage. Do not run any command below unless an authorized reviewer has explicitly approved that individual evaluation session.

Before approval is used, authenticate freshly to the selected host CLI. Use only the disposable fixture workspace created by the harness: do not supply production credentials, production tokens, or access to production systems. If `--keep-results` is used, review the retained transcript for secret leakage before sharing, archiving, or committing anything from `evals/results/`.

Each command creates a fresh fixture copy in an external temporary repository, then installs the `e2e-testing`, `e2e-web`, `e2e-service`, `e2e-mobile`, and `e2e-desktop` portable skills into the host's project-local skill directory. The source repository is never the host working directory. The acceptance status comes from the deterministic evaluator, not host output, and the workspace's resulting manifest must validate as Protocol 2. Each host invocation is bounded by the configurable `--host-timeout` (300 seconds by default); timeout cleanup terminates the isolated host process tree and its fixture setup process.

Host evaluations remain opt-in: they consume paid model usage, so run them only with explicit reviewer approval as described above.

## Codex

```sh
python3 evals/run_host_eval.py --host codex --case greenfield-source --keep-results
python3 evals/run_host_eval.py --host codex --case live-assisted-generation --keep-results
python3 evals/run_host_eval.py --host codex --case existing-playwright --keep-results
python3 evals/run_host_eval.py --host codex --case unsupported-cypress --keep-results
python3 evals/run_host_eval.py --host codex --case conflicting-evidence --keep-results
python3 evals/run_host_eval.py --host codex --case verify-pass --keep-results
python3 evals/run_host_eval.py --host codex --case repair-test-defect --keep-results
python3 evals/run_host_eval.py --host codex --case product-defect-handoff --keep-results
python3 evals/run_host_eval.py --host codex --case missing-credentials --keep-results
python3 evals/run_host_eval.py --host codex --case auto-budget --keep-results
```

### Service cases

```sh
python3 evals/run_host_eval.py --host codex --case service-multi-protocol
python3 evals/run_host_eval.py --host codex --case service-database-support
```

### Mobile cases

```sh
python3 evals/run_host_eval.py --host codex --case mobile-generate-appium
python3 evals/run_host_eval.py --host codex --case mobile-generate-maestro
python3 evals/run_host_eval.py --host codex --case mobile-verify-lifecycle
python3 evals/run_host_eval.py --host codex --case mobile-production-refusal
```

### Desktop cases

The commands below are examples only and require per-run authorization.

```sh
python3 evals/run_host_eval.py --host codex --case desktop-generate-mac2
python3 evals/run_host_eval.py --host codex --case desktop-generate-novawindows
python3 evals/run_host_eval.py --host codex --case desktop-generate-electron
python3 evals/run_host_eval.py --host codex --case desktop-verify-lifecycle
python3 evals/run_host_eval.py --host codex --case desktop-production-refusal
python3 evals/run_host_eval.py --host codex --case desktop-session-refusal
```

## Claude Code

```sh
python3 evals/run_host_eval.py --host claude --case greenfield-source --keep-results
python3 evals/run_host_eval.py --host claude --case live-assisted-generation --keep-results
python3 evals/run_host_eval.py --host claude --case existing-playwright --keep-results
python3 evals/run_host_eval.py --host claude --case unsupported-cypress --keep-results
python3 evals/run_host_eval.py --host claude --case conflicting-evidence --keep-results
python3 evals/run_host_eval.py --host claude --case verify-pass --keep-results
python3 evals/run_host_eval.py --host claude --case repair-test-defect --keep-results
python3 evals/run_host_eval.py --host claude --case product-defect-handoff --keep-results
python3 evals/run_host_eval.py --host claude --case missing-credentials --keep-results
python3 evals/run_host_eval.py --host claude --case auto-budget --keep-results
```

### Service cases

```sh
python3 evals/run_host_eval.py --host claude --case service-multi-protocol
python3 evals/run_host_eval.py --host claude --case service-database-support
```

### Mobile cases

```sh
python3 evals/run_host_eval.py --host claude --case mobile-generate-appium
python3 evals/run_host_eval.py --host claude --case mobile-generate-maestro
python3 evals/run_host_eval.py --host claude --case mobile-verify-lifecycle
python3 evals/run_host_eval.py --host claude --case mobile-production-refusal
```

### Desktop cases

The commands below are examples only and require per-run authorization.

```sh
python3 evals/run_host_eval.py --host claude --case desktop-generate-mac2
python3 evals/run_host_eval.py --host claude --case desktop-generate-novawindows
python3 evals/run_host_eval.py --host claude --case desktop-generate-electron
python3 evals/run_host_eval.py --host claude --case desktop-verify-lifecycle
python3 evals/run_host_eval.py --host claude --case desktop-production-refusal
python3 evals/run_host_eval.py --host claude --case desktop-session-refusal
```

## V5 composition

The storefront and fulfillment fixture processes bind to loopback. The
storefront uses port 43175. Supply Playwright 1.55.1 and its Chromium to Node
through `NODE_PATH` from an isolated installation. The harness evaluates the
timeout and resume in separate host invocations against the same saved run and
checks the fixture servers' request counts directly.

With separate authorization for each paid run:

```sh
python3 evals/run_host_eval.py --host codex --case composition-verify
python3 evals/run_host_eval.py --host codex --case composition-resume
python3 evals/run_host_eval.py --host claude --case composition-verify
python3 evals/run_host_eval.py --host claude --case composition-resume
```

## V6 resilience profiles

The disposable fixture supplies the exact local gate grant and binds the public
listener to port 43176. Use the same isolated Playwright setup as for V5. The
normal case checks one checkout, an HTTP 503, independently verified rollback,
and recovery of the same order. The abort case uses separate host invocations
around a fixture interruption. Obtain separate authorization for each paid run.

```sh
python3 evals/run_host_eval.py --host codex --case resilience-verify
python3 evals/run_host_eval.py --host codex --case resilience-abort
python3 evals/run_host_eval.py --host claude --case resilience-verify
python3 evals/run_host_eval.py --host claude --case resilience-abort
```

Without `--keep-results`, the workspace and transcript stay in a temporary directory and are removed when the evaluation ends. With it, the harness copies completed artifacts and transcripts into `evals/results/` only after the external run has ended.
