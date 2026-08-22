#!/usr/bin/env python3
"""
worker-delegate: MCP server that lets Claude Code (orchestrator) delegate
well-scoped implementation tasks to a cheap model behind any OpenAI-compatible
endpoint. Default target: LM Studio on the M1 Max 64GB
(lms server start && lms load qwen/qwen3.8-27b --context-length 65536
--gpu max). The worker is a VLM trained for tool use, so it also serves as
delegate_verified's render judge — one resident model covers everything.

Env vars:
  WORKER_BASE_URL     default http://127.0.0.1:1234/v1 (LM Studio)
  WORKER_MODEL        model id as served, or a unique substring of it
                      (default: "qwen/qwen3.8-27b")
  WORKER_START_HINT   how the error messages tell the orchestrator/user to
                      start the worker
  WORKER_API_KEY      optional; needed for hosted APIs, ignored by llama.cpp/vLLM
  WORKER_TIMEOUT_S    total wall-clock budget per request (default 1200 — the
                      dense 27B 8-bit worker generates ~10 tok/s; on expiry the
                      partial output is returned rather than an error)
  WORKER_STALL_S      max silence between streamed tokens (default 120)
  WORKER_MAX_PROMPT_TOKENS  reject prompts estimated above this (default 12000
                      — long prompts make local prefill+generation crawl)
  WORKER_TEMPERATURE  optional; unset = use the serving defaults
  WORKER_CTX_TOKENS   server context window, for the oversize guard (default 32768)
  WORKER_LOG          path to JSONL delegation log (default ~/.worker-delegate.log)

Design contract (keep it tight — this is what makes the pattern work):
  * Opus sends a precise spec + full file contents + acceptance criteria.
  * The worker returns a unified diff (or new-file blocks), never prose-only.
  * Opus reviews the diff before applying. The worker never touches disk.
"""

import base64
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
import pathlib

import httpx
from mcp.server.fastmcp import FastMCP, Context

mcp = FastMCP("worker-delegate")

BASE_URL = os.environ.get("WORKER_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")
MODEL = os.environ.get("WORKER_MODEL", "qwen/qwen3.8-27b")  # exact id, or substring of one
START_HINT = os.environ.get(
    "WORKER_START_HINT",
    "start it with: lms server start && "
    "lms load qwen/qwen3.8-27b --context-length 65536 --gpu max",
)
API_KEY = os.environ.get("WORKER_API_KEY", "not-needed")
TIMEOUT = float(os.environ.get("WORKER_TIMEOUT_S", "1200"))
STALL_S = float(os.environ.get("WORKER_STALL_S", "300"))  # must exceed worst-case
                                                          # prefill: no tokens stream
                                                          # until the prompt is processed
REASONING_CAP = int(os.environ.get("WORKER_MAX_REASONING_TOKENS", "12000"))
# The cap separates "thinking hard" from "stuck", so it must scale with how
# much a model legitimately deliberates. With qwen3.8, thinking=False is
# STRUCTURAL (reasoning_effort:"none" makes the template prefill a closed
# <think></think>, so zero reasoning tokens are possible and the cap cannot
# fire); the cap matters only for thinking=True calls. Substring match on the
# resolved model id; WORKER_MAX_REASONING_TOKENS is the fallback for the rest.
_REASONING_CAPS = {"qwen3.8": 32000, "qwen3.6": 32000, "ornith": 32000}


def _reasoning_cap(model: str) -> int:
    name = (model or MODEL).lower()
    for key, cap in _REASONING_CAPS.items():
        if key in name:
            return cap
    return REASONING_CAP


def _cap_is_default(model: str) -> bool:
    """True when the model matched no entry and took the env fallback.

    Matters because the cap is what separates "thinking hard" from "stuck", so
    an unlisted model is held to a different standard than a listed one. That
    silently invalidates any A/B between them — measured 2026-08-22: a MoE
    aborted at 12001 reasoning tokens while the dense model it was being
    compared against had 32000 and never came close, and the 200-second gap
    read as "the MoE is slow" rather than "the harness cut it off".
    """
    name = (model or MODEL).lower()
    return not any(key in name for key in _REASONING_CAPS)
TEMPERATURE = os.environ.get("WORKER_TEMPERATURE")  # unset -> server defaults
CTX_TOKENS = int(os.environ.get("WORKER_CTX_TOKENS", "32768"))
MAX_PROMPT_TOKENS = int(os.environ.get("WORKER_MAX_PROMPT_TOKENS", "12000"))
# Vision judge for delegate_verified's render stage. The worker IS a VLM
# (qwen3.8: vision=true), so the judge defaults to the same model and runs
# swap-free by construction. Pointing this at a DIFFERENT model reintroduces
# the JIT-load eviction race (~40 GB swap each way) — don't, without cause.
VISION_MODEL = os.environ.get("WORKER_VISION_MODEL", "qwen/qwen3.8-27b")
JUDGE_TIMEOUT_S = float(os.environ.get("WORKER_JUDGE_TIMEOUT_S", "600"))
LOG_PATH = Path(os.environ.get("WORKER_LOG", Path.home() / ".worker-delegate.log"))


_COMMENT_RE = re.compile(r"//[^\n]*|#[^\n]*|/\*.*?\*/|<!--.*?-->", re.S)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _extract_comments(text: str) -> list[str]:
    out = []
    for m in _COMMENT_RE.finditer(text):
        c = re.sub(r"^(//+|#+|/\*+|<!--)\s*", "", m.group(0).strip())
        c = re.sub(r"\s*(\*/|-->)$", "", c)
        c = _norm(re.sub(r"\n\s*\*\s?", " ", c))
        c = re.sub(r"^\*+\s*", "", c)  # KDoc first-line continuation marker
        if len(c) >= 4 and not c.startswith("!"):
            out.append(c)
    return out


def _comment_parity(file_context: str, spec_text: str, output: str,
                    check_dropped: bool = True) -> str:
    """Deterministic check: no source comment silently dropped, no comment
    invented that is in neither source nor spec. Compares comment CONTENT
    against joined comment content (document order), so comments that moved,
    reflowed across lines, or changed marker style (// -> KDoc) still match.
    Returns '' when clean."""
    code_out = "\n".join(m.group(1) for m in
                         re.finditer(r"```\S*\n(.*?)\n```", output, re.S))
    src_units = _extract_comments(file_context)
    out_units = _extract_comments(code_out)
    src_joined = _norm(" ".join(src_units))
    out_joined = _norm(" ".join(out_units))
    ref = src_joined + " " + _norm(spec_text)
    dropped = ([c for c in dict.fromkeys(src_units) if c not in out_joined]
               if check_dropped else [])
    invented = [c for c in dict.fromkeys(out_units) if c not in ref]
    if not dropped and not invented:
        return ""
    lines = ["", "", "--- COMMENT PARITY (deterministic check) ---"]
    if dropped:
        lines.append("DROPPED from source (restore or justify): "
                     + " | ".join(sorted(dropped)[:10]))
    if invented:
        lines.append("NOT IN SOURCE/SPEC (strip unless the spec asked for it): "
                     + " | ".join(sorted(invented)[:10]))
    return "\n".join(lines)


READ_CTX = int(os.environ.get("WORKER_READ_CTX_TOKENS", "110000"))

READER_SYSTEM_PROMPT = """You are a precise codebase analyst. You receive a
bundle of source files and questions about them.

Rules:
1. Answer ONLY from the bundle — never from general knowledge about similar
   codebases. If the bundle does not contain the answer, say NOT IN BUNDLE
   instead of guessing.
2. Cite the file name (and the function/class involved) for every claim.
3. On exhaustive questions ("every", "all", "list the...") completeness is
   the point: enumerate ALL matches, then state the count.
4. If the bundle REFERENCES a symbol but does not include its definition or
   value, say NOT IN BUNDLE for that content — never reconstruct plausible
   values, labels, or strings from the symbol's name.
5. Be terse otherwise. No code generation unless a question asks for a
   snippet.
"""


def _unverified_quotes(reference: str, answer: str) -> str:
    """Deterministic, advisory check: quoted text in the answer that appears
    nowhere in the bundle/questions may be reconstructed. PROSE quotes are
    held to byte-exact (normalized-whitespace) match — that is where copy
    drift hides. Identifier-shaped quotes flag only when their word-core is
    absent, since readers legitimately reformat `foo()` and backtick-wrap
    names (field lesson: 4/4 identifier flags were formatting noise while
    the consent copy passed byte-exact)."""
    ref = _norm(reference)
    ref_words = set(re.findall(r"\w+", reference))
    bad = []
    for m in re.finditer(r'["\'`“”]([^"\'`“”\n]{4,80})["\'`“”]', answer):
        q = _norm(m.group(1))
        if not q or q in ref:
            continue
        if re.fullmatch(r"[\w.()\[\]<>:]+", q):
            if all(w in ref_words for w in re.findall(r"\w+", q)):
                continue  # reformatted identifier, core exists in bundle
        bad.append(q)
    if not bad:
        return ""
    return ("\n\n--- QUOTE CHECK (deterministic, advisory) ---\n"
            "Quoted text NOT found in bundle (possibly reconstructed — verify "
            "before use): " + " | ".join(dict.fromkeys(bad))[:600])


_DIFF_MAX_LINES = 400


def _fenced_blocks(text: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2))
            for m in re.finditer(r"```(\S*)\n(.*?)\n```", text, re.S)]


def _computed_diff(file_context: str, output: str) -> str:
    """When the worker restates a whole file instead of returning a diff, diff
    it against the original ourselves. file_context already holds the source,
    so this needs no model call — and it is what surfaces one-character
    regressions that hide inside an otherwise faithful restatement."""
    if "@@" in output:                      # already a real unified diff
        return ""
    src = {m.group(1): m.group(2)
           for m in re.finditer(r"```(\S+)\n(.*?)\n```", file_context, re.S)}
    if not src:
        return ""
    chunks = []
    for _tag, body in _fenced_blocks(output):
        if len(body.splitlines()) < 5:
            continue
        best, score = None, 0.0
        for path, orig in src.items():
            r = difflib.SequenceMatcher(None, orig, body).quick_ratio()
            if r > score:
                best, score = path, r
        if not best or score < 0.5:         # not a restatement of a source file
            continue
        d = list(difflib.unified_diff(
            src[best].splitlines(), body.splitlines(),
            fromfile=f"a/{best}", tofile=f"b/{best}", lineterm="", n=3))
        if not d:
            chunks.append(f"(no change vs file_context: {best})")
        elif len(d) > _DIFF_MAX_LINES:
            chunks.append("\n".join(d[:_DIFF_MAX_LINES])
                          + f"\n… truncated, {len(d) - _DIFF_MAX_LINES} more lines")
        else:
            chunks.append("\n".join(d))
    if not chunks:
        return ""
    return ("\n\n--- COMPUTED DIFF (whole file returned; diffed against "
            "file_context — review THIS, not the restated file) ---\n"
            + "\n\n".join(chunks))


# ---------------------------------------------------------------- verify loop

# Build outputs and caches are NEVER copied into the sandbox. Two reasons,
# both measured: they are large (a SwiftPM .build was 207 MB), and several
# have ABSOLUTE PATHS BAKED IN so a copy at a new location is worse than no
# copy — SwiftPM's module cache fails with "compiled with module cache path
# /Users/... but the path is currently /private/var/...", and every build in
# the sandbox died before a single test ran. Field report 2026-08-18: "build"
# was listed but ".build" was not (ignore_patterns matches names exactly, and
# the leading dot makes it a different name), so for Swift projects the
# verify loop had NEVER run — every draft tied at the 0/1 fallback, best-of-N
# and the ratchet were inert, and two "successful" ports were sample 1 by
# luck. This list is the CLASS, not the one entry.
_SANDBOX_SKIP = shutil.ignore_patterns(
    # VCS
    ".git", ".hg", ".svn",
    # JS / TS
    "node_modules", "dist", ".next", ".turbo", ".vite", ".parcel-cache",
    ".cache", "coverage", ".nyc_output",
    # JVM / Android
    "build", ".gradle", ".kotlin", "out",
    # Swift / Xcode  (.build is SwiftPM; DerivedData when in-tree)
    ".build", ".swiftpm", "DerivedData",
    # Rust / Go / Python
    "target", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox", "*.egg-info",
)

