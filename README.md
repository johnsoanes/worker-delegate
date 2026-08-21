# worker-delegate

An MCP server that lets Claude Code delegate implementation work to a **local
open-weight model**, behind a test gate the model never sees — plus the
operating doctrine that makes the delegation reliable.

Claude Code plans, specifies, writes the acceptance tests and reviews. The
local model generates, for free. You keep the judgment on the expensive tier
and move the volume to a model that costs nothing to run.

**New here? Read [`docs/GUIDE.md`](docs/GUIDE.md)** — setup, how each tool
works, and how to drive it.

## What's in the box

```
mcp-server/server.py        the MCP server (single file, mcp + httpx, no other deps)
claude-code/CLAUDE.md       the delegation doctrine — paste into your ~/.claude/CLAUDE.md
claude-code/mcp-config.example.json    the ~/.claude.json block
docs/GUIDE.md               how to set it up and use it
docs/TOKENSAVE-SETUP.md     installing and indexing with tokensave (optional but recommended)
```

**Requires:** Python 3.11+, [LM Studio](https://lmstudio.ai) (or any
OpenAI-compatible endpoint) with a tool-calling model loaded. Optionally
[tokensave](https://github.com/aovestdipaperino/tokensave), which lets the local
model find its own context.

## The tools

| tool | what it does | use when |
|---|---|---|
| `delegate_task` | one round trip: spec + context in, PLAN + diff out | you can name every file |
| `delegate_verified` | best-of-N drafts in a sandbox, scored against your test command, revised under a ratchet at a higher reasoning level | you have an oracle |
| `delegate_agentic` | the model discovers its own context and edits surgically | finding the context *is* the work |
| `ask_worker` | synthesis over a file bundle you assembled | reading, never retrieval |
| `worker_status` | is the endpoint up, which model | before a batch |

Inside `delegate_agentic` the model gets eight tools of its own:
`search_symbols`, `task_context`, `read_symbol`, `callers_of`, `read_file`,
`write_file`, `edit_file`, `run_verify`.

## Quick start

```bash
git clone https://github.com/johnsoanes/worker-delegate
cd worker-delegate/mcp-server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Load a tool-calling model in LM Studio, then add to `~/.claude.json`:

```json
"worker-delegate": {
  "command": "/path/to/worker-delegate/mcp-server/.venv/bin/python",
  "args": ["/path/to/worker-delegate/mcp-server/server.py"],
  "env": {
    "WORKER_MODEL": "qwen/qwen3.8-27b",
    "WORKER_BASE_URL": "http://127.0.0.1:1234/v1"
  },
  "timeout": 7200000
}
```

Restart Claude Code, then paste the parts of `claude-code/CLAUDE.md` you want
into your own `~/.claude/CLAUDE.md`. Full walkthrough — including the
tool-calling smoke test you should run before trusting the setup — is in
[`docs/GUIDE.md`](docs/GUIDE.md).

## The rules it enforces

Structural, not advisory — a stated property gets ignored, a refusal does not:

- **Protected files are hashed**; any round that touches your tests is rejected
- **A write that deletes declarations is refused**, with the list of names
- **Green must be true of the current state**, not of an earlier round
- **Zero writes is not success**, whatever the oracle says
- **The baseline is checked first** — an already-green oracle is announced as
  unable to tell work from no work
- **`verify_cmd` runs under `bash -o pipefail`** so a failure piped to `tail`
  cannot score green
- **Build-died-before-tests** is reported as `HARNESS FAULT`, not as a score
- **An unparsed test runner is announced**, because best-of-N is inert without
  a real score
- **A built-in linter gates every round** on unbounded loops, magic bounds,
  DST-unsafe millisecond arithmetic and reasoning left in comments
- **`high`/`xhigh` calls get their budget raised** so deliberation cannot eat
  the whole of `max_tokens` and return an empty completion
- **Revision rounds escalate above the level that failed**, and each is logged
  with passes before/after, so the evidence for whether that pays accumulates
  from real work instead of synthetic benchmarks
- **`worker_status` reports the resident weight footprint**, because a reload
  can silently bring up a different quantisation and no other field reports it
  reliably

## Configuration

Environment variables on the MCP server entry:

| var | default | |
|---|---|---|
| `WORKER_BASE_URL` | `http://127.0.0.1:1234/v1` | any OpenAI-compatible endpoint |
| `WORKER_MODEL` | — | model id, or a unique substring |
| `WORKER_START_HINT` | built-in | shown when the endpoint is down; put your load command here |
| `WORKER_VISION_MODEL` | the worker | render judge for UI tasks |
| `WORKER_TIMEOUT_S` | 1200 | wall-clock budget per request |
| `WORKER_MAX_PROMPT_TOKENS` | 12000 | oversize guard |
| `WORKER_CTX_TOKENS` | 32768 | must cover prompt + max_tokens; match the loaded context length |
| `WORKER_DELIBERATIVE_MIN_TOKENS` | 24000 | max_tokens floor the server raises `high`/`xhigh` calls to |
| `WORKER_TEMPERATURE` | unset | unset = serving defaults |

## Licence

MIT. See `LICENSE`.
