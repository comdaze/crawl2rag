# crawl2rag

[English](README.md) | 简体中文

把一组网站变成 AWS 上**带版本管理的 RAG 知识库**的通用流水线。所有行为由配置驱动（站点清单 + 元数据 schema），不绑定任何行业；`examples/pharma/` 只是第一个示例配置。

流程：站点清单 → 采集器（Firecrawl SaaS 或自托管 Crawl4AI）→ S3（Markdown + Bedrock `.metadata.json` sidecar，原始文件开启版本控制）→ 版本/元数据处理 → Amazon Bedrock Knowledge Base（S3 数据源）→ 带元数据过滤的检索。

## 演示视频

![crawl2rag 检索演示](docs/demo.zh-CN.gif)

## 架构

![crawl2rag 架构图](docs/architecture.zh-CN.png)

1. EventBridge Scheduler 每天 02:00 调用 scheduler Lambda。它读取站点清单，挑出到期站点，每个站点往 sites 队列发一条消息（失败进 DLQ）。
2. submit Lambda 按采集器路由：Firecrawl 站点调用 `/v2/crawl` 并带上 webhook（`max_depth: 0` 的站点走同步 `/v2/scrape`，结果直接写 `raw/`）；crawl4ai 站点用 `ecs:RunTask` 启动 Fargate 任务；`api` 站点目前是 stub。
3. Firecrawl 把每个页面回推到 API Gateway HTTP API，webhook Lambda 校验 `X-Firecrawl-Signature` 后把 Markdown 和 sidecar 写入 `raw/`。Crawl4AI 任务直接写 `raw/`。
4. `raw/` 下新的 `.md` 触发 process Lambda：按内容哈希去重并迁移版本，当前版本写入 `kb/`，旧版本移到 `archive/`，版本记录写 DynamoDB，状态变更发到 SNS。
5. process 往 ingest 队列发消息；ingest Lambda 用 5 分钟批窗口合并后调用一次 `StartIngestionJob`，知识库增量同步 `kb/`。
6. 使用方（应用、Agent 或 Amazon Quick）调用 Retrieve，并按元数据过滤。


设计要点：

- **Lambda 都是短任务**，从不在 Lambda 里轮询爬取进度（15 分钟上限）。Firecrawl 通过 webhook 逐页回推；Crawl4AI 和大批量回填跑在 Fargate 上。
- **只有内容变化才会重新 embedding**。webhook 先按 Firecrawl `changeTracking` 跳过 `same` 页面；`process` 再按归一化文本的 SHA-256 与当前版本比较，未变化直接跳过。
- **版本模型**：DynamoDB `versions` 表（`doc_key` + `version`），状态为 `draft | current | withdrawn | superseded`，带 `supersedes` / `superseded_by` / `archived_key`。**`kb/` 只保留每个文档的当前版本**：旧版本变成 superseded 或 withdrawn 时，连同 sidecar 移到 `archive/<doc_key>/vNNNN/`，下一次增量同步会删除它的 chunk（已在真实同步中验证）。这样不支持元数据过滤的使用方（例如 AWS Quick）也只会看到现行内容。生命周期状态只由流水线决定；LLM 抽取的文档自述状态单独存为 `doc_status`。
- **提交顺序**：先写 S3（新版本、把旧版本复制到 archive/ 再从 kb/ 删除），最后写 DynamoDB 事务（带条件）。中途失败重试时会幂等地重做。
- **摄取去抖**：每个变更只往 ingest 队列发一条小消息；ingest Lambda 用 5 分钟批窗口合并，一次爬取只触发一次 `StartIngestionJob`。已有任务在跑时整批失败，等可见性超时后重试。

## 文档生命周期与版本

每个采集到的页面是一个文档（`doc_key` = 站点 id + 规范化 URL 的 slug），正文每变化一次就产生一个新版本。状态迁移由 `process` 决定（`src/crawl2rag/versioning.py`）：

