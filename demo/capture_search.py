#!/usr/bin/env python3
"""Record the real Retrieve responses that the search scene of the demo video replays.
    demo/.venv/bin/python demo/capture_search.py [--profile global]
Runs the query and the filtered query from SEARCH in demo/storyboard.py against the knowledge
base in .env, through the same code as demo/search_ui/server.py, and writes
demo/.cache/search_demo.json. Run it again after the knowledge base content changes.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "search_ui")]
import server  # noqa: E402
from storyboard import SEARCH  # noqa: E402

OUT = HERE / ".cache" / "search_demo.json"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "global"))
    args = ap.parse_args()
    server.load_env()
    kb = server.KB(args.profile)
    info = {"kb_id": kb.kb_id, "region": kb.region, **kb.facets()}
    base = {"query": SEARCH["query"], "n": SEARCH["n"]}
    first = kb.retrieve(base)
    second = kb.retrieve(base | {"agency": SEARCH["agency"]})
    if SEARCH["agency"] not in info["agency"]:
        sys.exit(f"agency {SEARCH['agency']!r} not in the knowledge base facets: {info['agency']}")
    data = {"captured": datetime.now(timezone.utc).isoformat(), "search": SEARCH, "info": info,
            "first": first, "second": second}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=float))
    for name, r in (("all", first), (SEARCH["agency"], second)):
        print(f"== {name}: {len(r['results'])} results, {r['took_ms']} ms, filter {json.dumps(r['filter'])}")
        for x in r["results"]:
            print(f"  {x['score']:.3f}  {x['agency']} | {x['title'][:70]} | {x['text'][:110]}")
    print(f"wrote {OUT.relative_to(HERE.parent)}")


if __name__ == "__main__":
    main()
