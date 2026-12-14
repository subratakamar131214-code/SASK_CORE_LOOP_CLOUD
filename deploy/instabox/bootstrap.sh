#!/usr/bin/env bash
# Idempotent bootstrap for /data/SASK_CORE_LOOP_CLOUD
set -euo pipefail

BASE="/data/SASK_CORE_LOOP_CLOUD"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# Create base sandbox
mkdir -p "$BASE"
mkdir -p "$BASE/reports"
mkdir -p "$BASE/emergency_inbox"
mkdir -p "$BASE/ip_quarantine/pending_leaps"

# Python / venv
if ! command -v python3 &>/dev/null; then
  echo "python3 not found"
  exit 1
fi

PY_VER=$(python3 --version 2>&1 | awk '{print $2}')
echo "Python version: $PY_VER"

VENV="$BASE/.venv"
if [ ! -d "$VENV" ]; then
  python3 -m venv "$VENV"
fi

# Shell into venv and install requirements
# shellcheck disable=SC1091
source "$VENV/bin/activate"
pip install --upgrade pip
if [ -f "$REPO_ROOT/requirements.txt" ]; then
  pip install -r "$REPO_ROOT/requirements.txt"
else
  echo "requirements.txt not found at $REPO_ROOT"
  exit 1
fi

# Safe git identity (only if not already set)
if [ -z "$(git config --global user.name 2>/dev/null)" ]; then
  git config --global user.name "SASK_CORE_LOOP_CLOUD"
fi
if [ -z "$(git config --global user.email 2>/dev/null)" ]; then
  git config --global "user.email" "sask@localhost"
fi

# Secure credential store perms
CRED="$HOME/.git-credentials"
if [ -f "$CRED" ]; then
  chmod 600 "$CRED"
fi

# Ensure local directories exist
mkdir -p "$BASE/reports" "$BASE/emergency_inbox" "$BASE/ip_quarantine/pending_leaps"

echo "Bootstrap complete for $BASE"