import { ALLOWED_DOMAINS, FACT_CHECK_DOMAINS, WIKIPEDIA_HOST } from "./domains.js";

export const RESERVE_SQL = `
INSERT INTO search_budget(period, production, evaluation, minute, burst)
VALUES (?1, ?2, ?3, ?4, 1)
ON CONFLICT(period) DO UPDATE SET
 production = production + excluded.production,
 evaluation = evaluation + excluded.evaluation,
 burst = CASE WHEN minute = excluded.minute THEN burst + 1 ELSE 1 END,
 minute = excluded.minute
WHERE production + excluded.production <= ?5
 AND evaluation + excluded.evaluation <= ?6
 AND production + evaluation + 1 <= ?7
 AND (minute <> excluded.minute OR burst < 30)
RETURNING production, evaluation`;

// Monthly lanes. Defaults 800 production + 200 evaluation; an operator may move credits between lanes with
// the PRODUCTION_CAP/EVALUATION_CAP vars, but never beyond the provider's free plan (1,000/month).
export const PLAN_CAP = 1000;
export function budgetCaps(env = {}) {
  const read = (value, fallback) => {
    const n = Number.parseInt(value ?? "", 10);
    return Number.isInteger(n) && n >= 0 ? n : fallback;
  };
  const production = read(env.PRODUCTION_CAP, 800);
  const evaluation = read(env.EVALUATION_CAP, 200);
  if (production + evaluation > PLAN_CAP) return { production: 800, evaluation: 200, total: PLAN_CAP };
  return { production, evaluation, total: PLAN_CAP };
}

function json(status, code, message, headers = {}) {
  return new Response(JSON.stringify({ detail: { code, error: message } }), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store", "X-Search-Error": code, ...headers },
  });
}

async function readJSON(request) {
  if (!request.headers.get("content-type")?.toLowerCase().startsWith("application/json")) throw new Error("content_type");
  if (Number(request.headers.get("content-length")) > 8192) throw new Error("body_too_large");
  const reader = request.body?.getReader();
  if (!reader) throw new Error("malformed_body");
  const chunks = []; let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 8192) { await reader.cancel(); throw new Error("body_too_large"); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return JSON.parse(new TextDecoder().decode(bytes));
}

async function matchesSecret(supplied, expected) {
  if (!supplied || !expected) return false;
  const encode = value => new TextEncoder().encode(value);
  const [a, b] = await Promise.all([crypto.subtle.digest("SHA-256", encode(supplied)), crypto.subtle.digest("SHA-256", encode(expected))]);
  const x = new Uint8Array(a), y = new Uint8Array(b);
  let difference = 0;
  for (let i = 0; i < x.length; i++) difference |= x[i] ^ y[i];
  return difference === 0;
}

/** Shared body/query/credential validation for every POST route. Returns a Response on rejection. */
async function readQuery(request, env) {
  let input;
  try { input = await readJSON(request); }
  catch (error) { return json(error.message === "body_too_large" ? 413 : 400, "invalid_body", "Invalid JSON request."); }
  if (!input || typeof input !== "object" || Array.isArray(input) || typeof input.query !== "string") {
    return json(400, "invalid_query", "A query is required.");
  }
  const query = input.query.trim();
  const length = [...new Intl.Segmenter("pt", { granularity: "grapheme" }).segment(query)].length;
  if (length < 1 || length > 200) return json(400, "invalid_query", "Query must contain 1 to 200 characters.");
  const suppliedKey = request.headers.get("X-Evaluation-Key");
  if (suppliedKey && !await matchesSecret(suppliedKey, env.EVALUATION_KEY)) return json(403, "unauthorized", "Invalid evaluation credentials.");
  return { input, query, evaluation: Boolean(suppliedKey) };
}

