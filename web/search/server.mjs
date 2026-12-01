// Search API for the crawl2rag knowledge base, deployed on Amplify Gen 3 (Node.js adapter).
// Port of demo/search_ui/server.py. Amplify serves public/ and sends /api/* here.
//
//   GET  /api/info      knowledge base id, region and facet values (agency, category)
//   POST /api/retrieve  {query, n, agency, category, since, current_only} -> Retrieve results
//
// Configuration (environment): KB_ID, KB_BUCKET, KB_REGION. On Amplify they come from the
// `crawl2rag_kb` custom integration; AWS credentials come from the environment's IAM role.
// Filters are built here from a fixed set of fields; the browser never sends raw filter JSON.
//
// Local run (serves public/ too, listens on 127.0.0.1 only): see package.json "dev".
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { BedrockAgentRuntimeClient, RetrieveCommand } from "@aws-sdk/client-bedrock-agent-runtime";
import { GetObjectCommand, S3Client, paginateListObjectsV2 } from "@aws-sdk/client-s3";

const KB_ID = process.env.KB_ID;
const BUCKET = process.env.KB_BUCKET;
const REGION = process.env.KB_REGION || process.env.AWS_REGION;
if (!KB_ID || !BUCKET || !REGION) throw new Error("KB_ID, KB_BUCKET and KB_REGION must be set");

const LOCAL = process.env.LOCAL === "1";
const HOST = process.env.HOST ?? "127.0.0.1";
const PORT = Number(process.env.PORT ?? 8765);
const MAX_BODY = 4096;
const FACETS = ["agency", "category"];
const FACET_TTL_MS = 300_000;

const rt = new BedrockAgentRuntimeClient({ region: REGION });
const s3 = new S3Client({ region: REGION });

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
      version: md.kb_version, doc_number: md.doc_number,
      publish_date: md.publish_date, crawl_date: md.crawl_date,
      uri: r.location?.s3Location?.uri,
    };
  });
  return { took_ms: took, filter, results };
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
  const path = new URL(req.url, "http://localhost").pathname;
  if (req.method === "GET") {
    if (!trusted(req, false)) return json(res, 403, { error: "forbidden" });
    if (path === "/api/info") return json(res, 200, { kb_id: KB_ID, region: REGION, ...(await facets()) });
    if (LOCAL && (path === "/" || path === "/index.html" || path === "/app.js")) {
      const file = path === "/app.js" ? "app.js" : "index.html";
      const body = await readFile(new URL(`./public/${file}`, import.meta.url), "utf8");
      return send(res, 200, body, file === "app.js" ? "text/javascript; charset=utf-8" : "text/html; charset=utf-8");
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
