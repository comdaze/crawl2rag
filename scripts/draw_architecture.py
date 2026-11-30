#!/usr/bin/env python3
"""Draw docs/architecture.svg and docs/architecture.png with the official AWS Architecture Icons.
    python scripts/draw_architecture.py [ICON_DIR]
ICON_DIR is an unpacked AWS Architecture Icons package. Without it, the pinned release below is
downloaded once to ~/.cache/crawl2rag/. The PNG is rendered with headless Google Chrome; set
CHROME to its binary if it is not in the default macOS location. Edit GROUPS, NODES, EDGES and
BADGES below to change the diagram. Icons: https://aws.amazon.com/architecture/icons/
"""
import base64
import io
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
OUT_SVG = ROOT / "docs" / "architecture.svg"
OUT_PNG = ROOT / "docs" / "architecture.png"
ICON_RELEASE = "07312026"
ICON_URL = ("https://d1.awsstatic.com/onedam/marketing-channels/website/public/shared/"
            "architecture-icon-release/Icon-package_07312026.5846e92413caa21490223536cc97f1269e44fa92.zip")
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

W, H = 1500, 1040
S = 56  # icon size
INK, GREY, LINE = "#232F3E", "#545B64", "#232F3E"
FONT = "'Amazon Ember', 'Helvetica Neue', Arial, 'PingFang SC', 'Microsoft YaHei', sans-serif"

ARCH = f"Architecture-Service-Icons_{ICON_RELEASE}"
RES = f"Resource-Icons_{ICON_RELEASE}"
GROUP = f"Architecture-Group-Icons_{ICON_RELEASE}"
ICONS = {
    "lambda": f"{ARCH}/Arch_Compute/64/Arch_AWS-Lambda_64.svg",
    "sqs": f"{ARCH}/Arch_Application-Integration/64/Arch_Amazon-Simple-Queue-Service_64.svg",
    "sns": f"{ARCH}/Arch_Application-Integration/64/Arch_Amazon-Simple-Notification-Service_64.svg",
    "apigw": f"{ARCH}/Arch_Networking-Content-Delivery/64/Arch_Amazon-API-Gateway_64.svg",
    "fargate": f"{ARCH}/Arch_Containers/64/Arch_AWS-Fargate_64.svg",
    "ddb": f"{ARCH}/Arch_Databases/64/Arch_Amazon-DynamoDB_64.svg",
    "bedrock": f"{ARCH}/Arch_Artificial-Intelligence/64/Arch_Amazon-Bedrock_64.svg",
    "secrets": f"{ARCH}/Arch_Security-Identity/64/Arch_AWS-Secrets-Manager_64.svg",
    "quick": f"{ARCH}/Arch_Business-Applications/64/Arch_Amazon-Quick_64.svg",
    "scheduler": f"{RES}/Res_Application-Integration/Res_Amazon-EventBridge_Scheduler_48.svg",
    "bucket": f"{RES}/Res_Storage/Res_Amazon-Simple-Storage-Service_Bucket-With-Objects_48.svg",
    "globe": f"{RES}/Res_General-Icons/Res_48_Light/Res_Globe_48_Light.svg",
    "saas": f"{RES}/Res_General-Icons/Res_48_Light/Res_Internet_48_Light.svg",
    "client": f"{RES}/Res_General-Icons/Res_48_Light/Res_Client_48_Light.svg",
    "g-cloud": f"{GROUP}/AWS-Cloud-logo_32.svg",
    "g-region": f"{GROUP}/Region_32.svg",
    "g-vpc": f"{GROUP}/Virtual-private-cloud-VPC_32.svg",
}