// Wikipedia PT: free, no API key, never touches the Tavily D1 budget.
const WIKI_API = `https://${WIKIPEDIA_HOST}/w/api.php`;
const WIKI_PAGES = 2;
const WIKI_RAW_CHARS = 2500; // lead section only (`exintro`)
const WIKI_CONTENT_CHARS = 2000; // within the ~2,200-char snippet size the app already expects in `content`
const WIKI_BURST = 30;
// Wikimedia User-Agent policy: client name/version plus contact. The contact is the project's public
// repository; no e-mail, account or device data.
export const WIKI_USER_AGENT = "FatoOuFarsa-Verificador/1.0 (https://github.com/GabriellaSMTomoda/Minotaur-s; proxy educacional de checagem; sem dados de usuarios)";

// Google Fact Check Tools: ClaimReview markup published by fact-checking agencies. The API key is a
// Worker secret sent only in a header; this route never touches Tavily or the D1 budget.
const FACTCHECK_API = "https://factchecktools.googleapis.com/v1alpha1/claims:search";
const FACTCHECK_PAGE_SIZE = 10; // claims per upstream page; each claim may carry several reviews
const FACTCHECK_RESULTS = 10; // claim × review pairs returned
const FACTCHECK_BURST = 30;
const FACTCHECK_URL_CHARS = 2048; // longer review URLs are dropped, never cut
// Caps in code points, cut at a word boundary when possible.
const FACTCHECK_CHARS = { claim: 500, title: 300, rating: 80, claimant: 200, publisher: 200, publisher_site: 200, language: 35 };
const DATE_PATTERN = /^(\d{4})-(\d{2})-(\d{2})(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))?$/;

/** Truncate by code points, backing off to the last whitespace so words are not cut. */
function truncate(text, limit) {
  const chars = Array.from(text.slice(0, limit * 2));
  if (chars.length <= limit && text.length <= limit * 2) return text;
  const cut = chars.slice(0, limit).join("");
  const space = cut.search(/\s\S*$/);
  return (space > cut.length * 0.8 ? cut.slice(0, space) : cut).trimEnd();
}

/** Canonical article URL on pt.wikipedia.org; anything else falls back to the title path. */
function wikiURL(page) {
  for (const candidate of [page.canonicalurl, page.fullurl]) {
    try {
      const url = new URL(candidate);
      if (url.protocol === "https:" && url.hostname === WIKIPEDIA_HOST && url.pathname.startsWith("/wiki/") && url.pathname.length > 6) {
        return `https://${WIKIPEDIA_HOST}${url.pathname}`;
      }
    } catch { /* invalid or absent */ }
  }
  const path = encodeURIComponent(page.title.replaceAll(" ", "_")).replaceAll("%2F", "/").replaceAll("%3A", ":");
  return `https://${WIKIPEDIA_HOST}/wiki/${path}`;
}

async function wikiQuery(fetchImpl, params, signal) {
  const url = new URL(WIKI_API);
  for (const [key, value] of Object.entries({ action: "query", format: "json", formatversion: "2", utf8: "1", ...params })) {
    url.searchParams.set(key, value);
  }
  const response = await fetchImpl(url.toString(), { headers: { "User-Agent": WIKI_USER_AGENT, Accept: "application/json" }, signal });
  if (!response.ok) throw new Error("upstream_status");
  const data = await response.json();
  if (data?.error) throw new Error("upstream_error");
  return data;
}

async function searchWikipedia(fetchImpl, query, signal) {
  const search = await wikiQuery(fetchImpl, { list: "search", srsearch: query, srlimit: "3", srnamespace: "0", srprop: "" }, signal);
  const hits = (search?.query?.search ?? []).filter(hit => Number.isInteger(hit?.pageid)).slice(0, WIKI_PAGES);
  // One request per page. `exintro` keeps only the lead section (text before the first heading).
  // MediaWiki booleans are true whenever present, whatever the value (even "0"): to get whole
  // articles again, remove the parameter instead of setting it to "0".
  const pages = await Promise.all(hits.map(hit => wikiQuery(fetchImpl, {
    prop: "extracts|info|pageprops", exintro: "1", explaintext: "1", exsectionformat: "plain", inprop: "url",
    ppprop: "disambiguation", pageids: String(hit.pageid),
  }, signal).then(data => (data?.query?.pages ?? []).find(page => page?.pageid === hit.pageid))));
  const results = [];
  pages.forEach((page, rank) => {
    if (!page || page.missing || page.pageprops?.disambiguation !== undefined || typeof page.title !== "string") return;
    const text = typeof page.extract === "string" ? page.extract.replace(/\n{3,}/g, "\n\n").trim() : "";
    if (!text) return;
    // Score is the search rank only (1, 0.67), not a confidence; the app ranks by its own similarity.
    results.push({ url: wikiURL(page), title: page.title, content: truncate(text, WIKI_CONTENT_CHARS),
      raw_content: truncate(text, WIKI_RAW_CHARS), score: Math.round((1 - rank / 3) * 100) / 100 });
  });
  return results;
}

