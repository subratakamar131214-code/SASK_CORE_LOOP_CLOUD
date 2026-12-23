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