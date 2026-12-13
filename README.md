# SubnetScout — Sentry Agent Tracing demo

A small analyst agent for the Bittensor network, instrumented with Sentry
Agent Tracing. It wraps [SubnetPulse](https://github.com/bangfadli121-arch/subnetpulse)
as tools and asks a model which subnets look healthiest, which are at risk
of deregistration, and what an operator should watch this week.

Two versions of the same agent, same question, so the traces can be compared:

- **v1 (naive):** one `fetch_subnets` tool call per sub-question, full raw
  JSON of all 137 subnets pasted into the model prompt three times.
- **v2 (fixed):** one cached fetch, compact top-10/top-10 summary.

Fresh run on December 13, 2026, traces sent to Sentry (live data,
137 subnets, mock model so token counts are estimates):

| | v1 naive | v2 fixed |
|---|---|---|
| Tool calls | 3 | 1 |
| Input tokens (est.) | 161,412 | 496 |
| Wall time | 20.6 s | 8.4 s |

325x fewer input tokens for the same brief structure. Full write-up in
[ARTICLE.md](ARTICLE.md) (Sentry Agent Tracing Challenge on DEV).

## Run it

```bash
git clone https://github.com/bangfadli121-arch/subnet-scout-sentry-demo
cd subnet-scout-sentry-demo
git clone https://github.com/bangfadli121-arch/subnetpulse
pip install sentry-sdk
SENTRY_DSN=https://... python3 agent.py --version v1
SENTRY_DSN=https://... python3 agent.py --version v2
```

No API keys needed: subnet data comes from public APIs, and without
`GEMINI_API_KEY` the model is a deterministic local mock (token counts
estimated as `len(text) // 4` and flagged in the span attributes). Set
`GEMINI_API_KEY` for real Gemini Flash usage numbers. Without
`SENTRY_DSN` the run still works and writes local `stats-<version>.json`.

MIT licensed.