/** Single-line text capped by code points, or null when absent or blank. */
function cleanText(value, limit) {
  if (typeof value !== "string") return null;
  const text = value.replace(/\s+/g, " ").trim();
  return text ? truncate(text, limit) : null;
}

/** RFC 3339 date or date-time re-serialized as UTC `YYYY-MM-DDTHH:MM:SSZ`, or null. */
function cleanDate(value) {
  const match = typeof value === "string" ? DATE_PATTERN.exec(value) : null;
  if (!match) return null;
  const time = Date.parse(value);
  // Date.parse rolls impossible days over (2020-02-30 becomes 03-01): the written day must exist.
  const day = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  if (Number.isNaN(time) || day.getUTCMonth() !== Number(match[2]) - 1 || day.getUTCDate() !== Number(match[3])) return null;
  return new Date(time).toISOString().replace(/\.\d{3}Z$/, "Z");
}

/** Re-serialized https URL without credentials, or null. */
function cleanURL(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value.trim());
    if (url.protocol !== "https:" || !url.hostname || url.username || url.password) return null;
    return url.href.length <= FACTCHECK_URL_CHARS ? url.href : null;
  } catch { return null; }
}

/** One item per claims[] × claimReview[] pair with an https review URL, in Google's order. */
function normalizeClaims(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("upstream_shape");
  if (data.claims === undefined) return []; // Google omits `claims` when nothing matches
  if (!Array.isArray(data.claims)) throw new Error("upstream_shape");
  const results = [];
  for (const claim of data.claims) {
    if (!claim || typeof claim !== "object" || !Array.isArray(claim.claimReview)) continue;
    for (const review of claim.claimReview) {
      const url = cleanURL(review?.url);
      if (!url) continue;
      results.push({
        claim: cleanText(claim.text, FACTCHECK_CHARS.claim),
        claimant: cleanText(claim.claimant, FACTCHECK_CHARS.claimant),
        claim_date: cleanDate(claim.claimDate),
        publisher: cleanText(review.publisher?.name, FACTCHECK_CHARS.publisher),
        publisher_site: cleanText(review.publisher?.site, FACTCHECK_CHARS.publisher_site)?.toLowerCase() ?? null,
        url,
        title: cleanText(review.title, FACTCHECK_CHARS.title),
        rating: cleanText(review.textualRating, FACTCHECK_CHARS.rating),
        review_date: cleanDate(review.reviewDate),
        language: cleanText(review.languageCode, FACTCHECK_CHARS.language),
      });
      if (results.length === FACTCHECK_RESULTS) return results;
    }
  }
  return results;
}

async function searchFactChecks(fetchImpl, query, apiKey, signal) {
  const url = new URL(FACTCHECK_API);
  url.searchParams.set("query", query);
  url.searchParams.set("languageCode", "pt");
  url.searchParams.set("pageSize", String(FACTCHECK_PAGE_SIZE));
  // Key only in the header: URLs end up in upstream logs and error reports. No client headers are forwarded.
  const response = await fetchImpl(url.toString(), { headers: { "X-Goog-Api-Key": apiKey, Accept: "application/json" }, signal });
  if (!response.ok) throw new Error("upstream_status");
  return normalizeClaims(await response.json());
}

