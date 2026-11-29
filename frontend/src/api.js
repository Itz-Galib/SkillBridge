const KEY = "sb_token";
// Set VITE_API_BASE_URL in Vercel to the deployed FastAPI origin (for example, https://skillbridge.onrender.com).
const API_BASE = (import.meta.env?.VITE_API_BASE_URL || "").trim().replace(/\/+$/, "").replace(/\/api$/, "");
export const getToken = () => localStorage.getItem(KEY);
export const setToken = (t) => (t ? localStorage.setItem(KEY, t) : localStorage.removeItem(KEY));

function formatApiError(detail, statusText) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        const path = Array.isArray(item?.loc) ? item.loc.join(".") : "";
        return [path, item?.msg].filter(Boolean).join(": ");
      })
      .filter(Boolean)
      .join("; ") || statusText;
  }
  if (detail && typeof detail === "object") {
    const messages = [];
    if (typeof detail.message === "string") messages.push(detail.message);
    if (Array.isArray(detail.fields)) {
      messages.push(
        detail.fields
          .map((item) => `${item.field}: missing ${(item.missing || []).join(", ")}`)
          .join("; "),
      );
    }
    if (Array.isArray(detail.errors)) {
      messages.push(
        detail.errors
          .map((item) => {
            const path = Array.isArray(item?.loc) ? item.loc.join(".") : "";
            return [path, item?.msg].filter(Boolean).join(": ");
          })
          .filter(Boolean)
          .join("; "),
      );
    }
    return messages.filter(Boolean).join(" ") || statusText;
  }
  return statusText;
}

// Server-provided document URLs already include /api. Never attach a bearer
// token to an arbitrary absolute URL, even if it came from a response.
export function apiUrl(path, base = API_BASE) {
  if (typeof path !== "string" || !path.startsWith("/") || path.startsWith("//") || /[\\\r\n]/.test(path)) {
    throw new Error("Invalid API path");
  }
  const normalized = path === "/api" || path.startsWith("/api/") ? path : "/api" + path;
  return base + normalized;
}

/** True when the API lives on another origin (for example Vercel UI + Render API). */
export function isCrossOriginApi(base = API_BASE, origin = globalThis.location?.origin) {
  if (!base) return false;
  try {
    return new URL(base, origin || "http://localhost").origin !== origin;
  } catch {
    return true;
  }
}

/**
 * Deliver a JSON payload while the page is unloading. sendBeacon cannot set an
 * Authorization header, so callers put the bearer token in the body (the
 * backend's /event/beacon endpoint reads `authorization`). A cross-origin
 * application/json request needs a CORS preflight, which sendBeacon does not
 * perform reliably, so the split deployment uses fetch keepalive instead.
 * Returns "beacon", "fetch" or "failed".
 */
export function sendExitBeacon(path, payload, {
  base = API_BASE,
  origin = globalThis.location?.origin,
  navigatorImpl = globalThis.navigator,
  fetchImpl = globalThis.fetch,
} = {}) {
  let url;
  try { url = apiUrl(path, base); } catch { return "failed"; }
  const json = JSON.stringify(payload);
  if (!isCrossOriginApi(base, origin) && typeof navigatorImpl?.sendBeacon === "function") {
    try {
      if (navigatorImpl.sendBeacon(url, new Blob([json], { type: "application/json" }))) return "beacon";
    } catch {
      /* fall through to fetch */
    }
  }
  if (typeof fetchImpl !== "function") return "failed";
  try {
    const pending = fetchImpl(url, {
      method: "POST", keepalive: true, mode: "cors", credentials: "omit",
      headers: { "Content-Type": "application/json" }, body: json,
    });
    pending?.catch?.(() => {});
    return "fetch";
  } catch {
    return "failed";
  }
}

export async function api(path, { method = "GET", body, form, responseType, signal, headers: extraHeaders } = {}) {
  const url = apiUrl(path);
  const headers = {};
  const t = getToken();
  if (t) headers.Authorization = "Bearer " + t;
  // Caller headers may add exam-session metadata, but never replace the bearer token.
  for (const [key, value] of Object.entries(extraHeaders || {})) {
    if (typeof key === "string" && typeof value === "string" && key.toLowerCase() !== "authorization") headers[key] = value;
  }
  let payload;
  if (form) payload = form;
  else if (body !== undefined) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(body); }
  const res = await fetch(url, { method, headers, body: payload, signal });
  let data = null;
  if (res.ok && responseType === "blob") return res.blob();
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) {
    const fallback = res.status >= 500
      ? "The server could not complete this request. Please try again."
      : `Request failed (HTTP ${res.status}). Please try again.`;
    const err = new Error(formatApiError(data?.detail, res.statusText || fallback));
    err.status = res.status; err.code = typeof data?.detail === "string" ? data.detail : null;
    err.detail = data?.detail ?? null;
    throw err;
  }
  return data;
}
