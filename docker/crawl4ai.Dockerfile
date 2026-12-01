# Crawl4AI collector image for ECS Fargate (linux/arm64, Graviton).
# Adapted from sample-crawl4ai-bedrock-knowledge-base/Dockerfile (MIT-0,
# Copyright Amazon.com, Inc. or its affiliates). Same pinned base image (ECR Public
# mirror of the official python image) and non-root user.
FROM public.ecr.aws/docker/library/python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

ARG SITES_FILE=config/sites.example.yaml
ARG SCHEMA_FILE=config/metadata_schema.example.json

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONPATH=/app/src

WORKDIR /app
COPY requirements-lambda.txt .
# libatomic1: Playwright's bundled Node driver needs it on arm64 (missing from -slim).
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
# requirements-lambda.txt carries hashes, which puts pip in hash-checking mode for every
# requirement of that command; install it on its own, then the collector's extras.
RUN pip install --no-cache-dir -r requirements-lambda.txt \
    && pip install --no-cache-dir "boto3>=1.35" "crawl4ai==0.9.2" \
    && python -m playwright install --with-deps chromium

COPY src/ ./src/
COPY ${SITES_FILE} ./config/sites.yaml
COPY ${SCHEMA_FILE} ./config/metadata_schema.json

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app /ms-playwright
USER appuser

ENTRYPOINT ["python", "-m", "crawl2rag.collectors.crawl4ai"]
