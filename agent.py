#!/usr/bin/env python3
"""SubnetScout — a small AI agent that answers questions about live Bittensor
subnet health, instrumented with Sentry Agent Tracing.

The agent wraps SubnetPulse (our subnet health/risk monitor) as tools and
asks a model to turn the tool results into a short analyst brief.

Two versions, same question, so the traces can be compared:
  v1  naive: re-fetches all subnets for every sub-question and pastes the
      full raw JSON of every subnet into the model prompt.
  v2  fixed: fetches once (cached), and sends the model a compact summary
      (top-10 healthiest + top-10 at-risk) instead of the raw dump.

Model: Gemini Flash via REST if GEMINI_API_KEY is set, otherwise a
deterministic local mock. Token counts are real usage numbers from the
Gemini response when the key is present; in mock mode they are estimated
as len(text)//4 and labelled as estimates in the span attributes.

Sentry: set SENTRY_DSN to send traces to your Sentry project (free
Developer plan includes Agent Tracing). Without a DSN the run still works
and writes local stats to stats-<version>.json.

Usage:
  pip install sentry-sdk
  SENTRY_DSN=https://... python3 agent.py --version v1
  SENTRY_DSN=https://... python3 agent.py --version v2
"""

import argparse
import json
import os
import sys
import time
import urllib.request
import uuid

for _candidate in (
    os.environ.get("SUBNETPULSE_PATH", ""),
    os.path.expanduser("~/workspace/bittensor-hackathon"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "subnetpulse"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "subnetpulse"),
):
    if _candidate and os.path.isdir(os.path.join(_candidate, "subnetpulse")):
        sys.path.insert(0, _candidate)
        break

import sentry_sdk  # noqa: E402
from subnetpulse import client, health, risk  # noqa: E402

AGENT_NAME = "SubnetScout"
MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
QUESTION = (
    "Which Bittensor subnets look healthiest right now, which ones are at "
    "risk of deregistration, and what should a subnet operator watch this week?"
)


# ---------------------------------------------------------------- tools
_cache: dict = {}


def tool_fetch_subnets(use_cache: bool) -> list[dict]:
    if use_cache and "rows" in _cache:
        return _cache["rows"]
    rows, _meta = client.fetch_subnets()
    try:
        extras, _ = client.fetch_taoswap()
        rows = client.enrich(rows, extras)
    except Exception:
        pass  # taoswap is enrichment only
    rows = health.score_all(rows)
    rows = risk.score_risk(rows)
    if use_cache:
        _cache["rows"] = rows
    return rows


def run_tool(name: str, fn, args: dict):
    with sentry_sdk.start_span(
        name=f"execute_tool {name}",
        attributes={
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": json.dumps(args),
        },
    ) as span:
        t0 = time.time()
        try:
            result = fn()
        except Exception as exc:  # broken tool call -> errored span
            span.set_attribute("gen_ai.tool.call.result", f"ERROR: {exc}")
            span.set_attribute("error.type", type(exc).__name__)
            raise
        span.set_attribute("app.tool.duration_ms", round((time.time() - t0) * 1000))
        span.set_attribute("app.tool.result_count", len(result) if hasattr(result, "__len__") else 1)
        return result


