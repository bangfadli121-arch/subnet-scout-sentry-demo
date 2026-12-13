---
title: My Agent Sent 160k Tokens to Answer One Question. Sentry Traces Showed Me Why.
published: false
tags: devchallenge, sentrychallenge
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

> AI disclosure: this post and the demo code were produced with AI assistance, and every number below comes from actually running the code against live data (first run December 12, 2026; numbers refreshed with a fresh run on December 13, 2026). Where a number is an estimate, it says so.

## What I Built

**SubnetScout** is a small analyst agent for the Bittensor network. It wraps [SubnetPulse](https://github.com/bangfadli121-arch/subnetpulse), a subnet health and deregistration-risk monitor I built earlier, as tools, and asks a model one question:

> Which Bittensor subnets look healthiest right now, which ones are at risk of deregistration, and what should a subnet operator watch this week?

The tools fetch live data for all 137 subnets from public APIs (Metagraphed + Taoswap, no keys, no TAO), score each subnet's health (0–100, percentile-based) and deregistration risk, and hand the result to the model, which writes a short analyst brief. The model is Gemini Flash via REST when a key is present, with a deterministic local mock as fallback so anyone can run the demo at zero cost.

I built two versions of the same agent and traced both:

- **v1 (naive):** one `fetch_subnets` tool call per sub-question, and the full raw JSON of all 137 subnets pasted into the model prompt — three times.
- **v2 (fixed):** one cached fetch, and the model gets a compact summary: top-10 healthiest + top-10 at-risk, with risk reasons.

## Demo

Run it yourself (no API keys needed for the mock model; a free Sentry DSN sends the traces to your own project):

```bash
git clone https://github.com/bangfadli121-arch/subnet-scout-sentry-demo
cd subnet-scout-sentry-demo
git clone https://github.com/bangfadli121-arch/subnetpulse
pip install sentry-sdk
SENTRY_DSN=https://... python3 agent.py --version v1
SENTRY_DSN=https://... python3 agent.py --version v2
```

Output from my fresh run on December 13, 2026 with traces sent to my Sentry project (live data, 137 subnets; earlier runs gave nearly identical numbers: 160,466 vs 489 tokens on December 12, and 161,455 vs 496 earlier on December 13):

```text
v1: {"model_calls": 1, "tool_calls": 3, "input_tokens": 161412,
     "output_tokens": 69, "wall_seconds": 20.55}
v2: {"model_calls": 1, "tool_calls": 1, "input_tokens": 496,
     "output_tokens": 69, "wall_seconds": 8.39}
```

## Code

`agent.py` in the [demo repo](https://github.com/bangfadli121-arch/subnet-scout-sentry-demo) is the whole demo: tool definitions, the model call, and the Sentry instrumentation. The subnet scoring lives in the [SubnetPulse](https://github.com/bangfadli121-arch/subnetpulse) package it imports (MIT, public).

## How I Traced My Agent with Sentry

Manual instrumentation with `sentry-sdk` 3.1.0, following the Agent Tracing span conventions. One trace per run:

```text
invoke_agent SubnetScout
├── execute_tool fetch_subnets   (x3 in v1, x1 in v2)
└── chat gemini-flash-latest
```

```python
sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DSN"),
    traces_sample_rate=1.0,
    environment="challenge-demo",
    release=f"subnet-scout@{version}",
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
)

with sentry_sdk.start_span(
    name=f"execute_tool {name}",
    attributes={
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.agent.name": "SubnetScout",
        "gen_ai.tool.name": name,
        "gen_ai.tool.call.arguments": json.dumps(args),
    },
) as span:
    result = fn()
    span.set_attribute("app.tool.duration_ms", ...)
    span.set_attribute("app.tool.result_count", len(result))
```

The chat span carries `gen_ai.request.model`, `gen_ai.usage.input_tokens`, and `gen_ai.usage.output_tokens` — real usage numbers from the Gemini response when a key is set, estimates (`len(text) // 4`, flagged with `app.tokens.measured=false`) in mock mode. Each run also gets a conversation ID via `sentry_sdk.ai.set_conversation_id()`, so v1 and v2 show up side by side in the Conversations view, and tool failures set `error.type` on the span instead of disappearing.

## What the Traces Showed

### 1. How the agent performs (latency, tokens, cost)

| | v1 naive | v2 fixed |
|---|---|---|
| Tool calls | 3 | 1 |
| Input tokens (est.) | 161,412 | 496 |
| Wall time | 20.6 s | 8.4 s |

Same question, same live data, **325x fewer input tokens**. The tool spans also showed where the wall time actually goes: each `fetch_subnets` call takes roughly 5–9 seconds against the public APIs, so v1 spent most of its 20 seconds re-fetching data it already had. The model was never the bottleneck — my tool usage was.

### 2. What went wrong

Two things, one loud and one silent:

- **Token snowball (loud):** v1 pasted the raw JSON of 137 subnets into the prompt three times. Nothing errored. The answer still came back. Without the per-span token attributes, this is invisible until the bill arrives.
- **Silent empty summary (quiet, worse):** my first v2 summary read field names that don't exist in the tool output (`health_score`, `validators`, `emission_pct` instead of `health`, `validator_count`, `emission_ema_percent`). Every value came out `None`, the prompt was tiny and cheap — and useless. The trace made this obvious in a way logs didn't: the tool span said `result_count=137` while the chat span's input was a page of `None`s. A cheap trace is not a correct trace.

### 3. How you fixed it

- Fetch once, cache, and summarize in code: the model only ever sees top-10 healthiest + top-10 at-risk with human-readable risk reasons (e.g. SN49 Nepher Robotics: prune rank #1 of 137, emission EMA 0.0009%, top-10 holders own 77%).
- Fixed the summary field names against the real tool output, and kept `app.tool.result_count` on the span so a future mismatch between "tool returned data" and "model saw data" is visible at a glance.
- Kept the token attributes on every chat span, with measured-vs-estimated flagged, so the next snowball shows up in the dashboard instead of the invoice.

## Traces and Screenshots

<!-- TODO before publishing (required): screenshots from the Sentry project —
     Dashboards -> AI Agents overview with v1 vs v2, one trace waterfall per
     version, and the Conversations view. Run both versions with SENTRY_DSN
     set first. -->

## Bonus

**Wasted tokens:** 160,916 of v1's 161,412 input tokens (99.7%) were raw subnet JSON the model never needed — the summary that replaced it is 496 tokens and produces the same brief structure. **Broken tool calls:** none in the final runs, but the silent-`None` summary was effectively a broken tool contract, and it was the trace — tool result count vs. chat input — that exposed it.
