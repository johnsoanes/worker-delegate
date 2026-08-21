# Claude directs, a local model writes the code

*A practical guide to putting a local open-weight model behind Claude Code, so
the frontier model does the thinking and a free model does the typing.*

The idea is simple. Claude Code plans the work, writes the specification and
the acceptance tests, and reviews what comes back. A local model does the
generation, behind a test gate it never sees. You keep the judgment on the
expensive tier and move the volume to a model that costs nothing to run.

This is how to set it up and how to drive it.

---

## What you need

| | |
|---|---|
| **Machine** | Apple silicon with enough unified memory to hold the model. Mine is an M1 Max, 64 GB. |
| **Server** | [LM Studio](https://lmstudio.ai) — serves an OpenAI-compatible API on `localhost:1234`. LM Studio Bionic is a nicer UI over the same server if you want to drive the model by hand. |
| **Model** | Anything trained for tool use. I run **Qwen3.8-27B**, MLX 8-bit — 29.5 GB resident, ~10.7 tok/s decode, ~75 tok/s prefill. |
| **Orchestrator** | Claude Code. |
| **Index** *(optional)* | [tokensave](https://github.com/aovestdipaperino/tokensave), if you want the local model to find its own context. See `TOKENSAVE-SETUP.md`. |

On throughput: 10.7 tok/s is slow by cloud standards and it does not matter as
much as you would think. You are not watching it type. You hand it a task with
a test suite attached and read the result. Pick the model on quality per
attempt, not tokens per second.

## Install

```bash
git clone https://github.com/johnsoanes/worker-delegate
cd worker-delegate/mcp-server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Load your model in LM Studio, then register the server in `~/.claude.json`:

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

That `timeout` matters: the loops legitimately run for tens of minutes.

**Then prove the model can emit a tool call.** A config that merely parses
tells you nothing, and a model that cannot call tools cannot drive the agentic
loop:

```bash
curl -s http://127.0.0.1:1234/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "qwen/qwen3.8-27b",
  "messages": [{"role":"user","content":"What files are in /tmp? Use the tool."}],
  "tools": [{"type":"function","function":{"name":"list_files","parameters":
             {"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}}],
  "max_tokens": 200}' | python3 -c "import json,sys; print(json.load(sys.stdin)['choices'][0]['message'].get('tool_calls') or 'NO TOOL CALL')"
```

Finally, paste the parts of `claude-code/CLAUDE.md` you want into your own
`~/.claude/CLAUDE.md`. That file is the operating doctrine — when to delegate,
how to shape a task, what to check on the way back. The tools without it are a
slower way to write code.

## The three ways to delegate

Pick by **who does the discovery**.

### 1. `delegate_task` — you have the context, you want a draft

```
delegate_task(task_spec, file_context="", context_files="", workdir="",
              acceptance_criteria="", style_exemplar="", thinking=True)
```

One round trip. You supply the spec and the file contents — either inline in
`file_context`, or as `context_files="src/a.kt,src/b.kt"` which the server
reads off disk so the contents never pass through your own context window. Back
comes a PLAN and a unified diff. The worker never touches your disk; you apply
what you have reviewed.

Use it for quick mechanical work where you can already name every file.

### 2. `delegate_verified` — you have an oracle, you want it to converge

```
delegate_verified(task_spec, workdir, target_files, verify_cmd,
                  context_files="", protect="", samples=3, max_revisions=2,
                  reasoning="low", lint=True, round_timeout=120)
```

This is the workhorse. What happens:

1. Your project tree is copied into a throwaway sandbox. Build caches are
   excluded (`.build`, `DerivedData`, `node_modules`, `target`, …) — several
   have absolute paths baked in and are worse than useless at a new location.
2. The untouched sandbox is scored first. That baseline is the floor.
3. **N independent drafts** are generated. Sample 1 runs greedy for a
   reproducible anchor; later samples sample, so best-of-N has something to
   choose between.
4. Each draft is written, `verify_cmd` runs, the best score wins.
5. **Revision rounds under a ratchet:** a revision is kept only if it *strictly*
   improves. Otherwise it is reverted.

Why best-of-N rather than one careful attempt: on a 30-test benchmark, six
single-shot samples with identical prompts scored **0, 0, 3, 4, 24, 29**. That
spread is wider than any effect worth tuning. The loop is the safety net. Under
it, the same task lands 30/30.

For UI work, add `render_cmd` and `judge_spec` and the model — a VLM — judges a
screenshot of its own output after the tests pass, with named visual defects
driving extra rounds under the same ratchet.

### Choosing between them: where the context is, then what the signal looks like

The three tools above split on **where the context lives** — can you name the
files, or is finding them the work. There is a second axis that matters just as
much and is easier to miss: **does each iteration produce a number that moves?**

`delegate_verified` is an *open* loop. It picks a value blind, samples N times,
and keeps the best. `delegate_agentic` is a *closed* loop — it reads its own
result back and steers on it. So the question is not only where the context is,
it is whether the worker can see the effect of what it just did.

- **A graded scalar that moves → loop.** Tuning a constant against a measurable
  ratio has a gradient to follow, and best-of-N cannot buy that at any sample
  count. Worked example: tuning a physics constant against a target window,
  `delegate_verified` failed twice (reasoning runaway at `xhigh`, nothing at
  `medium`) because it was guessing blind. `delegate_agentic` read the measured
  ratio back, changed one constant, and finished in minutes.
- **Pass/fail with no gradient → do not loop.** Open-ended logic repair reads
  "still broken" every iteration, so there is nothing to steer on: the loop
  wanders and the ratchet reverts everything. Same tool, same session, on a
  logic bug: over an hour, stalled, shipped nothing. Note *why* it did not fail
  fast — nothing was getting worse, and there is no guard for "not improving",
  only for breaking.

Graded-scalar tuning yes; open-ended logic repair no.

### 3. `delegate_agentic` — finding the context *is* the work

```
delegate_agentic(goal, workdir, target_files, verify_cmd, protect="",
                 max_iterations=12, samples=3, reasoning="low",
                 write_first=True, round_timeout=180)
```

Here the model gets tools and goes looking. Eight of them, declared on every
request — the schemas *are* the instructions, nothing is configured in LM
Studio:

| tool | what it does |
|---|---|
| `search_symbols` | find symbols by name or keyword across the indexed repo |
| `task_context` | describe the task in plain English, get the relevant code |
| `read_symbol` | one symbol's source without reading its file |
| `callers_of` | where a symbol is used |
| `read_file` | exact current contents |
| `write_file` | create a new file, or replace one it has fully read |
| `edit_file` | **surgical edit**: replace one exact `old_str` with `new_str` |
| `run_verify` | run the oracle |

The model emits structured tool calls; the server executes them and feeds the
results back. Every write is followed by a forced verify, so it always knows
whether an edit helped.

**`edit_file` is what makes edits to existing files work.** Adding four methods
to a 300-line service is not a whole-file rewrite — the model anchors on text
that exists (a closing brace, an exports line) and replaces it with that text
plus the addition. Measured on exactly that task: 20 tool calls, two surgical
edits, all 21 original endpoints intact, clean build. The same task with only a
whole-file write primitive cannot be done reliably, because the model would have
to reproduce 300 lines faithfully to add four.

**Rule of thumb:** if you can name the files in one line, use
`delegate_verified` — it is roughly twice as fast. If naming them means reading
the tree yourself, that reading *is* the work, and `delegate_agentic` does it
locally instead of at frontier rates.

Measured head-to-head on the same task (implement a module reusing two existing
helpers, with a plausible retired decoy sitting beside them):

* `delegate_verified`, spec naming both helpers and their paths: **8/8 in 206s**
* `delegate_agentic`, told only "helpers exist under `src/lib`, some are retired": **8/8 in 443s** — it searched by description, read all three files including the decoy, and chose correctly

Two more tools round it out: `ask_worker` for synthesis over a file bundle you
assembled yourself, and `worker_status` to check the endpoint before a batch.

## The rules the server enforces

These are not suggestions in a prompt. They are structural, because a stated
property gets ignored and a refusal does not.

**Your test files are hashed and protected.** Anything in `protect` is
fingerprinted before the run; any round that modifies one is rejected outright.
The worker cannot make its own exam easier.

**A write that deletes declarations is refused.** If a whole-file write to an
existing target drops symbols the file currently declares, it is rejected and
the model is handed the list of names — `REFUSED: that write would DELETE 21
symbol(s): fetchCheckIns, submitCheckIn, …`. Use `edit_file` for edits.

**Green must be true of the current state.** If a later write regresses a
previously-green run, the loop re-verifies and refuses to report success for a
state that no longer exists.

**Zero writes is not success.** A run that finishes without writing any target
file did no work, whatever the oracle says.

**The baseline is checked first.** If `verify_cmd` is already green on the
untouched tree, the report leads with a warning: this oracle detects breakage,
not completion, and cannot tell work from no work. That usually means your
oracle is a compile check when it needed to be a test that fails until the
feature exists.

**Every `verify_cmd` runs under `bash -o pipefail`.** Piping to `tail` or
`grep` is the natural thing to write, and without pipefail a failing build
piped to `tail` exits 0 and scores green.

**Build failures are named as harness faults.** If the build dies before any
test runs — a stale cache, a missing dependency, an env var — the loop reports
`HARNESS FAULT` with the reproduce command instead of scoring a draft.

**Unparsed runners are announced.** If the scorer cannot read your test
runner's output it falls back to a binary pass/fail, which makes best-of-N inert
— so it says so rather than presenting a meaningless number. Known formats:
`node --test`, vitest/jest, mocha, pytest, `swift test`/XCTest.

**A built-in linter gates every round** on defects a green suite lets through:
unbounded loops, magic loop bounds, DST-unsafe millisecond arithmetic, and
reasoning left behind in comments. It is a gate, not a score — a hit makes the
round red, so selection favours drafts that pass tests *and* lint.

**Thinking is per-request — route it by task complexity.** `reasoning_effort`
is sent on every call: `none` | `minimal` | `low` | `medium` | `high` |
`xhigh`. The delegation tools default to `low`, which is right for **simple**
work: one function to a clear spec, a port, boilerplate, a mechanical refactor,
anything the oracle fully pins.

**Use `xhigh` for complex work** — multi-file reasoning, a subtle invariant, an
algorithm with real edge cases, anything where a wrong first attempt costs a
revision round. It spends more tokens per *call* and fewer across the *task*,
because the model makes fewer mistakes and needs less self-review; the context
you tried to save by thinking less gets spent re-explaining the failure
instead. Escalate on a bounce for the same reason — a revision at the level
that just failed tends to reproduce the failure.

Two things `xhigh` costs that `low` does not:

- **Wall clock, not just tokens.** A single call can deliberate for many
  minutes on a dense model before the first output token — on one small task
  here, `xhigh` took several times the wall clock of `low` and returned
  slightly *less* output, which is the shape you should expect: the extra
  budget goes into deliberation, not into a longer answer. It is bounded by
  `WORKER_TIMEOUT_S`, *not* by `round_timeout` (which gates only the verify
  command). `delegate_verified` makes one call per sample plus one per
  revision, so multiply before starting a multi-sample run at `xhigh`.
- **Budget.** Reasoning and output share `max_tokens`, so a deliberative level
  on a tight budget can spend the whole thing thinking and return an empty
  completion. The server raises `max_tokens` to
  `WORKER_DELIBERATIVE_MIN_TOKENS` (default 24000) whenever you ask for
  `high`/`xhigh`, and says so when the context window cannot house it. Set
  `WORKER_CTX_TOKENS` to match the context length the model was loaded with,
  or the deliberative levels quietly get less headroom than they need.

At `none` the model still deliberates — it just does it *in the file*, leaving
abandoned attempts in the code. A little sanctioned thinking keeps that out of
the artifact.

**Revision rounds escalate automatically.** A revision at the level that just
failed tends to re-derive the same wrong reasoning from the same prompt, so
`delegate_verified` runs its revision rounds at `xhigh` while drafts stay at
`low`. Pass `escalate_revisions=False` if you want every round at one level.

**Whether that pays is an open question, and the tool collects the answer.**
Measured here on two self-contained single-file tasks, `low` went green on the
first call every time, so `xhigh` had no mistakes to prevent and cost several
times the wall clock for an identical result. That does not settle the harder
shapes — scattered edits in a large file, long multi-item outputs, multi-turn
discovery — so every revision round is written to `~/.worker-delegate.log` with
its draft level, revision level, passes before and after, and whether it
improved. The tasks that reach a revision round are by definition the ones
`low` could not do, which makes that log better evidence than any benchmark you
could construct.

## Know which weights are answering

If your endpoint serves a model that ships in several quantisations, check
which one is actually loaded — and do not trust the obvious field. On LM Studio
the REST `/api/v0/models` `quantization` value reports catalogue metadata, not
the loaded instance: it read `4bit` while the 8-bit weights were resident. The
CLI's `lms ls` reports the smallest variant's size regardless of what is
loaded. Only the resident footprint in `lms ps` distinguishes them.

`worker_status` prints that footprint for exactly this reason. Compare it
against the quantisation you expect, because a reload can change variant
without saying so.

Two related traps worth knowing:

- **No `@variant` suffix is a loadable key.** `@4bit`, `@8bit`, the
  `publisher/model-mlx-4bit` form — all return "Model not found". Only the bare
  hub key resolves, and it loads whatever the GUI has selected. Changing
  variant is a GUI action; the CLI cannot do it.
- **`--context-length` is not reliably honoured.** Set your context budget from
  what `lms ps` reports, not from what you asked for.

On this setup the 4-bit and 8-bit of the same 27B scored identically across a
temperature-0 battery — a 15-function module against a 16-test oracle, unicode
slugs, month-end date anchoring, largest-remainder money splitting, duration
parsing, and an agentic run that made five well-formed tool calls and fixed a
bug two files from the failing test. Seven of eight prompts diverged byte-wise
and none of the divergences was wrong. The 4-bit is worth taking for the
halved memory; the wall-clock gain was marginal and inconsistent.

Do not generalise from drafter results. A 1-layer MTP draft head collapses at
4-bit; that is a property of a single-layer component with no redundancy, and
says nothing about a 27B dense model.

## Getting good results

**Write the oracle first, and make it fail.** The worker never sees your tests.
An oracle that passes before the work starts is a regression guard, not an
acceptance test — the harness will warn you, but only you can write the test
that fails until the feature exists.

**Green means it satisfied the oracle, not that it is correct.** Best-of-N
actively selects for drafts that dodge tests you did not write. The untested
paths are still your review.

**Give it whole artefacts, not scattered edits.** The local tier is strongest
writing a new file, a self-contained module, a test suite, or a file-to-file
port from a short spec. Surgical work across a large existing file is where it
needs `edit_file` and close review.

**Specify mechanisms, not properties.** "Must not drift across DST" gets
ignored; "count calendar dates, step with `setDate`, never divide a millisecond
delta" gets followed. Same for output form: "a top-level function declaration,
no IIFE" rather than "a global function".

**Read the comments in what comes back.** The consistent gap in local output is
not correctness — it is thinner reasoning. On one task the generated code was
byte-identical to a hand-written version except it had dropped the doc comment
explaining the single non-obvious thing about those methods. Where comments are
load-bearing, the comments are the review item.

## What it handles now

Across a run of real tasks on a production codebase:

* **New files from a named context** — reliable, faithful, comments preserved
* **Edits to existing files with context it discovers itself** — works
  non-destructively via `edit_file`
* **Doc comments and design gaps a green oracle cannot see** — still yours

That covers most non-UI work. Screens are the one thing I still send to a cloud
model, and not for quality reasons: it can run the application and look at it,
which no local tier here can do.

## Performance, measured

All figures from my setup: M1 Max 64 GB, Qwen3.8-27B MLX 8-bit in LM Studio,
against a production TypeScript/Kotlin/Swift monorepo.

### Speed

The model runs at **~10.7 tok/s decode** and **~75 tok/s prefill**. Prefill is
the one to watch on a dense model — a 10k-token prompt costs about two minutes
before the first output token, which is why the doctrine pushes you to keep
delegation prompts tight.

Wall clock per call, from 150 real runs:

| tool | median | p90 | what drives it |
|---|---|---|---|
| `delegate_task` | **77s** | 578s | output length; one round trip |
| `delegate_verified` | **157s** | 380s | samples × (generate + test run) |
| `delegate_agentic` | **349s** | 1364s | iterations — half of them reading |
| `ask_worker` | **73s** | 151s | bundle size (prefill-bound) |

A typical `delegate_verified` job — a module plus tests, three samples, scored
against a real suite — lands in **three to six minutes**. The agentic loop
costs roughly **2× the verified loop** for the same task, because it is doing
the context-gathering you would otherwise do yourself.

Those runs total **12.3 hours of local compute**. All of it free, and none of
it spent on the frontier tier.

### Effectiveness

Concrete outcomes on real tasks, not benchmarks:

| task | tool | result |
|---|---|---|
| Kotlin → Swift port of a retry-policy module | `delegate_verified` | clean first pass, 228 tests green, every doc comment carried across |
| Kotlin → Swift port of a coverage calculator | `delegate_verified` | clean, 232 green |
| Offline outbox queue (new module + tests) | `delegate_agentic` | green, then needed one compile fix and one design correction on review → 241 green |
| Add four endpoints to a 22-method service + repository | `delegate_agentic` + `edit_file` | 20 tool calls, two surgical edits, all 21 existing endpoints intact, clean build; code identical to the hand-written version |
| 30-test logic module from spec | `delegate_verified` | 30/30 |

The single most useful number: on that 30-test module, **six single-shot
attempts with identical prompts scored 0, 0, 3, 4, 24, 29**. The same task under
the verified loop scores **30/30**. The loop is not a refinement — it is the
thing that makes a local model usable at all.

### What it does not do well

- **Doc comments.** The consistent gap. On the endpoint task the generated code
  was identical to the hand-written version except it had dropped the comment
  explaining the one non-obvious thing about those methods. Where comments carry
  reasoning, read them.
- **Design judgement a green oracle cannot see.** The outbox queue compiled,
  passed, and modelled "no reply at all" as impossible — the common offline
  case. A human caught it.
- **Open-ended logic repair in a loop.** `delegate_agentic` needs a signal that
  moves. Given a pass/fail bug with no gradient it reads "still broken" every
  iteration, wanders, and the ratchet reverts the lot — over an hour for nothing
  in one measured case. It does not fail fast, because nothing is getting worse.
- **UI.** Not a quality problem: nothing here can run the application and look
  at it. Defects that only a screen reveals — geometry wound inside-out, swapped
  axes, a selector that always picks the same branch — are structurally
  invisible to a headless suite, however green it is.

### Read these numbers carefully

One machine, one codebase, roughly ten substantial tasks. The per-call success
rates in my logs (66% for `delegate_verified`, 40% for `delegate_agentic`) are
**not** a measure of this build — they span a week in which the harness itself
was being fixed, and a large share of those failures were a blind test-runner
parser, a stale build cache, and a destructive-write bug, all since closed. The
task outcomes above are the honest signal; the aggregate rates are archaeology.

Expect to spend your first hour on the setup and your second on writing an
oracle that actually fails before the work starts. After that it is a tool you
hand a spec to and review the output of, like any other contributor.

---

Code and doctrine: **github.com/johnsoanes/worker-delegate**