/** Per-isolate, per-lane window of `limit` calls per minute (no D1, no content): cheap, but not a global cap. */
function burstLimiter(limit) {
  const lanes = new Map();
  return (lane, minute) => {
    const entry = lanes.get(lane);
    if (!entry || entry.minute !== minute) { lanes.set(lane, { minute, count: 1 }); return true; }
    if (entry.count >= limit) return false;
    entry.count++; return true;
  };
}

export function createWorker({ fetchImpl = fetch, now = () => new Date(), wikiTimeoutMs = 4000, factcheckTimeoutMs = 4000 } = {}) {
  // Each free route has its own window, so one cannot starve the other.
  const takeWikiBurst = burstLimiter(WIKI_BURST);
  const takeFactCheckBurst = burstLimiter(FACTCHECK_BURST);
  return {
    async fetch(request, env) {
      // Read-only operator check for reconciliation; never exposes the Tavily secret,
      // queries or search results, and never consumes the search budget.
      if (request.method === "GET" && new URL(request.url).pathname === "/_admin/usage") {
        if (!await matchesSecret(request.headers.get("X-Evaluation-Key"), env.EVALUATION_KEY)) {
          return json(404, "not_found", "Not found.");
        }
        if (!env.TAVILY_API_KEY) return json(503, "configuration", "Search is not configured.");
        try {
          const response = await fetchImpl("https://api.tavily.com/usage", {
            headers: { Authorization: `Bearer ${env.TAVILY_API_KEY}` },
            signal: AbortSignal.any([request.signal, AbortSignal.timeout(4500)]),
          });
          if (!response.ok) return json(503, "usage_unavailable", "Usage is temporarily unavailable.");
          const data = await response.json();
          const account = {};
          for (const field of ["current_plan", "plan_usage", "plan_limit", "paygo_usage", "paygo_limit"]) {
            account[field] = data.account?.[field] ?? null;
          }
          return Response.json({ account, key_usage: data.key?.usage ?? null }, { headers: { "Cache-Control": "no-store" } });
        } catch { return json(503, "usage_unavailable", "Usage is temporarily unavailable."); }
      }
      if (request.method !== "POST") return json(405, "method_not_allowed", "Use POST.");
      const path = new URL(request.url).pathname;
      if (path === "/factcheck") {
        if (!env.FACTCHECK_API_KEY) return json(503, "configuration", "Fact check is not configured.");
        const parsed = await readQuery(request, env);
        if (parsed instanceof Response) return parsed;
        if (!takeFactCheckBurst(parsed.evaluation ? "evaluation" : "production", Math.floor(now().getTime() / 60000))) {
          return json(429, "rate_limited", "Please wait before searching again.", { "Retry-After": "60" });
        }
        try {
          const results = await searchFactChecks(fetchImpl, parsed.query, env.FACTCHECK_API_KEY,
            AbortSignal.any([request.signal, AbortSignal.timeout(factcheckTimeoutMs)]));
          return Response.json({ query: parsed.query, results }, { headers: { "Cache-Control": "no-store" } });
        } catch (error) {
          return error?.name === "TimeoutError" ? json(504, "upstream_timeout", "Fact check request timed out.")
                                                : json(502, "upstream_failed", "Fact check request failed.");
        }
      }
      // The encyclopedia stays off until it measures without new critical errors (spike 16): a disabled
      // route answers like an unknown one, which the app reads as "no encyclopedia".
      if (path === "/wiki" && env.WIKI_ENABLED !== "true") return json(404, "not_found", "Not found.");
      if (path === "/wiki") {
        const parsed = await readQuery(request, env);
        if (parsed instanceof Response) return parsed;
        if (!takeWikiBurst(parsed.evaluation ? "evaluation" : "production", Math.floor(now().getTime() / 60000))) {
          return json(429, "rate_limited", "Please wait before searching again.", { "Retry-After": "60" });
        }
        try {
          const results = await searchWikipedia(fetchImpl, parsed.query, AbortSignal.any([request.signal, AbortSignal.timeout(wikiTimeoutMs)]));
          return Response.json({ query: parsed.query, results }, { headers: { "Cache-Control": "no-store" } });
        } catch (error) {
          return error?.name === "TimeoutError" ? json(504, "upstream_timeout", "Encyclopedia request timed out.")
                                                : json(502, "upstream_failed", "Encyclopedia request failed.");
        }
      }
      // Search lives only at the root: any other path (an old app calling a route this Worker does not
      // serve) must never spend a Tavily credit.
      if (path !== "/") return json(404, "not_found", "Not found.");
      if (!env.TAVILY_API_KEY || !env.SEARCH_BUDGET) return json(503, "configuration", "Search is not configured.");
      const parsed = await readQuery(request, env);
      if (parsed instanceof Response) return parsed;
      const { input, query, evaluation } = parsed;
      const date = now();
      // Calendar-month UTC; changing the reset requires reconciling the provider cycle.
      const period = date.toISOString().slice(0, 7);
      const minute = Math.floor(date.getTime() / 60000);
      const caps = budgetCaps(env);
      let reserved;
      try {
        reserved = await env.SEARCH_BUDGET.prepare(RESERVE_SQL)
          .bind(period, evaluation ? 0 : 1, evaluation ? 1 : 0, minute, caps.production, caps.evaluation, caps.total).first();
      } catch { return json(503, "budget_unavailable", "Search budget is temporarily unavailable."); }
      if (!reserved) {
        let row;
        try { row = await env.SEARCH_BUDGET.prepare("SELECT production, evaluation FROM search_budget WHERE period = ?").bind(period).first(); }
        catch { return json(503, "budget_unavailable", "Search budget is temporarily unavailable."); }
        const quota = row && (evaluation ? row.evaluation >= caps.evaluation : row.production >= caps.production
          || row.production + row.evaluation >= caps.total);
        return quota ? json(429, "quota_exceeded", "Monthly free search budget exhausted.")
                     : json(429, "rate_limited", "Please wait before searching again.", { "Retry-After": "60" });
      }
      // Server-owned policy. Discard client-supplied costs, answer flags, keys and domains.
      const body = {
        query, search_depth: "basic", max_results: 20, include_answer: false, auto_parameters: false,
        include_raw_content: false, include_images: false, include_image_descriptions: false,
        include_usage: true, include_published_date: true, chunks_per_source: 3,
        language: "pt", filter_by_language: true,
        include_domains_mode: "restrict", include_domains: input.query_kind === "factCheck" ? FACT_CHECK_DOMAINS : ALLOWED_DOMAINS,
        topic: input.topic === "news" ? "news" : "general",
      };
      // Preserve the validated geographic/time routing used by the deployed v1 clients.
      // These filters do not change the search credit cost.
      if (body.topic === "general" && input.country === "brazil") body.country = "brazil";
      if (body.topic === "news" && input.time_range === "year") body.time_range = "year";
      // Dates do not change the credit cost; reject invalid values without forwarding them.
      if (typeof input.start_date === "string" && /^\d{4}-\d{2}-\d{2}$/.test(input.start_date) && !Number.isNaN(Date.parse(input.start_date))
          && new Date(input.start_date).toISOString().slice(0, 10) === input.start_date) {
        body.start_date = input.start_date;
      }
      let upstream;
      try {
        upstream = await fetchImpl("https://api.tavily.com/search", {
          method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${env.TAVILY_API_KEY}` },
          body: JSON.stringify(body), signal: AbortSignal.any([request.signal, AbortSignal.timeout(4500)]),
        });
      } catch { return json(502, "upstream_failed", "Search request failed."); }
      // Never refund uncertain attempts: the provider may already have consumed a credit.
      const headers = { "Content-Type": "application/json", "Cache-Control": "no-store" };
      if ([432, 433].includes(upstream.status)) headers["X-Search-Error"] = "quota_exceeded";
      if (upstream.status === 429) headers["X-Search-Error"] = "rate_limited";
      const retry = upstream.headers.get("Retry-After");
      if (retry) headers["Retry-After"] = retry;
      return new Response(upstream.body, { status: upstream.status, headers });
    },
  };
}
export default createWorker();
