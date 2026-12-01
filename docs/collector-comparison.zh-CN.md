# 采集器对比：Crawl4AI vs Firecrawl（冒烟站点）

[English](collector-comparison.md) | 简体中文

背景：Firecrawl SaaS 不能用于这个客户，Crawl4AI 改为主采集器。本文用冒烟测试的 2 个公开页面（`examples/smoke/sites.yaml`）比较两者的输出质量。

## 方法

- **Firecrawl**：复用冒烟测试时已经存进 `raw/` 的输出（没有重新抓取，不消耗 credits）。设置是当时的默认值：`onlyMainContent: true`、markdown + changeTracking + JSON 抽取。
- **Crawl4AI**：在本地用仓库里的采集器（`crawl2rag.collectors.crawl4ai`，crawl4ai==0.9.2，和 Fargate 镜像同版本同配置）抓同样的站点，`max_depth: 1`、`limit: 5`。输出只写本地，不碰 `kb/` 和知识库。
- **元数据**：Crawl4AI 页面用 `crawl2rag.extract` 调 Bedrock（Amazon Nova Lite，US 跨区域推理配置 `us.amazon.nova-lite-v1:0`），使用和 Firecrawl 相同的 `metadata_schema`。两边都和人工核对的真值比较（`examples/smoke/compare_truth.json`）。
- **指标**（`crawl2rag.quality`）：
  - 噪声：总字符数、导航/样板行（"Skip to"、cookie、反馈表单、Home/Menu 链接等）、纯链接行占比；
  - 结构：标题、列表项、表格数量；
  - 完整性：每页从正文中选 3 句，检查是否出现；
  - 元数据：agency、title、doc_number、version、publish_date、doc_status、topics 逐字段比较；
  - 每页耗时、峰值内存（Crawl4AI 为 Python 进程加 Chromium 子进程的 RSS 峰值；Firecrawl 是 SaaS，耗时取 webhook 日志中 crawl.started 到页面写入的时间，内存无法测量）。

复现：

```bash
pip install -e ".[dev,crawl4ai]" && python -m playwright install chromium
python scripts/compare_collectors.py --download --extract-model us.amazon.nova-lite-v1:0
# 结果在 .compare/results.md 和 .compare/results.json（已被 git 忽略）
```

## 结果

### ICH Guidelines（`https://www.ich.org/page/ich-guidelines`）

| 指标 | Firecrawl | Crawl4AI（未调优） | Crawl4AI（调优） |
|---|---|---|---|
| 总字符数 | 445 | 367 | 2101 |
| 非空行数 | 6 | 5 | 15 |
| 导航/样板行 | 4 | 5 | 0 |
| 纯链接行 % | 16.7 | 0.0 | 0.0 |
| 标题 / 列表项 / 表格 | 2 / 0 / 0 | 1 / 0 / 0 | 5 / 0 / 0 |
| 关键句命中 | **0/3** | **0/3** | **3/3** |
| 元数据字段匹配 | 5/7 | — | 7/7 |
| 每页耗时 (s) | 9.6 | 5.2 | 9.3–9.7 |
| 峰值内存 (MB) | n/a | 538 | 807–843 |

ICH 是 Angular 单页应用，正文在 JavaScript 渲染后才出现。Firecrawl 和未调优的 Crawl4AI 都只拿到了 cookie 提示，正文完全缺失。调优后（等待 `article.page h1` 出现、只取 `article.page`）正文、四个类别的小标题都完整，且没有导航和 cookie 文本。

| 元数据字段 | 真值 | Firecrawl | Crawl4AI + Nova Lite |
|---|---|---|---|
| agency | ICH | ✅ ICH | ✅ ICH |
| title | ICH Guidelines | ✅ | ✅ |
| doc_number | 未说明 | ✅ 空 | ✅ 空 |
| version | 未说明 | ✅ 空 | ✅ 空 |
| publish_date | 未说明 | ✅ 空 | ✅ 空 |
| doc_status | 未说明（总览页） | ❌ final | ✅ 空 |
| topics | quality, safety, efficacy, multidisciplinary | ❌ 空 | ✅ 四个类别 |

### FDA Data Integrity Q&A（`https://www.fda.gov/regulatory-information/search-fda-guidance-documents/data-integrity-and-compliance-drug-cgmp-questions-and-answers`）

| 指标 | Firecrawl | Crawl4AI（未调优） | Crawl4AI（调优） |
|---|---|---|---|
| 总字符数 | 6343 | 2895 | 2259 |
| 非空行数 | 118 | 22 | 24 |
| 导航/样板行 | 18 | 8 | 3 |
| 纯链接行 % | 9.3 | 36.4 | 16.7 |
| 标题 / 列表项 / 表格 | 5 / 10 / 0 | 1 / 8 / 0 | 2 / 1 / 0 |
| 关键句命中 | 3/3 | 3/3 | 3/3 |
| 元数据字段匹配 | 6/7 | — | 7/7 |
| 每页耗时 (s) | 8.7 | 4.9 | 4.8–5.4 |
| 峰值内存 (MB) | n/a | 834 | 823–884 |

Firecrawl 的输出以 4 行 "Skip to …" 链接、面包屑、"In this section" 导航开头，结尾是评论表单、"Success / Error / Was this page helpful?"。它多出来的标题和列表项大多是这些导航和表单（"Success"、"Error" 也被算作标题），不是正文结构。调优后的 Crawl4AI 只保留 `article#main-content`（去掉 `aside` 和 `form`）：标题、"December 2018"、"Final Level 1 Guidance"、案卷号和正文都在；剩下的纯链接行是"下载最终版指南""联邦公报通知"和案卷号链接，属于有用链接。它仍保留了 "Submit Comments" 一段邮寄地址（3 行样板）。

