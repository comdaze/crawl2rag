"""Storyboard for the crawl2rag demo video: narration, subtitles and what moves on screen.

Every scene has `lines`: one subtitle line each, spoken in order. `cues` maps a line index to the
actions that start when that line starts, so the animation follows the voice:
    focus  [node ids]          highlight nodes (others are dimmed in step scenes)
    flow   ["from>to", ...]    draw an edge in orange and run dots along it
    show   [element ids]       reveal HTML elements of the scene (cards, chips, rows)
Node ids are the keys of NODES in scripts/draw_architecture.py; "consumers" is the 使用方 group.
`camera` is (center x, center y, width) in diagram coordinates.
"""

# Pronunciation fixes for the Polly voice. Subtitles always show the written form.
SAY = {
    "crawl2rag": '<sub alias="crawl to rag">crawl2rag</sub>',
    "Crawl4AI": '<sub alias="Crawl for AI">Crawl4AI</sub>',
    "create_kb": '<sub alias="create KB">create_kb</sub>',
    "RunTask": '<sub alias="Run Task">RunTask</sub>',
    "HMAC": '<say-as interpret-as="characters">HMAC</say-as>',
    "kb 前缀": '<sub alias="K B 前缀">kb 前缀</sub>',
    "kb 里": '<sub alias="K B 里">kb 里</sub>',
    "dry run": '<sub alias="dry run">dry run</sub>',
}

FULL = (750, 520, 1700)

# The search scene replays real Retrieve responses recorded by demo/capture_search.py.
SEARCH = {"query": "How often should audit trails be reviewed?", "n": 5, "agency": "EMA"}

