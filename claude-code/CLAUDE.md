# Delegation doctrine for a local-worker MCP

This is a machine-wide `CLAUDE.md` section, lifted from a working setup and
sanitised. Every rule below was measured before it was written down; the dates
are when. It is deliberately dense: it is read by the orchestrating model at
the start of every session, not by a human, and it earns its length by being
specific about mechanisms rather than properties.

Paste the parts you want into your own `~/.claude/CLAUDE.md`. Model names,
speeds and file paths are this machine's (M1 Max 64 GB, LM Studio, one
resident 27B 8-bit worker); adjust them, keep the rules.

---

## Delegation policy (three tiers: main model → workers)

You (the frontier model — Claude Opus/Fable) are the orchestrator: plan, decompose,
delegate, review, integrate. Do not do mechanical implementation yourself when
a worker fits; conserve top-tier capacity for judgment.

*MEASURED BASELINE, 2026-08-13 — 65.1M output tokens across all projects:
retrieval 0.7% indexed (25 tokensave vs 3,808 native reads), execution 1.2%
delegated (90 worker calls vs 7,119 direct edits), and 100% of tokens on
Opus/Fable with ZERO Sonnet ever. Every previous plan failed on ADOPTION, not
design, and nothing measured it. Check with
`the ai-mix report script report 7`; a SessionStart hook now runs
`preflight` so a missing index announces itself instead of degrading silently.*

*TIER BY PHASE, NOT BY SESSION.* Opus keeps design, spec and oracle
authorship, and final review — this week that judgment caught three broken
harnesses and an ambiguous spec, and a cheaper driver would have shipped all
of them. Everything BELOW that goes down a tier:
- ORACLE EXISTS (or is cheap to write) → the LOCAL worker, via the
  worker-delegate MCP. A deterministic gate does not care how weak the layer
  under it is, which is what makes this safe.
- ORACLE EXISTS but the CONTEXT must be DISCOVERED (which helper, which of
  three modules is live, scattered edits in a tree you have not read) →
  `delegate_agentic`. Since 2026-08-18 the local worker CAN see the repo:
  seven tools incl. tokensave search/context/body/callers, and it reached
  for them unprompted, found two helpers by description, read a retired
  decoy and declined it. Slower than delegate_verified (~2x) because it is
  doing the reading you would otherwise do at Opus rates.
- NO ORACLE, but mechanical and multi-file (refactors, renames, running and
  reading test loops, build-fix cycles) → `sonnet-worker`. It has repo
  access AND can run the app and look — that last part is what the local
  tiers still cannot do, and it is now the real boundary.
- NO ORACLE and needs judgment → you. This is the only tier that should be
  reading files to form an opinion.
The failure mode to avoid is doing execution loops yourself at Opus rates:
in one the app session that was 1,875 read/inspect calls, 1,110 test runs and
775 edits against 56 delegations — 159,000 Opus output tokens per delegation.

**Tier 1 — local worker, free (`worker-delegate` MCP: `delegate_task`)**
**qwen/qwen3.8-27b** served by LM Studio on the M1 Max 64GB — the
machine-wide standard since 2026-08-18 (see THE WORKER below for the
evidence and the thinking/temperature rules). LOCAL FIRST, but shape the
task before you send it.

*WHAT TO SEND — SHAPE FIRST (field report, a small web app 2026-08-09).* The
worker wins on WHOLE ARTIFACTS from a short spec: a new file, a self-contained
module, a test suite, a file-to-file port. It loses on SCATTERED EDITS through
a large existing file — you must ship the whole file, review the whole return,
one-character regressions hide inside faithful restatement, and you re-derive
the edits by hand anyway. Same file, same day, same settings: 13 scattered
items collapsed structurally (deleted two live endpoints, inverted a
validation guard, left a guaranteed ReferenceError); re-scoped to 6 items with
the constraint block below, it came back clean.
- Prefer whole-artifact generation. When you must edit an existing file, cap
  at ~6-8 items for files over ~400 lines (~15 only for small or greenfield
  work), and plan to apply the result as targeted re-derived edits rather
  than wholesale — re-deriving against the real file is what stops a bad line
  reaching disk.
- SPEC COST vs CODE COST: if a spec tight enough for the worker would be
  nearly as long as the code (config glue, one-off scripts, six surgical
  edits with known anchor text), write it yourself — Tier 3 work in disguise.
  Short spec + long self-contained output = delegate, not optional.
- SIZE BY OUTPUT, NOT INPUT: the binding constraint is generated volume —
  reasoning and code share one budget at ~60 tok/s. Chunk by what comes BACK
  (~800 lines per call). One big call (max_tokens ≤60k, thinking=False) is
  allowed for a genuinely contiguous file — budget minutes, review the tail
  hardest. Always thinking=False for mechanical work. A reasoning-runaway
  abort means "split the task", not "retry harder".
