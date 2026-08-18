# Moving 90% of code generation off the frontier model without moving the judgment

*How a single local 27B model behind a test gate took over the mechanical share of a Claude Code workflow — and what it took to make the measurements trustworthy.*

---

**The setup, so the numbers can be placed.** Everything below was measured on a MacBook Pro M1 Max, 64 GB unified memory, ~400 GB/s memory bandwidth. The worker is **Qwen3.8-27B** — a dense 27B vision-language model trained for tool use, run as the **MLX 8-bit** build (29.5 GB resident) — served by **LM Studio** on `localhost:1234` via its OpenAI-compatible API, with **LM Studio Bionic** as the desktop UI when a human is driving. Measured on this machine: ~10.7 tok/s decode, ~75 tok/s prefill. The orchestrator is Claude Code running Claude Opus. The MCP server is a single Python file on the `mcp` and `httpx` packages, registered in `~/.claude.json`.

## The cost problem, stated plainly

A frontier model driving an agentic coding session spends most of its output tokens on work that does not need a frontier model. Across 65 million output tokens on one machine, the measured split was: 0.7% of retrieval went through an indexed tool rather than raw file reads; 1.2% of execution was delegated rather than typed directly; 100% of tokens ran on the most expensive tier. In one session, 1,875 read calls, 1,110 test runs and 775 edits happened against 56 delegations — roughly 159,000 frontier-model output tokens per delegation.

The interesting finding was not the ratio. It was that every previous plan to fix it had failed on *adoption*, not design, and nothing had measured that. Doctrine written into a config file produced 0% change. A tool with a hook that fires at the moment of decision produced adoption. The lesson generalised: **tier by phase, and give each tier plumbing, not prose.**

## The architecture that emerged

Three tiers, each with a tool that surfaces "this is your job" at the moment it matters:

| tier | what it keeps | mechanism |
|---|---|---|
| Frontier (Claude Opus) | design, specification, oracle authorship, final review | the orchestrator; writes the tests the worker will be judged against |
| Local worker (Qwen3.8-27B, MLX 8-bit, one resident instance in LM Studio) | generation, ports, mechanical logic, repo discovery | an MCP server exposing five tools, all gated by tests the model never sees |
| Mid-tier cloud model | screens, build-fix loops, anything that needs to run the app and look | a subagent with repo access |

The local tier is the one that moved. It is Qwen3.8-27B at 8-bit, served by LM Studio on an M1 Max with 64 GB, at ~10.7 tok/s decode — slow by any cloud standard. It was chosen on quality-per-attempt, not throughput, after two field artifacts (a complete weather app with proper XSS discipline and versioned storage; a driving game whose comments record real debugging discoveries) showed what it could produce inside an agentic harness.

## The tool that carries the weight: best-of-N under a ratchet

`delegate_verified` is the workhorse. The frontier model writes a spec and an acceptance suite; the server copies the project tree into a sandbox, samples N independent drafts from the worker, scores each against the suite, keeps the best, then runs revision rounds under a ratchet — a revision is kept only if it strictly improves. The test files are hashed and any round that touches them is rejected.

Why best-of-N rather than one careful attempt: on a 30-test benchmark oracle, the same model with byte-identical prompts scored **0, 0, 3, 4, 24, 29** across six single-shot samples. That spread is wider than any effect worth measuring. The loop is the safety net; the model is the engine. Under the loop the same task went 30/30.

Two things were added after reading a "perfect" 30/30 file:

- **A built-in linter that gates every round.** The winning file carried three abandoned attempts left *executing* before the one that worked, a `while(true)`, two 100,000-iteration "bounds", and the exact millisecond division the spec had forbidden. All invisible to a green test suite. The linter fails the round on those classes, so selection now favours drafts that pass tests *and* lint. It is a gate, not a score — folding findings into the pass count would corrupt the ratchet.
- **A default reasoning level of "low".** At "none" the model still deliberated — in the artifact. A little sanctioned thinking kept it out of the code: same 30/30, zero abandoned attempts, every loop bounded, 275 lines instead of 331.

## Closing the capability gap: letting the local model see the repo

The standing objection to a local worker was structural: it sees only what the orchestrator pastes into its prompt. Assembling that context for a task that touches several files is itself frontier-model work — and when the bundle approaches the size of the code, the delegation stops paying.

