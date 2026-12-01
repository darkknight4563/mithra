#!/usr/bin/env bash
# Mithra Slurm Prolog — pre-caps the GPU tier before a GPU training job launches.
# Configure in slurm.conf:
#   Prolog=/opt/mithra/scripts/hooks/slurm-prolog.sh
# Required environment (set in /etc/default/mithra-hook or slurm.conf):
#   MITHRA_CONTROLLER_URL=http://10.0.0.10:8000
# Optional:
#   MITHRA_PRECAP_W=250          # per-GPU cap (W); omit for controller default
#   MITHRA_FAIL_OPEN=false       # fail closed by default on GPU jobs
#
# Supervisory load shaping only — never a protection function.

set -euo pipefail

export MITHRA_CONTROLLER_URL="${MITHRA_CONTROLLER_URL:-http://127.0.0.1:8000}"
exec python3 -m app.hooks.precap --mode slurm