| 元数据字段 | 真值 | Firecrawl | Crawl4AI + Nova Lite |
|---|---|---|---|
| agency | FDA | ✅ Food and Drug Administration | ✅ Food and Drug Administration |
| title | Data Integrity and Compliance With Drug CGMP: Questions and Answers | ✅ | ✅（带 " \| FDA" 后缀） |
| doc_number | FDA-2018-D-3984 | ✅ | ✅ |
| version | 未说明 | ✅ 空 | ✅ 空（加规则后，见下） |
| publish_date | 2018-12 | ❌ 空 | ✅ 2018-12-13 |
| doc_status | final | ✅ final | ✅ final |
| topics | data integrity, CGMP, pharmaceutical quality | ✅ | ✅ |

## 结论

- **两个站点都是调优后的 Crawl4AI 更干净**：ICH 上它是唯一拿到正文的；FDA 上同样完整，噪声行从 18 降到 3，总长度约为 Firecrawl 的三分之一。
- **差距主要来自按站点调优，而不是工具本身**：未调优的 Crawl4AI 在 ICH 上和 Firecrawl 一样失败，在 FDA 上纯链接行更多。Firecrawl 也有 `waitFor`、`includeTags` 等选项，本次为不消耗 credits 没有调优重跑，所以这不是 Firecrawl 的最佳水平。
- **元数据**：Nova Lite + 同一 schema 在两个页面都是 7/7；Firecrawl 是 5/7 和 6/7。过程中修掉的问题：
  - 图片 URL 里的日期（`/files/2019-05/x.png`）被当作发布日期 → 抽取前把图片替换成 alt 文本；
  - 模型用 "N/A" 填空字段 → 丢弃占位值；
  - 模型把 "Final Guidance" 填进 version → 不含数字的 version 丢弃（修订号通常带数字，如 R2、Rev. 1）；
  - 提示词补充：version 只写修订号；只有页面明确说明时才填 doc_status 和日期。该提示词也用于 Firecrawl（重新部署后生效）。
- **资源**：Crawl4AI 本地每页约 5–10 秒，峰值内存约 0.8–0.9 GB（Chromium）。Fargate 任务默认 2 vCPU / 4 GB，足够单并发抓取。

## Bedrock 成本（本次对比）

3 次完整运行加 1 次可用性测试，共约 8.5k 输入 token、0.5k 输出 token。按 Nova Lite 约 $0.06 / 百万输入 token、$0.24 / 百万输出 token 计，约 **$0.0006**。每页约 1.3k 输入、80 输出 token，即约 $0.0001 / 页。

## 推荐配置

```yaml
sites:
  - id: ich-guidelines
    collector: crawl4ai
    crawl4ai:
      wait_for: "css:article.page h1"   # Angular：等正文渲染
      target_elements: ["article.page"] # 只要正文，丢掉导航和 cookie 提示
      markdown: raw                     # 已经限定范围，不再剪枝
  - id: fda-data-integrity
    collector: crawl4ai
    crawl4ai:
      target_elements: ["article#main-content"]
      excluded_selector: "aside, form"
      markdown: raw
```

- `target_elements` 只影响生成 Markdown 的范围，深度抓取仍会跟随页面其他位置的链接（`css_selector` 会连链接一起裁掉，不要用）。
- 已经用 `target_elements` 限定范围时用 `markdown: raw`：在 FDA 上，剪枝（fit）会把标题和案卷号行删掉。
- `remove_overlay_elements` 默认关闭：在 fda.gov 上它会把正文一起删掉。cookie 提示用 `target_elements` 排除。
- 元数据抽取：Fargate 部署时加 `-c extract_model_id=us.amazon.nova-lite-v1:0`（容器得到 `EXTRACT_MODEL_ID`，任务角色只获得该模型的 `bedrock:InvokeModel`）；本地 CLI 用 `--extract-model`。生命周期 `status` 仍由流水线决定，页面自述状态写入 `doc_status`。

## 切换到 collector=crawl4ai

冒烟站点已切换为 `collector: crawl4ai`（Fargate，镜像由 CodeBuild 构建，`-c collector_image=ecr`），并端到端验证：scheduler → Fargate 任务 → `raw/` → process → `kb/`（旧的 Firecrawl 版本移到 `archive/`）→ 增量同步（新增 2、删除 2）→ Retrieve 只返回新的 Crawl4AI 版本，返回内容中没有导航行。

仍需注意：

1. **没有变更检测**：Crawl4AI 没有 Firecrawl 的 changeTracking，每次抓取都会重写 `raw/`；`process` 按内容哈希跳过未变化的页面，知识库不会重复 embedding，但每页每次会多一次 S3 写入和一次 Lambda 调用。
2. **每个站点要单独调选择器**：未调优时 ICH 拿不到正文。新站点加入前先在本地跑一遍 `scripts/compare_collectors.py` 或 dry run 检查输出。站点设置打包在镜像里，改动后要重新构建镜像。
3. **FDA 评论区**：FDA 指南页底部的 "Submit Comments" 一段（评论方式和邮寄地址）仍在正文里。它和案卷号在同一个 `div.inset-column` 类下，要去掉需要更精确的选择器，尚未处理。
4. **标题后缀**：抽取的 FDA 标题带 " | FDA"（来自网页 `<title>`），检索不受影响，必要时可在抽取后去掉站点后缀。
5. **中国区**：若最终部署在中国区，那里没有 Bedrock，LLM 抽取需要换成可用的模型服务；采集本身不受影响。