`delegate_agentic` addresses that directly. The server declares seven tools per request — semantic search, task-context retrieval, symbol body, callers, read, write, verify — and LM Studio renders the schemas into the model's system turn. The model emits structured tool calls; the server executes them and feeds results back. Nothing is configured in the inference server; the tool schemas *are* the instructions.

Measured head-to-head on a discovery task (implement a module that must reuse two existing helpers, with a plausible retired decoy alongside):

- `delegate_verified` with hand-assembled context: **8/8**, 206s — but the spec named both helpers and their paths, i.e. the discovery was done at frontier rates.
- `delegate_agentic` told only "helpers exist under `src/lib`; find and reuse them; some are retired": **8/8**, 443s. It searched by description, read all three files including the decoy, and chose correctly.

On a real cross-platform repository, unprompted, it found the web and Android implementations of a subsystem, the repository class, the entry type, and went looking for the existing test — no path supplied. Discovery is capable and iteration-expensive; the rule that fell out is simple: **if you can name the files in one line, use the verified loop; if naming them means reading the tree yourself, that is the work, and the agentic loop now does it locally.**

## What made the numbers trustworthy: the harness was wrong more often than the model

The uncomfortable statistic from the tuning session: **seven of eight anomalies were the instrument.** Each produced a number that read as a model verdict.

- The wrong test runner (vitest for a `node:test` suite) crashed before an assertion ran; the parser reported a serene `0/0`.
- A copied SwiftPM build cache carried absolute paths; every sample's build died before a test ran, all tied at the binary fallback, and the loop "shipped" sample 1 by luck. For Swift projects the verify loop had never run.
- The scorer had no XCTest rule, so `Executed 228 tests, with 0 failures` fell through to `0/1`. A regression check for that fix found a second hole: vitest's mixed line `Tests 14 passed | 1 failed` parsed as 14/0.
- A hand-rendered chat prompt dropped the turn-closing token; it scored [29,29,30] and nearly became a finding that "prompt rendering beats thinking".
- A model asked to port files it had never been given — because an unknown keyword argument was silently dropped — was recorded as "invents APIs", "reasoning runaway", "hallucinated tool calls". Given the source, one clean run: every doc comment carried across, idiomatic target-language code, exact test parity, 228 green.

Three rules came out of that, and they are worth more than any model choice:

1. **Suspect the harness before the model.** When every sample scores identically, the scorer is not reading the runner.
2. **Before recording a model defect, prove the model saw its inputs.** Invention, runaway and tool-hunting are the *rational* responses to an empty prompt.
3. **Instruments must announce their own failure.** The loop now reports `SCORER DID NOT PARSE THE RUNNER` and `HARNESS FAULT — the build died before any test ran` rather than a misleading score. Each of those messages sent a reviewer to a real bug within minutes.

## Two things that did not work, recorded so nobody re-tests them

**Speculative decoding on Apple silicon.** The MTP drafter was rebuilt from the one shard that carries the heads (the MLX conversions strip them, so the flag in the inference server is a silent no-op). Acceptance was 80–91%, output byte-identical — and throughput fell as block size rose, because on a ~400 GB/s part each drafted position costs about a full target step. Corroborated against a llama.cpp issue on the same chip and Apple's own ReDrafter numbers before being written down as settled. The chip is the wrong shape for the technique.

**Turning thinking on for the previous worker (Gemma 4 26B-A4B).** Its template suppresses thinking by prefilling a closed think channel — and skips that suppression after any tool call, so it was already thinking unasked in every agent loop. Enabling it explicitly on a real spec ran away: 24,000 tokens, 41 code blocks, no answer.

## What the setup looks like now

One resident model — Qwen3.8-27B, MLX 8-bit, in LM Studio on an M1 Max 64 GB. Three local tool shapes (spec-driven regen, best-of-N verify, repo-discovery agentic), all measured on the same oracles. Thinking controlled per-request via the standard `reasoning_effort` field, verified forwarded. Long loops that heartbeat instead of hitting the client's idle abort. A doctrine file, read by the orchestrator at session start, in which every rule carries the measurement and the date it was taken.

The mid-tier cloud model's territory narrowed to what the local tiers genuinely cannot do: run the application and look at it. That is a smaller gap than "cannot see the repository", and it is now stated precisely rather than assumed.

The code and the doctrine are at **github.com/johnsoanes/worker-delegate**. The doctrine is the part worth reading first; the server without it is a slower way to write code.
