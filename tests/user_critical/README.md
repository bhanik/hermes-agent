# Hermes User-Critical Regression Suite

This directory turns real Hermes workflows into a versioned release gate. The
machine-readable contract is
`contracts/hermes_user_critical_v1.yaml`; every workflow in version 1 is
`BLOCKING_CRITICAL`.

Run the complete gate sequentially:

```bash
python scripts/run_user_critical_regression_suite.py all-critical
```

Focused modes are `routing`, `calendar`, `social`, `background`,
`link-curator`, `lifeops`, and `home-assistant`. Reports are written beneath
`testlogs/user-critical/` by default and include JSON, JUnit XML, a human
summary, source hashes, commit identity, elapsed time, and child-process peak
memory.

## Isolation contract

- Each pytest case receives a new temporary `HERMES_HOME` and database.
- Calendar, delivery, research, Link Curator, LLMWiki, Memory Hub, and Home
  Assistant mutation boundaries use fake adapters or fake subprocesses.
- Credential-bearing environment variables are removed by both the supported
  runner and the pytest fixture.
- The suite never connects to WhatsApp, Calendar, Gmail, Home Assistant,
  external research, or publication endpoints.
- No test imports production task databases or production user state.
- The runner clears inherited pytest options, uses pytest's one-process default,
  and the harness rejects any requested parallel worker count.

The four obsolete out-of-repository Link Curator assertions are recorded in
`fixtures/stale_link_curator_assertions_v1.yaml`. They are advisory historical
evidence only and cannot make a failing workflow pass.