- UI IS DELEGABLE ONLY WITH AN ORACLE AND EYES (supersedes "UI code is out
  of scope"; screen experiments 2026-08-09). Prose design intent still does
  not compress — the three old failures stand as evidence for the bare-spec
  route. What changed: with (a) the design layer pinned as real artifacts
  (CSS/tokens/markup contract in context; worker forbidden to invent visual
  decisions), (b) a DOM oracle written FIRST covering the historical defect
  classes (exact class strings, focus identity across re-renders, escaping
  direction, chime ordering), and (c) delegate_verified's render+judge
  stage, screens converge: 14/14 across models measured (the only losing
  samples failed the FOCUS tests — the old defect zone, absorbed by
  selection), and the full loop
  (green-but-blank buttons → judge names the defect → visual revision →
  clean, tests still green) ran end-to-end unattended. THE WORKER IS THE
  VISION JUDGE: the standard worker is itself a VLM, so screens route to it
  like everything else and the judge runs with no model swap by
  construction. Pointing WORKER_VISION_MODEL at a different model
  reintroduces the JIT-load eviction race (~40 GB swap each way when both
  don't fit) — don't, without cause.
  The judge owns presence/absence/layout ONLY: it caught blank buttons that
  survived an all-green oracle with zero false positives, but misread
  struck-through text in every call — exact copy stays in the DOM oracle.
  Compose screens are delegable too — via the DEVICE render loop, next
  bullet.
- THE REFERENCE IMAGE IS FOR YOU AND THE JUDGE, NOT FOR THE CODER (corrected
  2026-08-13 by a clean negative; the earlier "pass the picture and write no
  geometry" version of this rule was WRONG and cost a run). `reference_png`
  reaches the JUDGE ONLY — verified in server.py: the single image_url in the
  file is inside `_judge_render`, and the coder call carries plain text.
  ITS HIGHEST VALUE IS UPSTREAM, ON YOU. Capturing the web table revealed
  that the screen being specced DID NOT EXIST: the real one is
  SYMPTOM | DAYS/WEEK | LOGGED ON, sorted by rate, not the invented
  Before/After/Overall. The picture caught a DESIGN error before any code was
  written — which no amount of judge iteration would ever have found, because
  the earlier delegation had built the invention faithfully.
  IT CANNOT REPLACE THE SPEC. Thin-spec-plus-picture scored 0/3 against a 1/3
  control, output incoherent (duplicate declarations, a stray third, missing
  imports, a trailing "Note: The above was a thought process correction").
  THE FAILURE MODE IS NOT A CODER LACKING A PICTURE — IT IS A CODER
  CONFIDENTLY INFERRING STRUCTURE FROM WHATEVER IT CAN SEE, AND WHAT IT CAN
  SEE IS THE DATA SHAPE: it rebuilt Before HRT / After HRT / Overall columns
  that appear nowhere in that spec, inferred from `beforeHrt`/`afterHrt` DTO
  field names.
  So: CAPTURE THE REFERENCE FIRST AND READ IT YOURSELF, then write a short
  spec that MATCHES it. The spec still has to NAME the structure — columns,
  order, grouping, sort. What the picture removes is you INVENTING structure,
  not you STATING it. Still no prose geometry: weights and paddings
  transcribed into a spec are lossy and expensive, and a property ("so they
  line up") is not actionable once text wraps.
  What the reference buys downstream: the judge switches from evaluation to
  COMPARISON, reporting only structural differences and explicitly ignoring
  colour, typeface, spacing scale and exact wording — Android and web differ
  there by design, and without that exclusion every run returns noise.
  A missing or blank reference FAILS the call rather than degrading to
  checklist mode.
- THE JUDGE CANNOT SEE AN INVARIANT. Everything that matters and does not
  show must be pinned deterministically — by tests, goldens or the parity
  suite — never by iteration against a judge. A table showing 70% instead of
  17 of 18 days is beautifully aligned and completely wrong; a chart line
  drawn to the floor across an unlogged week looks fine and is the worst
  defect in the product. Spec those as rules, in the task, and check them
  yourself.
  So a UI spec is now: A REFERENCE IMAGE, THE SIGNATURE, AND THE HANDFUL OF
  INVARIANTS. If it is longer than that, it is describing appearance and
  should be a picture instead.
- COMPOSE SCREENS: DELEGABLE VIA THE DEVICE RENDER LOOP (the app,
  2026-08-09; supersedes "composables are Tier 3"). adb talks to a host
  daemon, so a sandbox copy can build, install and capture on the REAL
  device — a better renderer than layoutlib with real fonts (layoutlib is a
  dead end: AGP's screenshot plugin needs the Security Manager JDK 24
  removed, and after JDK-17 gymnastics it found no previews anyway). The
  pattern: a PreviewActivity in the LOCAL build variant only (the class
  must not exist in a build that talks to a real server), rendering ONE
  screen by name from fixed data, plus a capture script (the app:
  render-preview.sh). Determinism is the whole game: same fixtures, a week
  apart, must give the identical image — then a diff means the code
  changed, not the account.
  THE HARNESS NEEDS ITS OWN VERIFIER (hardest-won line in this file's
  lineage — third instance of the shape: broken input + confident model =
  authoritative nonsense). A render_cmd pointing at a path the sandbox
  doesn't copy produced a blank page; the judge reported "missing headings,
  missing figures" in perfect good faith. So: the preview activity logs
  which screen it drew and the script refuses to hand over a mismatched
  picture; force-stop before am start (a running instance never re-reads
  the intent in onCreate); wait for content, never a fixed sleep (6s
  photographed the splash twice). delegate_verified now refuses to judge a
  near-uniform PNG, but that guard is a backstop, not the verifier.
  EVERY RUN: OPEN THE PNG YOURSELF — the judge's verdict is not the render.
  The picture also verifies the FIXTURE: it caught a sign error (b−a
  written positive) that made a summary teach the reverse of its own table.
  Fixtures are code — give their arithmetic its own assert, don't proofread
  them by eye.
  Compose runs are slow (~10 min/run) but converge once the types are in
  context. A RAISED REASONING CAP DOES NOT UNLOCK BIG SINGLE-SHOT TASKS: a
  whole-file spec once burned 24,001 reasoning tokens without starting
  output (354s wasted). SPLIT THE TASK remains the only remedy.

*HOW TO SPEC IT.*
- FIRST LINE states the output contract ("Reply: PLAN + unified diff for
  X.kt"). Implicit contracts get plan-with-no-diff replies; a diff request
  left in acceptance_criteria alone was ignored twice.
- For ANY edit to an existing file, paste this block at the TOP of task_spec.
  Prose asking for surgical edits was ignored; the numbered block was obeyed:
  > - Every hunk must be an IN-PLACE edit. Do NOT move any function, block
  >   or section.
  > - Do NOT delete, reword, relocate or re-indent any existing comment.
  > - <name any file/function/endpoint that must not appear in the diff>
  > - Do NOT make changes that are not on this list.
- FULL contents of every needed file in `file_context` — the worker sees
  nothing else and is STATELESS between calls; a revision must re-send the
  current file or it will hallucinate the surroundings.
- Style exemplars go in `style_exemplar`, never file_context (parity treats
  file_context as source and flags exemplar comments as dropped).
- The SPEC AND CRITERIA must be satisfiable and self-consistent — it
  implements impossible or contradictory instructions faithfully instead of
  pushing back (a small web app: "the raw `<` must never appear" in an
  HTML-emitting function; "days 8 through 14" for a window that is really
  7–13, implemented as the literal enumeration). Re-read the spec for
  contradictions before sending; you will not be warned.
- FOR KNOWN HAZARDS, SPECIFY THE MECHANISM, NOT THE PROPERTY (field lesson,
  adherence.js 2026-08-09): "must not drift across DST" was in the spec and
  it still divided a millisecond delta by 86,400,000. Say "count calendar
  dates; never derive day counts from a ms difference." Same principle as
  the constraint block — a named mechanism is obeyed, a stated property is
  not. Inclusive boundaries are the same trap: "the N days ending on
  todayKey INCLUSIVE" was misread in 2 of 3 runs (one dropped today from
  every window, costing 9 tests). Write the loop instead — "iterate
  i = 0..N-1 and subtract i days from todayKey". Mechanism rules shift the
  odds, they do not guarantee: the ms-division returned in run 3 after
  being absent in run 2.
- A rule given ONCE applies to every branch — say so. Specced a single
  uniform denominator, it invented per-branch formulas (`completedWindows/5`
  for the weekly path) that rounded scores to multiples of 20.
- State the platform floor for platform-targeted code (e.g. minSdk 26).
- ERASED TYPES ARE CLAIMS, NOT GUARANTEES (three instances now on the app:
  `cycle`, `meanBurden`, `key`). A `.ts` declaration says the field is
  present; the runtime emits null, and the TS side never feels it because
  the type is erased — the platform that enforces at runtime is the one that
  crashes. When porting from an erased-type source, derive nullability and
  shape from the code that PRODUCES the value, not from the type file, and
  put the declarations you actually verified into the spec. The third
  instance was found by the acceptance suite, not by reading the types.

*LIST ARGUMENTS ARE COMMA-SEPARATED STRINGS, NEVER JSON ARRAYS (field
lesson 2026-08-18, an Android app).* `context_files`, `target_files` and
`protect` on the worker tools take "src/a.kt,src/b.kt". An orchestrator
passed a JSON array on every call and built an entire false diagnosis on
the result: the array was stringified, split on commas, and every path came
back as `["apps/x/Foo.kt` — reported as CONTEXT FILE NOT FOUND, which read
as error formatting rather than as its own malformed argument. Worse, its
"control" probe passed context_files to delegate_task, which at the time had
NO such parameter — FastMCP silently DROPPED the unknown kwarg and the tool
answered from task_spec alone, so the comparison was between a tool that
parsed the argument and one that ignored it. Both are now fixed at the
server: JSON-shaped list values are REJECTED with the fix in the message,
and delegate_task has a real context_files (+ workdir) that reads the named
files off disk. The transferable rule: WHEN A TOOL RETURNS A PATH THAT
STARTS WITH A BRACKET OR QUOTE, THE ARGUMENT IS WRONG, NOT THE FORMATTING —
and a probe that "proves" behaviour must first prove the tool ACCEPTED the
argument (an unknown kwarg that is silently dropped proves nothing).
THE SAME SESSION THEN REVERSED THREE MODEL VERDICTS. "Invented an API",
"reasoning runaway (~9,800 tokens)" and "hallucinated tool calls" had all
been recorded as worker defects — every one was the worker being asked to
port files it could not see, because the dropped kwarg meant the prompt
was empty. Given the source, one clean run: every doc comment carried
across, idiomatic Swift not transliterated Kotlin, test translation exact,
228 tests green. And that was RAW SAMPLE 1 — the ratchet was inert (see the
XCTest note below), so best-of-N contributed nothing. Rule: BEFORE RECORDING
A MODEL DEFECT, PROVE THE MODEL SAW ITS INPUTS. An empty-context probe
produces invention, runaway and tool-hunting as the RATIONAL responses, and
they read exactly like model faults. Some field lessons about invention and
tail decay in this file predate this check; do not assume they are wrong,
but do not treat them as corroborated until re-measured with the scorer
parsing and the context confirmed delivered.

*REVIEWING WHAT COMES BACK.* Nothing reaches disk unreviewed; the worker
never touches disk.
- Prefer diffs. When a whole file comes back where a diff was asked for, the
  tool appends a COMPUTED DIFF against file_context — read that, not the
  file. It is the only thing that reliably catches the INVISIBLE SINGLE
  CHARACTER (`" done"` → `"done"`: compiles, lints, passes syntax checks,
  silently breaks styling).
- TAIL DECAY: early items are clean, late items go structurally wrong.
  Review the last third hardest, or size the call so there is no last third.
- FABRICATION: it invents plausible comments and domain claims (legal,
  medical, numeric) not present in the source. The tool appends a
  deterministic COMMENT PARITY note — DROPPED means restore, NOT-IN-SOURCE
  means strip. Semantic review of wording and domain claims stays yours.
- GENERATED TESTS ARE UNVERIFIED UNTIL RUN. a small web app: flawless
  scaffolding, ~8 of 22 assertions wrong, because correct expectations
  require simulating behaviour (it did not know 2026-08-09 was a Sunday). A
  failing generated test is honest; the hazard is one that passes for the
  wrong reason and freezes a bug. Run them, then mutate to prove they fail.
- WRITE THE ORACLE FIRST. For anything with real logic, write the
  acceptance suite BEFORE delegating, with fixtures that share no machinery
  with the code under test (adherence.js: every date hardcoded, so the tests
  could not inherit the code's date bugs). The worker never sees it. This is
  the enabling condition for the whole economics — on a task in its own win
  condition it still scored 21/30 first pass, and without an independent
  oracle the invented denominators and the DST drift would have shipped.
- THE PLAN CAN LIE. It claimed "adding a hard cap on iterations"; no cap was
  written and the hang survived. Diff the PLAN against the actual code, not
  just against the spec — self-report is unreliable about its own diff, not
  only about correctness.
- HANGS ARE AN OUTPUT CLASS. It emitted a non-terminating loop (indexed the
  latest element where it meant the earliest). Run generated code with a
  timeout or one process per test, or a single hang takes the suite down.
- Run the acceptance criteria yourself; never trust the self-report. A
  TIMEOUT reply carries partial output — salvage it or re-scope smaller.
- SUSPECT YOUR HARNESS BEFORE BLAMING THE WORKER: a `vm.runInNewContext`
  sandbox has its own Array/Object prototypes, so structurally identical
  values compare unequal — 6 phantom failures charged to the worker until
  the harness was fixed (`vm.runInThisContext` instead).
- DESKTOP-GREEN IS NOT DEVICE-SAFE: compiler and JVM tests see a desktop
  JDK; API-level defects are visible only to the platform linter. Verify
  must include lint, lint must abort the build, and inherited suppressions
  must be audited (an Android project's abortOnError=false silenced live checks at
  zero benefit).

*WHEN IT'S WRONG.*
- BOUNCE MECHANICAL, HAND-FIX BEHAVIOURAL. Compiler/lint/test failures go
  back via `revise_task` (verifier output verbatim + FULL current files);
  two failed bounces → fix by hand and record the pattern. Defects the
  worker cannot reason about — timing, ordering, what the user sees,
  anything needing execution — must NOT be bounced; it will answer
  confidently and wrongly. Fix those yourself.
- A BOUNCE CAN REGRESS WHAT WAS ALREADY RIGHT. One bounce fixed 3 of 6
  items, silently over-corrected a rule it had implemented correctly, and
  broke a previously passing case. Re-run the FULL suite after every
  bounce, never just the tests that were failing.
- READ THE DIFF BEFORE BOUNCING: some defects compile clean and explode at
  runtime (JS negative indices, truthiness, coercion have no typed
  equivalent). Do the semantic read FIRST and send semantic findings down
  WITH the compiler errors in one call — bouncing errors alone means
  bouncing twice.
- ESCALATE ON INVENTION: the two-bounce rule covers mechanical failures
  only. If a revision fabricates — invented comments or invariants, extra
  tests beyond spec, restored prose rewritten — stop immediately; a second
  bounce risks more invention.
- COMMENT RESTORATION IS MANUAL, never a worker task: parity lists the
  dropped text and the source shows where it belongs. Pasting it back is
  seconds for you and a fabrication hazard for a stateless worker.

*VERIFY LOOP (`delegate_verified`) — use whenever there is a runnable oracle.*
It samples N independent drafts (default 3), keeps the best by test score,
then revises under a ratchet — a revision is kept only if it strictly
improves, otherwise it is reverted, which is what stops a bounce regressing
what was already right. Everything happens in a throwaway copy of the
project; your tree is never written to; the test files you name in `protect`
are hashed and any round that edits them is rejected outright. Prefer it to
`delegate_task` when `verify_cmd` is fast (JS/pytest seconds; a 60s Gradle
build makes it tedious). Two things to read first in its report: the tests
failing in EVERY sample point at your SPEC, not the code, and green means it
satisfied the oracle — best-of-N actively selects for drafts that dodge tests
you don't have, so the untested-path review is still yours.
THE WORKER CANNOT SEE THE SANDBOX. The copy exists so the tests can run; the
model gets only what you name. Put every declaration it needs in
`context_files` (paths read off disk, so the contents never pass through your
context). Describing existing types in prose instead makes it invent APIs —
0/1 on every sample and both revisions, green on sample 3 once four
declarations were supplied (field lesson 2026-08).
DELEGATE_VERIFIED RUNS AT reasoning="low" AND LINTS EVERY DRAFT BY DEFAULT
(2026-08-18). Measured that day on the adherence oracle at "none": the loop
went 30/30 — and the winning file carried three abandoned attempts left
EXECUTING before the one that worked, a while(true), two 100000-iteration
"bounds" and the forbidden ms/86400000 day count. All invisible to a
30-test suite. Two consequences now built in: (a) "low" is the default
reasoning level so a little sanctioned thinking keeps the deliberation out
of the artifact — pass reasoning="none" to compare, and MEASURE, this is a
hypothesis not a rule; (b) a built-in linter (`_lint_worker_output`) gates
every round on those exact defect classes plus reasoning-in-comments. It
is a GATE not a score — a hit makes the round red, so best-of-N selects for
drafts that pass tests AND lint; findings are appended to the verifier
output so a revision can be pointed at them. `lint=False` disables it.
PUT LINT IN verify_cmd, NOT JUST TESTS. The loop converges to whatever that
command measures, and best-of-N actively selects for drafts that dodge what
you do not check — so anything only a linter sees (API-level misuse, dead
state, platform gates) is free to be wrong. Check it aborts rather than
warns: an inherited abortOnError=false silences it at zero benefit. The
report flags a test-only verify_cmd.
FOR UI TARGETS add render_cmd (a headless-Chrome one-liner writing {png}
over a demo page you supply as harness — protect it like the tests) and
judge_spec: after the ratchet, the vision model (WORKER_VISION_MODEL,
default = the worker itself, a VLM) judges the screenshot and named defects drive up to
max_visual_revisions extra rounds, kept only if tests stay green AND the
defect count strictly drops. Keep that ratchet: with best-of-N plus a judge,
anything looser selects for drafts that satisfy the judge's blind spots.
Add `reference_png` whenever the screen exists on another platform (see SHOW
THE PICTURE above). The judge is parsed STRICTLY and retried once; a second
unparseable reply is reported INCONCLUSIVE, never folded into "reverted" —
a correct diagnosis was lost that way in 2026-08. The PNG path is in the
report — open it; the aesthetic layer is yours.

*MEASURING THE WORKER — ONE RUN IS A DRAW, NOT A MEASUREMENT.* Byte-identical
spec, same model, three samples on the same task: 14/30, 21/30, 23/30. The
spread is wider than any effect worth measuring. Never conclude that a prompt
change helped, or that one model beats another, from a single run. Sample ≥3,
and compare DEFECT CLASSES — did a hang appear? did it invent a per-branch
formula? — which are near-binary and stable, rather than scores, which are
dominated by variance. That is how the 2026-08-09 rules were shown to work:
hangs 6 → 0 across both post-change runs, per-branch invention absent in both.
The score moved 21 → 14 → 23 and says nothing. Note also that the suite
undercounts: run 3 shipped an 8-day "weekly" window no test could see.

*A SCORER THAT CANNOT PARSE THE RUNNER TURNS THE RATCHET OFF SILENTLY
(field report 2026-08-18, Swift).* `_PASS_PATTERNS` had no XCTest rule, so
`swift test` output fell to the binary 0/1 fallback: three samples tied at
0/1, both revisions "REVERTED (no improvement)", and the loop shipped
sample 1 unimproved — a good result BY LUCK, with its quality mechanism off
and nothing announcing it. Fixed with a dedicated parser (passes are DERIVED
as executed - failures; the summary prints up to three times so take the
last; the noun is "failure"/"failures"; swift-testing's trailing "0 tests
passed" line would false-match a generic rule). The regression check that
came with it found a SECOND pre-existing hole: vitest's mixed line
"Tests 14 passed | 1 failed" parsed as 14/0. THEN THE REAL CAUSE, ONE LAYER DOWN: the scorer had nothing to
parse because EVERY BUILD DIED BEFORE A TEST RAN. `_SANDBOX_SKIP` listed
"build" but not ".build" (ignore_patterns matches names exactly), so
SwiftPM's 207 MB module cache — with absolute paths baked in — was copied
into the sandbox and failed with "compiled with module cache path /Users/...
but the path is currently /private/var/...". For Swift projects the verify
loop had NEVER run. Fixed two ways: the skip list is now the CLASS of build
outputs and caches (.build, .swiftpm, DerivedData, .kotlin, .turbo, .vite,
.pytest_cache, .mypy_cache, .ruff_cache, .tox, *.egg-info ...), and the loop
now DETECTS a build that died before any test ran (module-cache, missing
module, BUILD FAILED, linker, TS/py import errors) and returns HARNESS FAULT
with the reproduce command instead of scoring sample 1 — that specific
message is what sent the reviewer to the bug, so it earns its place. Two
"successful" Swift ports had shipped sample 1 by luck under the inert loop;
re-run them with the oracle live to learn whether best-of-N moves anything
or sample 1 was already at ceiling. Transferable rule: WHEN EVERY
SAMPLE SCORES IDENTICALLY, SUSPECT THE PARSER BEFORE THE MODEL — identical
scores across independent samples is the signature of a scorer that is not
reading the runner, and the loop's report should be read for "0/1" as a red
flag, not a score.

*WHAT EACH TIER IS ACTUALLY FOR (field session, the app Android 2026-08-14).*
- OPUS EARNS ITS KEEP BY NOTICING ABSENCES, not by writing code. That session's
  four real findings were all things that were NOT there: the tree did not
  compile and CI had no Gradle job to say so; an outcome field could not send
  an explicit null under explicitNulls=false, so deleted text would reappear
  weeks later in front of a clinician; period logging was missing entirely so
  the cycle banner could never speak; the web offers a custom-symptom area its
  own API rejects with a 400. A cheaper tier answers the question asked. It
  does not notice the question nobody asked.
- GREEN MEANS IT SATISFIED THE ORACLE — the canonical demonstration: the local
  worker's UNMODIFIED draft would have scored 15/15. Its two defects were an
  invented try/catch mapping a parse failure to 0L (an untested path) and both
  source doc comments dropped (not testable at all). Both were caught by eye
  and by comment parity, neither by the suite.
- SONNET STAYED AT ZERO because it is the only tier with no plumbing — no
  tool, no hook, nothing that surfaces "this is Tier 2" at the moment of
  choosing. In that session three near-identical Retrofit files (service, repo,
  DTOs) whose only oracle was the compiler got written inline at Opus rates.
  THE TELLS: 3+ near-identical files, a build-fix loop, or a task whose oracle
  IS just the compiler/typechecker. When you see one, say "that is
  sonnet-worker" out loud in the plan before starting.
- Adoption moved where plumbing exists and nowhere else: delegation 1.2% ->
  7%, the grep hook fired twice and was right twice, Sonnet 0. Check a single
  session with `the ai-mix report script session` — the aggregate
  `report` is dominated by whichever project has been busiest and hides it.

*MECHANISM 2 — THE LOCAL MODEL CAN SEE THE REPO, AND IT USES IT (first live
run 2026-08-18).* `delegate_agentic` gives the worker seven tools declared
per-request in the API call (search_symbols, task_context, read_symbol,
callers_of, read_file, write_file, run_verify); LM Studio renders the
schemas into the system turn and the model emits `tool_calls` that server.py
executes — the model never runs anything itself, and NOTHING is configured
in LM Studio or Bionic for this. Discovery test: a stub to implement, an
existing helper it was NOT told the name of, an oracle asserting the helper
is reused. Trace: read the test, read the stub, `search_symbols("date key
parse format step")`, read the file it found, ONE write -> 6/6, 222s. It
reached for tokensave unprompted, with a plain-English query, and reused
`stepBack` via require. That is the "capability gap" the field review named
(local worker cannot see the repo) — closed, for the tools' part of it.
Three things that made it work, all fixed that day: each tokensave kind
gets its OWN named flag (--query/--task/--symbol/--node-id — one bare
positional only ever worked for search/context); callers/callees take a
SYMBOL NAME and the wrapper resolves the graph id (the model was being asked
to supply ids it had never seen); the index root is found by WALKING UP from
workdir (the CLI does not — it errors from a subdirectory, and the old
wrapper ran it in workdir). One seam remains a lesson: tokensave reports
paths relative to the INDEXED root, read_file resolved relative to the
sandbox, so the model got not-found twice and worked out the prefix itself
— read_file now accepts both forms. The 2026-08-13 verdict below was
measured on a different model, on a REPAIR task, with two of three
tokensave kinds unable to work; treat it as unmeasured for DISCOVERY until
the outbox three-way (verified-with-hand-context vs agentic vs Sonnet) runs.

*HEAD-TO-HEAD ON DISCOVERY (2026-08-18): VERIFIED WHEN YOU KNOW THE
CONTEXT, AGENTIC WHEN FINDING IT IS THE WORK.* Same task (implement a
weekly summary reusing TWO existing helpers with a plausible RETIRED decoy
alongside), same 8-test oracle asserting reuse and decoy-rejection, same
reasoning="low". delegate_verified with hand-assembled context_files: 8/8 on
all 3 samples, 206s — but the spec NAMED lastNDays, isDone and both require
paths, i.e. the discovery was done by the orchestrator at Opus rates.
delegate_agentic told only "helpers exist under src/lib, find and reuse
them, some are retired": 8/8 first sample, 443s — searched "done" and
"date key", read all three lib files INCLUDING the decoy, chose correctly,
required both real helpers. ~40% of its wall clock was a harness seam (it
wrote to the repo-relative path tokensave reported, creating a stray file
and scoring 1/8 for four iterations — write_file is now prefix-aware and
REFUSES paths outside target_files with the allowed list in the message).
Rule: if you can name the files in one line, use delegate_verified — faster
and best-of-N. If naming them means reading the tree yourself, that IS the
Sonnet-shaped work, and delegate_agentic now does it locally. n=1 vs n=3 on
a small task; the outbox job is the real measurement.

*THE OUTBOX RUN (2026-08-18) — WRITE FIRST, AND GREEN MEANS THE CURRENT
STATE.* First real job on the agentic loop, a Swift outbox queue in the
shared package. Three findings, all fixed in server.py that day:
- WRITE BEFORE YOU READ. Three runs under the old "inspect first" opening
  read for EVERY iteration and never wrote — 24, 36 and 36 tool calls, zero
  writes, nothing delivered. One instruction ("your FIRST action must be
  write_file, do not read first") went green in 4 tool calls and 349s. A
  rough draft plus a compiler error beats perfect knowledge and no file:
  the forced verify after each write gives the model something concrete to
  steer by. `write_first=True` is now the default; discovery still happens,
  after the first write and pointed at real failures.
- ALL GREEN WAS TRUE OF A ROUND THAT NO LONGER EXISTED. The model wrote the
  source (232/232) then the test file (0/1 — a model initialiser resolved to
  the Decodable init) in the same iteration; the ratchet kept the 232 round
  as best, reported green, and delivered a broken test. The loop now
  RE-VERIFIES THE SANDBOX AS IT STANDS before accepting green — a later
  write that regressed it is reported ("best round was green but CURRENT
  state is 1/2 — not accepting"), the model is told to fix that file, and
  the delivered set is the verified current state. Reproduced with a
  scripted worker before and after; the fix delivers the fixed file.
- samples=3 BOUGHT NOTHING: three byte-identical 36-call traces, because
  the agent loop hardcoded temperature 0. Sample 1 is now greedy (a
  reproducible anchor) and later samples run at 0.7 so best-of-N can select.
- AND THE SPEC WAS UNSATISFIABLE FIRST. "Drop entries older than the
  cutoff the prior art uses — do not invent one": there is no such rule;
  a retention module holds only isNonRetryable. It searched under eleven
  names and correctly refused to fabricate a number — implementing the
  impossible faithfully instead of pushing back, exactly as the shaping
  rules warn. Two of the three "failed" runs were this. Read the spec for
  satisfiability before blaming the loop.
- One real defect survived a green oracle: handleFailure took a
  non-optional status, so "no reply at all" — the common offline case —
  was inexpressible. Fixed by review, with a test. 241 green. The review
  discipline does not go away because the loop is local.

*WRITE-FIRST IS DESTRUCTIVE ON AN EDIT — AND A PIPED verify_cmd LIES
(field report 2026-08-19).* Told to ADD four methods to a 22-method Swift
service, the agentic loop delivered a file containing only the four —
header, @MainActor, init, import and 21 endpoints gone — despite an explicit
instruction that every existing method must survive, and reported ALL GREEN
1/1 for a build that had FAILED. Two causes, both now closed in server.py:
- The verify_cmd ended `| tail -30`; a pipeline's status is its LAST
  command's, so BUILD FAILED exited 0. Every verify_cmd now runs under
  `bash -o pipefail -c`. Piping to tail/grep is the natural thing to write
  and it silently disabled the oracle.
- The toolset has write_file and no patch tool, so "write first, from what
  the goal tells you, before reading" on an EXISTING file is an instruction
  to overwrite what the model has never seen. Write-first (the rule that
  unlocked the outbox) is now applied ONLY to targets that do not yet exist;
  existing targets get "read first, then write the whole file back with
  every declaration kept". And a SYMBOL-DROP GUARD refuses any write to a
  pre-existing target that drops names it declared, handing back the list
  ("would DELETE 5 symbols: JSONObjectBody, deleteCheckIn, ...") — the
  stated property ("every method must survive") did nothing; the structural
  refusal did. Reproduced end to end with a scripted worker: destructive
  write refused, model reads, rewrites whole, delivers a,b,c+d, 2/2.
Running tally after five agentic runs: strong at whole new artefacts from
bounded context, weak at surgical edits to large existing files — exactly
what SHAPE FIRST already says. The guard makes the weak case fail loudly
instead of shipping a deletion.

*THE NULL CHANGE SATISFIED THE ORACLE (field report 2026-08-19, the retest
of the deletion case).* With the symbol-drop guard in place the retest read
first and returned every file intact — and did NOTHING: zero writes, files
byte-identical, "ALL GREEN 1/1". The trace: search, read, run_verify, green,
stop. "The app must build" cannot fail on an unmodified tree, so it was never
a gate for ADDING anything — it only detects breakage. Progression across
the three fixes: destroyed the file -> protected the file -> protected the
file and did nothing. The last gap is a check, not a behaviour, and it is
now three checks in server.py:
- BASELINE FIRST. Both loops score the untouched sandbox before any draft.
  If it is already green the report LEADS with a warning: this oracle
  cannot tell work from no work; green means "did not break anything", not
  "did the task"; give the loop an oracle that FAILS until the goal is met.
- ZERO WRITES IS NOT GREEN. The agentic loop refuses to accept green when
  no target has been written and tells the model why; the per-sample line
  carries the write count and "NO WRITES (nothing was done)".
- A STOP WITH ZERO WRITES IS SENT BACK ONCE. After the refusal the model
  said "All green — done" and the loop obligingly ended; a no-tool reply is
  now only a legitimate stop when the run is accepted.
Reproduced with a scripted worker on the exact trace: refused, sent back,
wrote, green with 1 write, delivered file correct — and the head still
warns that the oracle was already green, because it was. THE CALLER'S HALF:
when adding behaviour, the oracle must exercise the NEW behaviour. A
compile-only oracle is a regression guard, not an acceptance test, and the
harness now says so instead of reporting a null change as success.

*THE TWO GUARDS WERE A DEADLOCK; THE FIX WAS A MISSING PRIMITIVE (field
report 2026-08-19, third retest).* With the symbol-drop guard AND the
zero-writes check both in place, the retest did everything right and could
not finish: whole-file write -> would drop 21 symbols -> refused -> zero
writes -> green not accepted -> try again -> whole-file write... 52 tool
calls, 8 refusals of green, nothing delivered, and the report said so
plainly (BEST EFFORT, "NO WRITES (nothing was done)"). Each guard was
correct. Jointly they formed a wall, because the toolset had write_file
and NO edit primitive: to add four methods to a 300-line file the model had
to reproduce 300 lines faithfully, which is exactly what it cannot do.
The fix is `edit_file(path, old_str, new_str)` in the agentic toolset —
exact-match replace, refused on 0 matches (with nearby text as a hint) or
>1 (demand more context), refused if it would delete a declaration,
sandbox-native so it can never touch the real tree (tokensave's own edit
tools write to the indexed repo, which is the thing the sandbox prevents).
Reproduced on the exact deadlock: whole-file write refused with all 22
names, then ONE edit_file anchored on the exports line added the four, 2/2,
all 22 originals kept. Progression across four fixes: destroyed the file ->
protected it -> did nothing and claimed success -> did nothing and said so
-> does the work. Each step removed a way to be silently wrong; the last
added the capability the others had been guarding an empty room for.
Prompt for existing targets now says: read first, then edit_file; do not
rewrite whole files. A rename via edit_file is refused (it deletes a
declaration) — that is the conservative call, and renames are scattered-
edit work the doctrine already routes elsewhere.
THE RETEST WITH edit_file IN THE TOOLSET (same day, identical call): 20
tool calls, two surgical edits at iteration 9, both files fully intact —
21 original endpoints plus the four new, 29 repository methods, BUILD
SUCCEEDED, verified independently. Against the hand-written commit the code
was IDENTICAL; what it dropped was the `// MARK:` header and both doc
comments — including the one load-bearing fact about those four methods ("a
real delete, unlike a symptom's ... a milestone is a note about her life
rather than a column in the record"), sitting three methods below a
soft-delete that looks the same. Correct structure, thinner reasoning — the
same shape every port has shown. The reviewer kept the committed version for
that reason, and that is the right call: WHERE COMMENTS ARE LOAD-BEARING,
THE COMMENTS ARE THE REVIEW ITEM. Not a harness gap to chase; the loop's
job is correctness and the review's job is what a green oracle cannot see.
Tally across seven runs: new files from named context 3/3 faithful with
comments preserved (delegate_verified); edits to existing files now work
non-destructively with discovered context (delegate_agentic + edit_file);
doc comments and design gaps still need eyes. That is enough to take most
non-screen work. Screens stay with Sonnet — it can run the app and look.

*REGENERATE, DO NOT REPAIR (measured 2026-08-13, head to head).* Given a
file with three injected defects and a 15-test oracle, `delegate_verified`
(regenerates the whole file from the spec, best-of-3) scored 15/15 in 80s;
`delegate_agentic` (reads the repo, edits, re-tests itself, best-of-3) scored
14/15 in 996s. The agentic loop patched the broken version and ANCHORED on it
— asked to fix a timezone bug it appended `.toUTC()` rather than moving the
parse to UTC, the identical wrong shape in all three samples, unmoved by
forced verification, by re-serving the file's own documented invariants, or by
sampling. So: for anything that fits in one file, ship the spec and let the
worker REGENERATE. Reach for the agentic loop only when the task needs
DISCOVERY across files you cannot put in context — and note it is ~12x the
wall clock.

*HARNESS BUGS OUTNUMBERED MODEL DEFECTS 7:1 IN THAT EXERCISE* — nested
node_modules unlinked in the sandbox, vitest scored 1/1 instead of 15/15, an
all-failed run scored 0/0, raw ANSI corrupting the chat template, a truncated
turn read as "model finished", a scope error after a refactor, and a probe
whose own max_tokens=900 truncated every response and invalidated a whole
bisection. The tell in that last one was that the malformed content was
EXACTLY 28 characters every time — a fixed-length prefix is truncation, not
behaviour. Check the instrument before theorising about the model.

*THE WORKER (standardised 2026-08-18): **qwen/qwen3.8-27b** — ONE
model for ALL local work, including vision.* Dense 27B, MLX 8-bit (29.5 GB),
VLM, trained for tool use, 262k ctx. Measured on this machine: ~10.7 tok/s
decode, ~75 tok/s prefill. Chosen on QUALITY-PER-ATTEMPT, not throughput —
field evidence: a complete weather app (clean XSS discipline, versioned
storage, three-state error UI) built in minutes via an agentic harness, and
a three.js/cannon-es driving game whose comments record real debugging
discoveries. The 8-bit is the standard, not the 4-bit: 8-bit PTQ is
~lossless while the 4-bit is a naive non-QAT quant whose quality is
UNMEASURED, and precision loss bit twice elsewhere (an MTP head died at
4-bit; a prior worker emitted unparseable long files at temp 0).
- REQUEST AND LOAD BY THE BASE KEY `qwen/qwen3.8-27b`, NEVER `@8bit` (learned
  the hard way 2026-08-18, twice). The 8-bit is pinned as LM Studio's
  selectedVariant, so the base key IS the 8-bit. The `@variant` suffix is not
  a stable name: `lms load qwen/qwen3.8-27b@8bit` says "Model not found", and
  an API request for `@8bit` while the weights are resident under the base
  name makes LM Studio try to JIT-load a SECOND 29 GB instance under a new
  identifier — that is the double-load you saw, and when it fails it fails
  as "Operation canceled" with no completion. server.py's resolver now maps
  any name to the already-loaded instance, but the defaults are the base key
  so nothing ever ASKS for a load. If the model is ever unloaded:
  `lms load qwen/qwen3.8-27b --context-length 65536 --gpu max`.
- ONE RESIDENT MODEL IS A RULE, NOT A PREFERENCE. opencode, the worker MCP
  and the render judge all point at the same key, so LM Studio never swaps
  models mid-task. A second big model reintroduces the eviction race that
  killed an agent run with {"message":"Model unloaded."}.
- THINKING IS PER-REQUEST, STRUCTURAL, AND OFF FOR MECHANICAL WORK. The
  OpenAI-standard `reasoning_effort` field is forwarded by LM Studio to the
  chat template ("none" | minimal | low | medium | high | xhigh; verified
  forwarded — a bogus value 400s). "none" prefills a closed
  <think></think>, so zero deliberation is possible; server.py maps
  thinking=False to it. Scenarios: "none" for agent loops and oracle-gated
  delegation (the loop/oracle is the deliberation); low/medium for one-shot
  judgment calls with no oracle; xhigh only for hard standalone problems
  with a generous max_tokens — reasoning and output share one budget, and a
  400-token probe once spent 399 tokens deliberating and returned an EMPTY
  completion.
- THE PREFILL TAX IS THE REAL COST of a dense model: ~75 tok/s prompt
  ingestion means a 10k-token prompt pays ~2 minutes before the first
  output token. Keep delegation prompts small (WORKER_MAX_PROMPT_TOKENS
  stays at 12000); in agent loops rely on LM Studio prefix caching.
- TEMPERATURE: greedy long-code degeneration (3/3 unparseable at temp 0)
  was measured on a PREVIOUS worker and is unmeasured on qwen3.8. If
  UNLOADABLE files appear at temp 0, sample at 0.7 before blaming the model.

*MODEL-SPECIFIC PROMPT TUNING DIES WITH ITS MODEL.* A 12-rule system prompt
written against one retired model's failures measurably HURT every other
model it was tried on (two models dropped 26 and 7 oracle points under it).
server.py now sends one MINIMAL prompt; if a future worker seems to need its
own, measure both arms before adding it back.

*SPECS MUST PIN THE OUTPUT FORM, NOT JUST THE BEHAVIOUR.* "A single global
function" let models legitimately write `window.foo = ...` inside an IIFE,
invisible to an oracle that loads via `vm.runInThisContext` — it cost two
different models 2 of 3 samples each before the spec said "top-level
function declaration, no IIFE, no window". Scores measured before such a fix
are partly form-guessing, not quality.

*SPECULATIVE DECODING IS DEAD ON THIS MACHINE — STOP RE-TESTING IT (settled
2026-08-15, third and final attempt).* The M1 Max is the WRONG HARDWARE for
the technique, which is a property of the chip and cannot be fixed by a
better model, drafter or implementation. Speculative decoding trades compute
for bandwidth, so its payoff scales with how bandwidth-STARVED you are. At
~400 GB/s the target forward is already cheap here, and the fixed per-step
overhead (Metal kernel dispatch, drafter forward, per-position vocab
projection) is a comparable fraction that eats the entire gain.
MEASURED, Qwen3.8-27B MLX 4-bit, mlx-vlm 0.6.13, same CLI both arms —
no drafter 19.03 tok/s; block_size 2 19.81 (91.1% acc); 3 18.67 (81.1%);
5 14.79 (61.7%); 8 7.90 (43.4%). THROUGHPUT FALLS AS ACCEPTED TOKENS/ROUND
RISES: 2.6 accepted tokens per round still lost to the baseline, because
each drafted position costs ~48-64ms against a 52.5ms plain decode — i.e. a
draft step costs about a full target step. Acceptance was never the problem
(80-91%) and output was byte-identical, so nothing here was misbuilt.
CORROBORATED THREE WAYS: llama.cpp #23752 on the SAME chip reports net loss
at EVERY configuration (-11% even at 100% acceptance) across a different
stack; Apple's own ReDrafter paper gets only 1.37x on M1 Max and is optimal
at the SMALLEST beam width, exactly matching the sweep above; and every
success story is a bandwidth-starved machine — the widely-cited "18 tok/s
from a 27B" is an M4 Pro whose BASELINE was 7 tok/s, i.e. this machine
already beats their MTP-accelerated result without a drafter at all.
Corollaries worth keeping: MLX conversions STRIP `mtp.*` weights (upstream
Qwen3.8-27B has 15 such tensors, all three MLX 4-/8-bit conversions have 0),
so `--speculative-draft-mtp` in LM Studio is a SILENT NO-OP on MLX — a
no-speedup result there means the flag never ran, not that the technique
failed; rebuild the drafter with
`python -m mlx_vlm.speculative.drafters.qwen3_5_mtp.split` from the ONE shard
that holds them (3.4 GB, not the 54 GB repo) if this must ever be re-checked.
And 4-BIT KILLS AN MTP HEAD: a 1-layer drafter quantized to 4-bit dropped
acceptance from 80% to 0.0%; 8-bit preserved it exactly (81.1%). Quantize
small drafters to 8-bit, never 4.

*THINKING CONTROL IS A TEMPLATE PROPERTY — VERIFY THE MECHANISM, NEVER THE
FLAG (lesson kept from the previous worker, 2026-08-15).* A "thinking off"
flag can be a template soft-switch, a structural prefill of a closed think
block, or inert stray text — and an API that silently drops parameters makes
all three look identical. Two rules survive the model that taught them:
ALWAYS include a nonsense-parameter control when testing whether an API
forwards an option (an error proves delivery; byte-identical output proves
dropping), and check whether suppression LIFTS inside tool loops — one
model's template skipped its suppression prefill after tool responses, so
its agent paths deliberated unasked while its delegation path could not.

*THE MCP IDLE ABORT IS ABOUT SILENCE, NOT DURATION (field report
2026-08-18, twice).* Claude Code kills a tool that "sent no response or
progress for 1800s". A per-server `timeout` in ~/.claude.json does NOT
prevent it — it was set to 2h and the 1800s abort still fired on a 30-minute
agentic run. The cause was structural: FastMCP calls a SYNC tool directly on
the event loop (`return fn(**args)`), blocking it for the whole run, so a
sync tool cannot emit progress even if it wants to. delegate_agentic and
delegate_verified are now ASYNC wrappers that run the unchanged body in a
worker thread (anyio.to_thread) and heartbeat once per iteration/sample via
ctx.report_progress (anyio.from_thread) — verified: events land on
MainThread while the body runs. So long loops now run for as long as the
work takes. Sizing rule still applies: samples x max_iterations x
round_timeout is the worst case; a discovery task on a real repo spent all
6 iterations READING before it would have written, so give agentic runs
max_iterations >= 14 and expect the first half to be reads.

*OPS.* Reasoning cap for the worker: 32k (server.py `_REASONING_CAPS`),
bounded at 0.6 * max_tokens because REASONING AND OUTPUT SHARE ONE BUDGET —
a cap above that can never fire and the call grinds to the budget then
returns empty at twice the wall clock. The cap only matters for
thinking=True calls: thinking=False is structural (reasoning_effort:"none")
and generates zero reasoning tokens. Keep prompts inside
WORKER_MAX_PROMPT_TOKENS (12000): dense prefill is ~75 tok/s, so oversized
prompts crawl before they fail. WORKER_CTX_TOKENS must cover
prompt + max_tokens or you get CONTEXT OVERFLOW before the call is made.
If `worker_status` says DOWN: `lms server start --port 1234 && lms load
qwen/qwen3.8-27b --context-length 65536 --gpu max` (needs LM Studio
model-loading guardrails on Relaxed). No local fallback roster — if the
worker is unusable, degrade to Tier 2.

**Tier 1b — READING TIER (`ask_worker`): synthesis only, never retrieval**
Subordinate to the tokensave-first rule at the top of this file: tokensave
answers "where/what/who-calls" questions; `ask_worker` never does. Its only
job is semantic synthesis over a file set you have already identified —
invariants, data flows, prose summaries, exhaustive surveys across a bundle
you assembled on purpose.
- Build the bundle ONCE per session (`cat <files> > /tmp/<proj>-bundle.txt`),
  keep it byte-stable so the KV prefix cache makes repeat calls ~3x
  cheaper, and BATCH up to ~5 questions per call. First call on a big
  bundle pays minutes of prefill — fire it early in the session.
- Use tokensave (search/impact/context) to DECIDE which files go in the
  bundle. Never ask the worker which files matter.
- Read files yourself ONLY when your own judgment of the code is the
  deliverable (design review, security, diff review before applying).
The reader cites files and says NOT IN BUNDLE rather than guessing —
treat uncited claims as suspect, and never let reader answers substitute
for your review of code you are about to apply. Known failure mode (field
lesson 2026-08): when the bundle REFERENCES a symbol whose definition is
elsewhere, the reader may reconstruct plausible values instead of saying
NOT IN BUNDLE — the tool appends an ADVISORY quote check: prose quotes are
held to byte-exact match (where copy drift hides); identifier-shaped
quotes flag only when their word-core is absent (readers legitimately
reformat `foo()`). A flag means "go verify", not "fabricated". When a
question chases exact strings, make sure the defining file is in the
bundle.

**Tier 2 — `sonnet-worker` agent (subscription, slow quota burn)**
For tasks needing repo access, multi-file edits, or verification: implementing
across files, writing AND running tests, mechanical refactors/renames, and
anything too large for the worker's prompt budget. It reads files itself, edits
directly, and runs tests; review its summary.

**Tier 3 — yourself**
Keep: architecture and API design, security/auth/payment-adjacent logic,
ambiguous specs, interactive debugging, and final review of all worker output.

Never block on an unavailable worker — degrade one tier and continue. Never
delegate what you cannot spec precisely in one message. When you notice
yourself writing implementation inline, stop and apply the spec-cost test
above: at ~23s per round-trip the worker is cheap to try and cheap to redo,
but scattered edits through a big file are Tier 3 work wearing a costume.