SCENES = [
    {
        "id": "search", "kind": "search", "header": "检索效果演示",
        "lines": [
            "先看效果：这是一个连接到 Amazon Bedrock 知识库的检索页面。",
            "我们问一个具体问题：审计追踪应该多久审核一次？",
            "排在第一的，正是 FDA 指南里回答这个问题的段落，还带着来源链接、机构和版本号。",
            "再把机构限定为 EMA，结果就只来自欧洲药品管理局的问答。",
            "右边是实际发给 Retrieve 接口的过滤条件。用中文提问，也能命中同一段英文原文。",
        ],
        "cues": {0: {"search": "intro"}, 1: {"search": "type"}, 2: {"search": "submit"},
                 3: {"search": "filter"}, 4: {"search": "explain"}},
    },
    {
        "id": "title", "kind": "title", "header": "",
        "lines": ["这些内容来自 crawl2rag：一条通用的流水线，", "把一组网站变成 AWS 上带版本管理的 RAG 知识库。"],
        "cues": {0: {"show": ["t-name"]}, 1: {"show": ["t-sub", "t-icons"]}},
    },
    {
        "id": "config", "kind": "config", "header": "配置驱动",
        "lines": [
            "它完全由配置驱动。",
            "一份站点清单，决定采哪些站、多久采一次；",
            "一份元数据 schema，决定每个文档带哪些可过滤的字段。",
            "采集可以交给 Firecrawl SaaS，",
            "也可以用跑在 Fargate 上的 Crawl4AI 自己完成。",
        ],
        "cues": {1: {"show": ["c-sites"]}, 2: {"show": ["c-schema"]}, 3: {"show": ["c-fc"]},
                 4: {"show": ["c-c4"]}},
    },
    {
        "id": "overview", "kind": "diagram", "header": "整体架构", "step": 0, "camera": FULL,
        "lines": [
            "接下来看整体架构。",
            "整条流水线都是无服务器的：",
            "EventBridge、Lambda、SQS、API Gateway、S3 和 DynamoDB，",
            "最后落到 Amazon Bedrock 托管知识库。",
        ],
        "build": True,
        "cues": {3: {"focus": ["bedrock"]}},
    },
    {
        "id": "step1", "kind": "diagram", "header": "① 定时调度", "step": 1, "camera": (360, 450, 700),
        "lines": [
            "第一步，EventBridge Scheduler 每天凌晨两点调用 scheduler 函数。",
            "它读取站点清单，挑出今天到期的站点，",
            "每个站点往 SQS 队列发一条消息，失败的消息进入死信队列。",
        ],
        "cues": {0: {"focus": ["sched", "fn_sched"], "flow": ["sched>fn_sched"], "show": ["i-sched"]},
                 2: {"focus": ["q_sites"], "flow": ["fn_sched>q_sites"]}},
    },
    {
        "id": "step2", "kind": "diagram", "header": "② 提交采集", "step": 2, "camera": (640, 350, 1010),
        "lines": [
            "第二步，submit 函数按采集器路由。",
            "Firecrawl 站点调用 crawl 接口，并带上 webhook 地址；",
            "中国区站点用 RunTask 启动 Fargate 上的 Crawl4AI 任务。",
            "Lambda 只负责提交，从不在函数里等待爬取完成。",
        ],
        "cues": {0: {"focus": ["q_sites", "fn_submit"], "flow": ["q_sites>fn_submit"], "show": ["i-route"]},
                 1: {"focus": ["firecrawl"], "flow": ["fn_submit>firecrawl"], "show": ["r-fc"]},
                 2: {"focus": ["fargate"], "flow": ["fn_submit>fargate"], "show": ["r-c4"]},
                 3: {"show": ["r-note"]}},
    },
    {
        "id": "step3", "kind": "diagram", "header": "③ 回调写入", "step": 3, "camera": (1010, 345, 1030),
        "lines": [
            "第三步，Firecrawl 每抓完一页，就回调 API Gateway。",
            "webhook 函数先校验 HMAC 签名，再确认站点和域名都在清单里，",
            "然后把 Markdown 和元数据 sidecar 写进 S3 的 raw 前缀。",
            "Crawl4AI 任务则自己抓取页面，直接写入 raw。",
        ],
        "cues": {0: {"focus": ["firecrawl", "web", "apigw"], "flow": ["firecrawl>web", "firecrawl>apigw"],
                     "show": ["i-hook"]},
                 1: {"focus": ["fn_webhook"], "flow": ["apigw>fn_webhook"], "show": ["h-1", "h-2"]},
                 2: {"focus": ["raw"], "flow": ["fn_webhook>raw"], "show": ["h-3"]},
                 3: {"focus": ["fargate"], "flow": ["fargate>web", "fargate>raw"]}},
    },
    {
        "id": "step4", "kind": "diagram", "header": "④ 版本处理", "step": 4, "camera": (1030, 670, 960),
        "lines": [
            "第四步，raw 下的新文件会触发 process 函数。",
            "它对归一化后的正文计算哈希，内容没变就直接跳过；",
            "内容变了就生成新版本，当前版本写入 kb 前缀，",
            "旧版本连同 sidecar 移到 archive，",
            "版本记录写进 DynamoDB，状态变化通过 SNS 通知订阅者。",
        ],
        "cues": {0: {"focus": ["raw", "fn_process"], "flow": ["raw>fn_process"], "show": ["i-ver"]},
                 1: {"show": ["v-hash"]},
                 2: {"focus": ["kb"], "flow": ["fn_process>kb"], "show": ["v-new"]},
                 3: {"focus": ["archive"], "flow": ["fn_process>archive"], "show": ["v-old"]},
                 4: {"focus": ["ddb", "sns"], "flow": ["fn_process>ddb", "fn_process>sns"], "show": ["v-ddb"]}},
    },
    {
        "id": "step5", "kind": "diagram", "header": "⑤ 摄取去抖", "step": 5, "camera": (905, 790, 960),
        "lines": [
            "第五步是摄取去抖。",
            "每个变更只往 ingest 队列发一条小消息，",
            "ingest 函数用五分钟的批窗口把它们合并，",
            "一次爬取只触发一次知识库同步。",
            "因为 kb 里只有当前版本，旧版本的分块会在增量同步时被删除。",
        ],
        "cues": {0: {"focus": ["fn_process", "q_ingest"], "flow": ["fn_process>q_ingest"], "show": ["i-batch"]},
                 1: {"show": ["b-msgs"]},
                 2: {"focus": ["fn_ingest"], "flow": ["q_ingest>fn_ingest"], "show": ["b-window"]},
                 3: {"focus": ["bedrock", "kb"], "flow": ["fn_ingest>bedrock", "kb>bedrock"], "show": ["b-job"]},
                 4: {"show": ["b-note"]}},
    },
    {
        "id": "step6", "kind": "diagram", "header": "⑥ 检索", "step": 6, "camera": (400, 715, 760),
        "lines": [
            "第六步就是开头演示的检索：应用、Agent 或 Amazon Quick 调用 Retrieve 接口，",
            "还可以按状态、发布日期、类别这些元数据过滤。",
        ],
        "cues": {0: {"focus": ["consumers", "quick", "app", "bedrock"], "flow": ["consumers>bedrock"],
                     "show": ["i-code"]},
                 1: {"show": ["k-filter"]}},
    },
    {
        "id": "recap", "kind": "diagram", "header": "全流程", "step": 7, "camera": FULL,
        "lines": ["六个步骤连起来，网站内容就能持续、可追溯地进入知识库。"],
        "cues": {0: {"flow": ["*"]}},
    },
    {
        "id": "dryrun", "kind": "terminal", "header": "本地 dry run",
        "lines": [
            "不需要 AWS 账号，也能在本地完整体验。",
            "dry run 用假采集器和内存中的 AWS 跑完整个流程：",
            "第一轮，八个页面都生成 v1；",
            "第二轮修改了部分页面，只为变化的页面生成 v2，没变的直接跳过；",
            "第三轮从清单删掉一个站点，它的文档被标为撤回。",
        ],
        "cues": {0: {"show": ["cmd"]}, 2: {"show": ["round1"]}, 3: {"show": ["round2"]}, 4: {"show": ["round3"]}},
    },
    {
        "id": "deploy", "kind": "deploy", "header": "部署到 AWS",
        "lines": [
            "部署到自己的账号也只要几步：",
            "用 CDK 部署整套栈，",
            "运行 create_kb 脚本创建托管知识库，",
            "带上知识库 ID 重新部署，",
            "然后手动触发第一次采集。",
        ],
        "cues": {1: {"show": ["d-1", "d-res"]}, 2: {"show": ["d-2", "d-kb"]}, 3: {"show": ["d-3"]}, 4: {"show": ["d-4"]}},
    },
    {
        "id": "outro", "kind": "outro", "header": "",
        "lines": ["这就是 crawl2rag，欢迎试用。"],
        "cues": {0: {"show": ["o-all", "o-arch"]}},
    },
]
