/**
 * Cloudflare Worker: Dynamic Synology DSM 7 Package Center source endpoint
 * for Google Photos Migrator (0denko/gphotos-to-synology).
 *
 * Synology Package Center sends HTTP POST (application/x-www-form-urlencoded)
 * with fields such as:
 *   language=enu&unique=synology_broadwellnk_3622xs%2B&arch=broadwellnk
 *   &major=7&minor=3&micro=2&build=72806&nano=0&package_update_channel=stable
 *
 * Static GitHub Pages rejects POST with 405 (and serves index.html on root GET),
 * causing DSM to report "Invalid location". This Worker accepts both POST and GET,
 * fetches the per-arch static catalogs from GitHub Pages (cached at the edge),
 * filters by the NAS's reported arch & DSM major/build version, and returns a
 * clean DSM Package Center JSON response containing at most one matching entry
 * per package name.
 */

const DEFAULT_CATALOG_BASE = "https://0denko.github.io/gphotos-synology-repo";
const CACHE_TTL_SECONDS = 30;
const CATALOG_FILES = ["packages-x86_64.json", "packages-arm64.json"];

/**
 * Parse DSM request parameters from either POST body (form-urlencoded or JSON)
 * or URL query string.
 */
export async function parseDsmParams(request) {
  const url = new URL(request.url);
  const params = {};

  for (const [k, v] of url.searchParams.entries()) {
    params[k.toLowerCase()] = v;
  }

  if (request.method === "POST") {
    const contentType = (request.headers.get("content-type") || "").toLowerCase();
    const raw = await request.text();
    if (raw.trim()) {
      if (contentType.includes("application/json")) {
        try {
          const parsed = JSON.parse(raw);
          if (parsed && typeof parsed === "object") {
            for (const [k, v] of Object.entries(parsed)) {
              if (v !== undefined && v !== null) {
                params[k.toLowerCase()] = String(v);
              }
            }
          }
        } catch {
          // Ignore malformed JSON body; fall back to query params
        }
      } else {
        const form = new URLSearchParams(raw);
        for (const [k, v] of form.entries()) {
          params[k.toLowerCase()] = v;
        }
      }
    }
  }

  return {
    arch: (params.arch || "").trim().toLowerCase(),
    major: params.major !== undefined && params.major !== "" ? Number.parseInt(params.major, 10) : null,
    minor: params.minor !== undefined && params.minor !== "" ? Number.parseInt(params.minor, 10) : null,
    build: params.build !== undefined && params.build !== "" ? Number.parseInt(params.build, 10) : null,
    language: (params.language || "enu").trim().toLowerCase(),
    channel: (params.package_update_channel || "stable").trim().toLowerCase(),
    unique: (params.unique || "").trim().toLowerCase(),
  };
}

/**
 * Parse a DSM firmware string like "7.0-40000" into { major, minor, build }.
 */
export function parseFirmware(firmwareStr) {
  const match = String(firmwareStr || "").match(/^(\d+)\.(\d+)(?:-(\d+))?/);
  if (!match) return { major: 0, minor: 0, build: 0 };
  return {
    major: Number.parseInt(match[1], 10),
    minor: Number.parseInt(match[2], 10),
    build: match[3] ? Number.parseInt(match[3], 10) : 0,
  };
}

/**
 * Check whether the requesting NAS's DSM version meets a package's minimum firmware.
 */
export function meetsFirmware(dsm, minFirmwareStr) {
  if (!minFirmwareStr) return true;
  if (dsm.major === null || Number.isNaN(dsm.major)) return true;

  const min = parseFirmware(minFirmwareStr);
  if (dsm.major !== min.major) return dsm.major > min.major;
  if (dsm.minor !== null && !Number.isNaN(dsm.minor) && dsm.minor !== min.minor) {
    return dsm.minor > min.minor;
  }
  if (dsm.build !== null && !Number.isNaN(dsm.build) && min.build > 0) {
    return dsm.build >= min.build;
  }
  return true;
}

/**
 * Check whether a package entry's space-separated `arch` list supports `reqArch`.
 */
export function matchesArch(pkgArchStr, reqArch) {
  if (!reqArch) return true;
  const arches = String(pkgArchStr || "")
    .toLowerCase()
    .split(/[\s,]+/)
    .filter(Boolean);
  if (arches.includes("noarch") || arches.includes("all")) return true;
  return arches.includes(reqArch);
}

/**
 * Filter catalog entries for the requesting DSM client, deduplicating by `package`.
 */
export function filterPackages(allEntries, dsm) {
  const seen = new Set();
  const matched = [];
  for (const entry of allEntries) {
    if (!entry || typeof entry !== "object") continue;
    const pkgName = entry.package;
    if (!pkgName || seen.has(pkgName)) continue;
    if (!matchesArch(entry.arch, dsm.arch)) continue;
    if (!meetsFirmware(dsm, entry.firmware)) continue;
    if (dsm.channel === "stable" && entry.beta === true) continue;
    seen.add(pkgName);
    matched.push(entry);
  }
  return matched;
}

/**
 * Fetch and merge the per-arch static catalogs from GitHub Pages.
 */
async function loadCatalogEntries(catalogBase, fetchImpl) {
  const base = catalogBase.replace(/\/+$/, "");
  const results = await Promise.all(
    CATALOG_FILES.map(async (filename) => {
      const resp = await fetchImpl(`${base}/${filename}`, {
        headers: { Accept: "application/json" },
        cf: { cacheTtl: CACHE_TTL_SECONDS, cacheEverything: true },
      });
      if (!resp.ok) {
        throw new Error(`Upstream ${filename} returned HTTP ${resp.status}`);
      }
      const data = await resp.json();
      return Array.isArray(data) ? data : Array.isArray(data?.packages) ? data.packages : [];
    }),
  );
  return results.flat();
}

export async function handleRequest(request, env = {}, fetchImpl = fetch) {
  const catalogBase = (env.CATALOG_BASE_URL || DEFAULT_CATALOG_BASE).replace(/\/+$/, "");

  if (request.method === "OPTIONS") {
    return new Response(null, {
      status: 204,
      headers: {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
      },
    });
  }

  if (request.method !== "GET" && request.method !== "POST") {
    return new Response(JSON.stringify({ error: "Method not allowed" }), {
      status: 405,
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  const url = new URL(request.url);
  if (url.pathname === "/health") {
    return new Response(JSON.stringify({ status: "ok", upstream: catalogBase }), {
      status: 200,
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  const dsm = await parseDsmParams(request);

  // If a human opens the Worker root in a browser with no DSM query params, redirect to the info page
  const accept = (request.headers.get("accept") || "").toLowerCase();
  if (
    request.method === "GET" &&
    !dsm.arch &&
    dsm.major === null &&
    accept.includes("text/html") &&
    !accept.includes("application/json")
  ) {
    return Response.redirect(`${catalogBase}/`, 302);
  }

  try {
    const allEntries = await loadCatalogEntries(catalogBase, fetchImpl);
    const packages = filterPackages(allEntries, dsm);
    return new Response(JSON.stringify({ packages }), {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        Pragma: "no-cache",
      },
    });
  } catch (err) {
    return new Response(
      JSON.stringify({ packages: [], error: String(err?.message || err) }),
      {
        status: 502,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      },
    );
  }
}

export default {
  async fetch(request, env) {
    return handleRequest(request, env, fetch);
  },
};
