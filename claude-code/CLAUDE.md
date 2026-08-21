# Delegation doctrine for a local-worker MCP

This is a machine-wide `CLAUDE.md` section, lifted from a working setup and
sanitised. Every rule below was measured before it was written down. It is
deliberately dense: it is read by the orchestrating model at the start of every
session, not by a human, and it earns its length by being specific about
mechanisms rather than properties — a stated property gets ignored, a named
mechanism gets obeyed.

Paste the parts you want into your own `~/.claude/CLAUDE.md`. Model names,
speeds and file paths are this machine's (M1 Max 64 GB, LM Studio, one
resident 27B 8-bit worker); adjust them, keep the rules.

---

## Delegation policy

You are the orchestrator: plan, decompose, delegate, review, integrate. Do not
do mechanical implementation yourself when a worker fits — conserve top-tier
capacity for judgment. The failure mode to avoid is running execution loops at
frontier rates: read, edit, run tests, read, edit, for hundreds of turns.

Tier by PHASE, not by session. You keep design, spec and oracle authorship, and
final review. Everything below that goes down a tier.

---

### 1. Routing

Ask three questions: **is there an oracle?**, **do I already know which
files?**, and **does each iteration produce a number that MOVES?**

The first two decide which tool CAN do the work. The third decides whether a
loop is worth paying for, and it is the one that gets skipped.

- **Oracle exists, and I can name the files** → `delegate_verified`. Best-of-N
  drafts scored against your test command in a sandbox. The fastest path, and
  the one that regenerates whole artifacts rather than patching them.
- **Oracle exists, but finding the context IS the work** → `delegate_agentic`.
  The worker searches the repo itself. Slower, because it is doing the reading
  you would otherwise do at frontier rates — which is exactly why it is worth it.
- **One round trip, no runnable oracle, you name every file** → `delegate_task`.
  Spec in, PLAN + diff out. Nothing runs; the review is entirely yours.
- **No oracle, mechanical, and it needs to RUN THE APP AND LOOK** →
  `sonnet-worker`. This is the real boundary the local tiers cannot cross.
  The tells: three or more near-identical files, a build-fix loop, a task whose
  only oracle is the compiler, or anything visual on a real device.
- **No oracle and it needs judgment** → you. This is the only tier that should
  be reading files to form an opinion.

