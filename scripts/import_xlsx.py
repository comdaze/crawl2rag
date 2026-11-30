#!/usr/bin/env python3
"""Generate a sites.yaml from a spreadsheet plus a small rules file.

    pip install openpyxl
    python scripts/import_xlsx.py SITES.xlsx examples/pharma/import_rules.yaml -o examples/pharma/sites.yaml

The rules file names the sheet and columns and the routing rules (which hosts use an
official API, which are China-region, which are licensed). Rows with a URL already
seen are skipped. The output is validated with the same schema the pipeline uses.
"""

from __future__ import annotations

import argparse
import re
import sys
from urllib.parse import urlsplit

import yaml
from _common import ROOT  # noqa: F401  (puts src/ on sys.path)

from crawl2rag.config import SiteList


def host_matches(host: str, patterns: list[str]) -> bool:
    return any(host == p or host.endswith("." + p) for p in patterns)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50].strip("-")


def site_id(name: str, url: str, used: set[str]) -> str:
    base = slug(name) or slug((urlsplit(url).hostname or "site").removeprefix("www."))
    if len(base) < 2:
        base = slug((urlsplit(url).hostname or "site").removeprefix("www."))
    candidate, n = base, 2
    while candidate in used:
        candidate, n = f"{base}-{n}", n + 1
    used.add(candidate)
    return candidate


def build(rows: list[dict], rules: dict) -> tuple[dict, list[str]]:
    cols = rules["columns"]
    sites, notes, used, seen = [], [], set(), set()
    for row in rows:
        url = str(row.get(cols["url"]) or "").strip()
        name = str(row.get(cols["name"]) or "").strip()
        if not url or not name:
            continue
        if url.rstrip("/").lower() in seen:
            notes.append(f"duplicate URL skipped: {name} ({url})")
            continue
        seen.add(url.rstrip("/").lower())
        host = (urlsplit(url).hostname or "").lower()
        priority = str(row.get(cols["priority"]) or "P2").strip()
        raw_category = str(row.get(cols["category"]) or "").strip()
        site = {
            "id": site_id(name, url, used),
            "name": name,
            "url": url,
            "category": rules.get("category_map", {}).get(raw_category, raw_category or "uncategorized"),
            "priority": priority,
            "collector": "firecrawl",
            "schedule": rules.get("schedule_by_priority", {}).get(priority, "monthly"),
        }
        if host_matches(host, rules.get("api_hosts", [])):
            site["collector"] = "api"
        if host_matches(host, rules.get("cn_hosts", [])):
            site["collector"], site["region_group"] = "crawl4ai", "cn"
        if host_matches(host, rules.get("licensed_hosts", [])) or name in rules.get("licensed_names", []):
            site["access"] = "licensed"
        static = {"source_name": name}
        if cols.get("region") and row.get(cols["region"]):
            static["region"] = str(row[cols["region"]]).strip()
        site["static_metadata"] = static
        sites.append(site)
    return {"version": 1, "defaults": rules.get("defaults", {}), "sites": sites}, notes


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("xlsx")
    p.add_argument("rules")
    p.add_argument("-o", "--output", default="-")
    args = p.parse_args()

    from openpyxl import load_workbook

    rules = yaml.safe_load(open(args.rules, encoding="utf-8"))
    sheet = load_workbook(args.xlsx, read_only=True, data_only=True)[rules["sheet"]]
    values = list(sheet.iter_rows(values_only=True))
    header = [str(h).strip() if h is not None else "" for h in values[0]]
    rows = [dict(zip(header, r)) for r in values[1:]]

    data, notes = build(rows, rules)
    SiteList.model_validate(data)  # fail before writing anything invalid
    text = rules.get("header", "") + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)
    if args.output == "-":
        sys.stdout.write(text)
    else:
        open(args.output, "w", encoding="utf-8").write(text)
    for note in notes:
        print(note, file=sys.stderr)
    print(f"{len(data['sites'])} site(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