# ---------------------------------------------------------------- model
def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def call_model(prompt: str) -> tuple[str, int, int, bool]:
    """Returns (answer, input_tokens, output_tokens, tokens_are_real)."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        # Deterministic mock: echo a structured brief built from the prompt size.
        answer = (
            "Mock brief (no GEMINI_API_KEY set): based on the subnet data provided, "
            "the healthiest subnets combine high emission share with many active "
            "validators; the at-risk list is dominated by low-emission subnets near "
            "the prune line. Watch validator count and emission trend this week."
        )
        return answer, est_tokens(prompt), est_tokens(answer), False
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}"
        f":generateContent?key={api_key}"
    )
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.load(resp)
    answer = data["candidates"][0]["content"]["parts"][0]["text"]
    usage = data.get("usageMetadata", {})
    return (
        answer,
        int(usage.get("promptTokenCount", est_tokens(prompt))),
        int(usage.get("candidatesTokenCount", est_tokens(answer))),
        True,
    )


def chat_span(prompt: str, label: str) -> tuple[str, int, int]:
    with sentry_sdk.start_span(
        name=f"chat {MODEL}",
        attributes={
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.request.model": MODEL,
            "app.chat.label": label,
        },
    ) as span:
        answer, tin, tout, real = call_model(prompt)
        span.set_attribute("gen_ai.usage.input_tokens", tin)
        span.set_attribute("gen_ai.usage.output_tokens", tout)
        span.set_attribute("app.tokens.measured", real)
        span.set_attribute("gen_ai.response.finish_reasons", '["stop"]')
        return answer, tin, tout


# ---------------------------------------------------------------- agent
def summarize(rows: list[dict]) -> str:
    top = sorted(rows, key=lambda r: r.get("health", 0), reverse=True)[:10]
    risky = risk.at_risk(rows, limit=10)
    lines = ["TOP 10 HEALTHIEST (netuid, name, health, validators, emission%):"]
    for r in top:
        lines.append(
            f"SN{r['netuid']} {r.get('name','?')} health={r.get('health')} "
            f"validators={r.get('validator_count')} emission={r.get('emission_ema_percent')}"
        )
    lines.append("TOP 10 AT RISK (netuid, name, risk, reasons):")
    for r in risky:
        lines.append(
            f"SN{r['netuid']} {r.get('name','?')} risk={r.get('dereg_risk')} "
            f"reasons={'; '.join(r.get('risk_reasons', []))}"
        )
    return "\n".join(lines)


def run_agent(version: str) -> dict:
    conversation_id = f"subnet-scout-{version}-{uuid.uuid4().hex[:8]}"
    try:
        sentry_sdk.ai.set_conversation_id(conversation_id)
    except Exception:
        pass
    stats = {"version": version, "model_calls": 0, "tool_calls": 0,
             "input_tokens": 0, "output_tokens": 0}
    t_start = time.time()
    with sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}",
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.request.model": MODEL,
            "app.agent.version": version,
        },
    ) as root:
        if version == "v1":
            # Naive: one fetch per sub-question, raw JSON dump into the prompt.
            sub_questions = ["healthiest subnets", "at-risk subnets", "what to watch"]
            context_parts = []
            for q in sub_questions:
                rows = run_tool("fetch_subnets", lambda: tool_fetch_subnets(use_cache=False), {})
                stats["tool_calls"] += 1
                context_parts.append(f"Data for '{q}':\n" + json.dumps(rows))
            prompt = QUESTION + "\n\n" + "\n\n".join(context_parts)
        else:
            rows = run_tool("fetch_subnets", lambda: tool_fetch_subnets(use_cache=True), {})
            stats["tool_calls"] += 1
            prompt = QUESTION + "\n\n" + summarize(rows)
        answer, tin, tout = chat_span(prompt, "analyst-brief")
        stats["model_calls"] += 1
        stats["input_tokens"] += tin
        stats["output_tokens"] += tout
        root.set_attribute("gen_ai.usage.input_tokens", stats["input_tokens"])
        root.set_attribute("gen_ai.usage.output_tokens", stats["output_tokens"])
        root.set_attribute("app.agent.answer_chars", len(answer))
    stats["wall_seconds"] = round(time.time() - t_start, 2)
    stats["answer_preview"] = answer[:300]
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", choices=["v1", "v2"], required=True)
    args = ap.parse_args()

    dsn = os.environ.get("SENTRY_DSN")
    sentry_sdk.init(
        dsn=dsn,  # None = local-only run, spans still created, nothing sent
        traces_sample_rate=1.0,
        environment="challenge-demo",
        release=f"subnet-scout@{args.version}",
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    )
    stats = run_agent(args.version)
    sentry_sdk.flush(timeout=10)
    out = f"stats-{args.version}.json"
    with open(out, "w") as f:
        json.dump(stats, f, indent=2)
    print(json.dumps(stats, indent=2))
    print(f"traces sent to Sentry: {bool(dsn)}; stats written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
