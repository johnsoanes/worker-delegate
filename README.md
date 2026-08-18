# worker-delegate

An MCP server that lets Claude Code delegate well-scoped implementation work to
a **local open-weight model**, and the operating doctrine that makes the
delegation reliable.

The economics: a frontier model (Claude Opus) does the planning, specification,
oracle authorship and review; a local 27B model does the generation, for free,
behind a deterministic test gate. Measured on real work, the local tier now
covers three shapes of task that used to be either frontier-model tokens or a
mid-tier cloud model.

## What's in the box

```
mcp-server/server.py     the MCP server (single file, ~2,200 lines, no framework beyond mcp+httpx)
claude-code/CLAUDE.md    the delegation doctrine — every rule was measured before it was written
claude-code/mcp-config.example.json   the ~/.claude.json block
gcp/                     an alternative deployment: the same worker on a spot GPU VM
```

Requires: Python 3.11+, [LM Studio](https://lmstudio.ai) (or any
OpenAI-compatible endpoint), and optionally [tokensave](https://github.com/aovestdipaperino/tokensave)
for the repo-aware tool.

## The five tools

| tool | what it does | when |
|---|---|---|
| `delegate_task` | one-shot: spec + file context in, PLAN + diff out | quick mechanical jobs |
| `delegate_verified` | **best-of-N with a ratchet** against a test command you supply, in a sandbox copy of your tree; optional render+vision judge for UI | anything with an oracle |
| `delegate_agentic` | the model **discovers its own context** via seven tools (tokensave search/context/body/callers, read/write, verify) and iterates | when finding the context is the work |
| `ask_worker` | synthesis over a file bundle you assembled | reading, never retrieval |
| `worker_status` | is the endpoint up, which model | before a batch |

`delegate_verified` is the workhorse. It samples N independent drafts, keeps
the best by test score, then revises under a ratchet — a revision is kept
only if it strictly improves. A built-in linter gates every round on the
defect classes a green test suite lets through (unbounded loops, magic
bounds, DST-unsafe millisecond arithmetic, reasoning left in comments). It
detects a build that died before any test ran and reports **HARNESS FAULT**
instead of scoring sample 1. It announces when the scorer could not parse the
runner, because at that point best-of-N is inert and the report would
otherwise look like a result.

## Install

```bash
git clone https://github.com/johnsoanes/worker-delegate
cd worker-delegate/mcp-server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Load a model in LM Studio (the doctrine's current standard is a dense 27B at
8-bit; any tool-calling model on an OpenAI-compatible endpoint works), then
register the server in `~/.claude.json`:

```json
"worker-delegate": {
  "command": "/path/to/worker-delegate/mcp-server/.venv/bin/python",
  "args": ["/path/to/worker-delegate/mcp-server/server.py"],
  "env": {
    "WORKER_MODEL": "qwen/qwen3.8-27b",
    "WORKER_BASE_URL": "http://127.0.0.1:1234/v1"
  }
}
```

Before trusting the setup, prove the model can emit a tool call — a config
that merely parses proves nothing, and a model that cannot call tools cannot
drive `delegate_agentic`:

```bash
curl -s http://127.0.0.1:1234/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "qwen/qwen3.8-27b",
  "messages": [{"role":"user","content":"What files are in /tmp? Use the tool."}],
  "tools": [{"type":"function","function":{"name":"list_files","parameters":
             {"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}}],
  "max_tokens": 200}' | python3 -c "import json,sys; print(json.load(sys.stdin)['choices'][0]['message'].get('tool_calls') or 'NO TOOL CALL — this model will not work as an agent')"
```

Then paste the parts of `claude-code/CLAUDE.md` you want into your own
`~/.claude/CLAUDE.md`. The doctrine is what makes the tools pay off; the
tools without it are just a slower way to write code.

## Design decisions worth knowing before you use it

**The oracle is yours, and the worker never sees it.** Write the acceptance
suite first, with fixtures that share no machinery with the code under test.
`delegate_verified` hashes the files you name in `protect` and rejects any
round that touches them.

**Green means it satisfied the oracle, not that it is correct.** Best-of-N
actively selects for drafts that dodge tests you do not have. The untested
paths are still your review.

**Thinking is per-request and structural.** `reasoning_effort` is sent on
every call; `"none"` prefills a closed think block so the model cannot
deliberate. Verified forwarded (a bogus value 400s). The loops default to
`"low"`: measured, `"none"` produced 30/30 on the benchmark oracle with three
abandoned attempts left executing in the file — the deliberation happened in
the artifact instead.

**One resident model.** The worker is a VLM trained for tool use, so it is
also the render judge and the agentic worker. Requesting a second big model
reintroduces an eviction race the field found the hard way. The resolver
maps any name to the already-loaded instance rather than triggering a load.

**The long loops heartbeat.** Claude Code aborts any MCP tool silent for
1800s, and a per-server `timeout` does not change that. FastMCP calls a sync
tool directly on the event loop, so it *cannot* emit progress. The two long
loops are async wrappers that run the body in a worker thread and report
progress once per iteration/sample.

**List arguments are comma-separated strings, never JSON arrays.** The
server rejects JSON-shaped values with the fix in the message. An
orchestrator passed arrays for a day and built a false diagnosis on the
resulting `["apps/…` paths.

## What was measured

Everything in `claude-code/CLAUDE.md` carries its measurement. Highlights:

- Same 30-test oracle, same model, single-shot: scores of 0, 0, 3, 4, 24,
  29. That spread is the argument for best-of-N — the loop is the safety
  net, not the model.
- Head-to-head on a discovery task (implement a module reusing two existing
  helpers, with a plausible retired decoy alongside): `delegate_verified`
  with hand-assembled context 8/8 in 206s; `delegate_agentic` told only
  "helpers exist under src/lib, find them" 8/8 in 443s — it searched, read
  all three including the decoy, and chose correctly. Slower because it did
  the reading the orchestrator would otherwise do at frontier rates.
- On a real cross-platform repo, unprompted: it found the web and Android
  implementations of a subsystem, the repository, the entry type, and went
  looking for the existing test. No path was supplied.
- Speculative decoding (MTP) on this hardware: acceptance 80–91%, output
  byte-identical, and still slower than baseline at every block size. The
  chip is the wrong shape for the technique. Corroborated against two other
  stacks before recording it as settled.

## The pattern this repo actually encodes

Most of the value is not in the server. It is in the discipline the doctrine
enforces, and that discipline came from failures:

- **Suspect the harness before the model.** Seven of eight anomalies in one
  session were the instrument — the wrong test runner, a copied build cache
  with absolute paths, a scorer that could not parse the runner and fell
  back to 0/1, a hand-rendered prompt missing a token type. Each produced a
  number that looked like a model verdict.
- **Before recording a model defect, prove the model saw its inputs.** Three
  recorded defects — invention, runaway, hallucinated tool calls — were a
  model asked to port files it had never been given. They are the rational
  responses to an empty prompt.
- **A rule stated as a mechanism is obeyed; a rule stated as a property is
  not.** "Must not drift across DST" was in the spec and it still divided by
  86,400,000. "Count calendar dates; step with setDate" is what worked.
- **Instruments that announce their own failure are the whole game.** The
  `SCORER DID NOT PARSE` and `HARNESS FAULT` messages each sent a reviewer to
  a real bug within minutes.

## Licence

MIT. See `LICENSE`.
