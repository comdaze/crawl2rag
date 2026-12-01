#!/usr/bin/env python3
"""Build the Crawl4AI collector image in AWS CodeBuild (arm64) and push it to ECR. No local Docker.

    python scripts/build_collector_image.py [--stack Crawl2Rag] \
        [--sites examples/smoke/sites.yaml] [--schema config/metadata_schema.example.json]

Needs the stack deployed with -c enable_fargate=true -c collector_image=ecr. Steps:
  1. zip only what docker/crawl4ai.Dockerfile needs (tracked files under docker/, src/,
     config/, examples/, requirements-lambda.txt; never .env)
  2. upload it to s3://<bucket>/build/source.zip (expires after 1 day by lifecycle rule)
  3. start the CodeBuild project, wait, print phase times, cost estimate and image size

The sites and schema files are baked into the image: use the same files as the stack's
sites_config / metadata_schema context.
"""

import argparse
import io
import math
import subprocess
import sys
import time
import zipfile

from _common import ROOT, load_env, save_env

load_env()

import os  # noqa: E402

import boto3  # noqa: E402

INCLUDE = ("docker/", "src/", "config/", "examples/", "requirements-lambda.txt")  # .in is not needed
PRICE_PER_MIN = 0.0034  # CodeBuild arm1.small (ARM g1.small), us-east-1, Price List API


def source_zip() -> bytes:
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, check=True,
                           capture_output=True, text=True).stdout.splitlines()
    files = [f for f in files if f.startswith(INCLUDE) and "__pycache__" not in f and (ROOT / f).is_file()]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(files):
            zf.write(ROOT / f, f)
    print(f"source zip: {len(files)} files, {buf.tell() / 1024:.0f} KiB")
    return buf.getvalue()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stack", default="Crawl2Rag")
    p.add_argument("--sites", default="examples/smoke/sites.yaml")
    p.add_argument("--schema", default="config/metadata_schema.example.json")
    p.add_argument("--tag", default="latest")
    args = p.parse_args()

    cfn = boto3.client("cloudformation")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in cfn.describe_stacks(StackName=args.stack)["Stacks"][0]["Outputs"]}
    if "CollectorBuildProject" not in outputs:
        sys.exit("stack has no CollectorBuildProject: deploy with -c enable_fargate=true -c collector_image=ecr")
    project, repo_uri = outputs["CollectorBuildProject"], outputs["CollectorRepoUri"]
    save_env({"COLLECTOR_BUILD_PROJECT": project, "COLLECTOR_REPO_URI": repo_uri})

    boto3.client("s3").put_object(Bucket=os.environ["BUCKET_NAME"], Key="build/source.zip", Body=source_zip())
    cb = boto3.client("codebuild")
    build = cb.start_build(projectName=project, environmentVariablesOverride=[
        {"name": "SITES_FILE", "value": args.sites, "type": "PLAINTEXT"},
        {"name": "SCHEMA_FILE", "value": args.schema, "type": "PLAINTEXT"},
        {"name": "IMAGE_TAG", "value": args.tag, "type": "PLAINTEXT"},
    ])["build"]
    print(f"build {build['id'].split(':')[-1]} started")
    while True:
        time.sleep(30)
        build = cb.batch_get_builds(ids=[build["id"]])["builds"][0]
        if build["buildComplete"]:
            break
        print(f"  {build['currentPhase']}")

    for phase in build.get("phases", []):
        if phase.get("durationInSeconds") is not None:
            print(f"  {phase['phaseType']:<16} {phase.get('phaseStatus', ''):<10} {phase['durationInSeconds']:>5} s")
    seconds = (build["endTime"] - build["startTime"]).total_seconds()
    # Waiting in the queue is not billed; compute time starts at PROVISIONING.
    billed = sum(ph.get("durationInSeconds") or 0 for ph in build.get("phases", [])
                 if ph["phaseType"] not in ("SUBMITTED", "QUEUED"))
    print(f"status {build['buildStatus']}: {seconds / 60:.1f} min wall clock, {billed / 60:.1f} min billed, "
          f"about ${math.ceil(billed / 60) * PRICE_PER_MIN:.4f} (whole minutes x ${PRICE_PER_MIN}/min)")
    if build["buildStatus"] != "SUCCEEDED":
        sys.exit(f"logs: {build.get('logs', {}).get('deepLink', 'see CodeBuild console')}")

    repo_name = repo_uri.split("/", 1)[1]
    image = boto3.client("ecr").describe_images(repositoryName=repo_name, imageIds=[{"imageTag": args.tag}])["imageDetails"][0]
    print(f"image {args.tag}: {image['imageSizeInBytes'] / 2**20:.0f} MiB compressed, "
          f"digest {image['imageDigest'][:19]}..., tags {image.get('imageTags')}")


if __name__ == "__main__":
    main()
