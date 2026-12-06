// Search API for the crawl2rag knowledge base, deployed on Amplify Gen 3 (Node.js adapter).
// Port of demo/search_ui/server.py. Amplify serves public/ and sends /api/* here.
//
//   GET  /api/info      knowledge base id, region, facet values (agency, category), lifecycle on/off
//   POST /api/retrieve  {query, n, agency, category, since, current_only} -> Retrieve results
//   GET  /api/lifecycle/summary                 documents and versions per site, by status
//   GET  /api/lifecycle/changes?days=&site=&event=  change log, newest first (days 1-90)
//   GET  /api/lifecycle/history?doc_key=        every version of one document
//   GET  /api/lifecycle/diff?doc_key=&from=&to=  line diff between two versions' Markdown
//
// Configuration (environment): KB_ID, KB_BUCKET, KB_REGION, and for the lifecycle endpoints
// VERSIONS_TABLE and CHANGES_TABLE (DynamoDB tables of the crawl2rag stack; without them those
// endpoints answer 404). On Amplify they come from the `crawl2rag_kb` custom integration; AWS
// credentials come from the environment's IAM role.
// Filters are built here from a fixed set of fields; the browser never sends raw filter JSON.
//
// Local run (serves public/ too, listens on 127.0.0.1 only): see package.json "dev".
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { BedrockAgentRuntimeClient, RetrieveCommand } from "@aws-sdk/client-bedrock-agent-runtime";
import { GetObjectCommand, S3Client, paginateListObjectsV2 } from "@aws-sdk/client-s3";
import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { DynamoDBDocumentClient, paginateQuery, paginateScan } from "@aws-sdk/lib-dynamodb";
import { structuredPatch } from "diff";

const KB_ID = process.env.KB_ID;
const BUCKET = process.env.KB_BUCKET;
const REGION = process.env.KB_REGION || process.env.AWS_REGION;
if (!KB_ID || !BUCKET || !REGION) throw new Error("KB_ID, KB_BUCKET and KB_REGION must be set");
const VERSIONS_TABLE = process.env.VERSIONS_TABLE;
const CHANGES_TABLE = process.env.CHANGES_TABLE;
const LIFECYCLE = Boolean(VERSIONS_TABLE && CHANGES_TABLE);

const LOCAL = process.env.LOCAL === "1";
const HOST = process.env.HOST ?? "127.0.0.1";
const PORT = Number(process.env.PORT ?? 8765);
const MAX_BODY = 4096;
const FACETS = ["agency", "category"];
const FACET_TTL_MS = 300_000;

const rt = new BedrockAgentRuntimeClient({ region: REGION });
const s3 = new S3Client({ region: REGION });
const ddb = LIFECYCLE ? DynamoDBDocumentClient.from(new DynamoDBClient({ region: REGION })) : null;

class BadRequest extends Error {}

