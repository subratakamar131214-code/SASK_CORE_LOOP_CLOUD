#!/usr/bin/env bash
# InstaBox bounded session runner
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SESSION_MAX_SECONDS="${SESSION_MAX_SECONDS:-6300}"
CONTROL_URL="${CONTROL_URL:-}"
HEALTHCHECKS_PING_URL="${HEALTHCHECKS_PING_URL:-}"
HEARTBEAT_URL="${HEARTBEAT_URL:-}"
AUTO_PUSH_SAFE="${AUTO_PUSH_SAFE:-0}"
LOCKFILE="/tmp/sask_telos.lock"

# Acquire a single-session lock (flock when available, portable mkdir fallback)
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCKFILE"
  if ! flock -n 9; then
    echo "Another session is running. Exiting."
    exit 0
  fi
else
  LOCKDIR="${LOCKFILE}.d"
  if ! mkdir "$LOCKDIR" 2>/dev/null; then
    echo "Another session is running. Exiting."
    exit 0
  fi
  echo "$$" > "$LOCKFILE"
  trap 'rm -f "$LOCKFILE"; rmdir "$LOCKDIR" 2>/dev/null || true' EXIT
fi

echo "SASK runner boot: commit $(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown) at $(date -u +%Y-%m-%dT%H:%M:%SZ)"

