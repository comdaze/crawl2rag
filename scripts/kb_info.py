#!/usr/bin/env python3
"""Print the knowledge base identifiers needed to connect it to AWS Quick.

    python scripts/kb_info.py

Reads only the local, git-ignored .env written by scripts/create_kb.py and prints to the
terminal. It never writes a file. See docs/quick-integration.md.
"""

import sys

from _common import ROOT, load_env

load_env()

import os  # noqa: E402


def main() -> None:
    if not (ROOT / ".env").exists():
        sys.exit("no .env found: run scripts/create_kb.py first")
    values = {name: os.environ.get(name, "") for name in ("KB_ARN", "KB_ID", "DATA_SOURCE_ID", "AWS_DEFAULT_REGION")}
    missing = [k for k, v in values.items() if not v]
    if missing:
        sys.exit(f"missing in .env: {', '.join(missing)} (re-run scripts/create_kb.py)")
    region = values["AWS_DEFAULT_REGION"]
    if region not in values["KB_ARN"]:
        sys.exit("KB_ARN and AWS_DEFAULT_REGION in .env disagree; re-run scripts/create_kb.py")
    print(f"Knowledge base ARN : {values['KB_ARN']}")
    print(f"Knowledge base ID  : {values['KB_ID']}")
    print(f"Data source ID     : {values['DATA_SOURCE_ID']}")
    print(f"Region             : {region}")
    print("\nPaste the ARN into Quick: Manage account > AWS Resources > Bedrock (see docs/quick-integration.md).")


if __name__ == "__main__":
    main()