/** Markdown chunk -> readable plain text. */
function clean(text) {
  return text
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/^\s{0,3}(#{1,6}|[-*+]|\d+\.)\s+/gm, "")
    .replace(/[*_`>|]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function buildFilter(req) {
  const conds = [];
  for (const key of FACETS) {
    const value = req[key];
    if (value) {
      if (typeof value !== "string" || value.length > 200) throw new BadRequest(key);
      conds.push({ equals: { key, value } });
    }
  }
  if (req.since) {
    const m = typeof req.since === "string" && /^(\d{4})-(\d{2})-(\d{2})$/.exec(req.since);
    const d = m && new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    if (!d || d.getUTCMonth() !== +m[2] - 1 || d.getUTCDate() !== +m[3]) throw new BadRequest("since");
    conds.push({ greaterThanOrEquals: { key: "publish_date", value: Number(m[1] + m[2] + m[3]) } });
  }
  if (req.current_only) conds.push({ equals: { key: "status", value: "current" } });
  if (!conds.length) return null;
  return conds.length === 1 ? conds[0] : { andAll: conds };
}

// Distinct facet values of the current versions, read from the kb/ sidecars, cached 5 minutes.
let facetCache = null;
let facetAt = 0;
let facetLoad = null;

async function loadFacets() {
  const keys = [];
  for await (const page of paginateListObjectsV2({ client: s3 }, { Bucket: BUCKET, Prefix: "kb/" })) {
    for (const obj of page.Contents ?? []) if (obj.Key.endsWith(".metadata.json")) keys.push(obj.Key);
  }
  const values = Object.fromEntries(FACETS.map((k) => [k, new Set()]));
  for (let i = 0; i < keys.length; i += 8) {
    await Promise.all(keys.slice(i, i + 8).map(async (Key) => {
      const resp = await s3.send(new GetObjectCommand({ Bucket: BUCKET, Key }));
      const attrs = JSON.parse(await resp.Body.transformToString());
      for (const k of FACETS) {
        const v = attrs?.metadataAttributes?.[k]?.value?.stringValue;
        if (v) values[k].add(v);
      }
    }));
  }
  return { ...Object.fromEntries(FACETS.map((k) => [k, [...values[k]].sort()])), documents: keys.length };
}

async function facets() {
  if (facetCache && Date.now() - facetAt < FACET_TTL_MS) return facetCache;
  facetLoad ??= loadFacets()
    .then((f) => { facetCache = f; facetAt = Date.now(); return f; })
    .finally(() => { facetLoad = null; });
  return facetLoad;
}

async function retrieve(req) {
  if (!req || typeof req !== "object" || Array.isArray(req)) throw new BadRequest("body");
  const query = req.query;
  if (typeof query !== "string" || !query.trim() || query.length > 1000) throw new BadRequest("query");
  const n = req.n === undefined || req.n === null || req.n === "" || req.n === 0 ? 5 : Number(req.n);
  if (!Number.isInteger(n) || n < 1 || n > 10) throw new BadRequest("n");
  const filter = buildFilter(req);
  const cfg = { numberOfResults: n, ...(filter ? { filter } : {}) };
  const t0 = Date.now();
  const resp = await rt.send(new RetrieveCommand({
    knowledgeBaseId: KB_ID,
    retrievalQuery: { text: query.trim() },
    retrievalConfiguration: { managedSearchConfiguration: cfg },
  }));
  const took = Date.now() - t0;
  const results = (resp.retrievalResults ?? []).map((r) => {
    const md = r.metadata ?? {};
    return {
      score: r.score,
      text: clean(r.content?.text ?? "").slice(0, 12000),
      title: md.title || md.site_id,
      agency: md.agency, category: md.category,
      source_url: md.source_url, status: md.status,
      version: md.kb_version, doc_number: md.doc_number, doc_key: md.doc_key,
      publish_date: md.publish_date, crawl_date: md.crawl_date,
      uri: r.location?.s3Location?.uri,
    };
  });
  return { took_ms: took, filter, results };
}

// ---- document lifecycle ------------------------------------------------------------------
const LIVE = new Set(["current", "draft"]);
const EVENTS = new Set(["created", "updated", "reappeared", "withdrawn"]);
const SITE_ID = /^[a-z0-9][a-z0-9-]{1,62}$/;
const DOC_KEY = /^[a-z0-9][a-z0-9-]{1,62}\/[A-Za-z0-9._-]{1,200}$/;
const MAX_DAYS = 90;
const MAX_EVENTS = 500;
const MAX_TEXT_BYTES = 3 * 1024 * 1024;
const MAX_DIFF_LINES = 4000;
const SUMMARY_TTL_MS = 60_000;

function param(url, name, re) {
  const v = url.searchParams.get(name);
  if (v === null || v === "") return "";
  if (v.length > 300 || (re && !re.test(v))) throw new BadRequest(name);
  return v;
}
function intParam(url, name, lo, hi, dflt) {
  const raw = url.searchParams.get(name);
  if (raw === null || raw === "") {
    if (dflt === undefined) throw new BadRequest(name);
    return dflt;
  }
  const n = Number(raw);
  if (!Number.isInteger(n) || n < lo || n > hi) throw new BadRequest(name);
  return n;
}

// Documents and versions per site, from a scan of the versions table (cached a minute).
// A document's state is the status of its newest version.
let summaryCache = null;
let summaryAt = 0;
let summaryLoad = null;
async function loadSummary() {
  const docs = new Map();
  const sites = new Map();
  const site = (id) => {
    if (!sites.has(id)) sites.set(id, { site_id: id, documents: 0, current: 0, draft: 0, withdrawn: 0, versions: 0, superseded_versions: 0, last_change: null });
    return sites.get(id);
  };
  for await (const page of paginateScan({ client: ddb }, {
    TableName: VERSIONS_TABLE,
    ProjectionExpression: "doc_key, version, #s, created_at, status_changed_at",
    ExpressionAttributeNames: { "#s": "status" },
  })) {
    for (const it of page.Items ?? []) {
      const s = site(it.doc_key.split("/")[0]);
      s.versions += 1;
      if (it.status === "superseded") s.superseded_versions += 1;
      const at = it.status_changed_at || it.created_at || null;
      if (at && (!s.last_change || at > s.last_change)) s.last_change = at;
      const prev = docs.get(it.doc_key);
      if (!prev || Number(it.version) > Number(prev.version)) docs.set(it.doc_key, it);
    }
  }
  for (const [key, it] of docs) {
    const s = site(key.split("/")[0]);
    s.documents += 1;
    if (it.status in { current: 1, draft: 1, withdrawn: 1 }) s[it.status] += 1;
  }
  const list = [...sites.values()].sort((a, b) => a.site_id.localeCompare(b.site_id));
  const totals = list.reduce((t, s) => {
    for (const k of ["documents", "current", "draft", "withdrawn", "versions", "superseded_versions"]) t[k] += s[k];
    return t;
  }, { documents: 0, current: 0, draft: 0, withdrawn: 0, versions: 0, superseded_versions: 0 });
  return { generated_at: new Date().toISOString(), totals, sites: list };
}
async function summary() {
  if (summaryCache && Date.now() - summaryAt < SUMMARY_TTL_MS) return summaryCache;
  summaryLoad ??= loadSummary()
    .then((x) => { summaryCache = x; summaryAt = Date.now(); return x; })
    .finally(() => { summaryLoad = null; });
  return summaryLoad;
}

function utcDays(n) {
  const out = [];
  const now = Date.now();
  for (let i = 0; i < n; i++) out.push(new Date(now - i * 86_400_000).toISOString().slice(0, 10));
  return out;
}
async function changes(url) {
  const days = intParam(url, "days", 1, MAX_DAYS, 7);
  const site = param(url, "site", SITE_ID);
  const event = param(url, "event");
  if (event && !EVENTS.has(event)) throw new BadRequest("event");
  const perDay = [];
  const list = utcDays(days);
  for (let i = 0; i < list.length; i += 10) {
    perDay.push(...await Promise.all(list.slice(i, i + 10).map(async (day) => {
      const items = [];
      for await (const page of paginateQuery({ client: ddb }, {
        TableName: CHANGES_TABLE, KeyConditionExpression: "#d = :d",
        ExpressionAttributeNames: { "#d": "day" }, ExpressionAttributeValues: { ":d": day }, ScanIndexForward: false,
      })) items.push(...(page.Items ?? []));
      return items;
    })));
  }
  let events = perDay.flat()
    .filter((e) => (!site || e.site_id === site) && (!event || e.event === event))
    .sort((a, b) => (a.sk < b.sk ? 1 : -1));
  const total = events.length;
  events = events.slice(0, MAX_EVENTS).map((e) => ({
    at: e.at, doc_key: e.doc_key, site_id: e.site_id, version: Number(e.version),
    previous_version: e.previous_version === undefined ? null : Number(e.previous_version),
    event: e.event, reason: e.reason, title: e.title ?? null, source_url: e.source_url ?? null,
  }));
  return { days, total, truncated: total > events.length, events };
}

async function versions(docKey) {
  const items = [];
  for await (const page of paginateQuery({ client: ddb }, {
    TableName: VERSIONS_TABLE, KeyConditionExpression: "doc_key = :k", ExpressionAttributeValues: { ":k": docKey },
  })) items.push(...(page.Items ?? []));
  return items.sort((a, b) => Number(b.version) - Number(a.version));
}
async function history(url) {
  const docKey = param(url, "doc_key", DOC_KEY);
  if (!docKey) throw new BadRequest("doc_key");
  const items = await versions(docKey);
  if (!items.length) return null;
  const pick = (k) => items.find((it) => it[k])?.[k] ?? null;
  return {
    doc_key: docKey, title: pick("title"), source_url: pick("source_url"),
    versions: items.map((it) => ({
      version: Number(it.version), status: it.status,
      created_at: it.created_at ?? null, status_changed_at: it.status_changed_at ?? null,
      reason: it.reason ?? null, retire_reason: it.retire_reason ?? null,
      crawl_date: it.crawl_date === undefined ? null : Number(it.crawl_date),
      content_hash: String(it.content_hash ?? "").slice(0, 12), collector: it.collector ?? null,
      supersedes: it.supersedes === undefined ? null : Number(it.supersedes),
      superseded_by: it.superseded_by === undefined ? null : Number(it.superseded_by),
    })),
  };
}

// Where a version's Markdown is: kb/ while it is live, archive/ once it left the knowledge base.
function textKey(docKey, it) {
  const n = String(Number(it.version)).padStart(4, "0");
  const key = LIVE.has(it.status) ? (it.kb_key || `kb/${docKey}/v${n}.md`)
    : (it.archived_key || `archive/${docKey}/v${n}/document.md`);
  if (!key.startsWith(`kb/${docKey}/`) && !key.startsWith(`archive/${docKey}/`)) throw new Error("unexpected object key");
  return key;
}
async function readText(key) {
  try {
    const resp = await s3.send(new GetObjectCommand({ Bucket: BUCKET, Key: key }));
    if ((resp.ContentLength ?? 0) > MAX_TEXT_BYTES) return { tooLarge: true };
    return { text: await resp.Body.transformToString("utf-8") };
  } catch (e) {
    if (e?.name === "NoSuchKey") return { missing: true };
    throw e;
  }
}
async function diff(url) {
  const docKey = param(url, "doc_key", DOC_KEY);
  if (!docKey) throw new BadRequest("doc_key");
  const from = intParam(url, "from", 1, 1_000_000);
  const to = intParam(url, "to", 1, 1_000_000);
  if (from === to) throw new BadRequest("to");
  const items = await versions(docKey);
  const a = items.find((it) => Number(it.version) === from);
  const b = items.find((it) => Number(it.version) === to);
  if (!a || !b) return null;
  const [ta, tb] = await Promise.all([readText(textKey(docKey, a)), readText(textKey(docKey, b))]);
  const unavailable = [ta.missing && from, tb.missing && to].filter(Boolean);
  if (unavailable.length) return { from, to, unavailable };
  if (ta.tooLarge || tb.tooLarge) return { from, to, too_large: true };
  const patch = structuredPatch(`v${from}`, `v${to}`, ta.text, tb.text, "", "", { context: 3 });
  let added = 0, removed = 0, shown = 0, truncated = false;
  const hunks = [];
  for (const h of patch.hunks) {
    for (const l of h.lines) { if (l[0] === "+") added += 1; else if (l[0] === "-") removed += 1; }
    if (shown >= MAX_DIFF_LINES) { truncated = true; continue; }
    const lines = h.lines.slice(0, MAX_DIFF_LINES - shown);
    if (lines.length < h.lines.length) truncated = true;
    shown += lines.length;
    hunks.push({ old_start: h.oldStart, old_lines: h.oldLines, new_start: h.newStart, new_lines: h.newLines, lines });
  }
  return { from, to, added, removed, identical: patch.hunks.length === 0, truncated, hunks };
}

async function lifecycle(url) {
  const path = url.pathname;
  if (path === "/api/lifecycle/summary") return summary();
  if (path === "/api/lifecycle/changes") return changes(url);
  if (path === "/api/lifecycle/history") return history(url);
  if (path === "/api/lifecycle/diff") return diff(url);
  return undefined;
}

function send(res, code, body, ctype = "application/json; charset=utf-8") {
  res.writeHead(code, {
    "Content-Type": ctype,
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
  });
  res.end(body);
}
const json = (res, code, obj) => send(res, code, JSON.stringify(obj));

// Reads at most MAX_BODY bytes; returns null when the body is larger.
async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) return null;
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

// The browser only calls this API same-origin. Refuse cross-site requests: require a JSON
// body on POST (a cross-origin JSON POST needs a CORS preflight this server never grants),
// an Origin matching the requested host when one is sent, and no cross-site fetch metadata.
// Locally, also accept only loopback Host values, since loopback binding alone does not stop
// DNS rebinding.
function trusted(req, post) {
  const host = req.headers.host;
  if (LOCAL && host !== `127.0.0.1:${PORT}` && host !== `localhost:${PORT}`) return false;
  if (req.headers["sec-fetch-site"] === "cross-site") return false;
  if (!post) return true;
  const origin = req.headers.origin;
  if (origin !== undefined) {
    try { if (new URL(origin).host !== host) return false; } catch { return false; }
  }
  const ctype = (req.headers["content-type"] ?? "").split(";")[0].trim().toLowerCase();
  return ctype === "application/json";
}

async function handle(req, res) {
  const url = new URL(req.url, "http://localhost");
  const path = url.pathname;
  if (req.method === "GET") {
    if (!trusted(req, false)) return json(res, 403, { error: "forbidden" });
    if (path === "/api/info") return json(res, 200, { kb_id: KB_ID, region: REGION, lifecycle: LIFECYCLE, ...(await facets()) });
    if (path.startsWith("/api/lifecycle/")) {
      if (!LIFECYCLE) return json(res, 404, { error: "lifecycle not configured" });
      const out = await lifecycle(url);
      return out === undefined || out === null ? json(res, 404, { error: "not found" }) : json(res, 200, out);
    }
    if (LOCAL && (path === "/" || path === "/index.html" || path === "/app.js" || path === "/lifecycle.js")) {
      const file = path === "/" ? "index.html" : path.slice(1);
      const body = await readFile(new URL(`./public/${file}`, import.meta.url), "utf8");
      return send(res, 200, body, file.endsWith(".js") ? "text/javascript; charset=utf-8" : "text/html; charset=utf-8");
    }
    return json(res, 404, { error: "not found" });
  }
  if (req.method === "POST") {
    if (!trusted(req, true)) return json(res, 403, { error: "forbidden" });
    if (path !== "/api/retrieve") return json(res, 404, { error: "not found" });
    const raw = await readBody(req);
    if (raw === null) return json(res, 413, { error: "bad request size" });
    if (!raw) return json(res, 400, { error: "bad request size" });
    let body;
    try { body = JSON.parse(raw); } catch { return json(res, 400, { error: "invalid json" }); }
    return json(res, 200, await retrieve(body));
  }
  return json(res, 405, { error: "method not allowed" });
}

createServer((req, res) => {
  handle(req, res).catch((e) => {
    if (e instanceof BadRequest) return json(res, 400, { error: `invalid ${e.message}` });
    console.error("request failed:", e?.name, e?.message);  // runtime log; the page gets the error name only
    if (!res.headersSent) json(res, 502, { error: e?.name ?? "Error" });
  });
}).listen(PORT, HOST, () => {
  console.log(`crawl2rag search API on http://${HOST}:${PORT} (knowledge base ${KB_ID}, ${REGION})`);
});
