#!/bin/bash
# =============================================================================
# Point opencode at the local worker served by LM Studio.
#
# DEFAULT IS qwen/qwen3.8-27b — the machine-wide standard (2026-08-18):
# all local work runs on this one model. It is a VLM trained for tool use, it
# is the delegation worker behind the worker MCP, and it is the render judge
# in delegate_verified — ONE resident model, so the eviction race that killed
# an earlier two-model setup ({"message":"Model unloaded."} mid-task when LM
# Studio swapped models underneath opencode) cannot happen.
#
# Thinking is controlled PER REQUEST via the OpenAI-standard reasoning_effort
# field ("none" | minimal | low | medium | high | xhigh — verified forwarded:
# a bogus value 400s). Agent loops want "none": the loop is the deliberation.
# No reload is ever needed to change it.
#
# The verification at the end is the point of the script. Tool calling decides
# whether an agent framework can use a model at all, and a config that merely
# parses tells you nothing — so this probes a real tool call and refuses to
# claim success without one.
#
# Usage:  ./setup-opencode-local.sh [model-key] [context-length]
#         ./setup-opencode-local.sh                        # the standard
# =============================================================================
set -euo pipefail

MODEL_KEY="${1:-qwen/qwen3.8-27b}"
CTX="${2:-65536}"
PROVIDER_ID="lmstudio"
BASE_URL="http://127.0.0.1:1234/v1"
CONFIG_DIR="$HOME/.config/opencode"
CONFIG="$CONFIG_DIR/opencode.jsonc"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

# --- 1. server ---------------------------------------------------------------
say "1/4  LM Studio server"
if ! curl -sf "$BASE_URL/models" >/dev/null 2>&1; then
  echo "  not responding — starting it"
  lms server start --port 1234 >/dev/null 2>&1 || true
  until curl -sf "$BASE_URL/models" >/dev/null 2>&1; do sleep 1; done
fi
echo "  up at $BASE_URL"
lms ls 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -q "$MODEL_KEY" \
  || { echo "  FAILED: no model '$MODEL_KEY'. Run 'lms ls' for valid keys." >&2; exit 1; }

# --- 2. model ----------------------------------------------------------------
# "Is it loaded?" is the WRONG question — it can be loaded at the wrong context.
# Read `lms ps --json`, NOT the table: the human table prints a number that is
# neither the loaded context nor the max (246272 against an actual 65536 and a
# max of 262144), and parsing it with awk invented a mismatch that sent an
# earlier version of this script into a reload on every run.
say "2/4  Model: $MODEL_KEY (want context >= $CTX)"
loaded_ctx() {
  lms ps --json 2>/dev/null | python3 -c "
import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit()
for m in (d if isinstance(d,list) else d.get('models',[])):
    if m.get('identifier')=='$1' or m.get('modelKey')=='$1':
        print(m.get('contextLength','')); break
" 2>/dev/null
}
LOADED_CTX="$(loaded_ctx "$MODEL_KEY")"

