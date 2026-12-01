import json

import pytest

from crawl2rag import layout, sidecar
from crawl2rag.collectors.base import Page
from crawl2rag.storage import RawWriter
from tests.conftest import BUCKET


def test_typed_attributes(schema):
    doc = sidecar.build_sidecar(
        {"title": "T", "topics": ["gmp", ""], "publish_date": "2025年3月1日", "kb_version": 2,
         "access": "public", "status": "bogus", "empty": "", "flag": True, "site_id": "s"},
        schema,
    )
    attrs = doc["metadataAttributes"]
    assert attrs["title"] == {"value": {"type": "STRING", "stringValue": "T"}, "includeForEmbedding": True}
    assert attrs["topics"]["value"] == {"type": "STRING_LIST", "stringListValue": ["gmp"]}
    assert attrs["publish_date"]["value"] == {"type": "NUMBER", "numberValue": 20250301}
    assert attrs["kb_version"]["value"] == {"type": "NUMBER", "numberValue": 2}
    assert attrs["flag"]["value"] == {"type": "BOOLEAN", "booleanValue": True}
    assert attrs["site_id"]["includeForEmbedding"] is False
    assert "status" not in attrs  # not in the enum
    assert "empty" not in attrs


def test_round_trip(schema):
    plain = {"title": "T", "topics": ["a"], "crawl_date": 20260102}
    assert sidecar.read_sidecar(sidecar.build_sidecar(plain, schema)) == plain


def test_size_limit(schema):
    big = {f"k{i}": "x" * 400 for i in range(40)}
    with pytest.raises(ValueError, match="maximum is"):
        sidecar.build_sidecar(big, schema)


def test_extraction_schema_strips_pipeline_fields(schema):
    ext = sidecar.extraction_schema(schema)
    assert "title" in ext["properties"] and "doc_status" in ext["properties"]
    assert "status" not in ext["properties"]  # lifecycle status is pipeline-only
    assert "source_url" not in ext["properties"] and "content_hash" not in ext["properties"]
    assert not any(k.startswith("x-") for spec in ext["properties"].values() for k in spec)


def test_sidecar_lives_next_to_markdown(aws, schema, sites):
    key = RawWriter(aws["s3"], BUCKET, schema).write(
        sites.get("example-docs"), Page(url="https://example.com/docs/a?b=1", markdown="# x"), "test")
    assert key.startswith("raw/example-docs/") and key.endswith(".md")
    meta = aws["s3"].get_object(Bucket=BUCKET, Key=f"{key}.metadata.json")
    assert "metadataAttributes" in json.loads(meta["Body"].read())


def test_slug_is_stable_and_safe():
    a = layout.doc_slug("https://Example.com:443/Docs/../Docs/A b#frag")
    assert a == layout.doc_slug("https://example.com/Docs/A%20b")
    assert all(c.isalnum() or c in "-._" for c in a)


def test_same_page_is_written_once(aws, schema, sites):
    writer = RawWriter(aws["s3"], BUCKET, schema)
    site = sites.get("example-docs")
    page = Page(url="https://example.com/docs/a", markdown="# x", change_status="same")
    assert writer.write(site, page, "test") is not None  # not stored yet: write it
    assert writer.write(site, page, "test") is None  # stored and unchanged: skip


def test_static_metadata_overrides_extracted(aws, schema, sites):
    site = sites.get("example-docs")  # static_metadata: agency Example Org, region global
    page = Page(url="https://example.com/docs/b", markdown="# x",
                extracted={"agency": "Example Organization, Inc.", "title": "B"})
    key = RawWriter(aws["s3"], BUCKET, schema).write(site, page, "test")
    attrs = sidecar.read_sidecar(json.loads(aws["s3"].get_object(Bucket=BUCKET, Key=f"{key}.metadata.json")["Body"].read()))
    assert attrs["agency"] == "Example Org"  # the site list wins
    assert attrs["title"] == "B"  # fields the site list does not set still come from extraction


def test_licensed_site_is_never_written(aws, schema, sites):
    site = sites.get("example-paywalled")
    page = Page(url=f"{site.url}doc", markdown="# paywalled")
    assert RawWriter(aws["s3"], BUCKET, schema).write(site, page, "test") is None
    assert "Contents" not in aws["s3"].list_objects_v2(Bucket=BUCKET, Prefix=layout.RAW_PREFIX)