| 发生了什么 | 结果 | 变更日志事件 |
|---|---|---|
| 第一次采集到这个页面 | v1，`current` | `created`（新增） |
| 归一化后的正文没变（SHA-256） | 什么都不做：不产生新版本，也不重新 embedding | — |
| 正文变了 | 新版本 `current`；旧版本改为 `superseded`，移到 `archive/` | `updated`（更新） |
| 页面消失（Firecrawl 报告 `removed`），或站点从清单删除 / 改为 licensed（`reconcile.py --apply`） | `withdrawn`，移到 `archive/` | `withdrawn`（撤回） |
| 撤回的页面又出现 | 新版本 `current` | `reappeared`（重新出现） |

存在哪里：

- **`versions` 表**（DynamoDB）：每个版本一条，记录状态、内容哈希、采集日期、来源 URL、`supersedes` / `superseded_by`、`archived_key`，以及创建和退役的时间与原因（`created_at`、`reason`、`status_changed_at`、`retire_reason`），还有标题和采集器。
- **变更日志表**（DynamoDB，分区键是 UTC 日期）：每个事件一条，只追加，和版本变化写在同一个事务里。版本条目在退役时会被原地更新，变更日志保留每一次事件。
- **S3**：`kb/` 只放每个文档的当前版本（知识库的数据源），`archive/` 放每个旧版本和它的 sidecar；桶开了版本控制。
- **知识库**：每个分块都带 `status`、`kb_version`、`doc_key` 元数据。
- **SNS**：每次状态变化发一条消息，带 `status`、`site_id`、`priority` 属性，可以按属性过滤订阅。

怎么查看：

- **检索页的“文档生命周期”页签**（`web/search/`，见下文）：各状态的文档数，最近 7 / 30 / 90 天的变更（可按站点和事件筛选），以及每个站点的统计表。
- **版本历史**（从检索结果或变更记录打开）：每个版本的时间线，包括何时、为何创建、被替代或撤回，并可对任意两个版本做逐行对比，正文从 `kb/` 和 `archive/` 读取。

变更日志之前写入的版本没有时间和原因。`python scripts/backfill_lifecycle.py --apply` 会根据它们 `kb/` 和 `archive/` 对象的 S3 版本历史补上时间，并补写变更日志；旧版本被撤回的原因当时没有记录，显示为“未记录”。归档副本已被删除的版本（`reconcile.py --delete`）保留历史，但无法对比正文。

## 采集器路由

| 条件（按顺序判断） | 采集器 | 说明 |
|---|---|---|
| `access: licensed` | 不采集 | 需登录或付费的内容（如药典订阅库）。如有授权，走授权数据源导入 |
| `region_group: cn` | `crawl4ai`（或 `api`） | Firecrawl SaaS 在境外，配置校验会拒绝 `cn + firecrawl` |
| `collector: api` | 官方 API 适配器 | **目前是 stub**，返回 `skipped`，不会进 DLQ |
| `collector: crawl4ai` | Fargate 上的 Crawl4AI | 需 `-c enable_fargate=true`，否则返回 `skipped` |
| `collector: firecrawl`，`max_depth: 0` | Firecrawl `/v2/scrape`（同步） | 单页站点，不走 webhook |
| `collector: firecrawl` | Firecrawl `/v2/crawl` + webhook | 默认路径 |

Firecrawl 请求参数（已对照 docs.firecrawl.dev v2 核实）：`includePaths` / `excludePaths`（对 URL path 的 RE2 正则，不支持 look-around）、`maxDiscoveryDepth`、`limit`、`sitemap: include`、`webhook {url, metadata{site_id, run_id}, events[started, page, completed]}`、`scrapeOptions.formats = [markdown, changeTracking, json(schema, prompt)]`。webhook 签名为 `X-Firecrawl-Signature: sha256=<对原始 body 的 HMAC-SHA256>`，用 `hmac.compare_digest` 校验。

## S3 布局

```
raw/{site_id}/{slug}.md                    采集结果（webhook / Crawl4AI 写入），S3 版本化保留历史
raw/{site_id}/{slug}.md.metadata.json
kb/{site_id}/{slug}/v0002.md               process 写入，只有当前版本；Bedrock KB 数据源只包含 kb/ 前缀
kb/{site_id}/{slug}/v0002.md.metadata.json
archive/{site_id}/{slug}/v0001/document.md  被替代或撤回的版本（不进入知识库）
archive/{site_id}/{slug}/v0001/document.md.metadata.json
```

