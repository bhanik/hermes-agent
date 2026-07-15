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
