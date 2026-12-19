/**
 * DriveFlow Download Counter — Cloudflare Worker
 *
 * Endpoints:
 *   GET /dl/:filename   → increment counter (on actual GET start), 302 redirect to R2 file
 *   POST /hit/:filename → increment counter when app downloads directly from R2 CDN
 *   GET /stats          → JSON download counts (CORS-enabled)
 */

const R2_PUBLIC = "https://pub-aee4bd130ff54b7b98e4ea7eb853fea5.r2.dev";

const ALLOWED = new Set([
  "DriveFlow-Setup.exe",
  "DriveFlow.exe",
  "DriveFlow-macOS-arm64.dmg",
  "DriveFlow-macOS-x86_64.dmg",
]);

const VERSION_RE = /^(?:latest|v?\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)$/;

function safeDecode(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return null;
  }
}

function categorize(name) {
  if (name.endsWith(".exe")) return "win";
  if (name.includes("arm64")) return "mac_arm";
  if (name.includes("x86_64")) return "mac_intel";
  return "other";
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Max-Age": "86400",
};

async function incrementCounter(env, filename) {
  const key = `dl:${filename}`;
  const cur = parseInt((await env.STATS.get(key)) || "0", 10);
  await env.STATS.put(key, String(cur + 1));
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    // ── GET / HEAD /dl/:filename ───────────────────────
    if (path.startsWith("/dl/")) {
      const filename = safeDecode(path.slice(4));
      if (filename === null) {
        return new Response("Bad request", { status: 400 });
      }
      if (!ALLOWED.has(filename)) {
        return new Response("Not found", { status: 404 });
      }

      const version = url.searchParams.get("v") || "latest";
      if (!VERSION_RE.test(version)) {
        return new Response("Invalid version", { status: 400 });
      }

      // Only count actual download starts (skip HEAD probes and non-zero Range resume/multi-stream chunks)
      const rangeHeader = request.headers.get("Range") || "";
      const isInitialGet =
        request.method === "GET" && (!rangeHeader || /^bytes=0-/i.test(rangeHeader));
      if (isInitialGet) {
        ctx.waitUntil(incrementCounter(env, filename));
      }

      const target = `${R2_PUBLIC}/${version}/${filename}`;
      return new Response(null, {
        status: 302,
        headers: {
          Location: target,
          "Cache-Control": "no-store, no-cache, must-revalidate",
        },
      });
    }

    // ── POST /hit/:filename ────────────────────────────
    if (path.startsWith("/hit/") && request.method === "POST") {
      const filename = safeDecode(path.slice(5));
      if (filename === null) {
        return new Response("Bad request", { status: 400, headers: CORS });
      }
      if (!ALLOWED.has(filename)) {
        return new Response("Not found", { status: 404, headers: CORS });
      }
      ctx.waitUntil(incrementCounter(env, filename));
      return new Response(null, {
        status: 204,
        headers: { "Cache-Control": "no-store", ...CORS },
      });
    }

    // ── GET /stats ─────────────────────────────────────
    if (path === "/stats" || path === "/stats/") {
      const counts = { total: 0, win: 0, mac_arm: 0, mac_intel: 0, files: {} };

      for (const name of ALLOWED) {
        const val = parseInt((await env.STATS.get(`dl:${name}`)) || "0", 10);
        counts.files[name] = val;
        counts.total += val;
        const cat = categorize(name);
        counts[cat] = (counts[cat] || 0) + val;
      }

      return new Response(JSON.stringify(counts), {
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "public, max-age=10",
          ...CORS,
        },
      });
    }

    // ── Fallback ───────────────────────────────────────
    return new Response(
      "DriveFlow Download Counter API\n\nGET /dl/{filename}\nPOST /hit/{filename}\nGET /stats",
      { status: 200, headers: { "Content-Type": "text/plain", ...CORS } }
    );
  },
};