sidecar 使用 Bedrock 的类型化格式（`{"metadataAttributes": {"k": {"value": {"type": "STRING", "stringValue": "..."}, "includeForEmbedding": false}}}`），单个文件上限 10 KB。日期字段存成 `NUMBER`（YYYYMMDD），可以做范围过滤。

## 快速开始

### 1. 本地 dry run（不需要 AWS 账号）

用假采集器 + moto 内存 AWS 跑完整流程：第一轮全部生成 v1，第二轮修改一页生成 v2 并把 v1 标为 superseded，第三轮从清单删除一个站点并由 reconcile 标为 withdrawn。

```bash
cd crawl2rag
uv venv -p 3.12 --seed .venv && source .venv/bin/activate   # 或 python3.12 -m venv .venv
pip install -e ".[dev,cdk]"
python scripts/dry_run.py                                    # 默认 config/sites.example.yaml
python scripts/dry_run.py examples/pharma/sites.yaml examples/pharma/metadata_schema.json
pytest -q
```

### 2. 部署到 AWS

前提：Node.js（用 `npx aws-cdk`）、已配置的 AWS 凭证、已 bootstrap 的账号/区域。打包 Lambda 时默认用本机 pip 交叉安装 arm64 wheel，不需要 Docker。开启 Fargate 时，Crawl4AI 镜像可以在本机用 Docker 构建（默认），也可以用 `-c collector_image=ecr` 改由 CodeBuild 构建（见下文），本机不需要 Docker。

```bash
export CDK_DEFAULT_ACCOUNT=123456789012 CDK_DEFAULT_REGION=us-east-1
npx aws-cdk@2 bootstrap
npx aws-cdk@2 synth
npx aws-cdk@2 deploy \
  -c sites_config=examples/pharma/sites.yaml \
  -c metadata_schema=examples/pharma/metadata_schema.json \
  --parameters KnowledgeBaseId=NONE --parameters DataSourceId=NONE
```

部署后：

1. 写入 Firecrawl 密钥（Firecrawl 控制台 Advanced 页的 webhook secret）。写入之前，webhook 对所有请求返回 503：
   ```bash
   aws secretsmanager put-secret-value --secret-id <FirecrawlSecretArn> \
     --secret-string '{"api_key":"fc-...","webhook_secret":"..."}'
   ```
2. 创建 Bedrock 托管知识库（type `MANAGED`，托管 embedding）和 S3 数据源（托管连接器，inclusion prefix `kb/`；sidecar 与文档放在同一路径，不设 metadataFilesPrefix）：`python scripts/create_kb.py`。脚本是幂等的，会把栈输出和 KB / 数据源 ID 写进被 git 忽略的 `.env`。PoC 不在 CDK 里创建 KB。
3. 用 KB ID 和数据源 ID 重新部署：`set -a; . ./.env; set +a` 后加 `--parameters KnowledgeBaseId=$KB_ID --parameters DataSourceId=$DATA_SOURCE_ID`。
4. 订阅 SNS `TopicArn`（可用消息属性 `status` / `priority` / `site_id` 过滤，例如只收 P0 的 `superseded`）。
5. 手动触发一次（不等调度）：
   ```bash
   aws lambda invoke --function-name <SchedulerFunctionName> \
     --payload '{"site_ids":["example-docs"],"force":true}' --cli-binary-format raw-in-base64-out out.json
   ```

冒烟测试：`-c sites_config=examples/smoke/sites.yaml -c schedule_enabled=false`（2 个公开页面，max_depth 1，每站最多 5 页，关闭每日调度，手动触发）。

### Crawl4AI 采集器（Fargate，镜像由 CodeBuild 构建）

```bash
CTX="-c sites_config=examples/smoke/sites.yaml -c schedule_enabled=false \
     -c enable_fargate=true -c collector_image=ecr -c extract_model_id=us.amazon.nova-lite-v1:0"
npx aws-cdk@2 deploy Crawl2Rag $CTX --parameters KnowledgeBaseId=$KB_ID --parameters DataSourceId=$DATA_SOURCE_ID
python scripts/build_collector_image.py --sites examples/smoke/sites.yaml   # CodeBuild ARM small → ECR :latest
```

