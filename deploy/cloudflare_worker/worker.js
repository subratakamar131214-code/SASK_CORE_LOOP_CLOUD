/**
 * SASK_CORE_LOOP_CLOUD Cloudflare Worker watchdog (free tier, zero billing risk).
 *
 * Routes:
 *   POST /heartbeat  — record a heartbeat (no auth body needed; KV write)
 *   GET  /status     — read current state (paused flag, last heartbeat)
 *   POST /control    — {"paused": true|false} (Bearer WATCHDOG_TOKEN)
 *   POST /dispatch   — trigger wake-instabox.yml via GitHub API (Bearer WATCHDOG_TOKEN)
 *
 * scheduled(): every 30 min, when unpaused and heartbeat is stale,
 * dispatch the GitHub workflow via GH_DISPATCH_TOKEN.
 *
 * Required bindings/secrets (see README.md):
 *   - KV namespace binding: SASK_STATE
 *   - Secret: WATCHDOG_TOKEN
 *   - Secret: GH_DISPATCH_TOKEN
 *   - Var (optional): GH_REPO (default "subratakamar131214-code/SASK_CORE_LOOP_CLOUD")
 *   - Var (optional): GH_REF  (default "v2.0-autonomy")
 */

// KV keys
const KEY_PAUSED = "control:paused";
const KEY_HEARTBEAT = "state:last_heartbeat";
const KEY_STATE = "state:status";

async function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function requireBearer(request, env) {
  const token = env.WATCHDOG_TOKEN || "";
  if (!token) {
    // If no token configured, fail closed for control/dispatch.
    return false;
  }
  const auth = request.headers.get("authorization") || "";
  return auth === "Bearer " + token;
}

async function getStatus(env) {
  const pausedRaw = await env.SASK_STATE.get(KEY_PAUSED);
  const heartbeatRaw = await env.SASK_STATE.get(KEY_HEARTBEAT);
  const stateRaw = await env.SASK_STATE.get(KEY_STATE);
  let paused = false;
  try {
    paused = pausedRaw ? JSON.parse(pausedRaw).paused === true : false;
  } catch (_) {
    paused = pausedRaw === "true";
  }
  let lastHeartbeat = null;
  if (heartbeatRaw) {
    try {
      const parsed = JSON.parse(heartbeatRaw);
      lastHeartbeat = parsed.at || heartbeatRaw;
    } catch (_) {
      lastHeartbeat = heartbeatRaw;
    }
  }
  let extra = null;
  if (stateRaw) {
    try { extra = JSON.parse(stateRaw); } catch (_) { extra = stateRaw; }
  }
  return { paused, last_heartbeat: lastHeartbeat, state: extra };
}

async function dispatchWorkflow(env) {
  const token = env.GH_DISPATCH_TOKEN || "";
  if (!token) {
    return { ok: false, reason: "GH_DISPATCH_TOKEN not configured" };
  }
  const repo = env.GH_REPO || "subratakamar131214-code/SASK_CORE_LOOP_CLOUD";
  const ref = env.GH_REF || "v2.0-autonomy";
  const url = `https://api.github.com/repos/${repo}/actions/workflows/wake-instabox.yml/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "sask-watchdog-worker",
    },
    body: JSON.stringify({ ref }),
  });
  return { ok: resp.status === 204, status: resp.status };
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (path === "/heartbeat" && request.method === "POST") {
      const now = new Date().toISOString();
      let body = {};
      try { body = await request.json(); } catch (_) { body = {}; }
      const record = { at: now, body };
      await env.SASK_STATE.put(KEY_HEARTBEAT, JSON.stringify(record));
      await env.SASK_STATE.put(KEY_STATE, JSON.stringify(record));
      return jsonResponse({ ok: true, last_heartbeat: now });
    }

    if (path === "/status" && request.method === "GET") {
      const status = await getStatus(env);
      return jsonResponse(status);
    }

    if (path === "/control" && request.method === "POST") {
      if (!requireBearer(request, env)) {
        return jsonResponse({ ok: false, error: "unauthorized" }, 401);
      }
      let body = {};
      try { body = await request.json(); } catch (_) {}
      const paused = body.paused === true;
      await env.SASK_STATE.put(KEY_PAUSED, JSON.stringify({ paused, at: new Date().toISOString() }));
      return jsonResponse({ ok: true, paused });
    }

    if (path === "/dispatch" && request.method === "POST") {
      if (!requireBearer(request, env)) {
        return jsonResponse({ ok: false, error: "unauthorized" }, 401);
      }
      const result = await dispatchWorkflow(env);
      return jsonResponse(result, result.ok ? 200 : 502);
    }

    return jsonResponse({ ok: false, error: "not_found" }, 404);
  },

  // */30 * * * * — when unpaused and heartbeat stale, dispatch wake workflow.
  async scheduled(event, env, ctx) {
    const status = await getStatus(env);
    if (status.paused) return;
    const last = status.last_heartbeat ? Date.parse(status.last_heartbeat) : NaN;
    const staleMs = 90 * 60 * 1000; // 90 min
    const isStale = !Number.isFinite(last) || (Date.now() - last > staleMs);
    if (!isStale) return;
    await dispatchWorkflow(env);
  },
};
