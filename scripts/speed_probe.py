#!/usr/bin/env python3
"""speed_probe — decode throughput for a loaded LM Studio model.

Deliberately simple: one fixed prompt, a fixed token budget, measure wall
clock for the generation only. Prefill is reported separately because on a
short prompt it is noise, and conflating them is how a "speedup" gets
claimed for a cache hit.

Run twice (with and without a load-time flag) and compare tok/s. The MTP
question is decided here, not by a vendor claim.
"""
import json, sys, time, urllib.request

MODEL = sys.argv[1] if len(sys.argv) > 1 else "q38-base"
BUDGET = int(sys.argv[2]) if len(sys.argv) > 2 else 400
N = int(sys.argv[3]) if len(sys.argv) > 3 else 3

# Code-shaped, because that is the workload. A prose prompt flatters
# speculative decoding: natural language is far more predictable than
# code, so a drafter's acceptance rate on prose does not transfer.
PROMPT = (
    "Write a JavaScript function `groupByWeek(entries, todayKey)` that takes "
    "an array of {dateKey, value} and returns an array of 4 weekly buckets "
    "ending on todayKey inclusive. Iterate i = 0..27 and subtract i days from "
    "todayKey. Return a top-level function declaration. No IIFE, no window."
)


def run_once(budget):
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": budget,
        "temperature": 0.0,
        "stream": False,
    }).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8080/v1/chat/completions",
        data=body, headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=900) as r:
        out = json.loads(r.read())
    dt = time.time() - t0
    u = out.get("usage", {})
    comp = u.get("completion_tokens", 0)
    prompt_toks = u.get("prompt_tokens", 0)
    msg = out["choices"][0]["message"]
    # Reasoning models put deliberation in a SEPARATE field. Hashing only
    # `content` compares two empty strings and calls MTP output-preserving
    # when it changed every reasoning token. Concatenate both channels.
    text = (msg.get("reasoning_content") or "") + "\x00" + (msg.get("content") or "")
    return dt, comp, prompt_toks, text


print(f"model={MODEL}  budget={BUDGET}  samples={N}")
rates = []
first_text = None
for i in range(N):
    dt, comp, pt, text = run_once(BUDGET)
    if first_text is None:
        first_text = text
    rate = comp / dt if dt else 0
    rates.append(rate)
    print(f"  run {i+1}: {comp:>5} tok in {dt:>6.1f}s = {rate:>6.2f} tok/s "
          f"(prompt {pt})")
rates.sort()
med = rates[len(rates) // 2]
print(f"MEDIAN {med:.2f} tok/s   (min {min(rates):.2f}, max {max(rates):.2f})")

# Byte-identity anchor: speculative decoding is only free if the output is
# unchanged. DFlash failed exactly here in mlx-vlm 0.6.13 and the speedup
# looked real until the text was compared.
import hashlib
h = hashlib.sha256(first_text.encode()).hexdigest()[:16]
print(f"OUTPUT-SHA {h}  ({len(first_text)} chars)")
open(f"/tmp/speed_probe_{MODEL.replace("/","_")}.txt", "w").write(first_text)