- `collector_image=ecr` 时栈里多出一个私有 ECR 仓库（push 时扫描，生命周期只保留最近 3 个镜像）和一个 CodeBuild 项目（ARM、最小规格、构建日志保留 1 周）。源码 zip 上传到桶的 `build/`，1 天后过期。
- 站点清单和 metadata schema 会打进镜像：修改 `sites_config` 后要重新运行构建脚本。
- 任务只在被触发时运行（submit Lambda 调 `ecs:RunTask`），没有常驻服务。VPC 只有公有子网、没有 NAT。
- 实测（冒烟站点）：构建约 3.4 分钟、约 $0.014，镜像压缩后约 1.1 GB；每个站点一个任务，计费约 70 秒（2 vCPU / 4 GB），约 $0.0015。

可选 CDK context：`schedule_enabled=false`（关闭每日调度）、`enable_fargate=true`（Crawl4AI 采集器，默认新建只有公有子网、无 NAT 的 VPC；或 `vpc_id=vpc-...`）、`schedule_timezone`（默认 `Asia/Shanghai`，每天 02:00 运行）。

### 3. 检索时按元数据过滤

```python
import boto3
rt = boto3.client("bedrock-agent-runtime")
rt.retrieve(
    knowledgeBaseId="ABCDEFGHIJ",
    retrievalQuery={"text": "What are the data integrity expectations for audit trails?"},
    # 托管知识库用 managedSearchConfiguration（vectorSearchConfiguration 会被拒绝）
    retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": 5, "filter": {"andAll": [
        {"equals": {"key": "status", "value": "current"}},
        {"greaterThanOrEquals": {"key": "publish_date", "value": 20230101}},
        {"in": {"key": "category", "value": ["regulation-guidance", "pharmacopoeia"]}},
    ]}}},
)
```

### 4. 在 AWS Amplify 上托管检索页（可选）

