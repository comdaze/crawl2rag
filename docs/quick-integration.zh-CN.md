# 把知识库接入 AWS Quick

[English](quick-integration.md) | 简体中文

AWS Quick 可以把 Amazon Bedrock **托管**知识库（managed knowledge base）作为知识源。接入后它和 Quick 里的其他知识库一样，可以加到 Space、agent 和自动化里，聊天时会自动检索。

## 为什么 `kb/` 只放当前版本

Quick 直接查询知识库，目前无法确认它支持 `status = current` 这类元数据过滤。因此 crawl2rag 保证 `kb/` 前缀（即知识库数据源）里**每个文档只有当前版本**：

- 新版本写入 `kb/<doc_key>/vNNNN.md`；
- 旧版本变成 `superseded` 或 `withdrawn` 时，Markdown 和 sidecar 从 `kb/` 移到 `archive/<doc_key>/vNNNN/`；
- 下一次增量同步会删除旧版本的 chunk（已在真实同步中验证：统计里 `numberOfDocumentsDeleted` 为 1，检索不再返回旧版本）；
- 完整历史保留在 S3 版本历史、`archive/` 和 DynamoDB versions 表里。

## 前提

- 知识库是 Bedrock **托管**知识库（`scripts/create_kb.py` 创建的就是），自建向量库的知识库不支持。
- 知识库和 Quick 实例在**同一个 Region**。该功能目前在 US East (N. Virginia)、US West (Oregon)、Europe (Ireland)、Asia Pacific (Sydney) 可用。
- 每个 Quick 实例**最多接入 2 个**托管知识库。
- 需要 Quick 管理员权限。

## 步骤

### 0. 取得知识库 ARN

在仓库目录运行（只读取本地被 git 忽略的 `.env`，只打印到终端）：

```bash
python scripts/kb_info.py
```

输出示例（占位值）：

```
Knowledge base ARN : arn:aws:bedrock:us-east-1:123456789012:knowledge-base/ABCDEFGHIJ
Knowledge base ID  : ABCDEFGHIJ
Data source ID     : KLMNOPQRST
Region             : us-east-1
```

### 1. 授权 Quick 访问知识库（Quick Admin → AWS Resources）

1. 以管理员身份登录 Quick 控制台。
2. 进入 **Manage account → AWS Resources → Bedrock**。
3. 填入上一步的知识库 ARN 并保存。Quick 会自动给它的服务角色挂上所需的 IAM 策略（预期名为 `AWSQuickSightBedrockAccess`），范围限定在这个 ARN，包含 `bedrock:Retrieve` 和 `bedrock:GetDocumentContent`。不需要手动改 IAM。

### 2. 在 Quick 中创建知识库（类型：Bedrock knowledge base）

1. 进入 **Knowledge bases → Set up new knowledge base**（部分界面称为 Integrations）。
2. 来源类型选择 **Amazon Bedrock managed knowledge base**。
3. 填写表单（名称、上面的知识库），选择 **Create**。

### 3. 加到 Space 或 agent

在 Space 或 agent 的知识源设置中添加刚创建的知识库。之后在该 Space / agent 中对话时会自动检索。

## 跨账号（本项目不需要）

Quick 和知识库在同一个账号时不需要资源策略。如果知识库在另一个账号，需要在**知识库所属账号**给知识库挂资源策略，允许 Quick 服务角色调用 `bedrock:Retrieve` 和 `bedrock:GetDocumentContent`（占位值）：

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

然后仍按步骤 1 在 Quick 中添加 ARN。

## 注意

- 进入知识库的内容会被 Quick 用户检索到。crawl2rag 只采集公开页面（`access: licensed` 的站点不采集）；如需按用户限制访问，参考 Quick 和托管知识库的 ACL 文档。
- 撤回（withdrawn）或被替代（superseded）的文档在下一次同步后才从 Quick 的检索结果中消失；ingest Lambda 在变更后约 5 分钟触发同步。

参考：[Bring your own Amazon Bedrock managed knowledge base](https://docs.aws.amazon.com/quick/latest/userguide/quick-byo-bedrock-kb.html)、[Setting up permissions](https://docs.aws.amazon.com/quick/latest/userguide/byo-bedrock-kb-permissions.html)、[Limitations](https://docs.aws.amazon.com/quick/latest/userguide/byo-bedrock-kb-limitations.html)。
