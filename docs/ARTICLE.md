# Claude directs, a local model writes the code

*How a small local model took over most of the code-writing in my Claude Code workflow — and why getting the measurements right was harder than getting the model right.*

First, the hardware, so you can place the numbers. All of this ran on a MacBook Pro M1 Max with 64 GB of unified memory (~400 GB/s bandwidth). The worker is Qwen3.8-27B — dense 27B, vision-language, trained for tool use — in the MLX 8-bit build, which sits at 29.5 GB resident. LM Studio serves it on localhost:1234 through its OpenAI-compatible API; when a human is driving, LM Studio Bionic is the UI. On this machine it decodes at about 10.7 tok/s and prefills at about 75. The orchestrator is Claude Code running Opus. The MCP server between them is one Python file using the mcp and httpx packages, registered in ~/.claude.json.

## The cost problem

If you watch a frontier model drive an agentic coding session, most of its output tokens go to work that plainly doesn't need a frontier model. I counted, across 65 million output tokens on one machine: 0.7% of retrieval went through an indexed tool instead of raw file reads, 1.2% of execution got delegated instead of typed directly, and 100% of the tokens ran on the most expensive tier. One session had 1,875 read calls, 1,110 test runs and 775 edits against 56 delegations — call it 159,000 frontier output tokens per delegation.

What surprised me wasn't the ratio. It was that I'd tried to fix this before, more than once, and every attempt had failed on adoption rather than design — and I'd never measured that. Writing doctrine into a config file changed behaviour by exactly 0%. A tool with a hook that fires at the moment of decision actually got used. That's the lesson I'd generalise: tier by phase, and give each tier plumbing, not prose.

## The architecture that came out of it

Three tiers, each with a tool that says "this is your job" at the moment it matters:

* **Frontier (Opus):** design, specs, writing the acceptance tests, final review. It's the orchestrator, and it writes the tests the worker gets judged against.
* **Local worker (Qwen3.8-27B, 8-bit, one resident instance):** generation, ports, mechanical logic, repo discovery. It sits behind an MCP server exposing five tools, all gated by tests the model never sees.
* **A mid-tier cloud model:** screens, build-fix loops, anything that needs to actually run the app and look at it. It gets a subagent with repo access.

The local tier is the one that moved. 10.7 tok/s is slow by any cloud standard. I picked the model on quality-per-attempt, not throughput, after two field artifacts — a complete weather app with proper XSS discipline and versioned storage, and a driving game whose comments record real debugging discoveries — showed what it could do inside an agentic harness.

## The workhorse tool: best-of-N under a ratchet

`delegate_verified` does most of the work. The frontier model writes a spec and an acceptance suite; the server copies the project tree into a sandbox, samples N independent drafts from the worker, scores each against the suite, keeps the best, then runs revision rounds under a ratchet: a revision is only kept if it strictly improves. The test files are hashed, and any round that touches them gets thrown out.

Why best-of-N instead of one careful attempt? On a 30-test benchmark oracle, single-shot samples with byte-identical prompts scored 0, 0, 3, 4, 24, 29 across six runs (four of those were the previous worker, Gemma, and two were Qwen3.8 with reasoning off — both models showed the same shape). That spread is wider than any effect I'd want to measure. The loop is the safety net. Under it, the same task went 30/30.

Two additions came from actually reading one of those "perfect" 30/30 files:

**A linter that gates every round.** The winning file contained three abandoned attempts still executing before the one that worked, a `while(true)`, two 100,000-iteration "bounds", and the exact millisecond division the spec had forbidden — all invisible to a green test suite. The linter fails the round on those classes, so selection now favours drafts that pass tests *and* lint. It's a gate, not a score; folding lint findings into the pass count would corrupt the ratchet.

**A default reasoning level of "low".** At "none" the model deliberated anyway — inside the artifact. Giving it a little sanctioned thinking kept it out of the code: same 30/30, zero abandoned attempts, every loop bounded, 275 lines instead of 331.

## Letting the local model see the repo

The standing objection to a local worker was structural: it only sees what the orchestrator pastes into its prompt. Assembling that context for a multi-file task is itself frontier work, and once the bundle approaches the size of the code, the delegation stops paying.