`web/search/` 是一个知识库检索页：静态页面（`public/`）加一个 Node.js API（`server.mjs`），API 调用 Retrieve，并从 `kb/` 的 sidecar 读取筛选项（机构、类别）。“文档生命周期”页签和版本历史读取 `versions` 表、变更日志表和 `archive/` 前缀（见[文档生命周期与版本](#文档生命周期与版本)）。它托管在 AWS Amplify Gen 3 上，用 Node.js adapter（`/api/*` 交给服务端，其余是静态文件），访问前要通过 IAM Identity Center 登录。浏览器拿不到 AWS 凭证：服务端用的 IAM 角色只能对这个知识库调用 Retrieve，读取 `kb/` 和 `archive/`，查询这两张表（为各站点统计扫描 `versions` 表）。

先在本地运行（Node.js 22 或更高，使用你自己的 AWS 凭证，监听 127.0.0.1:8765）：

```bash
cd web/search && npm ci
printf 'KB_ID=%s\nKB_BUCKET=%s\nKB_REGION=%s\nVERSIONS_TABLE=%s\nCHANGES_TABLE=%s\nAWS_PROFILE=%s\n' \
  "$KB_ID" "$BUCKET_NAME" us-east-1 "$TABLE_NAME" "$CHANGES_TABLE_NAME" <profile> > .env.local
npm run dev
```

部署（需要带 `aws amplifygen3` 的较新 AWS CLI v2）。Amplify Gen 3 没有知识库的内置集成，所以应用用 `custom` 集成，环境必须是 `full` 权限模式。先给每个环境建一个最小权限角色，这样应用永远不会用 `create` 自动生成的 `PowerUserAccess` 角色运行：

```bash
cd web/search
APP=crawl2rag-search ACCOUNT_ID=123456789012 REGION=us-east-1
for ENV in preview production; do
  for f in trust-policy permissions-policy; do
    sed -e "s/__ACCOUNT_ID__/${ACCOUNT_ID}/g" -e "s/__REGION__/${REGION}/g" -e "s/__APP__/${APP}/g" \
        -e "s/__ENV__/${ENV}/g" -e "s/__KB_ID__/${KB_ID}/g" -e "s/__BUCKET__/${BUCKET_NAME}/g" \
        -e "s/__VERSIONS_TABLE__/${TABLE_NAME}/g" -e "s/__CHANGES_TABLE__/${CHANGES_TABLE_NAME}/g" iam/${f}.json > /tmp/${f}-${ENV}.json
  done
  aws iam create-role --role-name ${APP}-${ENV}-amplify --assume-role-policy-document file:///tmp/trust-policy-${ENV}.json
  aws iam put-role-policy --role-name ${APP}-${ENV}-amplify --policy-name ${APP} --policy-document file:///tmp/permissions-policy-${ENV}.json
done
aws amplifygen3 create --name ${APP} --role-permissions-mode full
for ENV in preview production; do
  aws amplifygen3 env edit --env ${ENV} --role-arn arn:aws:iam::${ACCOUNT_ID}:role/${APP}-${ENV}-amplify
done
aws amplifygen3 integration connect custom --name crawl2rag_kb --arn arn:aws:bedrock:${REGION}:${ACCOUNT_ID}:knowledge-base/${KB_ID} \
  --integ-env-var KB_ID=${KB_ID} --integ-env-var KB_BUCKET=${BUCKET_NAME} --integ-env-var KB_REGION=${REGION} \
  --integ-env-var VERSIONS_TABLE=${TABLE_NAME} --integ-env-var CHANGES_TABLE=${CHANGES_TABLE_NAME} -e preview -e production
```

运行 `scripts/create_kb.py` 后，`.env` 里有 `TABLE_NAME` 和 `CHANGES_TABLE_NAME`。没有 `VERSIONS_TABLE` 和 `CHANGES_TABLE` 时页面不显示生命周期页签。加这个页签之前创建的应用需要补两个变量和新的权限语句：对每个环境重新运行上面的 `sed` 和 `put-role-policy`，再运行 `aws amplifygen3 integ edit --name crawl2rag_kb --integ-env-var VERSIONS_TABLE=${TABLE_NAME} --integ-env-var CHANGES_TABLE=${CHANGES_TABLE_NAME}`，然后部署。变量在每个环境下一次部署时生效。

然后用 IAM Identity Center 给环境加登录，再部署：

```bash
aws amplifygen3 access-control edit --type team --instance-arn <identity-center-instance-arn> --group-id <group-id>
# 每个环境（先 preview，再用 -e production / --env production 做 production）：
#   1. 部署占位页，2. 开启访问控制，3. 部署 web/search/
aws amplifygen3 access-control enable --env preview --scope all
aws amplifygen3 deploy                  # 在 web/search/ 下运行；部署到 preview，输出访问 URL
```

- 环境还没有任何部署时，`access-control enable` 会失败（`ENABLE_FAILED`）。为了让真实页面从不公开，先给环境部署一个只有一个文件的静态占位页：一个文件夹，里面放 `public/index.html` 和内容为 `{"name": "<app>", "deploy": {"install": "true", "build": "true", "output_directory": "public"}}` 的 `amplify.jsonc`，在这个文件夹里部署。然后开启访问控制，再部署 `web/search/`。production 的地址是 `<app>.amplify.app`。
- `access-control edit --type team` 会自己查找 Identity Center 实例；如果提示找不到，就传 `--instance-arn` 和 `--group-id`。只有这个组里的用户能登录，组不需要分配权限集。
- 每个环境都换成自己的角色后（`aws amplifygen3 env get -e <env>` 里的 `EnvironmentRoleArn`），`create` 生成的 `PowerUserAccess` 角色就不再使用，可以删除。
- 开启访问日志：`aws amplifygen3 logs-config edit --access-log-cwl-sampling-rate 100 -e <env>`。

## 添加站点

1. 在站点清单（如 `config/sites.yaml`）加一项：

   ```yaml
   - id: example-guidance          # 小写字母/数字/-，唯一
     name: Example Guidance
     url: https://example.com/guidance/
     category: regulation-guidance
     priority: P0                  # P0 | P1 | P2
     collector: firecrawl          # firecrawl | crawl4ai | api
     include_paths: ["guidance/.*"]
     exclude_paths: ["guidance/archive/.*"]
     max_depth: 2
     limit: 300
     schedule: weekly              # daily | weekly | monthly
     region_group: global          # global | cn
     access: public                # public | licensed
     static_metadata: {agency: Example Agency, region: US}
   ```
2. 本地校验：`python -c "from crawl2rag.config import load_sites; load_sites('config/sites.yaml')"`（`cdk synth` 也会先校验，配置错误不会部署）。
3. `npx aws-cdk@2 deploy -c sites_config=config/sites.yaml`。站点清单打包在 Lambda 里，改清单需要重新部署。
4. 删除站点后运行 `python scripts/reconcile.py config/sites.yaml --apply`，把该站点的文档标为 `withdrawn`。

从表格批量生成：`python scripts/import_xlsx.py SITES.xlsx examples/pharma/import_rules.yaml -o config/sites.yaml`（规则文件定义 sheet、列名、API / 中国区 / 授权站点列表）。

调度说明：调度器每天运行一次；`weekly` / `monthly` 按站点 id 的哈希分散到一周/一个月中的不同日期，避免同一天提交所有站点。调度是无状态的，某天失败会等到下一个周期（可用 `force` 手动补）。

## 元数据 schema

`config/metadata_schema.example.json` 是一个 JSON Schema，每个属性带两个扩展键：

- `x-source`：`extract`（交给 Firecrawl JSON 抽取）、`pipeline`（流水线填写：`source_url`、`crawl_date`、`content_hash`、`access` 等）、`both`（`status`：抽取结果作为提示，例如页面写着 draft guidance 就生成 `draft` 版本，最终值由流水线决定）。
- `x-embed: true`：设置 `includeForEmbedding`，把值加入向量文本（适合 title、agency、topics）。

同名字段的取值优先级：LLM 抽取结果 < 站点清单的 `static_metadata` < 流水线字段。站点清单里写了 `agency: FDA`，抽取结果再怎么写机构全称，sidecar 里都是 `FDA`，按机构过滤才不会漏。`static_metadata` 不能设置流水线字段（`status`、`access`、`site_id` 等），配置校验会拒绝。`process` 会跳过正文没变的页面，所以改了 `static_metadata` 之后，运行 `python scripts/apply_static_metadata.py SITES --apply` 更新现有文档，再运行 `scripts/sync.py`。

JSON 抽取每页会额外消耗 Firecrawl credits；如需关闭，把 submit Lambda 的 `FIRECRAWL_EXTRACT` 设为 `false`。

## 脚本

| 脚本 | 用途 |
|---|---|
| `scripts/dry_run.py` | 本地端到端演示（moto，无需 AWS） |
| `scripts/reconcile.py SITES [--apply\|--delete]` | 清单中删除（或改为 licensed）的站点 → 文档标为 withdrawn 并移到 archive/；`--delete` 同时删除 archive/ 副本。默认只报告，有漂移时 exit 1 |
| `scripts/evaluate.py eval/golden.example.json [--current-only] [--min-hit-rate 0.8]` | 黄金集评估 hit@k 和 MRR |
| `scripts/sync.py [--no-wait]` | 本地立即触发摄取并等待结果；有文档失败时 exit 1 |
| `scripts/import_xlsx.py` | 从表格生成站点清单 |
| `scripts/create_kb.py` | 幂等创建托管知识库、服务角色和 S3 数据源，ID 写入 `.env` |
| `scripts/kb_info.py` | 打印知识库 ARN / ID / 数据源 ID / Region（接入 AWS Quick 用），只输出到终端 |
| `scripts/apply_static_metadata.py SITES [--apply]` | 把站点清单的 `static_metadata` 写回当前版本的 kb/ sidecar（正文没变的文档不会重新处理）。默认只报告，有差异时 exit 1 |
| `scripts/build_collector_image.py` | 在 CodeBuild（arm64）里构建 Crawl4AI 镜像并推送到 ECR |
| `scripts/compare_collectors.py` | 在同一批页面上对比 Crawl4AI 和 Firecrawl 的输出 |
| `scripts/backfill_lifecycle.py [--apply]` | 根据 S3 版本历史，给变更日志之前写入的版本补上时间、原因和变更日志。默认只报告，有缺失时 exit 1；可以重复运行 |
| `scripts/draw_architecture.py [ICON_DIR]` | 用官方 AWS 架构图标重新生成中英文架构图（`docs/architecture.zh-CN.*` 和 `docs/architecture.*`，SVG + PNG）；不给图标目录时自动下载固定版本，PNG 需要 Google Chrome |

脚本从环境变量或被 git 忽略的 `.env` 读取配置（见 `.env.example`）。

Lambda 依赖：修改 `requirements-lambda.in`，再用该文件开头的命令重新生成带哈希的 `requirements-lambda.txt`。

## 中国区说明

- 中国区（北京、宁夏）**没有 Amazon Bedrock，因此也没有 Bedrock Knowledge Base**。可以复用采集、S3、版本处理部分，把最后一步换成 Amazon OpenSearch Service 向量索引：增加一个 indexer（分块 + embedding + 写 OpenSearch），在 OpenSearch 中按 `status` 等字段过滤。该 indexer 尚未实现（TODO）。
- 中国区站点用 **Crawl4AI 跑在 Fargate**（`-c enable_fargate=true`），不使用 Firecrawl SaaS，因此也不需要 webhook。部署前请确认所用服务（如 EventBridge Scheduler、API Gateway HTTP API）在目标中国区区域可用。
- 许可：**Crawl4AI** 是 Apache-2.0，另附署名要求，分发或公开使用时须在 NOTICE/README 等显著位置注明：“This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).” 本仓库已在 NOTICE 和 Crawl4AI 任务的命令行输出中包含该声明。**自托管 Firecrawl** 是 AGPL-3.0；如果修改它并通过网络提供服务，需要按 AGPL 公开修改后的源码，使用前请确认合规要求。crawl2rag 只通过 HTTP 调用 Firecrawl（`FIRECRAWL_API_URL` 可指向自托管实例）。

