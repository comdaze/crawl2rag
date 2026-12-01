#!/usr/bin/env python3
"""Local search page for the crawl2rag knowledge base, used in the demo video.
    demo/.venv/bin/python demo/search_ui/server.py [--port 8765] [--profile global]
Reads KB_ID, BUCKET_NAME and AWS_DEFAULT_REGION from the repo's git-ignored .env (written by
scripts/create_kb.py) and listens on 127.0.0.1 only. Filters are built here from a fixed set of
fields; the browser never sends raw filter JSON.
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
MAX_BODY = 4096
FACETS = ("agency", "category")


def load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        sys.exit("missing .env; run scripts/create_kb.py first (see README)")
    for line in env.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def clean(text: str) -> str:
    """Markdown chunk -> readable plain text."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}(#{1,6}|[-*+]|\d+\.)\s+", "", text, flags=re.M)
    text = re.sub(r"[*_`>|]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def build_filter(req: dict) -> dict | None:
    conds = []
    for key in FACETS:
        value = req.get(key)
        if value:
            if not isinstance(value, str) or len(value) > 200:
                raise ValueError(key)
            conds.append({"equals": {"key": key, "value": value}})
    since = req.get("since")
    if since:
        n = int(date.fromisoformat(since).strftime("%Y%m%d"))
        conds.append({"greaterThanOrEquals": {"key": "publish_date", "value": n}})
    if req.get("current_only"):
        conds.append({"equals": {"key": "status", "value": "current"}})
    if not conds:
        return None
    return conds[0] if len(conds) == 1 else {"andAll": conds}


class KB:
    def __init__(self, profile: str | None):
        session = boto3.Session(profile_name=profile, region_name=os.environ.get("AWS_DEFAULT_REGION"))
        self.rt = session.client("bedrock-agent-runtime")
        self.s3 = session.client("s3")
        self.kb_id = os.environ["KB_ID"]
        self.bucket = os.environ["BUCKET_NAME"]
        self.region = session.region_name
        self._facets, self._facets_at, self._lock = None, 0.0, threading.Lock()

    def facets(self) -> dict:
        """Distinct facet values of the current versions, read from the kb/ sidecars."""
        with self._lock:
            if self._facets is None or time.time() - self._facets_at > 300:
                values = {k: set() for k in FACETS}
                docs = 0
                for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix="kb/"):
                    for obj in page.get("Contents", []):
                        if not obj["Key"].endswith(".metadata.json"):
                            continue
                        docs += 1
                        attrs = json.loads(self.s3.get_object(Bucket=self.bucket, Key=obj["Key"])["Body"].read())
                        for k in FACETS:
                            v = attrs.get("metadataAttributes", {}).get(k, {}).get("value", {}).get("stringValue")
                            if v:
                                values[k].add(v)
                self._facets = {k: sorted(v) for k, v in values.items()} | {"documents": docs}
                self._facets_at = time.time()
            return self._facets

    def retrieve(self, req: dict) -> dict:
        query = req.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 1000:
            raise ValueError("query")
        n = int(req.get("n") or 5)
        if not 1 <= n <= 10:
            raise ValueError("n")
        flt = build_filter(req)
        cfg = {"numberOfResults": n} | ({"filter": flt} if flt else {})
        t0 = time.time()
        resp = self.rt.retrieve(knowledgeBaseId=self.kb_id, retrievalQuery={"text": query.strip()},
                                retrievalConfiguration={"managedSearchConfiguration": cfg})
        took = int((time.time() - t0) * 1000)
        results = []
        for r in resp.get("retrievalResults", []):
            md = r.get("metadata", {})
            results.append({
                "score": r.get("score"),
                "text": clean(r.get("content", {}).get("text", ""))[:12000],
                "title": md.get("title") or md.get("site_id"),
                "agency": md.get("agency"), "category": md.get("category"),
                "source_url": md.get("source_url"), "status": md.get("status"),
                "version": md.get("kb_version"), "doc_number": md.get("doc_number"),
                "publish_date": md.get("publish_date"), "crawl_date": md.get("crawl_date"),
                "uri": r.get("location", {}).get("s3Location", {}).get("uri"),
            })
        return {"took_ms": took, "filter": flt, "results": results}


def make_handler(kb: KB, port: int):
    page = (HERE / "index.html").read_bytes()
    # Loopback binding alone does not stop DNS rebinding: a page on another origin can
    # resolve its own name to 127.0.0.1. Accept only these Host values, and on POST
    # require JSON and a same-origin (or absent) Origin header.
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}

    class Handler(BaseHTTPRequestHandler):
        def _trusted(self, post: bool) -> bool:
            if self.headers.get("Host") not in hosts:
                return False
            if post:
                origin = self.headers.get("Origin")
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if (origin is not None and origin not in origins) or ctype != "application/json":
                    return False
            return True

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False, default=float).encode())

        def do_GET(self):  # noqa: N802
            if not self._trusted(post=False):
                return self._json(403, {"error": "forbidden"})
            if self.path in ("/", "/index.html"):
                return self._send(200, page, "text/html; charset=utf-8")
            if self.path == "/api/info":
                return self._json(200, {"kb_id": kb.kb_id, "region": kb.region, **kb.facets()})
            self._json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if not self._trusted(post=True):
                return self._json(403, {"error": "forbidden"})
            if self.path != "/api/retrieve":
                return self._json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                return self._json(411, {"error": "Content-Length required"})
            if not 0 < length <= MAX_BODY:
                return self._json(413 if length > MAX_BODY else 400, {"error": "bad request size"})
            try:
                req = json.loads(self.rfile.read(length) or b"{}")
                return self._json(200, kb.retrieve(req))
            except (ValueError, TypeError) as e:
                return self._json(400, {"error": f"invalid {e}"})
            except Exception as e:  # noqa: BLE001 - report AWS errors to the local page
                self.log_error("retrieve failed: %s", e)
                return self._json(502, {"error": type(e).__name__})

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    args = ap.parse_args()
    load_env()
    kb = KB(args.profile)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(kb, args.port))
    print(f"crawl2rag search: http://127.0.0.1:{args.port}  (knowledge base {kb.kb_id}, {kb.region})")
    server.serve_forever()


if __name__ == "__main__":
    main()