# Only a window SMALLER than what we advertise is dangerous. Do not chase an
# exact match: LM Studio re-expands the context toward the model max once an
# API request arrives, so a pinned 65536 reads back larger after the first
# call. Demanding equality reloads forever and never converges.
if [ -z "$LOADED_CTX" ]; then
  # Anything else resident is about to be evicted; say so before doing it.
  OTHERS=$(lms ps --json 2>/dev/null | python3 -c "
import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit()
print(' '.join(m.get('identifier','') for m in (d if isinstance(d,list) else d.get('models',[]))
                if m.get('identifier')!='$MODEL_KEY'))" 2>/dev/null)
  [ -n "$OTHERS" ] && echo "  note: loading this will evict:$OTHERS"
  lms load "$MODEL_KEY" --context-length "$CTX" --gpu max \
      --identifier "$MODEL_KEY" -y 2>&1 | tr '\r' '\n' \
      | grep -iE "loaded successfully|error" | tail -1 || true
elif [ "$LOADED_CTX" -lt "$CTX" ]; then
  echo "  loaded window $LOADED_CTX is SMALLER than the $CTX we advertise — reloading"
  lms unload "$MODEL_KEY" >/dev/null 2>&1 || true
  lms load "$MODEL_KEY" --context-length "$CTX" --gpu max \
      --identifier "$MODEL_KEY" -y 2>&1 | tr '\r' '\n' \
      | grep -iE "loaded successfully|error" | tail -1 || true
else
  echo "  loaded at $LOADED_CTX (>= $CTX) — config caps opencode at $CTX"
fi
lms ps 2>/dev/null | grep -q "$MODEL_KEY" \
  || { echo "  FAILED: $MODEL_KEY did not load." >&2; exit 1; }

# Sharing one model with the worker MCP is the POINT of the standard:
# no eviction race, so /delegate_* and opencode can be used in the same session.
if [ "$MODEL_KEY" = "qwen/qwen3.8-27b" ]; then
  echo "  shares the delegation worker — no eviction race with /delegate_*"
else
  echo "  WARNING: this is NOT the delegation worker. Any worker MCP call will"
  echo "           evict it and opencode will fail with 'Model unloaded.'"
fi

# --- 3. config ---------------------------------------------------------------
# Back up only what this script did not itself write. Re-running it eight times
# during development left eight backups, seven of them copies of its own output,
# and the one worth keeping was the hardest to pick out of the list.
say "3/4  Writing $CONFIG"
mkdir -p "$CONFIG_DIR"
if [ -f "$CONFIG" ]; then
  if grep -q "\"$PROVIDER_ID\"" "$CONFIG" 2>/dev/null; then
    echo "  existing config is already ours — not backing up again"
  else
    BAK="$CONFIG.bak-original"
    [ -f "$BAK" ] && BAK="$CONFIG.bak-$(date +%Y%m%d-%H%M%S)"
    cp "$CONFIG" "$BAK"
    echo "  backed up your config -> $(basename "$BAK")"
  fi
fi

# `limit.context` must be <= the window actually loaded, never the figure the
# architecture advertises. opencode packs context up to the number it is told;
# overshoot fails mid-session and reads as an agent bug rather than a config one.
DISPLAY_NAME="$MODEL_KEY (local)"
cat > "$CONFIG" <<JSON
{
  "\$schema": "https://opencode.ai/config.json",
  "provider": {
    "$PROVIDER_ID": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "LM Studio (local)",
      "options": { "baseURL": "$BASE_URL" },
      "models": {
        "$MODEL_KEY": {
          "name": "$DISPLAY_NAME",
          "tool_call": true,
          "limit": { "context": $CTX, "output": 16384 }
        }
      }
    }
  },
  "model": "$PROVIDER_ID/$MODEL_KEY"
}
JSON
python3 -c "import json;json.load(open('$CONFIG'))" && echo "  config is valid JSON"

# --- 4. verify ---------------------------------------------------------------
# The gate. A model that cannot emit a tool call cannot drive an agent, and the
# failure is invisible until you are mid-task, so prove it here.
say "4/4  Verifying tool calling (the thing that decides if this works)"
python3 - <<PYEOF
import json, sys, time, urllib.request
body = {"model": "$MODEL_KEY",
  "messages": [{"role": "user", "content": "What files are in /tmp? Use the tool."}],
  "tools": [{"type": "function", "function": {"name": "list_files",
      "description": "List files in a directory",
      "parameters": {"type": "object",
                     "properties": {"path": {"type": "string"}},
                     "required": ["path"]}}}],
  "max_tokens": 2000, "temperature": 0}
req = urllib.request.Request("$BASE_URL/chat/completions",
    data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
t0 = time.time()
try:
    out = json.loads(urllib.request.urlopen(req, timeout=600).read())
except Exception as e:
    print(f"  FAILED: {type(e).__name__}: {e}"); sys.exit(1)
msg = out["choices"][0]["message"]
tc = msg.get("tool_calls")
if not tc:
    print("  FAILED: model returned no tool_calls. opencode will not work.")
    sys.exit(1)
fn = tc[0]["function"]
print(f"  tool call OK: {fn['name']}({fn['arguments']})")
PYEOF

say "Done."
cat <<EOF
  Run it:          opencode
  Switch model:    /models  ->  LM Studio (local)
  Restore yours:   cp $CONFIG_DIR/opencode.jsonc.bak-original $CONFIG
EOF