## 何时加入 Step Functions（可选，默认不包含）

默认栈用 SQS + Lambda + webhook 就够了。以下情况再加 Step Functions：

- **人工审核**：新版本先以 `draft` 进入，等待审核人批准（`waitForTaskToken`）后再改为 `current` 并触发摄取。适合法规类内容要求“发布前复核”的场景。
- **超大回填**：用 Distributed Map 并发跑成千上万个 URL 或站点（例如首次导入或换 embedding 模型后全量重建），并控制并发和失败容忍度。
- **审计可见性**：需要在控制台看到每次运行的每一步、输入输出和失败点，并长期保留执行历史时。

## 安全

- **推荐启用 GuardDuty Malware Protection for S3**（未放在 CDK 中）：对该桶（至少 `raw/` 前缀）开启扫描，抓取到的 PDF/附件在进入知识库前先被扫描；可根据扫描结果标签（`GuardDutyMalwareScanStatus`）在桶策略里拒绝读取被感染的对象。
- webhook 走 API Gateway HTTP API（`POST /firecrawl`，带限流和访问日志），不用公开的 Lambda Function URL：Lambda 权限只授予这个 API，而不是 `Principal: *`，部分组织会自动移除公开的 Lambda 权限。
- webhook 在密钥未设置、仍是部署时的占位值 `REPLACE_ME` 或短于 16 个字符时拒绝所有请求（返回 503 并记录错误），所以部署后到写入真实密钥之前，没人能用公开的占位值签名。之后每个请求都先校验 HMAC 签名，再校验 `site_id` 在清单中、页面 URL 属于该站点域名，然后才写入 S3。签名校验失败的日志带来源 IP 和请求 ID。
- 写入和发布两道检查：`access: licensed` 的站点在所有写入路径（webhook、单页抓取、Crawl4AI 命令行）都被拒绝；`process` 只发布清单中公开站点的 `raw/` 对象。
- `static_metadata` 不能设置流水线字段（`status`、`access`、`site_id` 等），配置校验会报错，`apply_static_metadata.py` 也会跳过这些字段。
- 变更日志对流水线来说只能追加：`process` 只有 `PutItem` 权限，每条都带“条目不存在”的条件，所以无法通过 Lambda 改写版本历史。
- 密钥只放在 Secrets Manager（Firecrawl key、webhook secret）或被忽略的 `.env`；代码和日志里不出现密钥。
- Lambda 依赖在 `requirements-lambda.txt` 里锁定版本和哈希（由 `requirements-lambda.in` 生成，命令见该文件），pip 以哈希校验模式安装，不接受其他来源的文件。
- 知识库服务角色：`create_kb.py` 每次运行都会重新写入信任策略（只信任本账号的 Bedrock 知识库）和权限策略（`ListBucket` 限定 `kb/` 前缀，`GetObject` 只读 `kb/*`）。
- 桶：开启版本控制、阻止公共访问、强制 TLS、SSE-S3；`raw/` 的非当前版本 365 天后过期。DynamoDB 开启 PITR。
- 只采集公开内容；`access: licensed` 的站点永不抓取。Firecrawl 遵守 robots.txt；Crawl4AI 任务开启 `check_robots_txt` 并限速。

