# User-Critical Regression Policy

Hermes user-critical workflows take priority over new features. No feature,
refactor, routing change, model change, state migration, delivery change, or
platform change may activate if it breaks a `BLOCKING_CRITICAL` workflow in
the versioned user-critical contract.

The supported release gate is:

```bash
python scripts/run_user_critical_regression_suite.py all-critical
```

It must run with one worker and isolated temporary state. A nonzero result from
any blocking workflow blocks activation. Focused modes may be used while
developing, but they do not replace the complete gate before activation.

## Required development practice

1. Every change must identify the workflow contracts it can affect.
2. Affected critical tests must pass before commit.
3. The complete critical gate must pass before activation or release.
4. Tests must not be weakened merely to make a change pass. A real behavior
   change requires explicit approval and a new contract version with its
   compatibility and migration rationale recorded.
5. Production hotfixes still require the relevant critical tests before
   activation and the complete gate at the earliest safe release boundary.
6. State migrations require compatibility-copy tests using an isolated copy,
   including restart and replay behavior. Tests must never migrate production
   state in place.
7. Routing changes require negative-routing and stale-continuation
   contamination tests.
8. Delivery changes require restart, replay, durable-identity, and
   exactly-once tests.
9. Social changes require preview normalization, capture ownership, privacy,
   and duplicate-source tests.
10. Calendar changes require mutation, idempotency, reconciliation, failure,
    and completion tests.
11. Link Curator and LLMWiki changes require source uniqueness, evidence
    eligibility, and graph-integrity tests.

## Failure classification

- **Product regression:** a workflow behavior contract failed. Activation is
  blocked.
- **Fixture failure:** the contract, isolated fixture, or harness could not run
  reliably. Activation is blocked because the workflow is unqualified.
- **Unavailable optional dependency:** a deliberately optional dependency was
  absent. A `BLOCKING_CRITICAL` workflow still cannot be treated as passing.
- **Stale advisory assertion:** an obsolete historical assertion documented
  with a current replacement. It never overrides a real workflow failure.

## Safety and evidence

The gate must use temporary databases, fake mutation adapters, one pytest
worker, and no external messaging, Calendar, Gmail, Home Assistant, research,
or publication mutations. It records commit identity, source hashes, per-
workflow results, elapsed time, and machine-readable JSON and JUnit evidence.
The two final qualification runs must use the same frozen commit, source
hashes, and fixtures.

## Coverage qualification

Every user-critical workflow must be classified as exactly one of:

- `SYNTHETIC_UNIT`
- `SYNTHETIC_CONTRACT`
- `PRODUCTION_SHAPED_REPLAY`
- `TRUE_BOUNDARY_END_TO_END`
- `CONTROLLED_LIVE_CANARY`

These classifications are evidence levels, not interchangeable labels. A
hand-built or normalized object is synthetic even when it closely resembles a
live payload. A fixture is production-shaped only when it was captured through
the real integration boundary, retains the original wrapper and field-presence
shape, and has a reviewed redaction audit. A test is end-to-end only when it
executes the outbound adapter and verifies the corresponding delivery/result
ledger. Repeating an incomplete suite proves repeatability, not coverage.

External-integration contracts require sparse and malformed payloads,
dependency failure, timeout, negative constraints, restart/replay, duplicate
suppression, and visible terminal failure coverage. An integration remains
unqualified until both a production-shaped replay and a controlled live canary
pass. Missing evidence is a blocking qualification gap; it must not be replaced
with a synthetic approximation carrying a stronger label.

## Execution and performance contracts

Each request class must declare its execution lane and blocking latency/resource
budget. Deterministic local-evidence work must not initialize an agent, load
unrelated skills, or start background orchestration. Optional dependencies and
capture/enrichment work must remain outside the synchronous critical path unless
the current request requires them. Any budget adjustment requires contract
versioning, measurements, and explicit approval.

Every accepted foreground turn must terminate in a delivered success, delivered
explicit failure, delivered explicit safe deferral, recorded delivery-blocked
state, or intentional cancellation. Sanitization may replace unsafe internal
text, but it must never convert the only terminal response into silence.

## Production-shaped fixture capture

Capture is disabled by default and requires a short-lived one-shot maintenance
authorization scoped to an exact disposable public source. It must automatically
disable after the authorized count, retain wrapper shape, omit raw media bytes,
hash identities, redact credentials and private URLs, remove secret query
parameters, write mode `0600`, and emit a machine-readable redaction audit.
Approved fixtures are immutable and versioned with their integration and
library/schema version. Protected historical URLs must never be replayed merely
to create a fixture.

## Activation evidence

Qualification records the candidate source manifest, fixture manifest, loaded
runtime hashes, rollback plan, and a transactional campaign checkpoint. Source
on disk is not proof of loaded runtime. Activation requires two complete
one-worker critical passes against the same frozen commit and fixtures, followed
by service-health checks and a bounded observation period. Critical tests may
not be weakened, reclassified, or bypassed to permit activation.