**The SIGNAL SHAPE decides between sampling and looping, and it is a different
axis from where the context lives.** Best-of-N is OPEN loop: it picks a value
blind and hopes one of N samples lands. An agentic run is CLOSED loop: it reads
its own result back and steers. So the question is not where the context is —
it is whether the worker can SEE THE EFFECT of what it just did.
- **A graded scalar that moves → loop.** Tuning a constant against a measurable
  ratio has a gradient to follow, and best-of-N cannot buy that at any sample
  count. Field case (a driving game's handling): `delegate_verified` failed
  twice — reasoning runaway at `xhigh`, nothing at `medium` — because it was
  guessing a constant blind against a target window. `delegate_agentic` read
  the ratio back, changed ONE constant, and finished in minutes; the car went
  from 21% to 75% on-road.
- **Pass/fail with no gradient → do NOT loop.** Open-ended logic repair reads
  "still broken" every iteration, so there is nothing to steer on: the loop
  wanders and the ratchet reverts everything. Field case, SAME tool and same
  session: over an hour burned, stalled, shipped nothing. Note WHY it did not
  fail fast — nothing was getting worse, and there is no guard for "not
  improving", only for breaking. Graded-scalar tuning yes; open-ended logic
  repair no.

Never block on an unavailable worker — degrade one tier and continue. Never
delegate what you cannot spec precisely in one message.

**What the top tier is actually for: noticing ABSENCES.** The findings that
justify the expensive tier are things that are NOT there — a tree that does not
compile and no CI job to say so; a field that cannot express an explicit null,
so deleted text silently returns; a feature the UI offers that the API rejects.
A cheaper tier answers the question asked. It does not notice the question
nobody asked.

**Adoption moves where plumbing exists and nowhere else.** When you see a
Sonnet-shaped task, say "that is sonnet-worker" out loud in the plan before
starting — there is no hook to catch it.

---

### 2. Shaping the task

The worker wins on **whole artifacts from a short spec**: a new file, a
self-contained module, a test suite, a file-to-file port. It loses on
**scattered edits through a large existing file** — you ship the whole file,
review the whole return, and one-character regressions hide inside faithful
restatement.

- Prefer whole-artifact generation. `delegate_agentic` closes most of the edit
  gap (it has `edit_file`, an exact-match replace), but the shape still holds:
  additive and surgical work is fine, renames and sweeping restructures are not.
- **Spec cost vs code cost.** If a spec tight enough for the worker would be
  nearly as long as the code — config glue, one-off scripts, half a dozen
  surgical edits with known anchor text — write it yourself. Short spec plus
  long self-contained output is the delegation case.
- **Size by OUTPUT, not input.** The binding constraint is generated volume;
  reasoning and code share one budget. Chunk by what comes BACK — roughly 800
  lines per call. One big call is allowed for a genuinely contiguous file;
  budget minutes and review the tail hardest. A reasoning-runaway abort means
  "split the task", not "retry harder".
- For edits to an existing file, cap at ~6–8 items on files over ~400 lines
  (~15 only for small or greenfield work), and apply the result as re-derived
  targeted edits rather than wholesale.

---

### 3. Writing the spec

- **First line states the output contract** — "Reply: PLAN + unified diff for
  X.kt". Implicit contracts get plan-with-no-diff replies; a diff request left
  in `acceptance_criteria` alone gets ignored.
- **For ANY edit to an existing file, paste this block at the TOP of
  `task_spec`.** Prose asking for surgical edits is ignored; the numbered block
  is obeyed:
  > - Every hunk must be an IN-PLACE edit. Do NOT move any function, block or
  >   section.
  > - Do NOT delete, reword, relocate or re-indent any existing comment.
  > - `<name any file/function/endpoint that must not appear in the diff>`
  > - Do NOT make changes that are not on this list.
- **The worker is STATELESS and sees only what you send.** Full contents of
  every needed file in `file_context` (or `context_files` to read them off disk
  without passing through your context). A revision must re-send the current
  file or it will hallucinate the surroundings.
- Style exemplars go in `style_exemplar`, never `file_context` — the parity
  check treats `file_context` as source and flags exemplar comments as dropped.
- **The spec must be satisfiable and self-consistent.** It implements impossible
  or contradictory instructions faithfully instead of pushing back. Re-read for
  contradictions before sending; you will not be warned. Where a rule genuinely
  does not exist in the prior art, the worker searching for it and refusing to
  invent one is correct behaviour — read the spec for satisfiability before
  blaming the loop.
- **For known hazards, specify the MECHANISM, not the property.** "Must not
  drift across DST" gets ignored; "count calendar dates, never derive day counts
  from a millisecond difference" gets obeyed. Inclusive boundaries are the same
  trap — write the loop ("iterate i = 0..N-1 and subtract i days") rather than
  the property ("the N days ending today INCLUSIVE"). Mechanism rules shift the
  odds; they do not guarantee.
- **Pin the output FORM, not just the behaviour.** "A single global function"
  legitimately permits an IIFE assigning to `window`, invisible to an oracle
  that loads the file directly. Say "top-level function declaration, no IIFE,
  no window".
- **A rule given once applies to every branch — say so.** Specced one uniform
  denominator, it will invent per-branch formulas.
- State the platform floor for platform-targeted code (e.g. minSdk 26).
- **Erased types are claims, not guarantees.** A TypeScript declaration says a
  field is present; the runtime emits null, and the TS side never feels it. When
  porting from an erased-type source, derive nullability and shape from the code
  that PRODUCES the value, and put the declarations you actually verified into
  the spec.
- List arguments (`context_files`, `target_files`, `protect`) are
  comma-separated strings, never JSON arrays. The server rejects the wrong shape
  now, but a rejected call is still a wasted round trip.

---

### 4. Oracles

The oracle is what makes the whole economics work. Everything else is shaping.

- **Write the acceptance suite BEFORE delegating**, with fixtures that share no
  machinery with the code under test — hardcode the values, so the tests cannot
  inherit the code's bugs. The worker never sees it.
- **The oracle must FAIL until the goal is met.** A compile-only oracle is a
  regression guard, not an acceptance test: "the app must build" cannot fail on
  an unmodified tree, so it never gates ADDING anything. The loops probe the
  baseline first and warn when it is already green — read that warning.
- **Green means it SATISFIED the oracle.** Best-of-N actively selects for drafts
  that dodge tests you do not have, so the untested-path review is still yours.
  The canonical case: a draft that would have scored full marks, whose two real
  defects were an invented catch-block on an untested path and both source doc
  comments dropped.
- **Put lint in `verify_cmd`, not just tests.** The loop converges to whatever
  that command measures, so anything only a linter sees — API-level misuse, dead
  state, platform gates — is free to be wrong. Check it ABORTS rather than warns;
  an inherited `abortOnError=false` silences it at zero benefit.
- **`protect` your test files.** They are hashed, and any round that edits them
  is rejected outright.
- Tests failing in EVERY sample point at your SPEC, not at the code.
- **Generated tests are unverified until run.** Correct expectations require
  simulating behaviour, which the worker cannot do. A failing generated test is
  honest; the hazard is one that passes for the wrong reason and freezes a bug.
  Run them, then mutate the source to prove they fail.
- **Hangs are an output class.** Run generated code with a timeout, or one
  process per test, or a single non-terminating loop takes the suite down.
- **Desktop-green is not device-safe.** Compiler and JVM tests see a desktop
  JDK; API-level defects are visible only to the platform linter.

---

### 5. UI work

A UI spec is: **a reference image, the signature, and the handful of
invariants.** If it is longer than that, it is describing appearance and should
be a picture instead. Prose geometry does not compress — weights and paddings
transcribed into a spec are lossy and expensive, and a property ("so they line
up") is not actionable once text wraps.

- **The reference image is for YOU and the JUDGE, not for the coder.**
  `reference_png` reaches the judge only; the coder call carries plain text.
  Its highest value is upstream, on you: capturing the real screen once revealed
  that the screen being specced did not exist, and the earlier delegation had
  faithfully built an invention.
- **It cannot replace the spec.** Thin-spec-plus-picture loses to a plain spec.
  The failure mode is not a coder lacking a picture — it is a coder confidently
  inferring structure from whatever it can see, which is the DATA SHAPE: given
  `beforeX`/`afterX` field names it will build Before/After columns that
  appear in no spec. So capture the reference first, read it yourself, then
  write a short spec that MATCHES it and NAMES the structure — columns, order,
  grouping, sort. The picture stops you inventing structure; it does not excuse
  you from stating it.
- What the reference buys downstream: the judge switches from evaluation to
  COMPARISON, reporting only structural differences and explicitly ignoring
  colour, typeface, spacing scale and exact wording — platforms differ there by
  design, and without that exclusion every run returns noise. A missing or blank
  reference FAILS the call rather than degrading to checklist mode.
- **The judge owns presence, absence and layout ONLY.** It catches blank buttons
  that survive an all-green oracle. It misreads struck-through text every time —
  exact copy stays in the DOM oracle.
- **The judge cannot see an invariant.** Everything that matters and does not
  show must be pinned by tests or goldens, never by iteration against a judge. A
  table showing a percentage where it should show a count is beautifully aligned
  and completely wrong; a chart line drawn to the floor across an unlogged week
  looks fine and is the worst defect in the product.
- **The worker IS the vision judge** — it is a VLM, so screens route to it with
  no model swap. Pointing `WORKER_VISION_MODEL` elsewhere reintroduces the
  load-eviction race. Don't, without cause.
- `render_cmd` is a headless-Chrome one-liner writing `{png}` over a demo page
  you supply as harness — protect it like the tests. Named defects drive extra
  rounds, kept only if tests stay green AND the defect count strictly drops.
  Keep that ratchet: anything looser selects for drafts that satisfy the judge's
  blind spots.

**For native screens, the device render loop.** A preview activity in the LOCAL
build variant only, rendering ONE screen by name from fixed data, plus a capture
script. Determinism is the whole game: same fixtures, a week apart, must give
the identical image — then a diff means the code changed.

- **The harness needs its own verifier.** A render command pointing at a path
  the sandbox does not copy produces a blank page, and the judge reports
  "missing headings, missing figures" in perfect good faith. So: the preview
  logs which screen it drew and the script refuses to hand over a mismatched
  picture; force-stop before launching (a running instance never re-reads the
  intent); wait for content, never a fixed sleep.
- **Every run: open the PNG yourself.** The judge's verdict is not the render.
- **Fixtures are code** — give their arithmetic its own assert. A sign error in
  a fixture once made a summary teach the reverse of its own table.

---

### 6. Reviewing what comes back

Nothing reaches disk unreviewed. The worker never touches your tree.

- **Prefer diffs.** When a whole file comes back where a diff was asked for, the
  tool appends a COMPUTED DIFF against `file_context` — read that, not the file.
  It is the only thing that reliably catches the invisible single character
  (`" done"` → `"done"`: compiles, lints, passes, silently breaks styling).
- **Tail decay.** Early items are clean, late items go structurally wrong.
  Review the last third hardest, or size the call so there is no last third.
- **Fabrication.** It invents plausible comments and domain claims — legal,
  medical, numeric — not present in the source. The tool appends a deterministic
  COMMENT PARITY note: DROPPED means restore, NOT-IN-SOURCE means strip.
  Semantic review of wording and domain claims stays yours.
- **Where comments are load-bearing, the comments ARE the review item.** A port
  can come back structurally identical to a hand-written commit and still have
  dropped the one doc comment carrying the reason a method exists. That is not a
  harness gap to chase — a green oracle cannot see it, and the review can.
- **The plan can lie.** It will claim "adding a hard cap on iterations" with no
  cap in the code. Diff the PLAN against the actual code, not just against the
  spec.
- **Run the acceptance criteria yourself**; never trust the self-report. A
  TIMEOUT reply carries partial output — salvage it or re-scope smaller.
- **Suspect your harness before the model.** A `vm.runInNewContext` sandbox has
  its own prototypes, so structurally identical values compare unequal —
  phantom failures charged to the worker until the harness was fixed. In one
  investigation, harness bugs outnumbered model defects seven to one.
- **Before recording a model defect, prove the model saw its inputs.** An
  empty-context probe produces invention, reasoning runaway and tool-hunting as
  the RATIONAL responses, and they read exactly like model faults. When a tool
  returns a path that starts with a bracket or a quote, the argument is wrong,
  not the formatting. A probe that "proves" behaviour must first prove the tool
  ACCEPTED the argument — an unknown kwarg silently dropped proves nothing.
- **When every sample scores identically, suspect the PARSER before the model.**
  Identical scores across independent samples is the signature of a scorer that
  is not reading the runner, which turns the ratchet off silently. A "0/1" in a
  report is a red flag, not a score.

---

### 7. When it's wrong

- **Bounce mechanical, hand-fix behavioural.** Compiler, lint and test failures
  go back via `revise_task` — verifier output verbatim plus the FULL current
  files. Two failed bounces, then fix by hand and record the pattern. Defects
  the worker cannot reason about — timing, ordering, what the user sees,
  anything needing execution — must NOT be bounced; it will answer confidently
  and wrongly.
- **A bounce can regress what was already right.** Re-run the FULL suite after
  every bounce, never just the tests that were failing. (This is precisely what
  `delegate_verified`'s ratchet exists to prevent: a revision is kept only if it
  strictly improves, otherwise reverted.)
- **Read the diff before bouncing.** Some defects compile clean and explode at
  runtime — negative indices, truthiness, coercion. Do the semantic read FIRST
  and send semantic findings down WITH the compiler errors in one call.
- **Escalate on invention.** The two-bounce rule covers mechanical failures
  only. If a revision fabricates — invented comments or invariants, extra tests
  beyond spec, restored prose rewritten — stop immediately.
- **Comment restoration is manual**, never a worker task: parity lists the
  dropped text and the source shows where it belongs. Seconds for you, a
  fabrication hazard for a stateless worker.

---

### 8. Measuring anything

**One run is a draw, not a measurement.** Byte-identical spec, same model,
three samples: the spread is wider than any effect worth measuring. Never
conclude that a prompt change helped, or that one model beats another, from a
single run.

Sample at least three, and compare **DEFECT CLASSES** — did a hang appear? did
it invent a per-branch formula? — which are near-binary and stable, rather than
scores, which are dominated by variance. Note also that suites undercount: a
run can ship a defect no test can see.

---

### 9. Tier 1b — the reading tier (`ask_worker`)

Subordinate to the tokensave-first rule at the top of this file: tokensave
answers "where / what / who-calls"; `ask_worker` never does. Its only job is
semantic synthesis over a file set you have already identified — invariants,
data flows, prose summaries, exhaustive surveys across a bundle you assembled on
purpose.

- Build the bundle ONCE per session (`cat <files> > /tmp/<proj>-bundle.txt`),
  keep it byte-stable so the prefix cache makes repeat calls cheaper, and BATCH
  up to about five questions per call. The first call on a big bundle pays
  minutes of prefill — fire it early.
- Use tokensave to DECIDE which files go in the bundle. Never ask the worker
  which files matter.
- Read files yourself ONLY when your own judgment of the code is the deliverable
  — design review, security, diff review before applying.

The reader cites files and says NOT IN BUNDLE rather than guessing; treat
uncited claims as suspect. **Known failure mode:** when the bundle REFERENCES a
symbol defined elsewhere, it may reconstruct plausible values instead of saying
NOT IN BUNDLE. The tool appends an ADVISORY quote check — prose quotes held to
byte-exact match, identifier-shaped quotes flagged only when their word-core is
absent. A flag means "go verify", not "fabricated". When a question chases exact
strings, make sure the defining file is in the bundle.

---

### 10. Tier 2 — `sonnet-worker` (subscription, slow quota burn)

Repo access, multi-file edits, verification, and anything that must run the app
and look. Implementing across files, writing AND running tests, mechanical
refactors and renames, work too large for the local worker's prompt budget. It
reads files itself, edits directly, and runs tests; review its summary.

### 11. Tier 3 — yourself

Architecture and API design, security / auth / payment-adjacent logic, ambiguous
specs, interactive debugging, and final review of all worker output.

---

### 12. The setup

**The worker: `qwen/qwen3.8-27b`** — one model for all local work, including
vision. Dense 27B, MLX **4-bit**, VLM, trained for tool use. Chosen on
quality-per-attempt, not throughput.

- **The 4-bit is the standard.** Measured head-to-head against the 8-bit on one
  battery at temperature 0, same harness, same prompts: identical scores on
  every check — a 15-function module against a 16-test oracle, unicode slugs,
  month-end anchor drift, largest-remainder pence splitting, duration parsing —
  plus a clean `delegate_agentic` run that made five well-formed tool calls,
  traced a bug two files away from the failing test, and fixed it surgically.
  Seven of eight prompts diverged byte-wise; not one divergence became a wrong
  answer. Take it for the MEMORY (16 GB vs 29.5 GB), not the speed — the
  wall-clock gain was marginal and inconsistent, one prompt actively slower.
- **The 4-bit DRAFTER finding does not apply to the worker.** A 1-layer MTP
  drafter died at 4-bit (acceptance 80% to zero). That is a result about a
  single-layer head with no redundancy, not about a 27B dense model. Reading it
  as the latter is what left the 8-bit pinned, unmeasured, and costing double
  the memory for nothing.
- **No variant suffix is a loadable key, in either direction.** `@8bit`,
  `@4bit`, `lmstudio-community/...-mlx-4bit`, `qwen3.8-27b-mlx@4bit` — every
  form returns "Model not found". Only the bare hub key resolves, and it loads
  whatever LM Studio's GUI has selected. **Changing variant is a GUI action;
  the CLI cannot do it.**
- **VERIFY WHICH WEIGHTS ARE RESIDENT — the obvious instruments lie.** The REST
  `/api/v0/models` `quantization` field reported "4bit" while the 8-bit was
  resident; `lms ls` reports the smallest variant's size whatever is loaded.
  Only the footprint in `lms ps` separates them (16.08 GB vs 29.53 GB), and
  `worker_status` now prints it for exactly this reason. A reload can change
  variant silently and nothing else says so — which is how this setup ran for
  months without anyone knowing which weights were answering.
- **One resident model is a rule, not a preference.** opencode, the worker MCP
  and the render judge all point at the same key, so LM Studio never swaps
  models mid-task. A second big model reintroduces the eviction race that kills
  agent runs with `{"message":"Model unloaded."}`.
- **Thinking is per-request and structural.** `reasoning_effort` is forwarded to
  the chat template (`none` | `minimal` | `low` | `medium` | `high` | `xhigh`;
  a bogus value 400s, which is how you know it is delivered). `none` prefills a
  closed `<think></think>`, so zero deliberation is possible.
  **Route by task COMPLEXITY, not by cost intuition.** The intuition is that a
  cheap level is the thrifty choice; on hard work it is the opposite.
  - **`low` for SIMPLE delegated work** — one function to a clear spec, a port,
    boilerplate, a mechanical refactor, anything the oracle fully pins. This is
    the default on every delegation tool and should stay that way.
  - **`xhigh` for COMPLEX work** — multi-file reasoning, a subtle invariant, an
    algorithm with real edge cases, anything where a wrong first attempt costs a
    revision round. It spends more per CALL and less across the TASK: fewer
    mistakes means less self-review and fewer bounces, so the context you were
    trying to save by thinking less is spent re-explaining the failure instead.
  - **Escalate on the bounce — the loops now do this for you.** A revision at
    the level that just failed tends to re-derive the same wrong reasoning from
    the same prompt, so `delegate_verified` runs revision rounds at `xhigh`
    while drafts stay at `low` (`escalate_revisions=False` to disable, for a
    controlled comparison). On the MANUAL path — `revise_task` — it is still
    yours to pass: spend the second of your two bounces on `xhigh`.
  - **The open question answers itself from real work.** Whether the extra
    deliberation actually pays is NOT established here — measured on two
    self-contained single-file tasks, `low` went green first-call every time
    and `xhigh` cost several times the wall clock, more returned context and
    far more variance for an identical result. That says the saving needs
    mistakes to exist before it can prevent them; it says nothing about the
    shapes this worker is documented to be WORSE at (scattered edits in a large
    file, long multi-item outputs, multi-turn discovery). So every revision
    round is logged to `~/.worker-delegate.log` with its draft level, revision
    level, passes before/after and whether it improved. Read that log rather
    than building synthetic benchmarks: the tasks that reached a revision round
    are, by definition, the ones `low` could not do.
  - **`xhigh` buys accuracy with WALL CLOCK, not just tokens.** A single call
    can deliberate for many minutes on a dense model before the first output
    token, and it is bounded by `WORKER_TIMEOUT_S`, not by `round_timeout`
    (which gates only the verify command). Multiply by `samples` before starting
    a multi-sample run at `xhigh` — that is an hour-scale job, not a coffee
    break. `low` where it is sufficient is a latency decision as much as a cost
    one.
  - **The budget guard is automatic but not free.** Reasoning and output share
    `max_tokens`, so a deliberative level on a tight budget can spend everything
    thinking and return an EMPTY completion. The server now raises `max_tokens`
    to `DELIBERATIVE_MIN_TOKENS` whenever you ask for `high`/`xhigh`, and says
    so when the context window cannot house it — read that line rather than
    wondering why a call came back blank.
  - `none` only where the artifact is not the point. At `none` the deliberation
    moves INTO the code: a winning file once carried three abandoned attempts, a
    `while(true)` and two magic-number "bounds", all invisible to the suite. The
    built-in linter gates every round on exactly those classes plus
    reasoning-in-comments — a GATE, not a score, so best-of-N selects for drafts
    that pass tests AND lint. `lint=False` disables it.
- **The prefill tax is the real cost of a dense model.** Keep delegation prompts
  inside `WORKER_MAX_PROMPT_TOKENS` (12000); in agent loops rely on prefix
  caching.
- **Temperature.** `delegate_agentic` runs sample 1 greedy as a reproducible
  anchor and later samples at 0.7 so best-of-N can select. If unparseable long
  files appear at temperature 0, sample before blaming the model.

**Ops.** Reasoning cap 32k (`_REASONING_CAPS`), bounded at 0.6 × `max_tokens`
because reasoning and output share one budget — a cap above that can never fire
and the call grinds to the budget then returns empty at twice the wall clock.
`WORKER_CTX_TOKENS` must cover prompt + `max_tokens` or you get CONTEXT OVERFLOW
before the call is made — and it must be set to match the context length the
model was actually loaded with, or `high`/`xhigh` silently get less headroom
than they need (`WORKER_DELIBERATIVE_MIN_TOKENS` is the floor the server raises
them to). If `worker_status` says DOWN:

```
lms server start --port 1234 && lms load qwen/qwen3.8-27b --gpu max && lms ps
```

(needs LM Studio's model-loading guardrails on Relaxed). **Read the `lms ps`
size**: 16.08 GB is the intended 4-bit, 29.53 GB means the GUI has the 8-bit
selected and you are running double the memory for no measured gain.
`--context-length` is not reliably honoured — the loader picked 233984 when
asked for 131072 — so set `WORKER_CTX_TOKENS` from what `lms ps` reports rather
than from what you requested. No local fallback
roster — if the worker is unusable, degrade to Tier 2.

**Sizing agentic runs.** Worst case is samples × `max_iterations` × the slower
of the model call and `round_timeout` — at `low` the verify command usually
dominates, at `xhigh` the model call does, by a wide margin. A discovery task on a real repo can spend most of its
iterations reading, so give agentic runs `max_iterations` ≥ 14 and expect the
first half to be reads. Long loops are safe: the tools are async wrappers that
heartbeat per iteration, so the MCP idle abort — which is about SILENCE, not
duration — does not fire. A per-server `timeout` in `~/.claude.json` does not
prevent that abort; the heartbeat does.

---

### 13. What the loops enforce for you

Structural refusals, not advisory prose — a stated property gets ignored, a
refusal does not. You do not need to police these, but you do need to READ them
when they fire:

- Protected files are hashed; any round that touches your tests is rejected.
- A write that would delete declarations is refused, with the list of names.
- Whole-file rewrites of existing targets are refused in favour of `edit_file`
  (exact-match replace; refused on zero matches with a nearby-text hint, or on
  multiple matches demanding more context).
- Green must be true of the CURRENT state, not of an earlier round.
- Zero writes is not success, whatever the oracle says.
- The baseline is probed first — an already-green oracle is announced as unable
  to tell work from no work.
- `verify_cmd` runs under `bash -o pipefail`, so a failure piped to `tail`
  cannot score green.
- A build that died before any test ran is reported as HARNESS FAULT with a
  reproduce command, not scored.
- An unparsed test runner is announced, because best-of-N is inert without a
  real score. Recognised runners now include Python's stdlib `unittest`, whose
  summary carries no "N passed" line at all — without that it scored via exit
  code, and the ratchet could not tell one passing test from sixteen.
- Revision rounds escalate their deliberation level above the draft that
  failed, and each is logged with passes before/after so the evidence for
  whether that pays accumulates from real work.

Each of these exists because it silently produced a confident wrong answer once.
When one fires, the message is the diagnosis — read it rather than working
around it.

---

### 14. Settled — do not re-test

- **Speculative decoding is dead on this machine.** The M1 Max is the wrong
  hardware: the technique trades compute for bandwidth, and its payoff scales
  with how bandwidth-starved you are. Here the target forward is already cheap
  and the fixed per-step overhead eats the entire gain — throughput FALLS as
  accepted tokens per round rise. Acceptance was never the problem. Corroborated
  on the same chip in a different stack, and by Apple's own drafter paper.
  Corollaries: MLX conversions strip `mtp.*` weights, so
  `--speculative-draft-mtp` in LM Studio is a silent no-op on MLX; and
  quantising a small DRAFTER to 4-bit kills it outright while 8-bit preserves
  it — a statement about single-layer heads only, which does NOT generalise to
  the 27B worker (measured: 4-bit and 8-bit score identically there).
- **Model-specific prompt tuning dies with its model.** A rule-set written
  against one retired model's failures measurably HURT every other model it was
  tried on. The server sends one minimal prompt. If a future worker seems to
  need its own, measure both arms before adding it back.
- **Verify the mechanism, never the flag.** A "thinking off" flag can be a
  template soft-switch, a structural prefill, or inert stray text — and an API
  that silently drops parameters makes all three look identical. Always include
  a nonsense-parameter control when testing whether an API forwards an option:
  an error proves delivery, byte-identical output proves dropping. And check
  whether suppression LIFTS inside tool loops — one model's template skipped its
  prefill after tool responses, so its agent paths deliberated unasked.