### 已知取舍

以下几点来自 AWS Security Agent 的扫描结果，是 PoC 有意做的取舍，用于生产前请评估：

- **所有站点共用一个 webhook 密钥**：Firecrawl 每个团队只有一个 webhook 签名密钥，无法按站点分开。密钥泄露时，持有者可以为清单中任意站点写入或撤回页面（签名有效的 `removed` 事件就是页面下线的正常路径）。密钥按 Firecrawl 控制台的方式轮换即可，Lambda 5 分钟内生效。
- **站点范围只按主机名判断**：`same_site` 接受站点主机及其子域名，不看路径。不要把公开站点和 `licensed` 站点配置在同一主机上。
- **Crawl4AI 任务在公有子网**：为省掉 NAT 费用，默认 VPC 只有公有子网，任务带公网 IP；安全组没有入站规则，只允许出站。生产环境建议用 `-c vpc_id=...` 指定有 NAT 的私有子网。
- **日志保留**：Lambda、容器和 API 访问日志保留 30 天，删除栈时一起删除。桶没有开启 S3 服务器访问日志，也没有 CloudTrail 数据事件（有费用）；需要对象级审计时请在账号层面开启。
- **管理脚本用操作者的凭证运行**：`reconcile.py --delete`、`apply_static_metadata.py --apply` 会改写或删除线上文档。CloudTrail 记录管理面调用，S3 对象写入需要开启数据事件才有记录。生产环境建议给这些脚本单独的角色。