# Python's stdlib unittest prints no "N passed" line at all — only
# "Ran N tests", then "OK" or "FAILED (failures=X, errors=Y)". Without this it
# falls through to the binary exit-code fallback, which makes best-of-N and the
# ratchet inert on any stdlib-unittest project (found 2026-08-20: a revision
# that went 0 -> 1 test could not be distinguished from one that went 0 -> 16).
# Derive passes the same way _parse_xctest does: ran - failures - errors.
_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
_UNITTEST_BAD = re.compile(r"^FAILED \((.*)\)\s*$", re.M)
_UNITTEST_N = re.compile(r"(?:failures|errors)=(\d+)")
_UNITTEST_SKIP = re.compile(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", re.M)


def _parse_unittest(out: str):
    """(passes, fails) from stdlib unittest, or None if it did not run.

    Takes the LAST "Ran N tests" — a verify_cmd may chain several suites, and
    the earlier counts would otherwise mask a later failure.
    """
    ran = _UNITTEST_RAN.findall(out)
    if not ran:
        return None
    total = int(ran[-1])
    bad = _UNITTEST_BAD.findall(out)
    fails = sum(int(n) for group in bad for n in _UNITTEST_N.findall(group))
    # Skipped tests are neither passes nor failures: counting them as passes
    # would let a suite that skips everything read as fully green, which is
    # the "green must mean it did the work" failure this harness exists to
    # prevent. unittest prints them on the OK/FAILED line as "skipped=N".
    skipped = sum(int(n) for n in _UNITTEST_SKIP.findall(out))
    return max(0, total - fails - skipped), fails


_PASS_PATTERNS = [                       # (passes, fails) from common runners
    # "ℹ pass 2" (node spec reporter) and "# pass 21" (TAP) — same shape.
    # NB the marker glyph is \w to Python, so match it positionally, not by class.
    (re.compile(r"^\s*\S{0,2}\s*pass\s+(\d+)\s*$", re.M),
     re.compile(r"^\s*\S{0,2}\s*fail\s+(\d+)\s*$", re.M)),
    # vitest/jest print BOTH "Test Files 1 passed" and "Tests 15 passed".
    # Match the per-TEST line first or the ratchet gets 1-bit resolution and
    # cannot tell 14/15 from 15/15 — same defect class as the "ℹ pass" bug.
    # Vitest's mixed line is "Tests  14 passed | 1 failed (15)": the failed
    # count is NOT adjacent to "Tests", so both sides must use .*? — the old
    # fail rule silently read that line as 14/0 (found 2026-08-18 by the
    # regression check that accompanied the XCTest fix).
    (re.compile(r"^\s*Tests\s+.*?(\d+) passed", re.M),
     re.compile(r"^\s*Tests\s+.*?(\d+) failed", re.M)),
    (re.compile(r"(\d+) passed", re.M), re.compile(r"(\d+) failed", re.M)),
    (re.compile(r"(\d+) passing", re.M), re.compile(r"(\d+) failing", re.M)),
]
_FAIL_NAME_PATTERNS = [
    # node spec reporter: "✖ name (0.82ms)"; also ✗/×/x from other runners
    re.compile(r"^\W*[✖✗×]\s+(.+?)(?:\s+\(\d+(?:\.\d+)?m?s\))?\s*$", re.M),
    re.compile(r"^not ok \d+ - (.+?)\s*$", re.M),          # TAP
    re.compile(r"^FAILED \S+::(\S+)", re.M),               # pytest
]
_FAIL_NAME_NOISE = re.compile(r"^(failing tests|tests|suites)\b|:$", re.I)


def _make_sandbox(workdir: Path) -> Path:
    """Throwaway copy of the project. Heavy/derived dirs are skipped, but an
    existing node_modules is symlinked back so test runners still resolve
    dependencies. The real tree is never written to."""
    sandbox = Path(tempfile.mkdtemp(prefix="wv_"))
    dest = sandbox / workdir.name
    shutil.copytree(workdir, dest, ignore=_SANDBOX_SKIP, symlinks=True)
    # Symlink EVERY node_modules back, not just the top one — in a monorepo the
    # deps live at apps/<app>/node_modules and a sandbox without them fails the
    # run for harness reasons, which reads exactly like a model defect.
    for nm in [workdir / "node_modules", *(
            p for p in workdir.glob("*/*/node_modules") if p.is_dir())] + [
            p for p in workdir.glob("*/node_modules") if p.is_dir()]:
        if not nm.is_dir():
            continue
        link = dest / nm.relative_to(workdir)
        if link.exists() or link.is_symlink():
            continue
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(nm, target_is_directory=True)
        except OSError:
            pass
    return dest


def _hash_files(root: Path, rels: list[str]) -> dict[str, str]:
    out = {}
    for rel in rels:
        p = root / rel
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _strip_stray_fences(body: str, allowed: list[str] | None = None) -> str:
    """Drop non-code lines that ended up INSIDE a block.

    Two observed shapes, both of which compile to nothing and surface as a
    whole-suite crash rather than a test failure — so they look like model
    defects and are not:
      1. a nested fence (```public/x.js then ```js) leaves a literal ``` line;
      2. the worker writes the PATH as the first line inside the block instead
         of as the fence tag, leaving a bare `public/adherence.js` line that
         parses as an expression (ReferenceError: public is not defined).
    Real source never begins with either, nor ends with a fence."""
    lines = body.splitlines()
    while lines and lines[0].lstrip().startswith("```"):
        lines.pop(0)
    if lines and allowed:
        head = lines[0].strip().strip("`").rstrip(":")
        names = set(allowed) | {os.path.basename(a) for a in allowed}
        if head in names:
            lines.pop(0)
    while lines and lines[-1].lstrip().startswith("```"):
        lines.pop()
    return "\n".join(lines)


def _extract_named_files(output: str, allowed: list[str]) -> dict[str, str]:
    """{rel_path: content} from fenced blocks. A block is claimed when its
    fence tag names an allowed file, when its first line is a comment naming
    one, or — for a single-target task — when it is the only substantial
    block."""
    blocks = _fenced_blocks(output)
    by_base = {os.path.basename(a): a for a in allowed}
    found: dict[str, str] = {}
    unclaimed = []
    for tag, body in blocks:
        if len(body.strip()) < 20:
            continue
        rel = None
        if tag in allowed:
            rel = tag
        elif os.path.basename(tag) in by_base and "." in tag:
            rel = by_base[os.path.basename(tag)]
        else:
            head = body.lstrip().splitlines()[0] if body.strip() else ""
            for base, a in by_base.items():
                if base in head and head.lstrip().startswith(("//", "#", "/*")):
                    rel = a
                    break
        if rel:
            found.setdefault(rel, _strip_stray_fences(body, allowed))
        else:
            unclaimed.append(body)
    if not found and len(allowed) == 1 and unclaimed:
        # single-target task: the largest code block is the file
        found[allowed[0]] = _strip_stray_fences(max(unclaimed, key=len), allowed)
    return found


# Defect classes a 30/30 oracle let through on 2026-08-18, all mechanically
# detectable, so they are checked here on every round. Each pattern names the
# defect it exists for; a hit is reported with file:line so a revision round
# can be pointed at it. Language-agnostic where possible; the JS-shaped ones
# only fire on .js/.mjs/.cjs/.ts/.tsx/.jsx.
_LINT_ANY = [
    (re.compile(r"^\s*(//|#|/\*|\*)\s*(Re-?do|Hmm\b|Let'?s redo|redo cleanly|"
                r"Wait,|Actually,|Scratch that|Never ?mind|"
                r"the above (loop|code|attempt|version) (is|was) wrong)", re.I),
     "abandoned-attempt commentary — reasoning left in the artifact"),
]
_LINT_JS = [
    (re.compile(r"\bfor\s*\([^;]*;\s*\w+\s*<=?\s*\d{5,}\s*;"),
     "magic loop bound (>=5 digits) — a guess, not a bound"),
    (re.compile(r"/\s*(86400000|8\.64e7|864e5|1000\s*\*\s*60\s*\*\s*60\s*\*\s*24)\b"),
     "millisecond-to-day division — DST-unsafe; count calendar dates"),
    # while(<call>(...)) with NOTHING else in the condition — nested parens
    # allowed one level deep (the audited miss was while(isDone(formatKey(x), id))).
    (re.compile(r"\bwhile\s*\(\s*!?\s*[A-Za-z_$][\w$.]*\s*\((?:[^()]|\([^()]*\))*\)\s*\)\s*\{"),
     "while(<call>) with no counter in the condition — verify it terminates"),
]
_JS_EXT = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")


_WHILE_TRUE = re.compile(r"\bwhile\s*\(\s*true\s*\)\s*\{")


def _while_true_without_break(content: str) -> list[int]:
    """Line numbers of `while (true) {` loops whose body contains no `break`.

    A bare line-match on while(true) flagged two CORRECTLY bounded loops on
    2026-08-18 (each broke on the earliest logged day, exactly as the spec
    required) and would have spent revision rounds "fixing" right code. The
    defect the rule exists for is the loop with NO exit; so walk to the
    matching brace and look for one. Brace matching is by count and ignores
    strings/comments — good enough for a gate, and a false negative here
    still leaves the ordinary verify_cmd timeout as the backstop."""
    out: list[int] = []
    for m in _WHILE_TRUE.finditer(content):
        i = m.end() - 1                     # at the '{'
        depth, j = 0, i
        while j < len(content):
            c = content[j]
            if c == "{": depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0: break
            j += 1
        body = content[i:j]
        # `break` that belongs to THIS loop: strip nested loop bodies crudely
        # by requiring the token at depth 1. Cheap approximation: any break
        # in the body counts — a nested loop's break is rare in these files
        # and the alternative (a real parser) is out of proportion.
        if not re.search(r"\bbreak\b", body):
            out.append(content.count("\n", 0, m.start()) + 1)
    return out


def _lint_worker_output(files: dict[str, str]) -> list[str]:
    hits: list[str] = []
    for rel, content in files.items():
        rules = list(_LINT_ANY)
        if rel.endswith(_JS_EXT):
            rules += _LINT_JS
            for ln in _while_true_without_break(content):
                hits.append(f"{rel}:{ln}: while (true) with no break in its body "
                            f"— no exit at all")
        for n, line in enumerate(content.splitlines(), 1):
            for pat, why in rules:
                if pat.search(line):
                    hits.append(f"{rel}:{n}: {why}  | {line.strip()[:70]}")
                    break
    return sorted(hits, key=lambda h: int(h.split(":")[1]))


def _csv_paths(value: str, param: str) -> list[str]:
    """Parse a comma-separated path list, and REFUSE the shapes that mean the
    caller got the contract wrong.

    Measured 2026-08-18: an orchestrator passed a JSON array to `context_files`
    on every call. FastMCP rejects a real list, but a STRINGIFIED list is a
    valid str, so it reached .split(",") and produced paths like
    `["apps/x/Foo.kt` — reported as CONTEXT FILE NOT FOUND, which the caller
    read as error formatting rather than as its own malformed argument. The
    string type cannot catch this; shape recognition can. Reject loudly with
    the fix in the message, so the next call is right."""
    v = (value or "").strip()
    if not v:
        return []
    if v[0] in "[{" or v.startswith(('"', "'")):
        raise ValueError(
            f"{param} must be a COMMA-SEPARATED STRING of repo-relative paths, "
            f"not JSON. Got {v[:60]!r}. "
            f'Write it as: {param}="src/a.kt,src/b.kt"')
    parts = [c.strip() for c in v.split(",") if c.strip()]
    bad = [c for c in parts if any(ch in c for ch in '"[]{}')]
    if bad:
        raise ValueError(
            f"{param} contains JSON punctuation in a path: {bad[:2]!r}. "
            f"Pass a plain comma-separated string.")
    return parts


# XCTest / `swift test` prints, per suite AND per bundle AND for "All tests":
#     Executed 228 tests, with 0 failures (0 unexpected) in 1.2 (1.3) seconds
# so the same summary appears up to THREE times, the first number is the TOTAL
# (passes must be derived as executed - failures), and the noun is "failure"
# for 1 and "failures" otherwise. Field report 2026-08-18: no pattern matched
# it, every draft scored the binary 0/1 fallback, three samples tied, both
# revisions "REVERTED (no improvement)", and the ratchet shipped sample 1 by
# luck. The line for "All tests" comes LAST, so take the final match.
_XCTEST_RE = re.compile(r"Executed\s+(\d+)\s+tests?,\s+with\s+(\d+)\s+failures?", re.M)


def _parse_xctest(out: str):
    ms = _XCTEST_RE.findall(out)
    if not ms:
        return None
    executed, failures = (int(x) for x in ms[-1])
    return max(0, executed - failures), failures


# When verify fails with NO parseable test summary, distinguish "the runner
# is unknown" from "the build died before any test ran". The second is almost
# always the HARNESS (a stale copied cache, a missing symlink, an environment
# difference between the tree and the sandbox), not the draft — and it makes
# every sample tie at 0/1 so the loop cannot see it. Field report 2026-08-18:
# SwiftPM's copied .build failed with a module-cache path error on every
# sample; the loop reported three identical 0/1s and shipped sample 1.
_BUILD_DIED_RE = re.compile(
    r"(module cache path|missing required module|error: fatalError|"
    r"was compiled with|cannot find module|Could not resolve|"
    r"Compilation failed|BUILD FAILED|error: no such module|"
    r"ModuleNotFoundError|Cannot find module '|error TS\d{4}|"
    r"linker command failed|Undefined symbols)", re.I)


def _looks_like_build_died(out: str, parsed: bool) -> bool:
    return (not parsed) and bool(_BUILD_DIED_RE.search(out))


def _beat(ctx, msg: str, done: float = 0.0, total: float | None = None) -> None:
    """Heartbeat to the MCP client. The client aborts any tool that is SILENT
    for 1800s ("sent no response or progress") — and a 30-minute agentic loop
    with LM Studio generating the whole time is silent by construction. A
    per-server `timeout` in ~/.claude.json does NOT change that: it was set to
    2h and the 1800s idle abort still fired (field report 2026-08-18). The
    fix is to not be idle: one progress event per iteration/sample keeps the
    connection alive for as long as the work genuinely takes."""
    if ctx is None:
        return
    try:
        import anyio
        # The tool bodies run in a worker thread (see the async wrappers), so
        # this is the correct way to hop back onto the event loop and flush.
        anyio.from_thread.run(ctx.report_progress, done, total, msg)
    except Exception:
        pass


# Declaration keywords across the languages this loop is used on. A crude
# regex, deliberately: it only has to catch NAMED declarations that vanish,
# and under-counting is the safe direction (the guard fires only when it is
# sure a name that was there is gone). No parser, no per-language plugin.
_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|internal|fileprivate|open|static|final|override|"
    r"async|export|default|abstract|suspend|inline|const|declare|readonly)\s+)*"
    r"(?:func|function|def|class|struct|enum|protocol|interface|trait|impl|type|"
    r"fun|object|extension|actor|typealias|let|var|val|const)\s+"
    r"(?:mutating\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?", re.M)


def _declared_names(text: str) -> set[str]:
    return set(_DECL_RE.findall(text))


def _dropped_symbols(before: str, after: str) -> list[str]:
    """Names declared in `before` that no longer appear ANYWHERE in `after`.
    'Anywhere' (not just as declarations) so a rename-in-place or a move
    into a nested scope does not false-positive; only a genuine vanishing does."""
    if not before.strip():
        return []
    gone = []
    for name in sorted(_declared_names(before)):
        if not re.search(r"\b" + re.escape(name) + r"\b", after):
            gone.append(name)
    return gone


def _run_verify(cmd: str, cwd: Path, timeout: float) -> dict:
    try:
        # PIPEFAIL. A pipeline's exit status is its LAST command's, and
        # `| tail -30` / `| grep ...` is the natural thing for a caller to
        # write — so a BUILD FAILED piped to tail exits 0 and scores GREEN.
        # Field report 2026-08-19: an agentic run reported ALL GREEN 1/1 for a
        # Swift build that had failed with "cannot find type in scope".
        # Run everything under bash -o pipefail so the first failing stage
        # decides. (bash, not sh: pipefail is not POSIX.)
        p = subprocess.run(["bash", "-o", "pipefail", "-c", cmd], cwd=str(cwd),
                           timeout=timeout, capture_output=True, text=True)
        out, code, timed_out = (p.stdout or "") + (p.stderr or ""), p.returncode, False
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode(errors="replace")
               + (e.stderr or b"").decode(errors="replace")
               + f"\n[VERIFY TIMED OUT after {timeout}s — likely a non-terminating loop]")
        code, timed_out = 124, True
    passes = fails = None
    xc = _parse_xctest(out)          # before the generic patterns: swift-testing
    if xc:                           # also prints "... 0 tests ... passed", which
        passes, fails = xc           # a "(\d+) passed" rule would misread as 0.
    if not xc:
        ut = _parse_unittest(out)    # stdlib unittest prints no "N passed" line
        if ut:
            passes, fails = ut
            xc = True                # skip the generic patterns below
    for pat_p, pat_f in ([] if xc else _PASS_PATTERNS):
        mp, mf = pat_p.search(out), pat_f.search(out)
        # Accept the pair when EITHER side matches: a run where every test
        # failed prints no "passed" at all, and requiring the pass side would
        # report 0/0 — indistinguishable from "no tests ran".
        if mp or mf:
            passes = int(mp.group(1)) if mp else 0
            fails = int(mf.group(1)) if mf else 0
            break
    names: list[str] = []
    for pat in _FAIL_NAME_PATTERNS:
        names = [m.strip() for m in pat.findall(out)
                 if m.strip() and not _FAIL_NAME_NOISE.search(m.strip())]
        if names:
            break
    parsed = passes is not None
    if not parsed:                          # unparseable runner → binary score
        passes, fails = (1, 0) if code == 0 else (0, 1)
    return {"ok": code == 0 and not timed_out, "passes": passes, "fails": fails,
            "failing": sorted(set(names)), "timed_out": timed_out,
            "output": out[-4000:], "code": code, "parsed": parsed,
            "build_died": _looks_like_build_died(out, parsed)}