# ---- layout --------------------------------------------------------------------------------
# group: (x1, y1, x2, y2, label, style, label offset); style is cloud | region | vpc | generic
GROUPS = [
    (620, 10, 1000, 252, "Internet", "generic", 0),
    (30, 282, 1470, 1012, "AWS Cloud", "cloud", 0),
    (52, 326, 1448, 990, "Region", "region", 0),
    (650, 476, 840, 640, "VPC", "vpc", 0),
    (88, 640, 392, 790, "使用方", "generic", 26),
]
# node: id -> (icon, cx, cy, title ("\n" splits lines), detail lines, label side: below | right | above)
NODES = {
    "sched": ("scheduler", 125, 430, "Amazon EventBridge\nScheduler", ["每天 02:00（可关闭）"], "below"),
    "fn_sched": ("lambda", 270, 430, "Lambda: scheduler", ["挑出到期站点"], "below"),
    "q_sites": ("sqs", 415, 430, "Amazon SQS", ["sites 队列 + DLQ"], "below"),
    "fn_submit": ("lambda", 560, 430, "Lambda: submit", ["按采集器路由"], "below"),
    "firecrawl": ("saas", 745, 106, "Firecrawl SaaS", ["/v2/crawl · /v2/scrape"], "above"),
    "web": ("globe", 745, 210, "公开网站", ["站点清单中的站点"], "right"),
    "fargate": ("fargate", 745, 548, "AWS Fargate: Crawl4AI", ["可选 · 中国区站点"], "below"),
    "apigw": ("apigw", 935, 430, "Amazon API Gateway", ["HTTP API · POST /firecrawl"], "below"),
    "fn_webhook": ("lambda", 1080, 430, "Lambda: webhook", ["校验 HMAC 签名"], "below"),
    "raw": ("bucket", 1225, 430, "S3 raw/", ["md + sidecar", "开启版本控制"], "right"),
    "fn_process": ("lambda", 1225, 715, "Lambda: process", ["哈希 / 去重", "版本迁移"], "right"),
    "kb": ("bucket", 945, 715, "S3 kb/", ["只有当前版本"], "below"),
    "bedrock": ("bedrock", 590, 715, "Amazon Bedrock Knowledge Bases", ["托管 KB · S3 数据源 kb/"], "above"),
    "quick": ("quick", 170, 710, "Amazon Quick", [], "below"),
    "app": ("client", 310, 710, "应用 / Agent", [], "below"),
    "archive": ("bucket", 1225, 895, "S3 archive/", ["被替代或撤回的版本"], "right"),
    "ddb": ("ddb", 1065, 895, "Amazon DynamoDB", ["versions 表"], "below"),
    "sns": ("sns", 905, 895, "Amazon SNS", ["状态变更通知"], "below"),
    "q_ingest": ("sqs", 745, 895, "Amazon SQS", ["ingest 队列", "5 分钟批窗口"], "below"),
    "fn_ingest": ("lambda", 590, 895, "Lambda: ingest", ["StartIngestionJob"], "below"),
    "secrets": ("secrets", 240, 895, "AWS Secrets Manager", ["Firecrawl API key 与 webhook secret", "submit / webhook 读取"], "below"),
}
H2 = S // 2
# edge: (points, arrowhead?, dashed?, label: (text, x, y, anchor) or None)
EDGES = [
    ([(153, 430), (242, 430)], True, False, None),
    ([(298, 430), (387, 430)], True, False, None),
    ([(443, 430), (532, 430)], True, False, None),
    ([(560, 430 - H2), (560, 106), (717, 106)], True, False, ("提交爬取（带 webhook）", 552, 200, "end")),
    ([(773, 106), (935, 106), (935, 430 - H2)], True, False, ("逐页回调", 943, 200, "start")),
    ([(745, 134), (745, 182)], True, False, ("抓取", 753, 162, "start")),
    ([(588, 430), (632, 430), (632, 548), (717, 548)], True, True, ("ecs:RunTask", 624, 525, "end")),
    ([(745, 548 - H2), (745, 238)], True, True, ("抓取", 753, 370, "start")),
    ([(963, 430), (1052, 430)], True, False, None),
    ([(1108, 430), (1197, 430)], True, False, None),
    ([(773, 548), (1155, 548), (1155, 430)], False, True, ("直接写入 raw/", 960, 540, "middle")),
    ([(1225, 430 + H2), (1225, 715 - H2)], True, False, ("ObjectCreated *.md", 1235, 580, "start")),
    ([(1197, 715), (973, 715)], True, False, None),
    ([(917, 715), (618, 715)], True, True, ("增量同步", 768, 707, "middle")),
    ([(392, 715), (562, 715)], True, False, ("Retrieve + 元数据过滤", 477, 707, "middle")),
    ([(1225, 715 + H2), (1225, 895 - H2)], True, False, None),
    ([(1225, 815), (745, 815), (745, 895 - H2)], True, False, None),
    ([(1065, 815), (1065, 895 - H2)], True, False, None),
    ([(905, 815), (905, 895 - H2)], True, False, None),
    ([(717, 895), (618, 895)], True, False, None),
    ([(590, 895 - H2), (590, 715 + H2)], True, False, None),
]
# numbered step badges: (number, cx, cy)
BADGES = [(1, 89, 396), (2, 524, 396), (3, 899, 396), (4, 1189, 681), (5, 709, 861), (6, 104, 656)]


# ---- rendering -----------------------------------------------------------------------------
def icon_dir() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).expanduser()
    cache = Path.home() / ".cache" / "crawl2rag" / f"aws-icons-{ICON_RELEASE}"
    if not (cache / ARCH).is_dir():
        print(f"downloading AWS Architecture Icons {ICON_RELEASE} ...", file=sys.stderr)
        with urllib.request.urlopen(ICON_URL, timeout=120) as resp:
            data = resp.read()
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            zf.extractall(cache, [n for n in zf.namelist() if not n.startswith("__MACOSX")])
    return cache