## 限制与 TODO

- `collector: api` 只是 stub（各官方 API 的入口列在 `src/crawl2rag/collectors/api.py`）。
- Firecrawl 签名不含时间戳，理论上可以重放；写入是幂等的（确定性 key + 内容哈希），重放不会产生新版本。需要更严时可记录 `webhookId` 并拒绝重复。
- 中国区 OpenSearch indexer 未实现。
- 同一内容出现在两个 URL 时只做精确去重（哈希），不做近似去重。

## Crawl4AI 采集器设置与对比

Crawl4AI 按站点调整页面处理（Firecrawl 忽略这些设置）：

```yaml
    crawl4ai:
      wait_for: "css:article.page h1"   # JavaScript 渲染的页面：等正文出现
      target_elements: ["article.page"] # 只把这些元素转成 Markdown，仍跟随全页链接
      excluded_selector: "aside, form"
      markdown: raw                     # fit（剪枝，默认）或 raw
```

可选的 LLM 元数据抽取（`crawl2rag.extract`，Bedrock Converse + 同一 metadata schema）：本地 `--extract-model us.amazon.nova-lite-v1:0`，Fargate 用 `-c extract_model_id=...`。与 Firecrawl 的对比结果见 [docs/collector-comparison.zh-CN.md](docs/collector-comparison.zh-CN.md)，复现脚本 `scripts/compare_collectors.py`。

## 接入 AWS Quick

见 [docs/quick-integration.zh-CN.md](docs/quick-integration.zh-CN.md)。用 `python scripts/kb_info.py` 取得知识库 ARN。

## 致谢

复用代码的来源与许可见 [NOTICE](NOTICE)：aws-samples/sample-crawl4ai-bedrock-knowledge-base（MIT-0）和 luminati-io/bedrock-web-kb-brightdata（MIT-0）。
