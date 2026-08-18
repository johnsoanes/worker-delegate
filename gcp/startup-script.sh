#!/usr/bin/env bash
# Runs on every VM boot (GCE startup-script metadata).
# Starts vLLM in Docker serving an OpenAI-compatible API on :8000,
# installs Tailscale (first boot), and arms the idle-shutdown timer.
set -euo pipefail
exec > /var/log/startup-script.log 2>&1

# ── CONFIG — edit MODEL_ID before first boot ─────────────────────────
# Look up the EXACT Hugging Face repo id for your chosen model — do not
# guess; ids drift between releases. Candidates (July 2026):
#   * DeepSeek V4-Flash  (284B MoE / 13B active, 1M ctx, MIT) — best fit A100 80GB
#   * Qwen3-Coder-Next   (80B MoE / 3B active) — fits smaller/cheaper GPUs
# Quantised (AWQ/FP8) variants preferred to leave VRAM for long context.
# DeepSeek V4-Flash does NOT fit a single A100 80GB (160GB base; quant
# variants assume 4-way tensor parallel) — verified July 2026.
# Qwen3-Coder-Next AWQ 4-bit is ~40-45GB: fits with room for long context.
MODEL_ID="cyankiwi/Qwen3-Coder-Next-AWQ-4bit"
MAX_MODEL_LEN="131072"          # dial down if you hit OOM at boot
HF_TOKEN=""                     # only needed for gated repos
IDLE_MINUTES="45"               # auto-stop after this long with no requests
# ─────────────────────────────────────────────────────────────────────

# Tailscale (idempotent). First boot: SSH in and run `sudo tailscale up`.
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled || true

# Docker (idempotent). The cu129/ubuntu-2404 DLVM images ship the NVIDIA
# container toolkit but NOT docker itself (older cu124 images had both).
if ! command -v docker >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io
  nvidia-ctk runtime configure --runtime=docker
  systemctl restart docker
fi

# Wait for the NVIDIA driver before (re)starting the container — after a
# stop/start the docker restart policy can race the driver load and vLLM
# dies with "Failed to infer device type" (seen 2026-07-16).
for i in $(seq 1 60); do nvidia-smi >/dev/null 2>&1 && break; sleep 5; done

# A spot preemption mid-download leaves corrupt partial files in the HF
# cache that crash vLLM with JSONDecodeError on every restart (seen
# 2026-07-16). If the last vllm run died, clear incomplete downloads.
find /opt/models -name "*.incomplete" -delete 2>/dev/null || true

# vLLM via the official OpenAI-compatible server image
docker rm -f vllm 2>/dev/null || true
docker run -d --name vllm --restart unless-stopped \
  --gpus all --ipc=host \
  -p 8000:8000 \
  -v /opt/models:/root/.cache/huggingface \
  ${HF_TOKEN:+-e HF_TOKEN=${HF_TOKEN}} \
  vllm/vllm-openai:latest \
  --model "${MODEL_ID}" \
  --max-model-len "${MAX_MODEL_LEN}" \
  --gpu-memory-utilization 0.92 \
  --served-model-name default

# Idle shutdown: stop (not delete) the VM after IDLE_MINUTES with no
# completed requests. Weights persist on disk; next boot is fast.
cat > /usr/local/bin/idle-shutdown.sh << EOF
#!/usr/bin/env bash
STAMP=/var/run/vllm-last-active
# any request logged in the last interval refreshes the stamp
if docker logs vllm --since "5m" 2>/dev/null | grep -qE "POST /v1/(chat/)?completions"; then
  touch "\$STAMP"
fi
[ -f "\$STAMP" ] || touch "\$STAMP"
AGE_MIN=\$(( ( \$(date +%s) - \$(stat -c %Y "\$STAMP") ) / 60 ))
if [ "\$AGE_MIN" -ge ${IDLE_MINUTES} ]; then
  logger "idle-shutdown: \${AGE_MIN}m idle — powering off"
  poweroff
fi
EOF
chmod +x /usr/local/bin/idle-shutdown.sh
echo "*/5 * * * * root /usr/local/bin/idle-shutdown.sh" > /etc/cron.d/idle-shutdown

echo "startup complete: vLLM launching ${MODEL_ID} (first boot downloads weights — watch: docker logs -f vllm)"