def text(x: float, y: float, s: str, size: int = 13, color: str = INK, anchor: str = "middle",
         weight: int = 400, halo: bool = False) -> str:
    extra = ' paint-order="stroke" stroke="#FFFFFF" stroke-width="5" stroke-linejoin="round"' if halo else ""
    return (f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{color}" '
            f'text-anchor="{anchor}"{extra}>{escape(s)}</text>')


def label(cx: float, cy: float, title: str, details: list[str], side: str) -> list[str]:
    lines = [(t, True) for t in title.split("\n")] + [(d, False) for d in details]
    if side == "below":
        y, anchor, x = cy + H2 + 18, "middle", cx
    elif side == "right":
        y, anchor, x = cy - 8 * (len(lines) - 1) + 5, "start", cx + H2 + 10
    else:  # above
        y, anchor, x = cy - H2 - 10 - 16 * (len(lines) - 1), "middle", cx
    return [text(x, y + 16 * i, t, 14 if bold else 12, INK if bold else GREY, anchor, 600 if bold else 400)
            for i, (t, bold) in enumerate(lines)]


def group(x1: int, y1: int, x2: int, y2: int, name: str, style: str, offset: int) -> list[str]:
    color, dash, icon = {
        "cloud": ("#242F3E", "", "g-cloud"),
        "region": ("#00A4A6", ' stroke-dasharray="6 4"', "g-region"),
        "vpc": ("#8C4FFF", "", "g-vpc"),
        "generic": ("#7D8998", ' stroke-dasharray="6 4"', None),
    }[style]
    out = [f'<rect x="{x1}" y="{y1}" width="{x2 - x1}" height="{y2 - y1}" fill="none" '
           f'stroke="{color}" stroke-width="1.5"{dash}/>']
    if icon:
        out.append(f'<use href="#{icon}" x="{x1}" y="{y1}" width="32" height="32"/>')
        out.append(text(x1 + 40, y1 + 21, name, 14, INK, "start", 400))
    else:
        out.append(text(x1 + 10 + offset, y1 + 21, name, 14, GREY, "start", 400))
    return out


def build_svg(icons: Path) -> str:
    used = {n[0] for n in NODES.values()} | {"g-cloud", "g-region", "g-vpc"}
    defs = []
    for key in sorted(used):
        data = base64.b64encode((icons / ICONS[key]).read_bytes()).decode()
        defs.append(f'<symbol id="{key}" viewBox="0 0 1 1"><image href="data:image/svg+xml;base64,{data}" '
                    f'width="1" height="1"/></symbol>')
    body = []
    for g in GROUPS:
        body += group(*g)
    for points, arrow, dashed, lbl in EDGES:
        d = " ".join(f"{x},{y}" for x, y in points)
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        head = ' marker-end="url(#arrow)"' if arrow else ""
        body.append(f'<polyline points="{d}" fill="none" stroke="{LINE}" stroke-width="1.6"{dash}{head}/>')
    for points, _, _, lbl in EDGES:
        if lbl:
            s, x, y, anchor = lbl
            body.append(text(x, y, s, 12, GREY, anchor, 400, halo=True))
    for icon, cx, cy, title, details, side in NODES.values():
        body.append(f'<use href="#{icon}" x="{cx - H2}" y="{cy - H2}" width="{S}" height="{S}"/>')
        body += label(cx, cy, title, details, side)
    for n, cx, cy in BADGES:
        body.append(f'<circle cx="{cx}" cy="{cy}" r="12" fill="{INK}"/>')
        body.append(text(cx, cy + 5, str(n), 14, "#FFFFFF", "middle", 700))
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        f'font-family="{FONT}">',
        "<defs>",
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
        f'orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M0,0 L10,5 L0,10 z" fill="{LINE}"/></marker>',
        *defs,
        "</defs>",
        f'<rect width="{W}" height="{H}" fill="#FFFFFF"/>',
        *body,
        "</svg>",
    ]) + "\n"


def render_png(svg: Path, png: Path) -> None:
    if not Path(CHROME).exists() and not shutil.which(CHROME):
        print(f"Chrome not found at {CHROME}; skipped {png.name}", file=sys.stderr)
        return
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "page.html"
        page.write_text(f'<html><body style="margin:0"><img src="{svg.as_uri()}" width="{W}" height="{H}">'
                        "</body></html>", encoding="utf-8")
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                        "--allow-file-access-from-files", "--force-device-scale-factor=2",
                        f"--window-size={W},{H}", f"--screenshot={png}", page.as_uri()],
                       check=True, capture_output=True)


def main() -> None:
    OUT_SVG.write_text(build_svg(icon_dir()), encoding="utf-8")
    render_png(OUT_SVG, OUT_PNG)
    print(f"wrote {OUT_SVG.relative_to(ROOT)} and {OUT_PNG.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