`delegate_agentic` goes at that directly. The server declares seven tools per request — semantic search, task-context retrieval, symbol body, callers, read, write, verify — and LM Studio renders the schemas into the model's system turn. The model emits tool calls, the server executes them and feeds results back. Nothing is configured in the inference server; the schemas are the instructions.

Head-to-head on a discovery task (implement a module that must reuse two existing helpers, with a plausible retired decoy sitting next to them):

* `delegate_verified` with hand-assembled context: 8/8 in 206s — but the spec named both helpers and their paths, so the discovery had already been done at frontier rates.
* `delegate_agentic`, told only "helpers exist under src/lib; find and reuse them; some are retired": 8/8 in 443s. It searched by description, read all three files including the decoy, and chose correctly.

On a real cross-platform repo, unprompted, it found the web and Android implementations of a subsystem, the repository class, the entry type, and went looking for the existing test — no paths supplied. So: discovery works, but it's iteration-expensive. The rule that fell out is simple. If you can name the files in one line, use the verified loop. If naming them means reading the tree yourself, that *is* the work, and the agentic loop now does it locally.

## The harness was wrong more often than the model

The uncomfortable statistic from tuning: seven of eight anomalies were the instrument, and every one of them produced a number that read like a model verdict.

The wrong test runner (vitest on a `node:test` suite) crashed before an assertion ran; the parser reported a serene 0/0. A copied SwiftPM build cache carried absolute paths, so every sample's build died before a test ran, everything tied at the binary fallback, and the loop "shipped" sample 1 by luck — for Swift projects the verify loop had never actually run. The scorer had no XCTest rule, so "Executed 228 tests, with 0 failures" fell through to 0/1; the regression check for that fix found a second hole, where vitest's mixed "Tests 14 passed | 1 failed" line parsed as 14/0. A hand-rendered chat prompt dropped the turn-closing token, scored [29, 29, 30], and nearly became a finding that "prompt rendering beats thinking". And a model asked to port files it had never been given — an unknown keyword argument was silently dropped — got written up as "invents APIs", "reasoning runaway", "hallucinated tool calls". Given the source, it did it in one clean run: every doc comment carried across, idiomatic code in the target language, exact test parity, 228 green.

Three rules came out of that, and I'd rate them above any model choice:

1. **Suspect the harness before the model.** When every sample scores identically, the scorer isn't reading the runner.
2. **Before recording a model defect, prove the model saw its inputs.** Invention, runaway and tool-hunting are rational responses to an empty prompt.
3. **Instruments must announce their own failure.** The loop now says `SCORER DID NOT PARSE THE RUNNER`, or `HARNESS FAULT — the build died before any test ran`, instead of emitting a misleading score. Each of those messages sent a reviewer to a real bug within minutes.

## Two dead ends, recorded so nobody re-tests them

**Speculative decoding on Apple silicon.** I rebuilt the MTP drafter from the one shard that carries the heads (the MLX conversions strip them, so the flag in the inference server is a silent no-op). Acceptance was 80–91%, output byte-identical — and throughput fell as block size rose, because on a ~400 GB/s part each drafted position costs about a full target step. I checked this against a llama.cpp issue on the same chip and Apple's own ReDrafter numbers before writing it down as settled. The chip is the wrong shape for the technique.

**Turning thinking on for the previous worker (Gemma 4 26B-A4B).** Its template suppresses thinking by prefilling a closed think channel — and skips that suppression after any tool call, so it was already thinking unasked in every agent loop. Enabling it explicitly on a real spec ran away: 24,000 tokens, 41 code blocks, no answer.

## Where it stands

One resident model — Qwen3.8-27B, MLX 8-bit, LM Studio, M1 Max 64 GB. Three local tool shapes (spec-driven regen, best-of-N verify, repo-discovery agentic), all measured on the same oracles. Thinking is controlled per-request via the standard `reasoning_effort` field, and I verified it's actually forwarded. Long loops heartbeat instead of tripping the client's idle abort. And there's a doctrine file, read by the orchestrator at session start, where every rule carries the measurement behind it and the date it was taken.

The mid-tier cloud model's territory has narrowed to what the local tiers genuinely can't do: run the application and look at it. That's a smaller gap than "can't see the repository", and it's now stated precisely instead of assumed.

Code and doctrine: **github.com/johnsoanes/worker-delegate**. Read the doctrine first — the server without it is just a slower way to write code.
