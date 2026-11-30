"""Shared Lambda plumbing: environment, cached clients, secrets."""

from __future__ import annotations

import json
import logging
import os
import time
from functools import lru_cache
from typing import Any

import boto3

from crawl2rag.config import SiteList, load_metadata_schema, load_sites_cached

logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO"))


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing environment variable {name}")
    return value


@lru_cache(maxsize=None)
def client(service: str) -> Any:
    return boto3.client(service)


@lru_cache(maxsize=None)
def table(name: str) -> Any:
    return boto3.resource("dynamodb").Table(name)


def sites() -> SiteList:
    return load_sites_cached(env("SITES_CONFIG"))


@lru_cache(maxsize=1)
def metadata_schema() -> dict[str, Any]:
    return load_metadata_schema(env("METADATA_SCHEMA"))


_SECRET_TTL_SECONDS = 300
_secret_cache: dict[str, Any] = {"value": None, "expires": 0.0}


def firecrawl_secret() -> dict[str, str]:
    """{"api_key": ..., "webhook_secret": ...} from Secrets Manager.

    Cached for 5 minutes per container, so a rotated or newly set secret is picked
    up without a redeploy.
    """
    now = time.monotonic()
    if _secret_cache["value"] is None or now >= _secret_cache["expires"]:
        raw = client("secretsmanager").get_secret_value(SecretId=env("FIRECRAWL_SECRET_ARN"))["SecretString"]
        _secret_cache.update(value=json.loads(raw), expires=now + _SECRET_TTL_SECONDS)
    return _secret_cache["value"]
