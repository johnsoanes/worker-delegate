#!/usr/bin/env bash
# One-time provisioning of the spot GPU worker VM.
# Prereqs: gcloud CLI authenticated, billing enabled, Compute API on.
# NOTE: fresh projects usually need a GPU quota bump first:
#   Console -> IAM & Admin -> Quotas -> "NVIDIA A100 80GB GPUs" (region) -> request 1.
set -euo pipefail

# ── CONFIG — edit these ──────────────────────────────────────────────
PROJECT_ID="${GCP_PROJECT:?set GCP_PROJECT}"
ZONE="europe-west4-a"            # NL — good latency from West Wales, has A100 80GB
INSTANCE="llm-worker"
MACHINE_TYPE="a2-ultragpu-1g"    # 1x A100 80GB. Cheaper alt: g2-standard-24 (2x L4)
DISK_SIZE_GB="100"               # 45GB weights + ~20GB OS/Docker; pd-balanced ≈ £9/mo
# ─────────────────────────────────────────────────────────────────────

gcloud compute instances create "${INSTANCE}" \
  --project="${PROJECT_ID}" \
  --zone="${ZONE}" \
  --machine-type="${MACHINE_TYPE}" \
  --provisioning-model=SPOT \
  --instance-termination-action=STOP \
  --discard-local-ssds-at-termination-timestamp=true \
  --max-run-duration=6h \
  --image-family=common-cu129-ubuntu-2404-nvidia-580 \
  --image-project=deeplearning-platform-release \
  --boot-disk-size="${DISK_SIZE_GB}GB" \
  --boot-disk-type=pd-balanced \
  --metadata-from-file=startup-script=startup-script.sh \
  --metadata=install-nvidia-driver=True \
  --scopes=default

# Ephemeral public IP is REQUIRED (verified 2026-07-16): without it the VM has
# no outbound internet, which breaks not just the first-boot downloads but
# Tailscale itself (tailscaled needs outbound to its coordination server/DERP
# relays — removing the IP was tested and killed the tailnet link). The only
# way to go IP-less is Cloud NAT (~extra cost). Exposure is minimal anyway:
# the default firewall allows inbound SSH only; vLLM's :8000 is tailnet-only.

echo "
Provisioned. Next steps:
  1. gcloud compute ssh ${INSTANCE} --zone=${ZONE} --tunnel-through-iap
  2. On the VM:  sudo tailscale up        # authenticate in browser
  3. Confirm vLLM: curl http://localhost:8000/v1/models  (2–5 min after boot;
     first ever boot is longer — it downloads the model weights)
  4. From your Mac (same tailnet): curl http://${INSTANCE}:8000/v1/models
  5. Set a GCP budget alert (£20/mo) in Billing -> Budgets. Do it now.

Daily use: ./worker up | ./worker down | ./worker status
"
