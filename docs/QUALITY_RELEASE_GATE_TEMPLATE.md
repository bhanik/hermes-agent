# Product Reliability Release-Gate Template

Use this template for Hermes and related projects that accept user-facing work
or integrate with external systems. Fill every section before activation; a
missing critical item is a blocker, not an implicit pass.

## 1. Capability inventory

Record a stable capability ID, purpose, representative real inputs, execution
lane, response/action/delivery owners, required and optional dependencies,
allowed and forbidden side effects, acknowledgment/completion/failure behavior,
restart and replay behavior, duplicate protection, privacy constraints,
latency/resource targets, tests, fixture evidence, live-canary status, and
criticality.

## 2. User-critical contract

Define the accepted terminal outcomes and ownership boundaries. Include sparse
and malformed inputs, dependency failure, timeout, negative constraints,
restart/replay, duplicate suppression, and outbound-delivery verification. Tests
may not be weakened to accommodate an implementation change; intentional
behavior changes require approval and contract versioning.

## 3. Evidence classification

Assign exactly one evidence level to each test:

- `SYNTHETIC_UNIT`
- `SYNTHETIC_CONTRACT`
- `PRODUCTION_SHAPED_REPLAY`
- `TRUE_BOUNDARY_END_TO_END`
- `CONTROLLED_LIVE_CANARY`

List every exercised boundary. Synthetic fixtures cannot certify a live
integration boundary. A test is not end-to-end unless it verifies outbound
adapter invocation and the delivery/result ledger. Repeating an incomplete
suite proves repeatability, not coverage.

## 4. Production-shaped fixtures

Use disabled-by-default, one-shot, short-lived capture authorization scoped to
an exact disposable source. Preserve wrapper/field-presence shape; hash personal
identifiers; redact credentials, cookies, tokens, private URLs, and secret query
parameters; replace media bytes with bounded metadata and hashes; write mode
`0600`; and emit a reviewed redaction audit. Record integration and schema or
library version. Never call a hand-built approximation production-shaped.

## 5. Execution lane and complexity budget

Choose the minimum safe lane: deterministic fast path, bounded agent, guarded
mutation, capture/enrichment, or durable background. Identify model calls, tool
calls, skill loads, external requests, persistence, enrichment, index work, and
subsystem initialization. Remove or defer machinery that is not required by the
current request. Preserve safety, privacy, idempotency, recovery, uniqueness,
and durable delivery.

## 6. Performance budget

Set blocking p50, p95, hard-visible-outcome, model/tool/skill, external-request,
token, database, and memory budgets per workload. Benchmark on the same machine
against the current release and an appropriate reference. Break down justified
extra time by user-valued responsibility. Complexity must be justified by
measured user value; simple workflows use simple paths.

## 7. Qualification and rollback

Record focused gates, full critical passes, source and fixture manifests,
privacy/secret/network-isolation checks, loaded-runtime hashes, service health,
and post-activation observation. Use isolated temporary state and fake mutation
adapters. Keep a transactional, restart-safe checkpoint and explicit rollback
instructions. Do not activate while any critical workflow or performance budget
is failed or unqualified.

## 8. Controlled live canary

Run non-mutating canaries first, then one explicitly authorized disposable
integration sample. Verify facts or bounded failure, no silence, forbidden side
effects absent, uniqueness intact, latency recorded, and capture automatically
disabled. No integration is validated until both its production-shaped replay
and controlled live canary pass.
