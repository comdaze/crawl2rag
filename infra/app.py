#!/usr/bin/env python3
"""CDK entry point. Validates the site list before synthesizing anything."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

import aws_cdk as cdk  # noqa: E402

from crawl2rag.config import load_metadata_schema, load_sites  # noqa: E402
from infra.stack import Crawl2RagStack  # noqa: E402

app = cdk.App()
sites_file = app.node.try_get_context("sites_config") or "config/sites.example.yaml"
schema_file = app.node.try_get_context("metadata_schema") or "config/metadata_schema.example.json"
load_sites(ROOT / sites_file)  # raises on an invalid site list
load_metadata_schema(ROOT / schema_file)

Crawl2RagStack(
    app,
    app.node.try_get_context("stack_name") or "Crawl2Rag",
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=os.environ.get("CDK_DEFAULT_REGION")),
)
app.synth()
