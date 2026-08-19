# Setting up tokensave

[tokensave](https://github.com/aovestdipaperino/tokensave) builds a semantic
index of your repository — symbols, call graph, file structure, for 34
languages — and exposes it as MCP tools. It does two jobs in this setup:

1. **For Claude Code (the orchestrator):** indexed retrieval instead of raw
   file reads. "Where is X used", "what does Y take", "which code handles Z" are
   answered from the index, which is cheaper and more precise than grep.
2. **For the local worker (`delegate_agentic`):** the model's eyes on the
   repo. Four of its eight tools (`search_symbols`, `task_context`,
   `read_symbol`, `callers_of`) are thin wrappers over the tokensave CLI. Without
   an index, `delegate_agentic` falls back to `read_file` only, which works but
   means the model reads whole files to find things.

`delegate_task` and `delegate_verified` do not need tokensave at all.

## Install

```bash
brew install aovestdipaperino/tap/tokensave
tokensave --version        # 7.9.0 or later
```

## Index your repository

From the **root** of the repo:

```bash
cd /path/to/your/repo
tokensave init             # full index — minutes on a large monorepo, seconds on a small one
tokensave status           # node/file counts
```

Keep it current. Either commit to a habit of `tokensave sync` after pulling,
or let the install step below add a global `post-commit` hook that does it.

**The root matters.** tokensave resolves the index from the directory it is
run in. Run from a subdirectory and it errors (`no TokenSave index found at
...`); `delegate_agentic` handles this by walking up from `workdir` to find the
index, but Claude Code's own tokensave tools are served by an MCP server that
starts in the directory you launched `claude` from — **launch Claude Code from
the indexed root**, or its tokensave tools will show zero results with no
warning.

## Wire it into Claude Code

```bash
tokensave install --agent claude
```

This registers the tokensave MCP server in Claude Code and installs its
permissions, hooks and prompt rules. It can also install the `post-commit`
sync hook (`--git-hook yes` to skip the prompt). Restart Claude Code afterwards.

## Verify

```bash
tokensave doctor
```

A working setup shows `Index found`, a DB size, and the global DB. Then from
inside Claude Code, ask it to `tokensave_search` for a symbol you know exists —
if it returns hits with file and line, the orchestrator side is live.

For the worker side, the probe is the same CLI the agentic loop calls:

```bash
tokensave tool search --query SomeSymbolInYourRepo
tokensave tool context --task "describe a task in plain English"
tokensave tool body --symbol SomeFunction
```

If those return JSON, `delegate_agentic`'s discovery tools will work.

## How the agentic loop uses it

Each tokensave subcommand takes a **different named flag** — `--query`,
`--task`, `--symbol`, `--node-id`, `--file`. The server handles that per tool,
and hides one thing from the model entirely: `callers`/`callees` need a graph
node id, not a name, so `callers_of` takes a symbol name and resolves the id
with a `search` first. The model never sees node ids.

tokensave reports paths **relative to the indexed root**. The agentic loop
works in a sandbox copy of `workdir`, which may be a subdirectory of that root,
so `read_file` and `edit_file` accept both forms and strip the prefix. You do
not need to do anything about this; it is noted so a path in a trace that
starts with your subdirectory's name is not read as an error.

## Without tokensave

Everything still works. `delegate_agentic` keeps `read_file`, `edit_file`,
`write_file` and `run_verify`, and the four tokensave-backed tools return
`NOT INDEXED: no .tokensave index at or above <workdir>` — a message the model
can act on (it falls back to reading files by path). The loss is discovery
efficiency, not capability.
