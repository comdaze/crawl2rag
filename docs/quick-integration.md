# Connecting the knowledge base to AWS Quick

English | [简体中文](quick-integration.zh-CN.md)

AWS Quick can use an Amazon Bedrock **managed** knowledge base as a knowledge source. Once connected, it behaves like any other knowledge base in Quick: you can add it to spaces, agents and automations, and chats search it automatically.

## Why `kb/` holds only current versions

Quick queries the knowledge base directly, and it is not confirmed that it supports metadata filters such as `status = current`. crawl2rag therefore guarantees that the `kb/` prefix (the knowledge base data source) holds **only the current version of each document**:

- a new version is written to `kb/<doc_key>/vNNNN.md`;
- when an older version becomes `superseded` or `withdrawn`, its Markdown and sidecar move from `kb/` to `archive/<doc_key>/vNNNN/`;
- the next incremental sync deletes the chunks of the old version (verified on a real sync: the job statistics showed `numberOfDocumentsDeleted` = 1, and retrieval no longer returned the old version);
- the full history stays in S3 versioning, `archive/` and the DynamoDB versions table.

## Prerequisites

- The knowledge base is a Bedrock **managed** knowledge base (which is what `scripts/create_kb.py` creates); knowledge bases on your own vector store are not supported.
- The knowledge base and the Quick instance are in the **same Region**. The feature is currently available in US East (N. Virginia), US West (Oregon), Europe (Ireland) and Asia Pacific (Sydney).
- Each Quick instance can connect **at most 2** managed knowledge bases.
- You need Quick administrator rights.

## Steps

### 0. Get the knowledge base ARN

Run in the repository (it reads only the local, git-ignored `.env` and prints to the terminal):

```bash
python scripts/kb_info.py
```

Example output (placeholder values):

```
Knowledge base ARN : arn:aws:bedrock:us-east-1:123456789012:knowledge-base/ABCDEFGHIJ
Knowledge base ID  : ABCDEFGHIJ
Data source ID     : KLMNOPQRST
Region             : us-east-1
```

### 1. Let Quick access the knowledge base (Quick Admin → AWS Resources)

1. Sign in to the Quick console as an administrator.
2. Go to **Manage account → AWS Resources → Bedrock**.
3. Enter the knowledge base ARN from the previous step and save. Quick attaches the IAM policy it needs to its service role (expected name `AWSQuickSightBedrockAccess`), scoped to this ARN, with `bedrock:Retrieve` and `bedrock:GetDocumentContent`. No manual IAM change is needed.

### 2. Create the knowledge base in Quick (type: Bedrock knowledge base)

1. Go to **Knowledge bases → Set up new knowledge base** (some screens call it Integrations).
2. Choose **Amazon Bedrock managed knowledge base** as the source type.
3. Fill in the form (a name and the knowledge base above) and choose **Create**.

### 3. Add it to a space or an agent

Add the new knowledge base in the knowledge source settings of a space or an agent. Chats in that space or agent then search it automatically.

## Cross-account (not needed for this project)

When Quick and the knowledge base are in the same account, no resource policy is needed. If the knowledge base is in another account, attach a resource policy to the knowledge base **in the account that owns it**, allowing the Quick service role to call `bedrock:Retrieve` and `bedrock:GetDocumentContent` (placeholder values):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"AWS": "arn:aws:iam::111122223333:role/service-role/aws-quicksight-service-role-v0"},
    "Action": ["bedrock:Retrieve", "bedrock:GetDocumentContent"],
    "Resource": "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/ABCDEFGHIJ"
  }]
}
```

Then add the ARN in Quick as in step 1.

## Notes

- Quick users can find everything that enters the knowledge base. crawl2rag collects public pages only (sites with `access: licensed` are not collected); to restrict access per user, see the ACL documentation of Quick and of managed knowledge bases.
- Withdrawn or superseded documents disappear from Quick's results only after the next sync; the ingest Lambda starts a sync about 5 minutes after a change.

References: [Bring your own Amazon Bedrock managed knowledge base](https://docs.aws.amazon.com/quick/latest/userguide/quick-byo-bedrock-kb.html), [Setting up permissions](https://docs.aws.amazon.com/quick/latest/userguide/byo-bedrock-kb-permissions.html), [Limitations](https://docs.aws.amazon.com/quick/latest/userguide/byo-bedrock-kb-limitations.html).