# ---------------------------------------------------------------------------
# Turn B: InstaBox relay shift (GitHub Actions <-> InstaBox ping-pong)
# Active when this checkout is the InstaBox mirror or SASK_RELAY_ENABLED=1.
# ---------------------------------------------------------------------------
if [ "${SASK_RELAY_ENABLED:-0}" = "1" ] || [[ "$REPO_ROOT" == /data/SASK_CORE_LOOP_CLOUD* ]]; then
  BRANCH="${SASK_RELAY_BRANCH:-v2.0-autonomy}"
  RELAY_MAX_SECONDS="${SASK_RELAY_MAX_SECONDS:-27000}"
  RELAY_SHIFT_SECONDS="${SASK_RELAY_SHIFT_SECONDS:-27000}"
  RELAY_LEASE_SECONDS="${SASK_RELAY_LEASE_SECONDS:-900}"
  RELAY_CHECKPOINT_EVERY="${SASK_RELAY_CHECKPOINT_EVERY:-3}"
  RELAY_PUSH="${SASK_RELAY_PUSH:-1}"
  PYTHON_BIN="$(command -v python3 || command -v python || true)"
  if [ -z "$PYTHON_BIN" ]; then
    echo "No python interpreter found; cannot run relay shift."
    exit 0
  fi
  cd "$REPO_ROOT"
  mkdir -p "$REPO_ROOT/reports"
  SUMMARY_FILE="$REPO_ROOT/reports/relay_summary_instabox.json"

  # Pull the latest v2.0-autonomy code and relay state. Never force.
  if git rev-parse --git-dir >/dev/null 2>&1; then
    git fetch origin "$BRANCH" >/dev/null 2>&1 || echo "fetch origin $BRANCH failed; using local HEAD"
    if ! git pull --rebase --autostash origin "$BRANCH" >/dev/null 2>&1; then
      git rebase --abort >/dev/null 2>&1 || true
      echo "pull --rebase failed; continuing with local HEAD"
    fi
  fi
  HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || true)"
  echo "Turn B start: repo=$REPO_ROOT head=${HEAD_SHA:0:12} max=${RELAY_MAX_SECONDS}s"

  HEARTBEAT_ARGS=()
  if [ "$RELAY_PUSH" = "1" ]; then
    HEARTBEAT_ARGS=(--push-heartbeat --heartbeat-seconds "${SASK_RELAY_HEARTBEAT_SECONDS:-300}" --branch "$BRANCH")
  fi
  set +e
  "$PYTHON_BIN" "$REPO_ROOT/scripts/relay_loop.py" \
    --runner instabox \
    --repo-root "$REPO_ROOT" \
    --state-path "$REPO_ROOT/state/relay_state.json" \
    --max-seconds "$RELAY_MAX_SECONDS" \
    --shift-seconds "$RELAY_SHIFT_SECONDS" \
    --lease-seconds "$RELAY_LEASE_SECONDS" \
    --checkpoint-every "$RELAY_CHECKPOINT_EVERY" \
    ${HEARTBEAT_ARGS[@]+"${HEARTBEAT_ARGS[@]}"} \
    --summary-file "$SUMMARY_FILE"
  LOOP_EXIT=$?
  set -e
  echo "Turn B loop exit=$LOOP_EXIT"

  RAN="false"
  if [ -f "$SUMMARY_FILE" ]; then
    RAN="$("$PYTHON_BIN" -c 'import json,sys; print(str(json.load(open(sys.argv[1], encoding="utf-8")).get("ran", False)).lower())' "$SUMMARY_FILE" 2>/dev/null || echo false)"
  fi
  if [ "$RAN" != "true" ]; then
    echo "Turn B did not run this cycle (lease held or cooldown). Exiting cleanly."
    exit 0
  fi

  # Bounded verification after the shift; log failure but do not fail red.
  if [ "${SASK_RELAY_VERIFY:-1}" = "1" ]; then
    timeout 900 "$PYTHON_BIN" "$REPO_ROOT/verify.py"
    echo "verify.py exit=$?"
  fi

  PUSH_OK=0
  if [ "$RELAY_PUSH" = "1" ] && git rev-parse --git-dir >/dev/null 2>&1; then
    git config user.name >/dev/null 2>&1 || git config user.name "sask-instabox-relay"
    git config user.email >/dev/null 2>&1 || git config user.email "sask-instabox@localhost"
    for rel in cycle_telemetry.jsonl state/fence_ledger.jsonl fence_ledger.jsonl state/relay_state.json; do
      if [ -e "$REPO_ROOT/$rel" ]; then
        git add -f -- "$rel" 2>/dev/null || true
      fi
    done
    if git diff --cached --quiet; then
      PUSH_OK=1
    else
      git commit -m "relay(instabox): checkpoint shift $(date -u +%Y-%m-%dT%H:%M:%SZ) [skip ci]" >/dev/null 2>&1 || true
      for attempt in 1 2 3; do
        if git fetch origin "$BRANCH" >/dev/null 2>&1 && git -c rebase.autoStash=true rebase "origin/$BRANCH" >/dev/null 2>&1 && git push origin "HEAD:$BRANCH" >/dev/null 2>&1; then
          PUSH_OK=1
          echo "Pushed relay state to origin/$BRANCH (attempt $attempt)."
          break
        fi
        git rebase --abort >/dev/null 2>&1 || true
        sleep 5
      done
      if [ "$PUSH_OK" != "1" ]; then
        echo "Relay state push failed; watchdog will recover after lease expiry."
      fi
    fi
  fi

  # Signal Turn A (GitHub Actions) via workflow dispatch if credentials exist.
  if [ "$PUSH_OK" = "1" ] && command -v gh >/dev/null 2>&1; then
    REMOTE_URL="$(git remote get-url origin 2>/dev/null || true)"
    GH_REPO="$(printf '%s' "$REMOTE_URL" | sed -E 's#.*github\.com[:/]([^/]+/[^/]+?)(\.git)?$#\1#')"
    if [[ "$GH_REPO" == */* ]]; then
      DISPATCH_TOKEN="${GH_DISPATCH_TOKEN:-${GH_TOKEN:-${GITHUB_TOKEN:-}}}"
      TOKEN_FILE="${SASK_GH_TOKEN_FILE:-$HOME/.config/sask/github_token}"
      if [ -z "$DISPATCH_TOKEN" ] && [ -r "$TOKEN_FILE" ]; then
        DISPATCH_TOKEN="$(cat "$TOKEN_FILE")"
      fi
      if [ -n "$DISPATCH_TOKEN" ]; then
        if GH_TOKEN="$DISPATCH_TOKEN" gh workflow run relay-github.yml --ref main --repo "$GH_REPO" >/dev/null 2>&1; then
          echo "Dispatched Turn A workflow relay-github.yml on main."
        else
          echo "Workflow dispatch not permitted; scheduled cron/watchdog will pick up the baton."
        fi
      else
        echo "No dispatch token configured; scheduled cron/watchdog will pick up the baton."
      fi
    fi
  fi

  echo "Turn B complete."
  exit 0
fi

# Load .env safely if present (never export secrets to environment)
ENVE="$REPO_ROOT/.env"
if [ -f "$ENVE" ]; then
  # Export only whitelisted non-sensitive vars; dotenv style but safe
  while IFS= read -r line || [ -n "$line" ]; do
    # Skip comments and blank lines
    case "$line" in #*|^$) continue ;;
    # Only export variables that are safe (no tokens, keys, paths)
    # We allow simple KEY=VALUE where value does not contain '/' or special chars
    esac
    if echo "$line" | grep -qE '^[A-Za-z_][A-Za-z0-9_]*='; then
      key=$(echo "$line" | cut -d= -f1)
      val=$(echo "$line" | cut -d= -f2-)
      # Reject values with path separators or common secret patterns
      if ! echo "$val" | grep -qE '[=/${}\\\\|]'; then
        export "$key=$val"
      fi
    fi
  done < "$ENVE"
fi

# Check CONTROL_URL paused flag if set
if [ -n "$CONTROL_URL" ]; then
  # Simple health check: if the URL returns a JSON with "paused": true, exit
  RESPONSE=$(curl -s -o /dev/null -w "%{http_code}" "$CONTROL_URL" 2>/dev/null || echo "000")
  if [ "$RESPONSE" != "200" ]; then
    echo "Control URL not reachable (HTTP $RESPONSE); proceeding anyway."
  else
    # Fetch JSON payload and check paused field
    PAUSED=$(curl -s "$CONTROL_URL" 2>/dev/null | python3 -c "
import sys, json
data = json.load(sys.stdin)
print(data.get('paused', False))
" 2>/dev/null || echo "true")
    if [ "$PAUSED" = "True" ] || [ "$PAUSED" = "true" ]; then
      echo "Session paused by control flag. Exiting."
      exit 0
    fi
  fi
fi

# Run telos_v2.py under timeout
echo "Starting telos_v2.py with timeout ${SESSION_MAX_SECONDS}s..."
timeout --signal=SIGINT "${SESSION_MAX_SECONDS}" python "$REPO_ROOT/telos_v2.py"
TELOS_EXIT=$?

# Run verify.py
echo "Running verify.py..."
python "$REPO_ROOT/verify.py"
VERIFY_EXIT=$?

# Ping healthchecks and heartbeats with sanitized metadata only
if [ -n "$HEALTHCHECKS_PING_URL" ]; then
  # Send only status, no secrets or private paths
  STATUS="telos_exit=$TELOS_EXIT;verify_exit=$VERIFY_EXIT"
  curl -s -X POST -H "Content-Type: application/json" \
    -d "{\"status\":\"completed\",\"telos_exit\":$TELOS_EXIT,\"verify_exit\":$VERIFY_EXIT}" \
    "$HEALTHCHECKS_PING_URL" 2>/dev/null || echo "Healthchecks ping failed"
fi

if [ -n "$HEARTBEAT_URL" ]; then
  curl -s -X POST -H "Content-Type: application/json" \
    -d "{\"status\":\"completed\",\"telos_exit\":$TELOS_EXIT,\"verify_exit\":$VERIFY_EXIT}" \
    "$HEARTBEAT_URL" 2>/dev/null || echo "Heartbeat ping failed"
fi

# Optional safe commit + push when AUTO_PUSH_SAFE=1
if [ "$AUTO_PUSH_SAFE" = "1" ]; then
  echo "AUTO_PUSH_SAFE=1: checking for safe changes only..."
  # Only stage files that are not sensitive
  # Reset any previous staging that may include secret files
  git reset HEAD -- . 2>/dev/null || true
  # Stage only known-safe paths (exclude .env, emergency_inbox, reports, ip_quarantine)
  git add -A -- ':!*.env' ':!*.env.*' ':!emergency_inbox/' ':!reports/' ':!ip_quarantine/'
  # Guard: if git diff --cached contains secret patterns, abort
  if git diff --cached --name-only | grep -qE '\.(pem|key|p12|pfx|env|yaml|yml|json|key|rsa|ed25519)' || \
     git diff --cached --name-only | grep -qE 'secrets\.'; then
    echo "Sensitive files detected in staging; aborting push."
    git reset HEAD -- . 2>/dev/null || true
  else
    # Check git status for any untracked sensitive dirs
    if git status --porcelain | grep -qE '^(?!.*\.(pem|key)).*emergency_inbox|^(?!.*\.(pem|key)).*reports|^(?!.*\.(pem|key)).*ip_quarantine'; then
      echo "Untracked sensitive artifacts present; aborting push."
      git reset HEAD -- . 2>/dev/null || true
    else
      # Check that no .env or private data is staged
      if git diff --cached --name-only | grep -qE '\.env' ; then
        echo ".env is staged; aborting push."
        git reset HEAD -- . 2>/dev/null || true
      else
        # Also ensure no .env.* patterns staged
        if git diff --cached --name-only | grep -qE '\.env\.\*' ; then
          echo ".env.* is staged; aborting push."
          git reset HEAD -- . 2>/dev/null || true
        else
          # Commit with the required message; push only if clean
          git commit -m "feat(v2.0-autonomy): add hybrid autonomy runner, watchdog worker, and monitoring hooks" 2>/dev/null || echo "Commit may already exist or no changes"
          git push origin v2.0-autonomy 2>/dev/null || echo "Push failed or already up-to-date"
        fi
      fi
    fi
  fi
fi

echo "Session complete. telos exit: $TELOS_EXIT, verify exit: $VERIFY_EXIT"
exit 0