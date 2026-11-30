import os
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from crawl2rag.config import SiteList, load_metadata_schema, load_sites
from crawl2rag.versioning import TABLE_DEFINITION, VersionStore

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "my-bucket"
REGION = "us-east-1"


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    # Never touch a real account from tests.
    for key, value in {
        "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": REGION, "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def schema() -> dict:
    return load_metadata_schema(ROOT / "config/metadata_schema.example.json")


@pytest.fixture
def sites() -> SiteList:
    return load_sites(ROOT / "config/sites.example.yaml")


@pytest.fixture
def aws():
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        table = boto3.resource("dynamodb", region_name=REGION).create_table(TableName="versions", **TABLE_DEFINITION)
        yield {"s3": s3, "table": table, "store": VersionStore(table)}
