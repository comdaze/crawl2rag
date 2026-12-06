#!/usr/bin/env python3
"""Create (or find) the Bedrock managed knowledge base and its S3 data source. Idempotent.

    python scripts/create_kb.py [--stack Crawl2Rag]

Steps, each skipped if it already exists:
  1. read the stack outputs (bucket name) and save them to .env
  2. IAM service role trusted by bedrock.amazonaws.com (confused-deputy conditions),
     allowed only s3:ListBucket on the bucket and s3:GetObject on kb/*
  3. managed knowledge base (type MANAGED, managed embeddings), wait for ACTIVE
  4. data source: managed S3 connector, inclusion prefix kb/, sidecars next to documents,
     wait for AVAILABLE
  5. write KB_ID / DATA_SOURCE_ID / KB_ARN to the git-ignored .env

Then redeploy the stack with --parameters KnowledgeBaseId=$KB_ID --parameters DataSourceId=$DATA_SOURCE_ID.
Shapes follow https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3.html
"""

import argparse
import json
import sys
import time

from _common import load_env, save_env

load_env()

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402


def stack_outputs(cfn, stack: str) -> dict[str, str]:
    outputs = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Outputs", [])
    return {o["OutputKey"]: o["OutputValue"] for o in outputs}


def ensure_role(iam, name: str, account: str, region: str, bucket: str, partition: str) -> str:
    trust = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "bedrock.amazonaws.com"},
            "Action": "sts:AssumeRole",
            "Condition": {
                "StringEquals": {"aws:SourceAccount": account},
                "ArnLike": {"aws:SourceArn": f"arn:{partition}:bedrock:{region}:{account}:knowledge-base/*"},
            },
        }],
    }
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:{partition}:s3:::{bucket}",
             "Condition": {"StringLike": {"s3:prefix": ["kb/", "kb/*"]}}},
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": f"arn:{partition}:s3:::{bucket}/kb/*"},
        ],
    }
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        # Re-assert the trust policy too: an existing role of this name may trust more than
        # Bedrock in this account (confused deputy), and the permission policy below is
        # rewritten anyway.
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
        print(f"role exists: {name} (trust and permission policies re-applied)")
    except iam.exceptions.NoSuchEntityException:
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust),
                              Description="crawl2rag Bedrock managed KB S3 connector access")["Role"]["Arn"]
        print(f"created role {name}")
        time.sleep(10)  # IAM eventual consistency before Bedrock assumes it
    iam.put_role_policy(RoleName=name, PolicyName="s3-read-kb-prefix", PolicyDocument=json.dumps(policy))
    return arn


def wait(fn, field: str, ok: str, bad: tuple[str, ...], label: str, timeout: int = 600):
    deadline = time.monotonic() + timeout
    while True:
        status = fn()[field]["status"]
        if status == ok:
            return
        if status in bad or time.monotonic() > deadline:
            sys.exit(f"{label} ended in status {status}")
        time.sleep(15)


def ensure_kb(agent, name: str, role_arn: str) -> dict:
    for page in agent.get_paginator("list_knowledge_bases").paginate():
        for kb in page["knowledgeBaseSummaries"]:
            if kb["name"] == name:
                print(f"knowledge base exists: {kb['knowledgeBaseId']}")
                return agent.get_knowledge_base(knowledgeBaseId=kb["knowledgeBaseId"])["knowledgeBase"]
    for attempt in range(4):
        try:
            kb = agent.create_knowledge_base(
                name=name, roleArn=role_arn, description="crawl2rag versioned web knowledge base",
                knowledgeBaseConfiguration={"type": "MANAGED",
                                            "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"}},
            )["knowledgeBase"]
            break
        except ClientError as exc:  # role not assumable yet right after creation
            if exc.response["Error"]["Code"] != "ValidationException" or attempt == 3:
                raise
            print(f"retrying create_knowledge_base: {exc.response['Error']['Message']}")
            time.sleep(15)
    print(f"created knowledge base {kb['knowledgeBaseId']}")
    return kb


def ensure_data_source(agent, kb_id: str, name: str, bucket: str, account: str) -> str:
    for page in agent.get_paginator("list_data_sources").paginate(knowledgeBaseId=kb_id):
        for ds in page["dataSourceSummaries"]:
            if ds["name"] == name:
                print(f"data source exists: {ds['dataSourceId']}")
                return ds["dataSourceId"]
    ds = agent.create_data_source(
        knowledgeBaseId=kb_id, name=name,
        dataSourceConfiguration={
            "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
            "managedKnowledgeBaseConnectorConfiguration": {"connectorParameters": {
                "type": "S3", "version": "1",
                "connectionConfiguration": {"bucketName": bucket, "bucketOwnerAccountId": account},
                "filterConfiguration": {"inclusionPrefixes": ["kb/"]},
                # No metadataFilesPrefix: sidecars sit next to each document. Setting it to
                # "kb/" made ingestion scan 0 metadata files (verified on a real sync).
            }},
        },
    )["dataSource"]
    print(f"created data source {ds['dataSourceId']}")
    return ds["dataSourceId"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stack", default="Crawl2Rag")
    args = p.parse_args()

    session = boto3.session.Session()
    region = session.region_name
    identity = session.client("sts").get_caller_identity()
    account, partition = identity["Account"], identity["Arn"].split(":")[1]
    if partition != "aws":
        sys.exit(f"refusing to run in partition {partition}: Bedrock knowledge bases need a commercial Region")

    outputs = stack_outputs(session.client("cloudformation"), args.stack)
    bucket = outputs["BucketName"]
    save_env({"AWS_DEFAULT_REGION": region, "BUCKET_NAME": bucket, "TABLE_NAME": outputs["TableName"],
              "CHANGES_TABLE_NAME": outputs.get("ChangesTableName", ""),
              "TOPIC_ARN": outputs["TopicArn"], "WEBHOOK_URL": outputs["WebhookUrl"],
              "FIRECRAWL_SECRET_ARN": outputs["FirecrawlSecretArn"], "SITE_DLQ_URL": outputs["SiteDLQUrl"],
              "SCHEDULER_FUNCTION": outputs.get("SchedulerFunctionName", "")})

    base = args.stack.lower()
    role_arn = ensure_role(session.client("iam"), f"{base}-kb-role-{region}", account, region, bucket, partition)
    agent = session.client("bedrock-agent")
    kb = ensure_kb(agent, f"{base}-kb", role_arn)
    kb_id = kb["knowledgeBaseId"]
    wait(lambda: agent.get_knowledge_base(knowledgeBaseId=kb_id), "knowledgeBase", "ACTIVE",
         ("FAILED", "DELETE_UNSUCCESSFUL"), "knowledge base")
    ds_id = ensure_data_source(agent, kb_id, f"{base}-s3-kb-prefix", bucket, account)
    wait(lambda: agent.get_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id), "dataSource", "AVAILABLE",
         ("DELETE_UNSUCCESSFUL", "FAILED"), "data source")
    save_env({"KB_ID": kb_id, "DATA_SOURCE_ID": ds_id, "KB_ARN": kb["knowledgeBaseArn"], "KB_ROLE_ARN": role_arn})
    print("knowledge base ACTIVE, data source AVAILABLE; IDs saved to .env")


if __name__ == "__main__":
    main()