def _log(record: dict) -> None:
    try:
        record["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with LOG_PATH.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass  # logging must never break delegation


_resolved_models: dict[str, str] = {}


def _loaded_instance_for(client: httpx.Client, headers: dict, want: str) -> str:
    """Return the id of an already-LOADED instance whose weights match `want`
    (same base name, same quantization), or "" if none. Best-effort: any
    failure of the native endpoint falls back to normal resolution."""
    try:
        native = BASE_URL.rsplit("/v1", 1)[0] + "/api/v0/models"
        r = client.get(native, headers=headers, timeout=5.0)
        r.raise_for_status()
        rows = r.json().get("data", [])
    except Exception:
        return ""
    base = want.split("@", 1)[0].lower()
    want_q = want.split("@", 1)[1].lower() if "@" in want else ""
    for m in rows:
        mid = str(m.get("id", ""))
        if m.get("state") != "loaded":
            continue
        if mid.split("@", 1)[0].lower() != base:
            continue
        q = str(m.get("quantization", "")).lower()
        if want_q and q and want_q != q:
            continue
        return mid
    return ""


def _resolve_model(client: httpx.Client, headers: dict, want: str = "") -> str:
    """Accept a model name as an exact id or a substring — LM Studio and
    llama.cpp name the same weights differently, so match loosely once and
    cache the answer per name. Defaults to WORKER_MODEL."""
    want = want or MODEL
    if want in _resolved_models:
        return _resolved_models[want]

    # PREFER WHAT IS ALREADY LOADED. /v1/models lists every DOWNLOADED model,
    # so an exact-name match there can still trigger a JIT load — and LM
    # Studio keys instances by identifier, not by weights, so requesting
    # "qwen/qwen3.8-27b" while the identical weights sit resident as
    # "qwen/qwen3.8-27b" loads a SECOND 29 GB copy (observed 2026-08-18: two
    # instances resident, both 8-bit, until one was unloaded by hand). Ask
    # LM Studio's native API for loaded state and reuse a resident instance
    # of the same base name and quantization when one exists.
    loaded = _loaded_instance_for(client, headers, want)
    if loaded:
        _resolved_models[want] = loaded
        return loaded

    r = client.get(f"{BASE_URL}/models", headers=headers)
    r.raise_for_status()
    ids = [m.get("id", "") for m in r.json().get("data", [])]
    if want in ids:
        _resolved_models[want] = want
    else:
        hits = [i for i in ids
                if want.lower() in i.lower() and "embed" not in i.lower()]
        if not hits:
            raise KeyError(
                f"no model matching '{want}' at {BASE_URL} "
                f"(available: {', '.join(ids) or 'none'})")
        _resolved_models[want] = hits[0]
    return _resolved_models[want]


_REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")


# Levels at which the model legitimately spends a large share of the shared
# budget deliberating. Field report 2026-08-20: complex tasks cost LESS total
# context at xhigh than at low, because fewer mistakes means fewer revision
# round trips. That economy is per-TASK. The risk it trades against is
# per-CALL: reasoning and output share max_tokens, so a deliberative level on
# a tight budget can spend the whole thing thinking and return NOTHING.
_DELIBERATIVE = ("high", "xhigh")
# Floor that leaves the 0.6 reasoning cap room to fire AND the answer room to
# land: at 24000 the cap sits at 14400, leaving 9600 for output.
DELIBERATIVE_MIN_TOKENS = int(
    os.environ.get("WORKER_DELIBERATIVE_MIN_TOKENS", "24000"))


def _escalate(level: str) -> str:
    """Level to retry a FAILED round at.

    A revision at the level that just failed tends to reproduce the failure —
    the model re-derives the same wrong reasoning from the same prompt. This
    is the doctrine's escalate-on-the-bounce rule made structural, because
    advisory prose in a docstring is not read by the loop that does the
    revising.
    """
    return "xhigh" if level in ("", "none", "minimal", "low", "medium") else level


def _headroom(level: str, max_tokens: int) -> tuple[int, str]:
    """Give a deliberative level room to think AND still answer.

    Returns (max_tokens, note). Raising the budget is the fix; refusing is
    not, because a caller who passed xhigh did so on purpose. When the context
    window cannot house the floor, say so rather than silently under-budgeting
    — an empty completion at twice the wall clock is the failure this exists
    to prevent, and it looks exactly like a model fault when it happens.
    """
    if level not in _DELIBERATIVE or max_tokens >= DELIBERATIVE_MIN_TOKENS:
        return max_tokens, ""
    room = CTX_TOKENS - MAX_PROMPT_TOKENS
    target = min(DELIBERATIVE_MIN_TOKENS, room)
    if target <= max_tokens:
        return max_tokens, (
            f"HEADROOM: reasoning={level} wants max_tokens >= "
            f"{DELIBERATIVE_MIN_TOKENS}, but WORKER_CTX_TOKENS={CTX_TOKENS} "
            f"leaves only {room} after the prompt guard. Raise "
            f"WORKER_CTX_TOKENS to match the loaded context length, or use "
            f"reasoning=low.")
    return target, (
        f"HEADROOM: max_tokens {max_tokens} -> {target} for reasoning={level} "
        f"(reasoning and output share one budget).")


def _reasoning_level(thinking, reasoning: str = "") -> str:
    """Resolve the two ways callers express deliberation into one
    reasoning_effort value. `reasoning` (a level name) wins when given;
    otherwise the legacy bool maps False->"none", True->"" (server default,
    i.e. the model's own — xhigh for qwen3.8)."""
    r = (reasoning or "").strip().lower()
    if r:
        if r not in _REASONING_LEVELS:
            raise ValueError(f"reasoning must be one of {_REASONING_LEVELS}, got {r!r}")
        return r
    return "" if thinking else "none"


def _call_worker(messages: list[dict], max_tokens: int = 16384,
                 model: str = "", thinking: bool = True,
                 reasoning: str = "") -> str:
    """Stream the completion so a slow-but-alive generation is distinguishable
    from a stalled one: the read timeout only fires on silence between tokens,
    while the total budget is enforced by wall clock — on expiry the partial
    output is returned for salvage instead of raising."""
    headers = {"Authorization": f"Bearer {API_KEY}"}
    level = _reasoning_level(thinking, reasoning)
    # Resolve the budget BEFORE the payload is built: a deliberative level on
    # the default max_tokens is the empty-completion trap, and it must be
    # fixed here rather than at each of the six call sites.
    max_tokens, headroom_note = _headroom(level, max_tokens)
    if headroom_note:
        _log({"event": "headroom", "level": level, "note": headroom_note})
    payload = {
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if TEMPERATURE is not None:
        payload["temperature"] = float(TEMPERATURE)
    if level:
        # LM Studio forwards reasoning_effort to the chat template (verified
        # 2026-08-18: a bogus value 400s; "none" yields 0 reasoning chars).
        # "none" prefills a closed <think></think> so the model CANNOT
        # deliberate — structural, not a hint. Graded levels open the think
        # block with effort instructions. Measured 2026-08-18 on the
        # adherence oracle: with "none" the model still deliberated, but IN
        # THE OUTPUT — three abandoned attempts left executing in the file
        # before the one that worked. A little sanctioned thinking is meant
        # to keep that out of the artifact.
        payload["reasoning_effort"] = level

    content: list[str] = []
    reasoning_chars = 0
    finish = None
    timed_out = False
    reasoning_runaway = False
    # Reasoning and output share max_tokens, so a cap above what leaves room
    # for the answer can never fire — the call grinds to the budget and
    # returns empty instead, at twice the wall clock. Bound it so the abort
    # comes early; the fix for a genuinely long task is a bigger max_tokens.
    cap = min(_reasoning_cap(model), int(max_tokens * 0.6))
    deadline = time.monotonic() + TIMEOUT
    timeout = httpx.Timeout(connect=10.0, read=STALL_S, write=30.0, pool=10.0)

    with httpx.Client(timeout=timeout) as client:
        payload["model"] = _resolve_model(client, headers, model)
        cap = min(_reasoning_cap(payload["model"]), int(max_tokens * 0.6))
        with client.stream("POST", f"{BASE_URL}/chat/completions",
                           json=payload, headers=headers) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if time.monotonic() > deadline:
                    timed_out = True
                    break
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                choices = json.loads(line[6:]).get("choices") or [{}]
                delta = choices[0].get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                # llama.cpp calls it reasoning_content; LM Studio may use
                # reasoning, or inline <think> tags (stripped below).
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    reasoning_chars += len(reasoning)
                    # Abort runaway deliberation early: a task that reasons
                    # past the cap without emitting output will not recover.
                    if not content and reasoning_chars // 3 > cap:
                        reasoning_runaway = True
                        break
                finish = choices[0].get("finish_reason") or finish

    text = "".join(content).strip()
    if text.startswith("<think>") and "</think>" in text:
        think, _, text = text.partition("</think>")
        reasoning_chars += len(think)
        text = text.strip()
    est_reasoning = reasoning_chars // 3
    if reasoning_runaway:
        return (
            f"REASONING RUNAWAY: aborted after ~{est_reasoning} reasoning tokens "
            f"with no output started (cap {cap}"
            + (f", bounded by max_tokens={max_tokens}" if cap < _reasoning_cap(model)
               else "")
            + (f"; this model matches no _REASONING_CAPS entry so the cap is the "
               f"WORKER_MAX_REASONING_TOKENS default — do NOT compare its timings "
               f"against a listed model until you add it"
               if _cap_is_default(payload.get("model", model)) else "")
            + "). Split the task by expected OUTPUT size, retry with "
            "thinking=False for mechanical conversions, or — if this model "
            "legitimately deliberates this long — raise max_tokens, which "
            "raises the cap with it."
        )
    if timed_out:
        return (
            f"WORKER TIMEOUT: wall-clock budget of {int(TIMEOUT)}s spent "
            f"(~{est_reasoning} reasoning tokens). Partial output below — "
            "salvage what is usable, or re-delegate a smaller task.\n\n"
            + (text or "(no final output yet — all time went to reasoning)")
        )
    if not text:
        return (
            f"WORKER EMPTY OUTPUT: the {max_tokens}-token budget was exhausted "
            f"by reasoning (~{est_reasoning} reasoning tokens, "
            f"finish_reason={finish}) with no final answer. The task is too "
            "open-ended for this worker — split it into smaller pieces or use "
            "the sonnet-worker agent."
        )
    if finish == "length":
        text += ("\n\n[TRUNCATED at max_tokens — verify the diff is complete "
                 "before applying]")
    return text


@mcp.tool()
def delegate_task(
    task_spec: str,
    file_context: str = "",
    acceptance_criteria: str = "",
    style_exemplar: str = "",
    worker_model: str = "",
    max_tokens: int = 16384,
    thinking: bool = True,
    reasoning: str = "low",
    context_files: str = "",
    workdir: str = "",
) -> str:
    """Delegate a well-scoped implementation task to the cheap worker model.

    Use for: writing functions/modules to a clear spec, generating tests,
    mechanical refactors, boilerplate, format conversions.
    Do NOT use for: ambiguous design decisions, architecture, security-sensitive
    logic, or anything where the spec cannot be stated precisely.

    Args:
        task_spec: Precise description of what to implement. Include exact
            file paths, function signatures, and behaviour.
        file_context: Full contents of every file the worker needs, each in a
            fenced block headed by its path. The worker sees NOTHING else.
        acceptance_criteria: Bullet list of testable outcomes.
        style_exemplar: Optional reference code showing the target style.
            NOT source: the comment-parity check will not expect its comments
            in the output. Put exemplars here, never in file_context.
        max_tokens: Response budget incl. reasoning tokens (default 16384).
        thinking: legacy boolean, superseded by `reasoning`. False maps to
            reasoning_effort "none"; True defers to the model's own default.
            Pass `reasoning` instead — it is explicit, and the default here
            no longer depends on what the template happens to prefer.
        reasoning: deliberation level — "none" | "minimal" | "low" |
            "medium" | "high" | "xhigh". Sent as reasoning_effort, which LM
            Studio forwards to the chat template.
            ROUTE BY TASK COMPLEXITY, not by cost intuition:
              "low"   — the default, and correct for SIMPLE work: one
                        function to a clear spec, a port, boilerplate, a
                        mechanical refactor, anything the oracle fully pins.
              "xhigh" — for COMPLEX work: multi-file reasoning, a subtle
                        invariant, an algorithm with real edge cases,
                        anything where a wrong first attempt costs a
                        revision round.
            xhigh spends more tokens per CALL and fewer across the TASK on
            hard work, because the model makes fewer mistakes and needs less
            self-review (field report 2026-08-20). It is still not the safe
            default: reasoning and output share max_tokens, so a
            deliberative level on a tight budget can spend the whole thing
            thinking and return an EMPTY completion. The server raises
            max_tokens to DELIBERATIVE_MIN_TOKENS when you ask for
            high/xhigh, and says so when the context window cannot house it.
            "none" is structural off (the template prefills a closed
            <think></think>). Avoid it for artifacts — the deliberation
            moves INTO the code as abandoned attempts left executing.
        context_files: COMMA-SEPARATED STRING of repo-relative paths, e.g.
            "src/a.kt,src/b.kt" — NOT a JSON array. Read off disk relative
            to `workdir` (or the server cwd) and appended to file_context, so
            the contents never pass through your own context. A JSON-shaped
            value is REJECTED with the fix in the message rather than
            silently mis-split. Same contract as delegate_verified.
        workdir: root that context_files are resolved against.

    Returns:
        Worker output: PLAN + unified DIFF (or BLOCKED). Review the diff
        before applying it yourself — the worker never writes to disk.
        Expect minutes, not seconds — the worker is a local reasoning model.
    """
    # Fail fast if the request can't fit the worker's context window
    # (~3.5 chars/token heuristic; reserve max_tokens for the reply).
    est_prompt_tokens = (len(task_spec) + len(file_context) + len(style_exemplar)
                         + len(acceptance_criteria) + len(MINIMAL_SYSTEM_PROMPT)) // 3
    if est_prompt_tokens + max_tokens > CTX_TOKENS:
        return (
            f"CONTEXT OVERFLOW: prompt is ~{est_prompt_tokens} tokens; with "
            f"max_tokens={max_tokens} that exceeds the worker's {CTX_TOKENS}-token "
            "window. Trim file_context to only the needed files/sections, or "
            "split into delegate_batch subtasks."
        )
    if est_prompt_tokens > MAX_PROMPT_TOKENS:
        return (
            f"TASK TOO LARGE for the local worker: prompt is ~{est_prompt_tokens} "
            f"tokens (cap {MAX_PROMPT_TOKENS}). Long prompts make the local model "
            "crawl through prefill and generation. Trim file_context to the "
            "essential sections, or use the sonnet-worker agent for this one."
        )
    # context_files: same contract as delegate_verified — comma-separated
    # repo-relative paths, read off disk relative to workdir (or cwd) and
    # appended to file_context. Added 2026-08-18 because callers passed it
    # anyway and FastMCP silently DROPPED the unknown kwarg: the tool answered
    # from task_spec alone while the caller believed context had been supplied.
    # A silent no-op is worse than an error; a working parameter is better than
    # both.
    if context_files:
        root = Path(workdir).expanduser().resolve() if workdir else Path.cwd()
        extra = []
        for rel in _csv_paths(context_files, "context_files"):
            fp = root / rel
            if not fp.is_file():
                return f"CONTEXT FILE NOT FOUND: {rel!r} (relative to {root})"
            extra.append(f"```{rel}\n{fp.read_text()}```")
        file_context = (file_context + "\n\n" if file_context else "") + "\n\n".join(extra)
    user_msg = (
        "## TASK — your reply MUST contain a DIFF section (unified diff, or "
        "full contents for new files). A plan without a diff is an incomplete "
        "reply.\n"
        f"{task_spec}\n\n"
        f"## ACCEPTANCE CRITERIA\n{acceptance_criteria or '(none given)'}\n\n"
        f"## FILE CONTEXT\n{file_context or '(none — new code only)'}"
    )
    if style_exemplar:
        user_msg += ("\n\n## STYLE EXEMPLAR (reference only — NOT source; "
                     f"match its style, do not port its content)\n{style_exemplar}")
    start = time.time()
    try:
        out = _call_worker(
            [
                {"role": "system", "content": _system_prompt(worker_model)},
                {"role": "user", "content": user_msg},
            ],
            max_tokens=max_tokens,
            model=worker_model,
            thinking=thinking,
            reasoning=reasoning,
        )
        if file_context:
            out += _comment_parity(
                file_context,
                task_spec + " " + acceptance_criteria + " " + style_exemplar,
                out)
            out += _computed_diff(file_context, out)
        _log({"tool": "delegate_task", "ok": True, "secs": round(time.time() - start, 1),
              "spec_chars": len(task_spec), "ctx_chars": len(file_context),
              "thinking": thinking})
        return out
    except (httpx.HTTPError, KeyError, json.JSONDecodeError) as e:
        _log({"tool": "delegate_task", "ok": False, "error": str(e),
              "secs": round(time.time() - start, 1),
              "spec_chars": len(task_spec), "ctx_chars": len(file_context)})
        return (
            f"WORKER UNAVAILABLE ({type(e).__name__}: {e}). "
            f"The local worker is probably not running or has no model loaded — "
            f"{START_HINT}. Or perform this task yourself directly."
        )


@mcp.tool()
def revise_task(
    current_files: str,
    verifier_errors: str,
    instructions: str = "",
    worker_model: str = "",
    max_tokens: int = 16384,
    thinking: bool = False,
    reasoning: str = "",
) -> str:
    """Bounce mechanical verifier failures (compiler, tests, linter) back to
    the worker to fix its own errors. Use this INSTEAD of hand-fixing compile
    errors — forward the errors verbatim, re-run the verifier on the result.

    Args:
        current_files: FULL current contents of every affected file, each in
            a fenced block headed by its path. The worker is stateless —
            partial context guarantees hallucinated surroundings.
        verifier_errors: compiler/test/linter output, verbatim and untrimmed.
        instructions: optional constraints (e.g. which fix to prefer).
        thinking: default False — fixing named errors is mechanical.
        reasoning: default "" (defers to `thinking`, i.e. off). ESCALATE ON
            THE BOUNCE: if the first attempt ran at "low" and produced
            errors you are now sending back, retrying at the same level
            tends to reproduce the same mistake. Pass "xhigh" on the second
            bounce of anything non-trivial — the doctrine's two-bounce limit
            is cheaper to spend on a harder think than on a repeat.

    Returns:
        Corrected unified diff against current_files. Re-run the verifier
        after applying. If it fails after two bounces, fix by hand and note
        the error pattern for the worker checklist.
    """
    est = (len(current_files) + len(verifier_errors) + len(instructions)
           + len(MINIMAL_SYSTEM_PROMPT)) // 3
    if est + max_tokens > CTX_TOKENS:
        return (f"CONTEXT OVERFLOW: ~{est} prompt tokens + max_tokens="
                f"{max_tokens} exceeds {CTX_TOKENS}. Trim current_files to the "
                "affected files only.")
    user_msg = (
        "## REVISION TASK\nThe code below failed mechanical verification. "
        "Fix ONLY what the errors require — no refactors, no new features. "
        "COMMENTS ARE FROZEN: never add, move, reword, or restore comments in "
        "a revision; if a fix displaces code, its comment moves with it "
        "character-for-character.\n"
        f"{instructions and f'Additional constraints: {instructions}'}\n\n"
        f"## VERIFIER ERRORS (verbatim)\n{verifier_errors}\n\n"
        f"## CURRENT FILES\n{current_files}"
    )
    start = time.time()
    try:
        out = _call_worker(
            [{"role": "system", "content": _system_prompt(worker_model)},
             {"role": "user", "content": user_msg}],
            max_tokens=max_tokens,
            model=worker_model,
            thinking=thinking,
            reasoning=reasoning,
        )
        # Invented-comment check only: a fix diff legitimately omits most of
        # the file's comments, so the dropped side would be pure noise here.
        out += _comment_parity(current_files,
                               instructions + " " + verifier_errors, out,
                               check_dropped=False)
        _log({"tool": "revise_task", "ok": True,
              "secs": round(time.time() - start, 1),
              "files_chars": len(current_files),
              "errors_chars": len(verifier_errors)})
        return out
    except (httpx.HTTPError, KeyError, json.JSONDecodeError) as e:
        _log({"tool": "revise_task", "ok": False, "error": str(e),
              "secs": round(time.time() - start, 1)})
        return (f"WORKER UNAVAILABLE ({type(e).__name__}: {e}). {START_HINT}. "
                "Or fix the errors yourself directly.")


@mcp.tool()
def delegate_batch(tasks_json: str, max_tokens_each: int = 16384) -> str:
    """Delegate several INDEPENDENT tasks in one call (run sequentially
    server-side, one worker request each). Use when subtasks share no state.

    Args:
        tasks_json: JSON array of objects with keys: task_spec,
            file_context (optional), acceptance_criteria (optional).
        max_tokens_each: Response budget per task.

    Returns:
        Concatenated results, separated by '=== TASK n ===' headers.
    """
    try:
        tasks = json.loads(tasks_json)
        assert isinstance(tasks, list) and tasks
    except (json.JSONDecodeError, AssertionError):
        return "ERROR: tasks_json must be a non-empty JSON array of task objects."

    results = []
    for i, t in enumerate(tasks, 1):
        res = delegate_task(
            task_spec=t.get("task_spec", ""),
            file_context=t.get("file_context", ""),
            acceptance_criteria=t.get("acceptance_criteria", ""),
            style_exemplar=t.get("style_exemplar", ""),
            max_tokens=max_tokens_each,
            thinking=t.get("thinking", True),
        )
        results.append(f"=== TASK {i} ===\n{res}")
    return "\n\n".join(results)


@mcp.tool()
def ask_worker(
    questions: str,
    bundle_path: str = "",
    extra_context: str = "",
    max_tokens: int = 3000,
    thinking: bool = False,
    reasoning: str = "",
) -> str:
    """The reading tier: ask the free local worker questions about a code
    bundle instead of reading the files yourself. Use for semantic synthesis
    over a known set of files — invariants, data flows, summaries, exhaustive
    surveys ("every place that assumes X"). For exact structural queries
    (callers/callees/impact) prefer tokensave when the project has it.

    Args:
        questions: One or more questions. BATCH them — up to ~5 per call;
            each call after the first on the same bundle is much cheaper
            (KV prefix cache), and batching amortises further.
        bundle_path: Path to a bundle file on disk, built once per session,
            e.g.  cat src/main/kotlin/**/*.kt > /tmp/project-bundle.txt
            The server reads it directly — the content never has to pass
            through your context. Keep the file BYTE-STABLE across calls so
            the prefix cache hits; rebuild only when the code changes
            materially (first call after a rebuild re-pays prefill).
        extra_context: Small ad-hoc additions (a diff, an error) that should
            not invalidate the stable bundle prefix — goes after the bundle.
        thinking: default False — factual reading wants speed. Set True for
            genuinely analytical questions.
        reasoning: default "" (defers to `thinking`, i.e. off) — this is the
            READING tier, and the simple/complex routing that governs the
            delegation tools does not apply to retrieval. Reach for "xhigh"
            only when the question is genuine synthesis over the whole
            bundle (an invariant nobody wrote down, a data flow crossing
            several files), never to make a lookup more thorough.

    Returns:
        Answers citing file names, or NOT IN BUNDLE where the bundle has no
        answer. Treat uncited claims as suspect.
    """
    bundle = ""
    if bundle_path:
        try:
            bundle = Path(bundle_path).expanduser().read_text()
        except OSError as e:
            return f"BUNDLE UNREADABLE ({e}). Build it first, e.g.: cat <files> > {bundle_path}"
    est = (len(bundle) + len(extra_context) + len(questions)
           + len(READER_SYSTEM_PROMPT)) // 3
    if est + max_tokens > READ_CTX:
        return (f"BUNDLE TOO LARGE: ~{est} tokens vs read cap {READ_CTX} "
                "(WORKER_READ_CTX_TOKENS). Split the bundle, or reload the "
                "model with a larger --context-length and raise the cap.")
    user_msg = ""
    if bundle:
        user_msg += f"## REPO BUNDLE (source of truth)\n{bundle}\n\n"
    if extra_context:
        user_msg += f"## EXTRA CONTEXT\n{extra_context}\n\n"
    user_msg += f"## QUESTIONS\n{questions}"
    start = time.time()
    try:
        out = _call_worker(
            [{"role": "system", "content": READER_SYSTEM_PROMPT},
             {"role": "user", "content": user_msg}],
            max_tokens=max_tokens,
            thinking=thinking,
            reasoning=reasoning,
        )
        if bundle:
            out += _unverified_quotes(
                bundle + " " + extra_context + " " + questions, out)
        _log({"tool": "ask_worker", "ok": True,
              "secs": round(time.time() - start, 1),
              "bundle_chars": len(bundle), "q_chars": len(questions)})
        return out
    except (httpx.HTTPError, KeyError, json.JSONDecodeError) as e:
        _log({"tool": "ask_worker", "ok": False, "error": str(e),
              "secs": round(time.time() - start, 1)})
        return (f"WORKER UNAVAILABLE ({type(e).__name__}: {e}). {START_HINT}. "
                "Or read the files yourself.")


# Static analysis catches a class of defect tests never see — API-level
# misuse, unused state, platform gates. Field lesson (an Android project): a desktop
# JDK's tests pass on code the platform linter rejects, and an inherited
# abortOnError=false silences the check at zero benefit. Broad match: a false
# negative here means silence, which is the safe direction for an advisory.
_LINT_HINTS = ("lint", "eslint", "ruff", "flake8", "mypy", "tsc", "typecheck",
               "clippy", "vet", "detekt", "ktlint", "swiftlint", "check",
               "biome", "pylint", "shellcheck")


def _run_render(cmd: str, sandbox: Path, timeout: float) -> tuple[Path | None, str]:
    """Run render_cmd in the sandbox; it must write the {png} path. Returns
    (png_path, output) or (None, why)."""
    png = sandbox / "_render.png"
    png.unlink(missing_ok=True)
    full = cmd.replace("{png}", str(png)).replace("{root}", str(sandbox))
    try:
        p = subprocess.run(full, shell=True, cwd=sandbox, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"render timed out after {timeout:.0f}s"
    if not png.is_file() or png.stat().st_size == 0:
        return None, ((p.stdout + p.stderr)[-1500:]
                      or f"exit {p.returncode}, no {png.name} produced")
    return png, (p.stdout + p.stderr)[-500:]


def _render_is_blank(png: Path) -> bool:
    """Deterministic guard for the broken-harness failure mode (field lesson,
    field report 2026-08-09): a render_cmd with a wrong path produced a blank page
    and the judge reported 'missing headings, missing figures' in perfect
    good faith. Decode via sips to raw BMP and check byte uniformity; any
    conversion failure returns False — this guard must never block a real
    render."""
    try:
        with tempfile.TemporaryDirectory() as td:
            bmp = Path(td) / "r.bmp"
            p = subprocess.run(
                ["sips", "-s", "format", "bmp", str(png), "--out", str(bmp)],
                capture_output=True, timeout=30)
            if p.returncode != 0 or not bmp.is_file():
                return False
            raw = bmp.read_bytes()
            offset = int.from_bytes(raw[10:14], "little")
            data = raw[offset:]
            if len(data) < 1000:
                return False
            sample = data[::max(1, len(data) // 100_000)]
            counts: dict[int, int] = {}
            for b in sample:
                counts[b] = counts.get(b, 0) + 1
            return max(counts.values()) / len(sample) > 0.999
    except Exception:
        return False


_JUDGE_SCHEMA = (
    "Answer with ONLY this JSON and nothing else — no prose before or after, "
    "no markdown fence:\n"
    '{"defects": [<one short string per defect, [] if none>],\n'
    ' "observations": [<what you can see, briefly, top to bottom>]}\n')

_JUDGE_PROMPT = (
    "You are inspecting a screenshot of a UI against its spec.\n" + _JUDGE_SCHEMA
    + "Judge presence, absence, layout and styling. If text is too small or "
    "too styled to read reliably, say so in observations instead of "
    "guessing.\n\nSPEC: ")

# With a reference the task is COMPARISON, not evaluation. The exclusion list
# is load-bearing: Android and web legitimately differ on colour and type, and
# without it every run returns noise.
_JUDGE_COMPARE_PROMPT = (
    "Two screenshots: REFERENCE (the existing implementation) and CANDIDATE "
    "(new). The FIRST image is the REFERENCE; the SECOND is the CANDIDATE.\n"
    "Report only STRUCTURAL differences — missing or extra elements, "
    "different reading order, different grouping, misalignment, clipping, "
    "overlap. Do NOT report differences in colour, typeface, spacing scale, "
    "or exact wording: the two platforms differ there by design. If the "
    "candidate presents the same information in the same order and grouping, "
    "report no defects.\n" + _JUDGE_SCHEMA + "\nCONTEXT: ")


def _parse_judge_json(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("defects"), list):
        return None
    return {"defects": [str(d) for d in data["defects"]],
            "observations": [str(o) for o in data.get("observations", [])
                             if isinstance(data.get("observations"), list)]}


def _judge_render(png: Path, judge_spec: str, reference: Path | None = None) -> dict:
    """Show the render to the vision model. Returns {"defects": [...],
    "observations": [...]}, or {"error": ...}, or {"inconclusive": True, ...}.

    With `reference` the judge COMPARES rather than evaluates — see
    _JUDGE_COMPARE_PROMPT. Without one it judges against the spec.

    The judge owns presence/absence/layout only — it misreads styled text
    (strikethrough OCR), so exact strings belong in the DOM oracle. A model
    can also return unparseable output (observed 2026-08 on a revision round,
    losing a CORRECT diagnosis), so parse strictly and retry once; a second
    failure is INCONCLUSIVE, which the caller must not fold into "reverted".
    """
    def content(strict_nudge: bool) -> list:
        head = (_JUDGE_COMPARE_PROMPT if reference else _JUDGE_PROMPT) + judge_spec
        if strict_nudge:
            head += ("\n\nYour previous reply was not valid JSON. Reply with "
                     "the JSON object ONLY.")
        parts: list = [{"type": "text", "text": head}]
        for label, p in (("REFERENCE", reference), ("CANDIDATE", png)):
            if p is None:
                continue
            if reference:
                parts.append({"type": "text", "text": f"--- {label} ---"})
            b64 = base64.b64encode(p.read_bytes()).decode()
            parts.append({"type": "image_url",
                          "image_url": {"url": "data:image/png;base64," + b64}})
        return parts

    last = ""
    for attempt in (0, 1):
        body = {"model": VISION_MODEL, "max_tokens": 3000, "temperature": 0,
                "messages": [{"role": "user", "content": content(attempt == 1)}]}
        try:
            with httpx.Client(timeout=JUDGE_TIMEOUT_S) as client:
                r = client.post(f"{BASE_URL}/chat/completions", json=body,
                                headers={"Authorization": f"Bearer {API_KEY}"})
                r.raise_for_status()
                last = r.json()["choices"][0]["message"]["content"].strip()
        except (httpx.HTTPError, KeyError) as e:
            return {"error": f"judge unavailable ({type(e).__name__}: {e})"}
        parsed = _parse_judge_json(last)
        if parsed is not None:
            parsed["compared"] = reference is not None
            return parsed
    return {"inconclusive": True,
            "error": "judge returned unparseable JSON twice — verdict unknown, "
                     "NOT a pass and NOT a revert",
            "raw": last[:400]}


MINIMAL_SYSTEM_PROMPT = (
    "You are a senior engineer implementing to a precise spec. Follow the "
    "output contract exactly. Translate semantics, not surface syntax. Carry "
    "source comments over verbatim and never invent comments or domain claims."
)


def _system_prompt(model: str = "") -> str:
    """Always the minimal prompt. The old 12-rule prompt was tuning for a
    retired model, and it measurably HURT every other model it was tried on
    (adherence oracle, 2026-08-13: two models dropped 26 and 7 points under
    it). Model-specific prompt routing died with that model; if a future
    worker needs its own prompt, measure before adding it back."""
    return MINIMAL_SYSTEM_PROMPT


_VERIFIED_CONTRACT = (
    "Reply with the FULL CONTENTS of every file you write, each in its own "
    "fenced block whose opening tag is the file path exactly as given "
    "(```path/to/file.js). No unified diffs — full files only. A short PLAN "
    "first, as always.\n\n")


def _delegate_verified_impl(
    task_spec: str,
    workdir: str,
    target_files: str,
    verify_cmd: str,
    context_files: str = "",
    file_context: str = "",
    acceptance_criteria: str = "",
    protect: str = "",
    render_cmd: str = "",
    judge_spec: str = "",
    reference_png: str = "",
    max_visual_revisions: int = 1,
    worker_model: str = "",
    samples: int = 3,
    max_revisions: int = 2,
    max_tokens: int = 16384,
    round_timeout: float = 120.0,
    reasoning: str = "low",
    escalate_revisions: bool = True,
    lint: bool = True,
    ctx=None,
) -> str:
    """Delegate WITH a verification loop: sample several independent drafts,
    keep the best by test score, then revise it under a ratchet. Runs entirely
    in a throwaway copy of the project — your real tree is never written to.

    THE WORKER CANNOT SEE THE SANDBOX. It only ever receives what you put in
    `context_files` / `file_context`. The workdir copy exists so the TESTS can
    run, not so the model can read the repo — describing existing types in
    prose instead of supplying them makes it invent APIs (field lesson
    2026-08: 0/1 on every sample and both revisions; green on sample 3 once
    four declarations were supplied). Name every file it needs.

    Use when the task has a runnable oracle (tests/compiler). Without one, use
    delegate_task. The loop converges to the ORACLE, not to correctness: paths
    your suite does not cover are free to be wrong, and picking the
    best-scoring draft actively selects for drafts that dodge missing tests.
    Review the returned files, especially untested paths.

    Args:
        task_spec: as delegate_task. The output contract is set for you.
        workdir: project root, copied to a sandbox (node_modules symlinked).
        context_files: COMMA-SEPARATED STRING of repo-relative paths, e.g.
            "src/a.kt,src/b.kt" — NOT a JSON array (a JSON-shaped value is
            rejected with the fix in the message). READ FROM DISK and
            given to the worker as context. Prefer this to pasting into
            file_context — the contents never pass through your own context.
            Existing target_files are included automatically.
        target_files: comma-separated repo-relative paths the worker may write.
        verify_cmd: shell command run in the sandbox, e.g.
            "node --test --test-concurrency=1 test/adherence.test.js". INCLUDE
            LINT/STATIC ANALYSIS, not just tests — the loop converges to
            whatever this command measures, so a test-only oracle leaves
            linter-visible defects free to be wrong, and best-of-N actively
            selects for drafts that dodge what you do not check. Verify the
            linter aborts rather than warns (an inherited abortOnError=false
            silences it at zero benefit). The report flags a test-only cmd.
        protect: comma-separated paths (usually the test files) that are
            hashed; any round that modifies one is rejected outright.
        render_cmd: for UI targets — shell command run in the sandbox after
            the ratchet converges; must write a PNG to the {png} placeholder
            ({root} = sandbox root). E.g. a headless-Chrome --screenshot
            one-liner over a demo page you supply as harness. The PNG path is
            reported either way: the aesthetic layer stays with human eyes.
        reference_png: for a screen that already exists on another platform —
            path (relative to workdir) to its render.
            *** THE CODER NEVER SEES THIS IMAGE. It goes to the JUDGE ONLY. ***
            So it CANNOT substitute for structure in task_spec: the spec must
            still NAME the columns, order and grouping. Measured 2026-08-13 —
            a thin spec plus a reference scored 0/3 against a 1/3 control, and
            the worker rebuilt columns that appeared nowhere in the spec,
            inferring them from DTO field names. A coder with no structure
            stated infers structure from the data shape, which is the only
            thing it can see.
            What the reference DOES: copied into the sandbox beside
            _render.png, it switches the judge from EVALUATION to COMPARISON —
            reporting only structural differences (missing or extra elements,
            reading order, grouping, misalignment, clipping, overlap) while
            explicitly ignoring colour, typeface, spacing scale and exact
            wording, which differ between platforms by design. A missing or
            near-uniform reference FAILS THE CALL — never a silent degrade to
            checklist mode, because a confident verdict on the wrong picture
            is the failure class this guard exists for.
        judge_spec: what the render must show, in prose. Sent with the PNG to
            the vision model (WORKER_VISION_MODEL — defaults to the worker
            itself, which is a VLM).
            Named defects drive up to max_visual_revisions extra rounds,
            ratcheted: a visual revision is kept only if the DOM tests stay
            green AND the defect count strictly drops. The judge owns
            presence/absence/layout ONLY — it caught blank buttons that
            survived an all-green oracle, but misreads struck-through text —
            exact strings belong in the DOM oracle. The default worker is
            itself the judge, so no model swap exists; overriding
            WORKER_VISION_MODEL to a different model reintroduces one
            (minutes each way when both don't fit in RAM).
        worker_model: per-call override of WORKER_MODEL (exact id or
            substring). Leave empty for the default worker — it handles
            screens and general coding alike.
        samples: independent first drafts (default 3). One run is a draw, not
            a measurement — same spec, same model has scored 14/30 and 23/30.
        reasoning: deliberation level — "none" | "minimal" | "low" |
            "medium" | "high" | "xhigh". Sent as reasoning_effort, which LM
            Studio forwards to the chat template.
            ROUTE BY TASK COMPLEXITY, not by cost intuition:
              "low"   — the default, and correct for SIMPLE work: one
                        function to a clear spec, a port, boilerplate, a
                        mechanical refactor, anything the oracle fully pins.
              "xhigh" — for COMPLEX work: multi-file reasoning, a subtle
                        invariant, an algorithm with real edge cases,
                        anything where a wrong first attempt costs a
                        revision round.
            xhigh spends more tokens per CALL and fewer across the TASK on
            hard work, because the model makes fewer mistakes and needs less
            self-review (field report 2026-08-20). It is still not the safe
            default: reasoning and output share max_tokens, so a
            deliberative level on a tight budget can spend the whole thing
            thinking and return an EMPTY completion. The server raises
            max_tokens to DELIBERATIVE_MIN_TOKENS when you ask for
            high/xhigh, and says so when the context window cannot house it.
            "none" is structural off (the template prefills a closed
            <think></think>). Avoid it for artifacts — the deliberation
            moves INTO the code as abandoned attempts left executing.
        escalate_revisions: retry failed rounds at a HIGHER deliberation level
            than the draft that failed (default True). A revision at the level
            that just failed tends to re-derive the same wrong reasoning from
            the same prompt, so anything below "high" is escalated to "xhigh"
            for revision rounds only. Each round is logged with its level and
            whether it improved, so the evidence for whether escalation pays
            accumulates from real work rather than from synthetic benchmarks.
            Set False for a controlled comparison where every round must run
            at the same level.
        lint: run the built-in defect-class linter on every draft (default
            True). It is a GATE, not a score: a hit makes the round red, so
            best-of-N selects for drafts that pass tests AND lint. Catches
            what a green oracle let through on 2026-08-18 — while(true),
            magic loop bounds, ms/86400000 day counts, and reasoning left in
            comments. Findings are appended to the round's verifier output
            so a revision can be pointed at them.
        max_revisions: ratcheted revise rounds on the best draft. A revision
            is kept only if it strictly improves; otherwise it is reverted.
        round_timeout: seconds per verify run. A hang is an output class.

    Returns:
        A transcript: per-sample scores, revision accept/revert decisions,
        which tests failed in EVERY draft (spec-shaped) vs only SOME
        (variance), the sandbox path, and the final file contents.
    """
    targets = _csv_paths(target_files, "target_files")
    protected = _csv_paths(protect, "protect")
    root = Path(workdir).expanduser()
    if not root.is_dir():
        return f"WORKDIR NOT FOUND: {root}"
    if not targets or not verify_cmd.strip():
        return "target_files and verify_cmd are both required."

    # The worker sees only what we hand it — read named files off disk so the
    # contents never pass through the orchestrator's context.
    parts = [file_context] if file_context.strip() else []
    wanted = _csv_paths(context_files, "context_files")
    for rel in wanted + [t for t in targets if t not in wanted]:
        p = root / rel
        if p.is_file():
            parts.append(f"```{rel}\n{p.read_text()}```")
        elif rel in wanted:
            return f"CONTEXT FILE NOT FOUND: {rel!r} (relative to {root})"
    effective_context = "\n\n".join(parts)
    est = (len(task_spec) + len(effective_context) + len(acceptance_criteria)) // 3
    if est > MAX_PROMPT_TOKENS:
        return (f"CONTEXT TOO LARGE: ~{est} tokens (cap {MAX_PROMPT_TOKENS}). "
                "Trim context_files to the declarations the task actually needs.")

    # Validate the reference BEFORE any sampling: a missing or blank reference
    # must fail loudly rather than silently degrade to checklist mode. A
    # confident verdict on the wrong picture is the failure class this guards.
    ref_src: Path | None = None
    if reference_png.strip():
        ref_src = (root / reference_png.strip()).resolve()
        if not ref_src.is_file():
            return (f"REFERENCE NOT FOUND: {reference_png} (relative to {root}). "
                    "Refusing to run — a comparison judge without its reference "
                    "would silently become a spec checklist.")
        if _render_is_blank(ref_src):
            return (f"REFERENCE LOOKS BLANK: {ref_src}. Refusing to run — "
                    "judging against a near-uniform image produces confident "
                    "nonsense. Re-capture it.")

    sandbox = _make_sandbox(root)
    reference = None
    if ref_src is not None:
        reference = sandbox / "_reference.png"
        shutil.copy(ref_src, reference)
    guard = _hash_files(sandbox, protected)
    log: list[str] = []
    best: dict | None = None
    all_failing: list[set] = []

    def attempt(label: str, prompt: str, level: str = "") -> dict | None:
        """One worker call → write files → verify. None if unusable.

        `level` overrides the run's reasoning level for this call only, so a
        revision round can deliberate harder than the draft that failed.
        """
        lvl = level or reasoning
        try:
            raw = _call_worker(
                [{"role": "system", "content": _system_prompt(worker_model)},
                 {"role": "user", "content": prompt}], max_tokens=max_tokens,
                model=worker_model, reasoning=lvl)
        except (httpx.HTTPError, KeyError, json.JSONDecodeError) as e:
            log.append(f"{label}: worker unavailable ({type(e).__name__})")
            return None
        if raw.startswith(("REASONING RUNAWAY", "WORKER TIMEOUT", "CONTEXT", "TASK TOO")):
            log.append(f"{label}: {raw.splitlines()[0][:90]}")
            return None
        files = _extract_named_files(raw, targets)
        if not files:
            log.append(f"{label}: no file blocks matched {targets} — skipped")
            return None
        saved = {t: (sandbox / t).read_text() if (sandbox / t).is_file() else None
                 for t in targets}
        for rel, content in files.items():
            dest = (sandbox / rel).resolve()
            if not str(dest).startswith(str(sandbox.resolve())):
                log.append(f"{label}: refused path escape {rel}")
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content if content.endswith("\n") else content + "\n")
        if _hash_files(sandbox, protected) != guard:
            for rel, old in saved.items():                    # roll back
                if old is not None:
                    (sandbox / rel).write_text(old)
            log.append(f"{label}: REJECTED — modified a protected file")
            return None
        res = _run_verify(verify_cmd, sandbox, round_timeout)
        # Built-in lint is a GATE, not a score. Folding findings into the
        # pass count would corrupt the ratchet (a 30/30 draft with three lint
        # hits could tie a clean one). Instead a lint failure makes the round
        # red, so best-of-N selects for drafts that pass BOTH.
        if lint and res["ok"]:
            hits = _lint_worker_output(files)
            if hits:
                res["ok"] = False
                res["fails"] = res["fails"] + 1
                res["failing"] = sorted(set(res["failing"]) | {"lint"})
                res["lint"] = hits
                res["output"] = (res["output"] + "\n\nLINT (built-in, blocking):\n"
                                 + "\n".join(f"  {h}" for h in hits))
        res.update(files=files, raw=raw, label=label, saved=saved)
        return res

    def restore(res: dict) -> None:
        for rel, content in res["files"].items():
            (sandbox / rel).write_text(
                content if content.endswith("\n") else content + "\n")

    base_prompt = (
        _VERIFIED_CONTRACT
        + f"## TASK\n{task_spec}\n\n"
        + f"## ACCEPTANCE CRITERIA\n{acceptance_criteria or '(none given)'}\n\n"
        + f"## FILE CONTEXT\n{effective_context or '(none — new code only)'}"
        + "\n\nFILES YOU MAY WRITE: " + ", ".join(targets))

    start = time.time()
    samples_seen: list = []
    # BASELINE: score the untouched sandbox before any draft. If it is already
    # green, every sample "passes" and best-of-N is selecting between identical
    # nothings — the ratchet is inert and the report would read as a result.
    # Same class as the 2026-08-19 agentic finding (null change satisfied the
    # oracle); the verified loop is exposed to it identically.
    _base = _run_verify(verify_cmd, sandbox, round_timeout)
    oracle_already_green = bool(_base["ok"])
    for i in range(max(1, samples)):                          # ---- Phase A
        _beat(ctx, f"sample {i + 1}/{max(1, samples)}", i, max(1, samples) + max_revisions)
        r = attempt(f"sample {i + 1}", base_prompt)
        samples_seen.append(r)
        if not r:
            continue
        all_failing.append(set(r["failing"]))
        flag = " TIMEOUT" if r["timed_out"] else ""
        log.append(f"sample {i + 1}: {r['passes']}/{r['passes'] + r['fails']}{flag}")
        if best is None or (r["passes"], -r["fails"]) > (best["passes"], -best["fails"]):
            best = r
    if best is None:
        return (f"NO USABLE DRAFT after {samples} samples.\nsandbox: {sandbox}\n"
                + "\n".join(log))
    if best.get("build_died") and all_failing and all(
            r.get("build_died") for r in samples_seen if r):
        return (f"HARNESS FAULT — the build died before any test ran, in EVERY "
                f"sample. This is the sandbox, not the drafts: no draft was ever "
                f"scored, so nothing here is a result.\n"
                f"Likely causes: a copied build cache with absolute paths baked in "
                f"(SwiftPM .build, Xcode DerivedData, Rust target — now excluded, "
                f"but check for others), a dependency the sandbox cannot see, or "
                f"an env var the tree relies on.\n"
                f"Reproduce: cd {sandbox} && {verify_cmd}\n"
                f"First error:\n" + "\n".join(
                    l for l in best["output"].splitlines()
                    if _BUILD_DIED_RE.search(l))[:600]
                + "\n\nsandbox kept for inspection: " + str(sandbox))
    if oracle_already_green:
        log.insert(0, "WARNING: verify_cmd was ALREADY GREEN on the untouched tree — "
                      "every draft can only tie it. Best-of-N and the ratchet have "
                      "nothing to select on, and 'ALL GREEN' here means 'did not "
                      "break anything', not 'did the task'. Give the loop an oracle "
                      "that FAILS until the goal is met.")
    if not best.get("parsed", True):
        # Field report 2026-08-18 (Swift/XCTest): the scorer had no rule for
        # the runner, every sample scored the binary 0/1 fallback, three
        # samples tied, both revisions "REVERTED (no improvement)", and the
        # loop shipped sample 1 by luck with its ratchet switched off. Say so
        # up front — a caller reading "0/1" as a score is the failure mode.
        log.insert(0, "SCORER DID NOT PARSE THE RUNNER — scores below are the "
                      "binary exit-code fallback (1/0 or 0/1), NOT test counts. "
                      "Best-of-N and the ratchet are INERT at this resolution: "
                      "every green draft ties, every red draft ties, and no "
                      "revision can register as an improvement. Add a pattern "
                      "for this runner's summary line to _PASS_PATTERNS (or use "
                      "a runner it knows: node --test, vitest/jest, mocha, "
                      "pytest, swift test).")
    restore(best)

    rev = 0                                                    # ---- Phase B
    while rev < max_revisions and not best["ok"]:
        rev += 1
        _beat(ctx, f"revision {rev}/{max_revisions}", max(1, samples) + rev, max(1, samples) + max_revisions)
        cur = "\n".join(f"```{rel}\n{(sandbox / rel).read_text()}\n```" for rel in targets)
        rev_level = _escalate(reasoning) if escalate_revisions else reasoning
        before = best["passes"]
        r = attempt(f"revision {rev}",
                    _VERIFIED_CONTRACT
                    + "## REVISION TASK\nThe code below fails the tests shown. "
                      "Fix ONLY what the failures require. Do not restructure, "
                      "and do not change behaviour the tests already accept.\n\n"
                    + f"## ORIGINAL TASK\n{task_spec}\n\n"
                    + f"## VERIFIER OUTPUT (verbatim)\n{best['output']}\n\n"
                    + f"## CURRENT FILES\n{cur}\n\nFILES YOU MAY WRITE: "
                    + ", ".join(targets),
                    level=rev_level)
        if not r:
            # Record the round even when it produced nothing usable, or the
            # accumulated evidence silently over-states how often escalation
            # helps.
            _log({"event": "revision", "level": rev_level,
                  "draft_level": reasoning, "rev": rev, "usable": False})
            restore(best)
            continue
        better = (r["passes"], -r["fails"]) > (best["passes"], -best["fails"])
        _log({"event": "revision", "level": rev_level, "draft_level": reasoning,
              "rev": rev, "usable": True, "improved": better,
              "passes_before": before, "passes_after": r["passes"],
              "green": r["ok"]})
        log.append(f"revision {rev} ({rev_level}): "
                   f"{r['passes']}/{r['passes'] + r['fails']} "
                   + ("accepted" if better else "REVERTED (no improvement)"))
        if better:
            best = r
        else:
            restore(best)

    visual: list[str] = []                                     # ---- Phase C
    if judge_spec.strip() and not render_cmd.strip():
        visual = ["judge_spec given without render_cmd — nothing was judged."]
    elif render_cmd.strip() and "{png}" not in render_cmd:
        visual = ["RENDER SKIPPED: render_cmd must write to the {png} placeholder."]
    elif render_cmd.strip():
        png, rout = _run_render(render_cmd, sandbox, round_timeout)
        if png is None:
            visual = ["RENDER FAILED — fix the harness, not the worker:", f"  {rout}"]
        elif _render_is_blank(png):
            visual = [f"render: {png}",
                      "RENDER LOOKS BLANK — harness suspect (wrong path? wrong "
                      "screen? splash?). Judging SKIPPED: a confident judge on "
                      "a broken harness produces authoritative nonsense. Fix "
                      "the harness, and make it verify itself (log what it "
                      "drew; refuse a mismatched picture)."]
        else:
            visual = [f"render: {png}   (open it — the aesthetic layer is yours)"]
            if judge_spec.strip():
                if reference is not None:
                    visual.append(f"mode: COMPARISON against {reference_png} "
                                  "(structural differences only; colour, type, "
                                  "spacing and wording excluded by design)")
                verdict = _judge_render(png, judge_spec, reference)
                if verdict.get("inconclusive"):
                    visual.append(f"judge ({VISION_MODEL}): INCONCLUSIVE — "
                                  f"{verdict['error']}. No visual revision "
                                  "attempted; re-run or judge by eye.")
                elif "error" in verdict:
                    visual.append(f"judge ({VISION_MODEL}): {verdict['error']}")
                else:
                    defects = verdict["defects"]
                    visual.append(f"judge ({VISION_MODEL}) defects: "
                                  + (", ".join(defects) or "none"))
                    vrev = 0
                    while defects and best["ok"] and vrev < max_visual_revisions:
                        vrev += 1
                        cur = "\n".join(f"```{rel}\n{(sandbox / rel).read_text()}\n```"
                                        for rel in targets)
                        r = attempt(f"visual revision {vrev}",
                                    _VERIFIED_CONTRACT
                                    + "## VISUAL REVISION TASK\nThe code below passes "
                                      "all DOM tests, but a screenshot review of the "
                                      "rendered UI found the defects listed. Fix ONLY "
                                      "these defects. Do not change anything the tests "
                                      "assert.\n\n"
                                    + "## VISUAL DEFECTS\n"
                                    + "\n".join(f"- {d}" for d in defects) + "\n\n"
                                    + f"## ORIGINAL TASK\n{task_spec}\n\n"
                                    + f"## CURRENT FILES\n{cur}\n\nFILES YOU MAY WRITE: "
                                    + ", ".join(targets))
                        if not r or not r["ok"]:
                            restore(best)
                            _run_render(render_cmd, sandbox, round_timeout)
                            visual.append(f"visual revision {vrev}: REVERTED — "
                                          + ("no usable draft" if not r
                                             else "DOM tests regressed"))
                            break
                        png2, rout2 = _run_render(render_cmd, sandbox, round_timeout)
                        if png2 and _render_is_blank(png2):
                            v2 = {"error": "re-render looks blank — harness suspect"}
                        else:
                            v2 = (_judge_render(png2, judge_spec, reference)
                              if png2 else {"error": rout2})
                        if (not v2.get("inconclusive") and "error" not in v2
                                and len(v2["defects"]) < len(defects)):
                            best, defects = r, v2["defects"]
                            visual.append(f"visual revision {vrev}: accepted — defects "
                                          f"now: " + (", ".join(defects) or "none"))
                        else:
                            restore(best)
                            _run_render(render_cmd, sandbox, round_timeout)
                            why = ("judge INCONCLUSIVE — verdict unknown, so the "
                                   "ratchet could not confirm an improvement"
                                   if v2.get("inconclusive")
                                   else v2.get("error", "defect count did not drop"))
                            visual.append(f"visual revision {vrev}: REVERTED — {why}")
                            break
                    visual.append("judge reads presence/layout, not exact copy — "
                                  "exact strings belong in the DOM oracle.")

    always = set.intersection(*all_failing) if all_failing else set()
    sometimes = set.union(*all_failing) - always if all_failing else set()
    total = best["passes"] + best["fails"]
    head = (f"{'ALL GREEN' if best['ok'] else 'BEST EFFORT'}: {best['passes']}/{total}"
            f" from {best['label']}, {len(all_failing)} samples + {rev} revisions,"
            f" {time.time() - start:.0f}s")
    body = [head, "", "ROUNDS", *[f"  {line}" for line in log], ""]
    if not effective_context.strip():
        body += ["NOTE: the worker was given NO file context. It cannot read the "
                 "sandbox — if it invented APIs, name the declarations it needs "
                 "in context_files and re-run.", ""]
    if not any(h in verify_cmd.lower() for h in _LINT_HINTS):
        body += ["NOTE: verify_cmd looks test-only. The loop converges to the "
                 "oracle, so anything only a linter would catch (API-level "
                 "misuse, dead state, platform gates) is free to be wrong. Add "
                 "lint/static analysis to verify_cmd — and check it actually "
                 "aborts rather than warning.", ""]
    body += [
            f"protected files: {'unchanged' if _hash_files(sandbox, protected) == guard else 'CHANGED — INVESTIGATE'}",
            f"sandbox (inspect/diff here): {sandbox}", ""]
    if always:
        body += ["FAILING IN EVERY SAMPLE — suspect the SPEC, not the code:",
                 *[f"  - {n}" for n in sorted(always)], ""]
    if sometimes:
        body += ["FAILING IN SOME SAMPLES — variance:",
                 *[f"  - {n}" for n in sorted(sometimes)], ""]
    if visual:
        body += ["VISUAL", *[f"  {line}" for line in visual], ""]
    body += ["Green means it satisfies the oracle, not that it is correct — "
             "review untested paths yourself.", "", "--- FINAL FILES ---"]
    for rel in targets:
        p = sandbox / rel
        if p.is_file():
            body.append(f"```{rel}\n{p.read_text()}```")
    out = "\n".join(body)
    if file_context:
        out += _computed_diff(file_context, out)
    _log({"tool": "delegate_verified", "ok": best["ok"], "passes": best["passes"],
          "fails": best["fails"], "samples": max(1, samples), "revisions": rev,
          "secs": round(time.time() - start, 1)})
    return out


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _doc_invariants(root, rels: list[str], limit: int = 1200) -> str:
    """The rules a file states about ITSELF, pulled from its doc comments.

    The measured failure (2026-08-13): the model read local-date.ts — whose
    header says "a date crossing the Prisma boundary is a JS Date at UTC
    midnight" — then wrote a London-midnight-converted-to-UTC variant that
    looks like a fix and drifts by an hour. The information was present and
    unused, so it is re-served at the moment the score stops moving.
    """
    out = []
    for rel in rels:
        f = root / rel
        if not f.is_file():
            continue
        for m in re.finditer(r"/\*\*(.*?)\*/", f.read_text(), re.S):
            body = re.sub(r"^\s*\*\s?", "", m.group(1), flags=re.M).strip()
            for line in body.splitlines():
                line = line.strip()
                if len(line) > 30 and not line.startswith("@"):
                    out.append(f"  - {line}")
    text = "\n".join(dict.fromkeys(out))
    return text[:limit]


def _clean_for_model(text: str) -> str:
    """Strip ANSI escapes and control bytes before returning tool output.

    Raw terminal output corrupts the chat template: measured 2026-08-13, once
    write_file started returning 2.5k of vitest output the model began
    emitting bare template markers ("<|channel>thought<tool_call|>") as
    CONTENT instead of a parsed tool call, and the loop read that as "done".
    """
    return _ANSI_RE.sub("", text)


# The tool schemas ARE the instructions: LM Studio renders this list into the
# system turn, so a description here is prompt text the model steers by. Two
# rules learned 2026-08-18. (a) Every argument must be something the model can
# ALWAYS supply from what it has seen. The old `callers` took a `query` string
# but the CLI wanted a graph node id from a prior search — the model passed a
# name every time, got "node not found", and it read as "tokensave is broken".
# So callers/callees take a SYMBOL NAME here and the wrapper resolves the id.
# (b) Each tokensave subcommand wants a DIFFERENT named flag (--query, --task,
# --symbol, --node-id, --file); the old wrapper passed one bare positional and
# only search/context survived. Verified per kind against the real index.
_AGENT_TOOLS = [
    {"type": "function", "function": {
        "name": "search_symbols",
        "description": ("Find symbols (functions, classes, methods, constants) in the "
                        "INDEXED repo by name or keyword. Returns name, kind, file, line "
                        "and signature. Use this FIRST to locate things; then read_symbol "
                        "or read_file for detail."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "symbol name or keyword"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "task_context",
        "description": ("Describe what you are trying to do in plain English and get the "
                        "code sections most relevant to it, across the whole repo. Best "
                        "when you do not yet know which files matter."),
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string", "description": "plain-English description of the task"}},
            "required": ["task"]}}},
    {"type": "function", "function": {
        "name": "read_symbol",
        "description": ("Get the full source of ONE named symbol (function/class/method) "
                        "without reading its whole file. Cheaper than read_file when you "
                        "know the name."),
        "parameters": {"type": "object", "properties": {
            "symbol": {"type": "string", "description": "the symbol's name"}},
            "required": ["symbol"]}}},
    {"type": "function", "function": {
        "name": "callers_of",
        "description": ("List the places that CALL a named symbol. Use to see how "
                        "something is used before changing its signature."),
        "parameters": {"type": "object", "properties": {
            "symbol": {"type": "string"}}, "required": ["symbol"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": ("Read a file's exact current contents, path relative to the "
                        "project root. Prefer read_symbol when you only need one thing."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": ("Create a NEW file, or replace a whole file you have fully "
                        "read. Full contents, not a diff. For EDITS to an existing "
                        "file prefer edit_file — a whole-file write that drops any "
                        "existing declaration is refused."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": ("Surgical edit of an existing file: replace ONE exact "
                        "occurrence of old_str with new_str. old_str must match the "
                        "file byte-for-byte and must be unique — include enough "
                        "surrounding lines to make it so. To ADD code (e.g. new "
                        "methods), set old_str to an anchor that exists (such as the "
                        "last method's closing brace plus the class's closing brace) "
                        "and new_str to the anchor with your addition inserted. This "
                        "is the right tool for adding to or changing a file you did "
                        "not write; it never drops what is already there."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_str": {"type": "string", "description": "exact text to replace; must be unique in the file"},
            "new_str": {"type": "string", "description": "replacement text"}},
            "required": ["path", "old_str", "new_str"]}}},
    {"type": "function", "function": {
        "name": "run_verify",
        "description": ("Run the acceptance suite. Returns pass/fail counts and the "
                        "names of failing tests. This is the ONLY judge of whether you "
                        "are done."),
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]


def _find_index_root(start: Path) -> Path | None:
    """Walk up for a .tokensave index — the way tokensave itself resolves it.
    Running tokensave from an unindexed subdirectory returns NOTHING, silently
    (the SessionStart hook exists for the same reason at the top level)."""
    for d in [start, *start.parents]:
        if (d / ".tokensave" / "tokensave.db").is_file():
            return d
    return None


def _ts(kind: str, flag: str, value: str, cwd: Path, limit: int = 4000) -> str:
    """One tokensave CLI call with the CORRECT named flag for that kind."""
    try:
        p = subprocess.run(["tokensave", "tool", kind, flag, value],
                           cwd=str(cwd), capture_output=True, text=True, timeout=60)
        out = (p.stdout or p.stderr).strip()
        return out[:limit] or "(no results)"
    except FileNotFoundError:
        return "tokensave CLI not installed"
    except Exception as e:
        return f"tokensave error: {e}"


def _ts_resolve_id(symbol: str, cwd: Path) -> str | None:
    """search -> best node id. Kept internal so the model never has to know
    graph ids exist. Prefer an exact-name hit; else the top search hit."""
    raw = _ts("search", "--query", symbol, cwd, limit=20000)
    try:
        hits = json.loads(raw)
    except Exception:
        return None
    if not isinstance(hits, list):
        return None
    exact = [h for h in hits if h.get("name") == symbol]
    for h in exact + hits:
        if h.get("id"):
            return h["id"]
    return None


def _agent_tokensave(name: str, args: dict, root: Path) -> str:
    idx = _find_index_root(root)
    if idx is None:
        return (f"NOT INDEXED: no .tokensave index at or above {root}. Use read_file "
                f"with a path, or ask the orchestrator to run `tokensave init` there.")
    if name == "search_symbols":
        return _ts("search", "--query", str(args.get("query", "")), idx)
    if name == "task_context":
        return _ts("context", "--task", str(args.get("task", "")), idx, limit=8000)
    if name == "read_symbol":
        return _ts("body", "--symbol", str(args.get("symbol", "")), idx, limit=12000)
    if name == "callers_of":
        sym = str(args.get("symbol", ""))
        nid = _ts_resolve_id(sym, idx)
        if not nid:
            return f"no symbol named {sym!r} in the index (try search_symbols with a keyword)"
        out = _ts("callers", "--node-id", nid, idx)
        return out if out not in ("[]", "") else f"no callers of {sym!r} found in the index"
    return f"unknown tokensave tool {name}"




def _call_worker_tools(messages: list, model: str, max_tokens: int,
                       reasoning: str = "low", temperature: float = 0.0) -> dict:
    """Non-streaming tool-calling turn. Returns the assistant message dict."""
    headers = {"Authorization": f"Bearer {API_KEY}"}
    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=TIMEOUT,
                                            write=30.0, pool=10.0)) as client:
        payload = {"model": _resolve_model(client, headers, model),
                   "messages": messages, "tools": _AGENT_TOOLS,
                   "max_tokens": max_tokens, "temperature": temperature}
        # Without this the model runs at its own default — xhigh thinking on
        # EVERY tool turn for qwen3.8, which is the runaway configuration.
        # "none" is structural off; "low" keeps a little deliberation out of
        # the artifact (same finding as delegate_verified, 2026-08-18).
        lvl = _reasoning_level(True, reasoning)
        if lvl:
            payload["reasoning_effort"] = lvl
        r = client.post(f"{BASE_URL}/chat/completions", json=payload, headers=headers)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]


def _delegate_agentic_impl(
    goal: str,
    workdir: str,
    target_files: str,
    verify_cmd: str,
    protect: str = "",
    max_iterations: int = 12,
    samples: int = 3,
    max_tokens: int = 24000,
    reasoning: str = "low",
    write_first: bool = True,
    ctx=None,
    round_timeout: float = 180.0,
    worker_model: str = "",
) -> str:
    """Let the local worker DRIVE — read, edit and re-test itself until the
    oracle is green — instead of you shipping whole files and re-deriving the
    diff by hand.

    *** MEASURED 2026-08-13 — PREFER delegate_verified FOR SINGLE-FILE WORK. ***
    Head to head on a real project file (3 injected defects, 15-test vitest
    oracle): delegate_verified scored 15/15 best-of-3 in 80s; this tool scored
    14/15 on all three samples in 996s. It is ~12x the wall clock and did not
    beat it.
    WHY, and it generalises: delegate_verified REGENERATES the file from the
    spec, while this tool PATCHES a broken one and anchors on it. Given a
    timezone bug it appended `.toUTC()` instead of moving the parse to UTC —
    the same wrong shape in all three samples, unmoved by forced verification,
    by the invariants nudge, or by sampling. Regeneration escapes the anchor;
    incremental repair does not.
    Use this only where the task genuinely needs DISCOVERY across files that
    cannot be shipped in context. For anything that fits in one file, and for
    anything expressible as "here is the spec, write the file",
    delegate_verified is faster and better.

    This is the tier for SCATTERED EDITS in existing files, which delegate_task
    is explicitly bad at (you must ship the file, review the whole return, and
    one-character regressions hide inside faithful restatement). Here the model
    reads what it needs and the oracle judges the result, so none of that
    passes through your context.

    THE ORACLE IS THE ONLY GATE. An agent loop converges on whatever you
    measure, so with a weak verify_cmd it will converge confidently on
    nonsense. Do not use this without one; use it WITH lint/typecheck in
    verify_cmd, not just tests.

    Seven tools — search_symbols / task_context / read_symbol / callers_of (indexed retrieval against the REAL
    repo), read_file, write_file, run_verify. The narrow surface is
    deliberate: the 2026-08 attempt at a general local agent failed on
    hallucinated tool names with a 20-tool surface and a weaker model.
    Everything runs in a throwaway sandbox; `protect` files are hashed and any
    write to them is refused.

    Ratcheted: the best-scoring state is kept and restored at the end, so a
    late bad edit cannot lose earlier progress.

    Args:
        goal: what to achieve, in prose. Name the structure explicitly — a
            model with nothing stated infers it from whatever it can see.
        verify_cmd: the oracle. Include lint/typecheck, not just tests.
        max_iterations: hard bound on the loop (default 12).

    Returns:
        A transcript of what it did, the score history, and the final files.
    """
    targets = _csv_paths(target_files, "target_files")
    protected = _csv_paths(protect, "protect")
    root = Path(workdir).expanduser()
    if not root.is_dir():
        return f"WORKDIR NOT FOUND: {root}"
    if not targets or not verify_cmd.strip():
        return "target_files and verify_cmd are both required."

    overall = {"score": (-1, 0), "files": {}, "sandbox": None,
               "protected_changed": False}
    rounds: list[str] = []

    def one_run(sample: int) -> bool:
      sandbox = _make_sandbox(root)
      guard = _hash_files(sandbox, protected)
      log: list[str] = []
      best = {"score": (-1, 0), "files": {}, "iter": 0}
      stalled = {"n": 0}
      # BASELINE BEFORE ANY WORK. Field report 2026-08-19: told to add four
      # methods, the model read, searched, ran verify on the UNTOUCHED tree —
      # green, because "the app must build" cannot fail on an unmodified tree
      # — and stopped, reporting ALL GREEN 1/1 with zero writes. The null
      # change satisfied the oracle. So: score the untouched sandbox first.
      # If it is already green, the oracle cannot distinguish work from no
      # work and the run cannot succeed BY CONSTRUCTION — say so now, not
      # after 40 minutes. If it is not green, its score is the floor a
      # result must beat.
      base = _run_verify(verify_cmd, sandbox, round_timeout)
      baseline = (base["passes"], -base["fails"])
      writes = {"n": 0}
      stop_nudged = {"n": 0}
      # Field report 2026-08-18: the model wrote the source file (232/232), then
      # the TEST file (0/1 — it did not compile). The ratchet correctly kept the
      # 232 round as best, and the loop reported ALL GREEN and delivered
      # best.files — a state that PREDATED a target file the model had since
      # written. Green was true of a round that no longer existed. Track the
      # last write so the report can say when delivery is not the final state.
      last_write = {"iter": 0, "path": ""}
      it_ref = {"it": 0}

      def snapshot() -> dict:
          return {t: (sandbox / t).read_text() for t in targets if (sandbox / t).is_file()}

      def tool_call(name: str, args: dict) -> str:
          if name in ("search_symbols", "task_context", "read_symbol", "callers_of"):
              return _agent_tokensave(name, args, root)
          def norm(rel: str) -> str:
              """tokensave reports paths relative to the INDEXED REPO ROOT; the
              sandbox is a copy of `workdir`, which may be a subdirectory of it.
              Strip workdir's repo-relative prefix if present so both forms
              land on the same file. First live run: the model read the path
              tokensave gave it -> not found twice. Second run: it WROTE to it
              -> a stray file at h2h-probe/h2h-probe/src/summary.js, the real
              target untouched, 1/8, four wasted iterations. Both fixed here."""
              idx = _find_index_root(root)
              if idx and root != idx:
                  try:
                      prefix = root.resolve().relative_to(idx.resolve()).parts
                      parts = pathlib.PurePosixPath(rel).parts
                      if parts[:len(prefix)] == prefix and len(parts) > len(prefix):
                          return str(pathlib.PurePosixPath(*parts[len(prefix):]))
                  except ValueError:
                      pass
              return rel

          if name == "read_file":
              rel = norm(str(args.get("path", "")))
              f = (sandbox / rel).resolve()
              if not str(f).startswith(str(sandbox.resolve())):
                  return "refused: path escapes the project"
              return f.read_text()[:20000] if f.is_file() else f"not found: {rel}"
          if name == "write_file":
              rel = norm(str(args.get("path", "")))
              if rel not in targets:
                  return (f"REFUSED: {rel} is not in the files you may edit "
                          f"({', '.join(targets)}). Write to one of those exact paths.")
              if rel in protected:
                  return f"REFUSED: {rel} is protected and must not be modified."
              f = (sandbox / rel).resolve()
              if not str(f).startswith(str(sandbox.resolve())):
                  return "refused: path escapes the project"
              new_content = str(args.get("content", ""))
              # SYMBOL-DROP GUARD. Field report 2026-08-19: told to ADD four
              # methods to a 22-method Swift service, the model wrote a file
              # containing only the four — header, @MainActor, init, import
              # and 21 endpoints gone — despite an explicit instruction that
              # every existing method must survive. The toolset has
              # write_file and no patch tool, so a whole-file write from a
              # model that has not read the file IS a delete. Refuse any
              # write to a PRE-EXISTING target that drops names it declared,
              # and hand back the list so the next attempt keeps them.
              if f.is_file():
                  dropped = _dropped_symbols(f.read_text(), new_content)
                  if dropped:
                      shown = ", ".join(dropped[:12]) + (" …" if len(dropped) > 12 else "")
                      return (f"REFUSED: that write would DELETE {len(dropped)} "
                              f"symbol(s) that {rel} currently declares: {shown}. "
                              f"This is an EDIT of an existing file — read it first "
                              f"with read_file, then write the WHOLE file with every "
                              f"existing declaration kept and your additions in place. "
                              f"Nothing was written.")
              f.parent.mkdir(parents=True, exist_ok=True)
              f.write_text(new_content)
              writes["n"] += 1
              if _hash_files(sandbox, protected) != guard:
                  return "REFUSED: that write touched a protected file; reverted."
              # FORCED VERIFICATION. Measured 2026-08-13: left to its own
              # judgement the model made 8 consecutive writes with one verify
              # between them, thrashing until the iteration budget ran out. An
              # edit whose consequence is unmeasured is an edit made blind, so
              # every write pays for a test run and reports the ratchet.
              v = _run_verify(verify_cmd, sandbox, round_timeout)
              score = (v["passes"], -v["fails"])
              prev = best["score"]
              last_write.update(iter=it_ref["it"], path=rel)
              if score > prev:
                  best.update(score=score, files=snapshot(), iter=it_ref["it"])
                  verdict = "BETTER than any previous attempt — keep this direction."
              elif prev[0] >= 0 and score < prev:
                  verdict = (f"WORSE than your best ({prev[0]}/{prev[0] - prev[1]}). "
                             "Reconsider — do not keep patching on top of this.")
              else:
                  verdict = ("NO CHANGE in score. A different edit that looks "
                             "plausible is not progress; find the actual cause.")
              stalled["n"] = 0 if score > prev else stalled["n"] + 1
              if score <= prev and prev[0] >= 0:
                  inv = _doc_invariants(root, targets)
                  if inv:
                      verdict += ("\nThe file states these rules about itself — "
                                  "check your change against each:\n" + inv)
              log.append(f"  write+verify: {v['passes']}/{v['passes'] + v['fails']}")
              fails = ", ".join(sorted(v["failing"])[:6]) or "none"
              return (f"wrote {rel}. VERIFY: passes={v['passes']} fails={v['fails']} "
                      f"— {verdict}\nfailing: {fails}\n"
                      + ("ALL GREEN — you are done."
                         if v["ok"] else f"detail:\n{v['output'][-2500:]}"))
          if name == "edit_file":
              # Field report 2026-08-19: with write_file as the ONLY write primitive
              # and the symbol-drop guard in place, "add four methods to a 300-line
              # file" became a DEADLOCK — every whole-file write dropped symbols
              # and was refused, zero writes, never green, 52 tool calls. The
              # guards were individually right; the toolset lacked the one
              # primitive that makes an additive edit expressible. This is it:
              # exact-match replace, unique or refused, sandbox-native so it can
              # never touch the real tree (tokensave's own edit tools write to
              # the indexed repo, which is exactly what the sandbox prevents).
              rel = norm(str(args.get("path", "")))
              if rel not in targets:
                  return (f"REFUSED: {rel} is not in the files you may edit "
                          f"({', '.join(targets)}).")
              if rel in protected:
                  return f"REFUSED: {rel} is protected and must not be modified."
              f = (sandbox / rel).resolve()
              if not str(f).startswith(str(sandbox.resolve())):
                  return "refused: path escapes the project"
              if not f.is_file():
                  return f"not found: {rel} — use write_file to create a new file."
              old = str(args.get("old_str", "")); new = str(args.get("new_str", ""))
              if not old:
                  return "REFUSED: old_str is empty. Give the exact text to replace."
              cur = f.read_text()
              n = cur.count(old)
              if n == 0:
                  # Show the model what IS there near its best guess so the next
                  # attempt can match — a bare "not found" teaches nothing.
                  first_line = old.strip().splitlines()[0] if old.strip() else ""
                  hint = ""
                  if first_line:
                      idx = cur.find(first_line.strip()[:40])
                      if idx >= 0:
                          lo = cur.rfind("\n", 0, max(0, idx - 200)) + 1
                          hi = cur.find("\n", idx + 300)
                          hint = "\nNearby text in the file:\n" + cur[lo:(hi if hi > 0 else len(cur))][:800]
                  return (f"REFUSED: old_str not found in {rel} (0 matches). It must match "
                          f"byte-for-byte — whitespace and indentation included. read_file "
                          f"and copy the exact text." + hint)
              if n > 1:
                  return (f"REFUSED: old_str matches {n} places in {rel}; it must be unique. "
                          f"Include more surrounding lines so it matches exactly once.")
              # For a SURGICAL edit, compare DECLARATIONS, not mentions. The
              # whole-file guard uses "name still appears anywhere" so a rename
              # or a move into a nested scope does not false-positive; here the
              # edit is small and local, so a declaration vanishing while its
              # name lingers in an export list or a call site is exactly the
              # broken state to refuse (measured: deleting `function b(){...}`
              # was allowed because `b` survived in module.exports).
              after = cur.replace(old, new, 1)
              gone = sorted(_declared_names(cur) - _declared_names(after))
              if gone:
                  return (f"REFUSED: that edit would DELETE {len(gone)} declaration(s): "
                          f"{', '.join(gone[:8])}. Edits may add or change, not remove "
                          f"declarations the file currently has.")
              f.write_text(cur.replace(old, new, 1))
              writes["n"] += 1
              if _hash_files(sandbox, protected) != guard:
                  return "REFUSED: that edit touched a protected file; reverted."
              v = _run_verify(verify_cmd, sandbox, round_timeout)
              score = (v["passes"], -v["fails"])
              prev = best["score"]
              last_write.update(iter=it_ref["it"], path=rel)
              if score > prev:
                  best.update(score=score, files=snapshot(), iter=it_ref["it"])
                  verdict = "BETTER than any previous attempt — keep this direction."
              elif prev[0] >= 0 and score < prev:
                  verdict = (f"WORSE than your best ({prev[0]}/{prev[0] - prev[1]}). "
                             "Reconsider — do not keep patching on top of this.")
              else:
                  verdict = "NO CHANGE in score."
              stalled["n"] = 0 if score > prev else stalled["n"] + 1
              log.append(f"  edit+verify: {v['passes']}/{v['passes'] + v['fails']}")
              fails = ", ".join(sorted(v["failing"])[:6]) or "none"
              return (f"edited {rel} (1 replacement). passes={v['passes']} fails={v['fails']} — {verdict}\n"
                      f"failing: {fails}\n" + ("ALL GREEN — you are done." if v["ok"] else v["output"][-1500:]))
          if name == "run_verify":
              v = _run_verify(verify_cmd, sandbox, round_timeout)
              score = (v["passes"], -v["fails"])
              if score > best["score"]:
                  best.update(score=score, files=snapshot())
              log.append(f"  verify: {v['passes']}/{v['passes'] + v['fails']}"
                         + (" TIMEOUT" if v["timed_out"] else ""))
              fails = ", ".join(sorted(v["failing"])[:6]) or "none"
              return (f"passes={v['passes']} fails={v['fails']}\nfailing: {fails}\n"
                      + ("ALL GREEN — you are done." if v["ok"] else v["output"][-1500:]))
          return f"unknown tool {name}"

      system = ("You are a software engineer working in a sandboxed copy of a "
                "project. Use the tools to inspect and edit it.\n"
                "EVERY write_file automatically runs the test suite and returns "
                "the score, so you always know whether an edit helped. If it "
                "says WORSE or NO CHANGE, stop patching and re-read the code — "
                "a plausible-looking change that does not move the score is not "
                "progress. Read the failing assertion detail: it shows expected "
                "vs received, which usually names the real cause.\n"
                "Prefer search_symbols / read_symbol over reading whole files. Never modify "
                "test files. Stop as soon as the suite is fully green.")
      # WRITE FIRST. Field report 2026-08-18 on a real repo: three runs under
      # the old "inspect first, then change" instruction read for EVERY
      # iteration and never wrote — 24, 36 and 36 tool calls, zero writes,
      # zero deliverable. One change, "your first action MUST be write_file",
      # went green in 4 tool calls. A rough draft plus a compiler error is a
      # better starting point than perfect knowledge and no file: the forced
      # verify after each write gives the model real feedback to steer by,
      # where reading gives it only more to read. Discovery still happens —
      # after the first write, and pointed at concrete failures.
      # WRITE-FIRST IS ONLY FOR FILES THAT DO NOT EXIST YET. On a file that
      # already has content, "write from what the goal tells you, before
      # reading" is an instruction to overwrite what you have never seen —
      # field report 2026-08-19: 21 endpoints deleted. Split by target.
      new_targets = [t for t in targets
                     if not (root / t).is_file() or not (root / t).read_text().strip()]
      edit_targets = [t for t in targets if t not in new_targets]
      parts = []
      if write_first and new_targets:
          parts.append(f"NEW files ({', '.join(new_targets)}): your FIRST action must "
                       f"be write_file — write a complete first draft from what the goal "
                       f"tells you, BEFORE reading anything else. The verify after the "
                       f"write tells you what is wrong; then search/read to fix it.")
      if edit_targets:
          parts.append(f"EXISTING files ({', '.join(edit_targets)}): these already have "
                       f"content that MUST survive. read_file each one FIRST, then make "
                       f"your change with edit_file (exact old_str -> new_str; to ADD "
                       f"code, anchor on existing text such as the closing braces and "
                       f"insert your addition). Do NOT rewrite the whole file with "
                       f"write_file — a write that drops existing symbols is refused.")
      if not parts:
          parts.append("Start by inspecting the current state, then make changes, then verify.")
      opening = "\n".join(parts)
      user = (f"## GOAL\n{goal}\n\n## FILES YOU MAY EDIT\n{', '.join(targets)}\n"
              f"\n## ORACLE\nThe command `{verify_cmd}` must pass completely.\n"
              + opening)
      messages = [{"role": "system", "content": system},
                  {"role": "user", "content": user}]

      start = time.time()
      green = False
      nudged = False
      for it in range(1, max_iterations + 1):
          it_ref["it"] = it
          _beat(ctx, f"sample {sample}: iteration {it}/{max_iterations}",
                (sample - 1) * max_iterations + it, max(1, samples) * max_iterations)
          try:
              # Sample 1 greedy (reproducible anchor); later samples at 0.7 so
              # best-of-N can actually select. Field report 2026-08-18: at a
              # fixed temperature 0, samples=3 produced three BYTE-IDENTICAL
              # traces — same 36 calls, same order — tripling the cost for zero
              # diversity. Same convention as the benchmark harnesses.
              msg = _call_worker_tools(messages, worker_model, max_tokens, reasoning,
                                       temperature=0.0 if sample == 1 else 0.7)
          except (httpx.HTTPError, KeyError, json.JSONDecodeError) as e:
              log.append(f"iteration {it}: worker unavailable ({type(e).__name__})")
              break
          calls = msg.get("tool_calls") or []
          messages.append({"role": "assistant", "content": msg.get("content") or "",
                           "tool_calls": calls})
          if not calls:
              content = msg.get("content") or ""
              if re.search(r"<\|?\s*(channel|tool_call|function)", content) and not nudged:
                  # The model tried to call a tool and the adapter did not parse
                  # it. Treat that as MALFORMED, never as completion.
                  nudged = True
                  log.append(f"iteration {it}: MALFORMED tool call — retrying once")
                  messages.append({"role": "user", "content":
                                   "That reply was not a valid tool call. Emit a "
                                   "single well-formed tool call and nothing else."})
                  continue
              # A no-tool reply is only a legitimate stop when the run is
              # ALREADY accepted (green, with writes). Field report 2026-08-19:
              # after being told "green with zero writes is not done", the
              # model replied "All green — done" and the loop obligingly ended
              # with nothing written. Send it back once with the reason; a
              # second unprompted stop is a real stop.
              if writes["n"] == 0 and not stop_nudged["n"]:
                  stop_nudged["n"] = 1
                  messages.append({"role": "user", "content": (
                      "You stopped, but you have not written any file. The goal "
                      "requires changes to " + ", ".join(targets) + ". Make them "
                      "with write_file now, then verify. Do not stop until you "
                      "have written and the suite is green.")})
                  log.append(f"iteration {it}: stopped with ZERO writes — sent back")
                  continue
              log.append(f"iteration {it}: stopped without a tool call "
                         f"({content[:80]!r})")
              break
          for c in calls:
              fn = (c.get("function") or {})
              name = fn.get("name", "")
              try:
                  args = json.loads(fn.get("arguments") or "{}")
              except json.JSONDecodeError:
                  args = {}
              result = tool_call(name, args)
              _arg = next((str(args[k]) for k in ("path", "query", "symbol", "task") if args.get(k)), "")
              if name == "edit_file" and args.get("old_str"):
                  _arg += " ← " + str(args["old_str"]).strip().splitlines()[0][:30] + "…"
              log.append(f"iteration {it}: {name}({_arg[:48]})")
              messages.append({"role": "tool", "tool_call_id": c.get("id", ""),
                               "content": _clean_for_model(result)[:6000]})
          if best["score"][0] >= 0 and best["score"][1] == 0:
              # GREEN MUST BE TRUE OF THE CURRENT STATE, not of the best round.
              # Field report 2026-08-18: the model wrote the source (green) and
              # a broken test file in the SAME iteration; best held the green
              # score, the loop declared ALL GREEN and delivered the broken
              # test. Iteration bookkeeping cannot see that — both writes share
              # an iteration. So re-verify the sandbox AS IT STANDS before
              # accepting; if a later write regressed it, say so and continue.
              cur = _run_verify(verify_cmd, sandbox, round_timeout)
              if not cur["ok"]:
                  messages.append({"role": "user", "content": (
                      f"The suite was green after an earlier write, but it is NOT "
                      f"green now ({cur['passes']} passing, {cur['fails']} failing) "
                      f"— your later write to {last_write['path']} regressed it. "
                      f"Fix {last_write['path']} so the whole suite passes with "
                      f"every file you wrote in place.\n" + cur["output"][-1200:])})
                  log.append(f"iteration {it}: best round was green but CURRENT "
                             f"state is {cur['passes']}/{cur['passes']+cur['fails']} "
                             f"after {last_write['path']} — not accepting")
                  best.update(score=(cur["passes"], -cur["fails"]), files=snapshot(),
                              iter=it_ref["it"])   # deliver the TRUE current state
                  continue
              if writes["n"] == 0:
                  # Green with NOTHING written = the untouched tree was already
                  # green. That is "no work done", not success. Tell the model
                  # plainly and keep going.
                  messages.append({"role": "user", "content": (
                      "The suite is green, but you have not written any file yet — "
                      "the tree was already green before you started, so this "
                      "proves nothing about the goal. Do the work: write_file the "
                      "changes the goal asks for, then verify.")})
                  log.append(f"iteration {it}: green with ZERO writes — the "
                             f"untouched tree already passed; not accepting")
                  continue
              best.update(files=snapshot(), iter=it_ref["it"])  # deliver current, verified-green files
              green = True
              break
          # Measured 2026-08-13: on a defect it cannot solve, every sample
          # plateaus and then makes 6-8 further edits that move nothing —
          # most of the run's cost. Three stalled writes means it is out of
          # ideas, not one edit away.
          if stalled["n"] >= 3:
              log.append(f"iteration {it}: STALLED — 3 edits with no "
                         "improvement, ending this sample")
              break

      for rel, content in best["files"].items():        # restore best state
          (sandbox / rel).write_text(content)
      p_, nf_ = best["score"] if best["score"][0] >= 0 else (0, 0)
      tag = " GREEN" if green else ""
      if writes["n"] == 0:
          tag += " — NO WRITES (nothing was done)"
      elif best["score"] == baseline and base["ok"]:
          tag += (" — SCORE UNCHANGED FROM BASELINE: the oracle was already green "
                  "on the untouched tree and cannot tell work from no work")
      rounds.append(f"sample {sample}: {p_}/{p_ - nf_} "
                    f"after {len(log)} tool calls, {writes['n']} write(s)" + tag)
      rounds.extend("    " + ln for ln in log)
      if _hash_files(sandbox, protected) != guard:
          overall["protected_changed"] = True
      if last_write["iter"] > best["iter"]:
          log.append(f"DELIVERY NOTE: files below are from iteration {best['iter']} "
                     f"(the best-scoring round). {last_write['path']} was written "
                     f"later at iteration {last_write['iter']} and scored worse; it "
                     f"is NOT in the delivered set. Inspect the sandbox for it.")
      if best["score"] > overall["score"]:
          overall.update(score=best["score"], files=best["files"], sandbox=sandbox)
      return green

    start = time.time()
    any_green = False
    # Probe the untouched tree ONCE up front so the report can lead with it.
    _probe_sb = _make_sandbox(root)
    _probe = _run_verify(verify_cmd, _probe_sb, round_timeout)
    shutil.rmtree(_probe_sb.parent, ignore_errors=True)
    oracle_already_green = bool(_probe["ok"])
    for smp in range(1, max(1, samples) + 1):
        if one_run(smp):                 # green is terminal — stop sampling
            any_green = True
            break
    sandbox = overall["sandbox"]
    log = rounds
    green = any_green
    if sandbox is None:
        # No run ever produced a score — typically the FIRST worker call
        # failed (model not loaded, endpoint down). Report that instead of
        # crashing on `None / rel` below, which hid the real message.
        return ("NO RUN COMPLETED — the worker never returned a usable turn.\n"
                + "\n".join(rounds)
                + "\nCheck worker_status; if LM Studio shows nothing loaded: "
                + START_HINT)
    passes, negfails = overall["score"] if overall["score"][0] >= 0 else (0, 0)
    head = (f"{'ALL GREEN' if green else 'BEST EFFORT'}: "
            f"{passes}/{passes - negfails} across {len(rounds and [r for r in rounds if r.startswith('sample')])} samples, "
            f"{time.time() - start:.0f}s")
    if oracle_already_green:
        head += ("\n\nWARNING: verify_cmd was ALREADY GREEN on the untouched tree. "
                 "This oracle cannot distinguish work from no work — it only "
                 "detects breakage. A green result here means 'did not break "
                 "anything', not 'did the task'. Read the trace for write "
                 "counts and inspect the delivered files; better, give the loop "
                 "an oracle that FAILS until the goal is met (a test that "
                 "exercises the new behaviour).")
    body = [head, "", "TRACE", *log, "",
            f"protected files: {'CHANGED — INVESTIGATE' if overall['protected_changed'] else 'unchanged'}",
            f"sandbox (inspect/diff here): {sandbox}", "",
            "The loop converged to the ORACLE. Review untested paths yourself.",
            "", "--- FINAL FILES ---"]
    for rel in targets:
        p = sandbox / rel
        if p.is_file():
            body.append(f"```{rel}\n{p.read_text()}```")
    _log({"tool": "delegate_agentic", "ok": green, "iterations": len(log),
          "secs": round(time.time() - start, 1)})
    return "\n".join(body)


# ---------------------------------------------------------------------------
# ASYNC WRAPPERS FOR THE LONG-RUNNING LOOPS.
# FastMCP calls a SYNC tool directly on the event loop (verified: func_metadata
# does `return fn(**args)`), which blocks the loop for the whole run — so a
# sync tool cannot emit progress and the client's 1800s IDLE abort fires on
# any loop longer than 30 minutes, regardless of the per-server `timeout`
# (set to 2h; the idle abort still fired — field report 2026-08-18). These
# wrappers run the unchanged blocking body in a worker thread and pass the
# request Context so the loop can heartbeat once per iteration/sample.
# ---------------------------------------------------------------------------
@mcp.tool()
async def delegate_agentic(
    goal: str,
    workdir: str,
    target_files: str,
    verify_cmd: str,
    protect: str = "",
    max_iterations: int = 12,
    samples: int = 3,
    max_tokens: int = 24000,
    reasoning: str = "low",
    round_timeout: float = 180.0,
    worker_model: str = "",
    write_first: bool = True,
    ctx: Context = None,
) -> str:
    import anyio
    return await anyio.to_thread.run_sync(
        lambda: _delegate_agentic_impl(
            goal=goal, workdir=workdir, target_files=target_files,
            verify_cmd=verify_cmd, protect=protect, max_iterations=max_iterations,
            samples=samples, max_tokens=max_tokens, reasoning=reasoning,
            round_timeout=round_timeout, worker_model=worker_model,
            write_first=write_first, ctx=ctx))


@mcp.tool()
async def delegate_verified(
    task_spec: str,
    workdir: str,
    target_files: str,
    verify_cmd: str,
    context_files: str = "",
    file_context: str = "",
    acceptance_criteria: str = "",
    protect: str = "",
    render_cmd: str = "",
    judge_spec: str = "",
    reference_png: str = "",
    max_visual_revisions: int = 1,
    worker_model: str = "",
    samples: int = 3,
    max_revisions: int = 2,
    max_tokens: int = 16384,
    round_timeout: float = 120.0,
    reasoning: str = "low",
    escalate_revisions: bool = True,
    lint: bool = True,
    ctx: Context = None,
) -> str:
    import anyio
    return await anyio.to_thread.run_sync(
        lambda: _delegate_verified_impl(
            task_spec=task_spec, workdir=workdir, target_files=target_files,
            verify_cmd=verify_cmd, context_files=context_files,
            file_context=file_context, acceptance_criteria=acceptance_criteria,
            protect=protect, render_cmd=render_cmd, judge_spec=judge_spec,
            reference_png=reference_png, max_visual_revisions=max_visual_revisions,
            worker_model=worker_model, samples=samples, max_revisions=max_revisions,
            max_tokens=max_tokens, round_timeout=round_timeout, reasoning=reasoning,
            escalate_revisions=escalate_revisions, lint=lint, ctx=ctx))


@mcp.tool()
def _resident_weights() -> str:
    """What is ACTUALLY loaded, by memory footprint.

    Best-effort and LM Studio specific; returns "" anywhere else, so the rest
    of the server stays endpoint-agnostic. Worth the special case because
    every cheaper signal has been caught lying (2026-08-20): the REST
    /api/v0/models `quantization` field reported "4bit" while the 8-bit was
    resident, and `lms ls` reports the smallest variant's size regardless of
    what is loaded. Only the resident footprint distinguishes them, and a
    silent quant downgrade otherwise looks exactly like a normal restart.
    """
    try:
        out = subprocess.run(["lms", "ps"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        f = line.split()
        # IDENTIFIER MODEL STATUS SIZE UNIT ... — take the number before GB/GiB
        for i, tok in enumerate(f):
            if tok in ("GB", "GiB") and i and MODEL.split("/")[-1][:8].lower() in line.lower():
                return f"{f[i-1]} {tok} resident ({f[1] if len(f) > 1 else '?'})"
    return ""


def worker_status() -> str:
    """Check whether the worker endpoint is up and which model it serves.
    Call this before a big delegation batch, or when delegate_task fails."""
    try:
        with httpx.Client(timeout=10) as client:
            r = client.get(f"{BASE_URL}/models",
                           headers={"Authorization": f"Bearer {API_KEY}"})
            r.raise_for_status()
            models = [m.get("id", "?") for m in r.json().get("data", [])]
        if not any(MODEL.lower() in m.lower() for m in models):
            return (f"UP BUT WORKER MODEL MISSING — endpoint {BASE_URL} is "
                    f"serving [{', '.join(models) or 'nothing'}], no match for "
                    f"'{MODEL}'. {START_HINT}")
        weights = _resident_weights()
        return (f"UP — endpoint {BASE_URL}, serving: "
                f"{', '.join(models) or 'unknown'}"
                + (f"\n  WEIGHTS: {weights} — check this against the quant you "
                   f"expect. A reload can silently bring up a different "
                   f"variant, and no other field reports it reliably."
                   if weights else ""))
    except httpx.HTTPError as e:
        return (f"DOWN — {BASE_URL} unreachable ({type(e).__name__}). "
                f"{START_HINT}")


if __name__ == "__main__":
    mcp.run()
