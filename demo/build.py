#!/usr/bin/env python3
"""Build the crawl2rag demo video: Chinese narration, burned-in subtitles, animated architecture.
    demo/.venv/bin/python demo/build.py                     # full video
    demo/.venv/bin/python demo/build.py --frames 12,40.5    # preview stills only
    demo/.venv/bin/python demo/build.py --gif               # docs/demo.gif from the rendered MP4
Narration comes from Amazon Polly (neural voice Zhiyu) and is cached in demo/.cache/tts/, so only
changed lines are synthesized again. Frames are rendered by headless Google Chrome through
Playwright and encoded with the ffmpeg binary from imageio-ffmpeg. Outputs go to demo/out/.
Edit demo/storyboard.py to change the narration or what moves on screen.
"""
import argparse
import base64
import hashlib
import html
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import boto3
import imageio_ffmpeg

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "out"
CACHE = HERE / ".cache"
sys.path.insert(0, str(ROOT / "scripts"))
import draw_architecture as da  # noqa: E402
from storyboard import FULL, SAY, SCENES, SEARCH  # noqa: E402

FF = imageio_ffmpeg.get_ffmpeg_exe()
VOICE, SR = "Zhiyu", 24000
W, H = 1920, 1080
GIF, GIF_SCENE, GIF_WIDTH, GIF_FPS = ROOT / "docs" / "demo.gif", "search", 1280, 12
BUILD_ORDER = ["sched", "fn_sched", "q_sites", "fn_submit", "firecrawl", "web", "fargate", "apigw",
               "fn_webhook", "raw", "fn_process", "kb", "archive", "ddb", "sns", "q_ingest", "fn_ingest",
               "secrets", "consumers", "quick", "app"]


# ---- narration ---------------------------------------------------------------------------
_say_re = re.compile("|".join(re.escape(html.escape(k, quote=False)) for k in sorted(SAY, key=len, reverse=True)))


def ssml(lines: list[str]) -> str:
    def line(text: str) -> str:
        return _say_re.sub(lambda m: SAY[html.unescape(m.group(0))], html.escape(text, quote=False))
    return "<speak>" + "".join(f'<mark name="L{i}"/>{line(t)}' for i, t in enumerate(lines)) + "</speak>"


def tts(polly, text: str) -> tuple[bytes, dict[str, float]]:
    """Return (16-bit mono PCM at SR, {mark name: seconds}) for one scene, cached by content."""
    key = hashlib.sha256(f"{VOICE}|neural|{text}".encode()).hexdigest()[:20]
    mp3, marks_file = CACHE / "tts" / f"{key}.mp3", CACHE / "tts" / f"{key}.json"
    if not mp3.exists():
        mp3.parent.mkdir(parents=True, exist_ok=True)
        args = dict(Engine="neural", VoiceId=VOICE, TextType="ssml", Text=text)
        marks = polly.synthesize_speech(**args, OutputFormat="json", SpeechMarkTypes=["ssml"])["AudioStream"].read()
        audio = polly.synthesize_speech(**args, OutputFormat="mp3", SampleRate=str(SR))["AudioStream"].read()
        marks_file.write_bytes(marks)
        mp3.write_bytes(audio)
        print(f"  synthesized {key} ({len(text)} chars)")
    marks = {}
    for row in marks_file.read_text().splitlines():
        if row.strip():
            m = json.loads(row)
            marks[m["value"]] = m["time"] / 1000
    pcm = subprocess.run([FF, "-v", "error", "-i", str(mp3), "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         check=True, capture_output=True).stdout
    return pcm, marks


def build_timeline(profile: str) -> tuple[dict, bytes]:
    polly = boto3.Session(profile_name=profile, region_name="us-east-1").client("polly")
    scenes, subtitles, segments = [], [], []
    cursor = 0.0
    for n, s in enumerate(SCENES):
        pcm, marks = tts(polly, ssml(s["lines"]))
        dur = len(pcm) / 2 / SR
        lead = 1.0 if n == 0 or s["kind"] == "title" else 0.6
        tail = 2.8 if s["kind"] == "outro" else 0.9
        t0, a0 = cursor, cursor + lead
        t1 = a0 + dur + tail
        starts = [a0 + marks[f"L{i}"] for i in range(len(s["lines"]))]
        for i, text in enumerate(s["lines"]):
            end = starts[i + 1] if i + 1 < len(starts) else a0 + dur + 0.2
            subtitles.append({"t0": round(starts[i], 3), "t1": round(end, 3), "text": text})
        cues = [{"t": round(starts[i], 3), **c} for i, c in sorted(s.get("cues", {}).items())]
        scenes.append({"id": s["id"], "kind": s["kind"], "header": s["header"], "step": s.get("step", -1),
                       "camera": list(s.get("camera", FULL)), "t0": round(t0, 3), "t1": round(t1, 3),
                       "cues": cues, "build": bool(s.get("build"))})
        segments.append((a0, pcm))
        cursor = t1
    total = cursor
    runs = []
    for sc in scenes:
        if runs and runs[-1]["kind"] == sc["kind"]:
            runs[-1]["t1"] = sc["t1"]
        else:
            runs.append({"kind": sc["kind"], "t0": sc["t0"], "t1": sc["t1"], "last": False})
    runs[-1]["last"] = True
    audio = bytearray(int(total * SR) * 2)
    for a0, pcm in segments:
        off = int(a0 * SR) * 2
        audio[off:off + len(pcm)] = pcm
    return {"duration": round(total, 3), "scenes": scenes, "subtitles": subtitles, "runs": runs}, bytes(audio)


def build_times(timeline: dict) -> dict:
    """Appear times for the diagram build-up in the scene marked build=True."""
    sc = next((s for s in timeline["scenes"] if s["build"]), None)
    if not sc:
        return {}
    lines = [x for x in timeline["subtitles"] if sc["t0"] <= x["t0"] < sc["t1"]]
    start, end = lines[1]["t0"], lines[3]["t0"] if len(lines) > 3 else sc["t1"] - 1
    out = {nid: round(start + (end - start) * i / len(BUILD_ORDER), 3) for i, nid in enumerate(BUILD_ORDER)}
    out["bedrock"] = end
    out["__groups"] = sc["t0"] + 0.2
    out["__badges"] = end
    return out


# ---- diagram -----------------------------------------------------------------------------
def icon_root() -> Path:
    saved, sys.argv = sys.argv, sys.argv[:1]  # draw_architecture reads an optional ICON_DIR argument
    try:
        return da.icon_dir()
    finally:
        sys.argv = saved


def node_boxes() -> dict[str, tuple[float, float, float, float]]:
    boxes = {nid: (cx - da.H2, cy - da.H2, cx + da.H2, cy + da.H2) for nid, (_, cx, cy, *_r) in da.NODES.items()}
    for x1, y1, x2, y2, name, *_ in da.GROUPS:
        if name == "使用方":
            boxes["consumers"] = (x1, y1, x2, y2)
    return boxes


def _box_dist(p, box) -> float:
    x, y = p
    dx = max(box[0] - x, 0, x - box[2])
    dy = max(box[1] - y, 0, y - box[3])
    return (dx * dx + dy * dy) ** 0.5


def _on_segment(p, a, b) -> bool:
    (x, y), (x1, y1), (x2, y2) = p, a, b
    return min(x1, x2) - .5 <= x <= max(x1, x2) + .5 and min(y1, y2) - .5 <= y <= max(y1, y2) + .5 and \
        abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) < 1


def resolve_edges() -> list[dict]:
    """Name every edge "from>to" and give it the full path for the flow animation. An edge that
    starts on another edge (a fan-out) inherits that edge's source; one that ends on another edge
    (a merge) inherits its target."""
    boxes = node_boxes()
    raw = [{"id": f"e-{k}", "pts": [list(p) for p in pts], "arrow": arrow} for k, (pts, arrow, _d, _l) in enumerate(da.EDGES)]

    def touch(p):
        best = min(boxes, key=lambda n: _box_dist(p, boxes[n]))
        return best if _box_dist(p, boxes[best]) < 4 else None

    def host(p, me):
        for e in raw:
            if e is not me and any(_on_segment(p, a, b) for a, b in zip(e["pts"], e["pts"][1:])):
                return e
        raise ValueError(f"edge endpoint {p} touches no node or edge")

    def source(e):
        n = touch(e["pts"][0])
        if n:
            return n, e["pts"]
        h = host(e["pts"][0], e)
        name, path = source(h)
        cut = next(i for i, (a, b) in enumerate(zip(h["pts"], h["pts"][1:])) if _on_segment(e["pts"][0], a, b))
        return name, path[:len(path) - len(h["pts"]) + cut + 1] + e["pts"]

    def target(e, path):
        n = touch(e["pts"][-1])
        if n:
            return n, path, e["arrow"]
        h = host(e["pts"][-1], e)
        cut = next(i for i, (a, b) in enumerate(zip(h["pts"], h["pts"][1:])) if _on_segment(e["pts"][-1], a, b))
        return target(h, path + h["pts"][cut + 1:])

    out = []
    for e in raw:
        src, path = source(e)
        dst, path, arrow = target(e, path)
        out.append({"id": e["id"], "name": f"{src}>{dst}", "from": src, "to": dst, "pts": path, "arrow": arrow})
    names = [e["name"] for e in out]
    assert len(names) == len(set(names)), names
    return out


def video_svg(icons: Path) -> str:
    used = {n[0] for n in da.NODES.values()} | {"g-cloud", "g-region", "g-vpc"}
    defs = [f'<symbol id="{k}" viewBox="0 0 1 1"><image href="data:image/svg+xml;base64,'
            f'{base64.b64encode((icons / da.ICONS[k]).read_bytes()).decode()}" width="1" height="1"/></symbol>'
            for k in sorted(used)]
    for mid, color in (("arrow", da.LINE), ("arrow-hl", "#FF9900")):
        defs.append(f'<marker id="{mid}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
                    f'orient="auto-start-reverse" markerUnits="userSpaceOnUse"><path d="M0,0 L10,5 L0,10 z" fill="{color}"/></marker>')
    body = []
    for i, g in enumerate(da.GROUPS):
        gid = "consumers" if g[4] == "使用方" else f"grp{i}"
        body.append(f'<g class="grp" id="grp-{gid}">' + "".join(da.group(*g)) + "</g>")
    for k, (points, arrow, dashed, lbl) in enumerate(da.EDGES):
        d = " ".join(f"{x},{y}" for x, y in points)
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        head = ' marker-end="url(#arrow)"' if arrow else ""
        part = f'<polyline points="{d}" fill="none" stroke="{da.LINE}" stroke-width="1.6"{dash}{head}/>'
        if lbl:
            s, x, y, anchor = lbl
            part += da.text(x, y, s, 12, da.GREY, anchor, 400, halo=True)
        body.append(f'<g class="edge" id="e-{k}">{part}</g>')
    body.append('<g id="hl"></g>')
    for nid, (icon, cx, cy, title, details, side) in da.NODES.items():
        body.append(f'<g class="node" id="n-{nid}" data-id="{nid}" data-cx="{cx}" data-cy="{cy}">'
                    f'<rect class="halo" x="{cx - 33}" y="{cy - 33}" width="66" height="66" rx="9" fill="#FFF4E0" '
                    f'stroke="#FF9900" stroke-width="3" style="opacity:0"/>'
                    f'<use href="#{icon}" x="{cx - da.H2}" y="{cy - da.H2}" width="{da.S}" height="{da.S}"/>'
                    + "".join(da.label(cx, cy, title, details, side)) + "</g>")
    for n, cx, cy in da.BADGES:
        body.append(f'<g class="badge" data-n="{n}" data-cx="{cx}" data-cy="{cy}"><circle cx="{cx}" cy="{cy}" r="12" '
                    f'fill="{da.INK}"/>{da.text(cx, cy + 5, str(n), 14, "#FFFFFF", "middle", 700)}</g>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{da.W}" height="{da.H}" viewBox="0 0 {da.W} {da.H}" '
            f'font-family="{da.FONT}"><defs>{"".join(defs)}</defs>'
            f'<rect x="-2000" y="-2000" width="6000" height="6000" fill="#FFFFFF"/>{"".join(body)}</svg>')


def html_icons() -> dict[str, str]:
    root = icon_root()

    def uri(path: Path) -> str:
        return "data:image/svg+xml;base64," + base64.b64encode(path.read_bytes()).decode()
    out = {k: uri(root / da.ICONS[k]) for k in ("scheduler", "lambda", "sqs", "apigw", "bucket", "ddb", "sns",
                                                 "bedrock", "saas", "fargate", "secrets")}
    out["arch"] = uri(ROOT / "docs" / "architecture.svg")
    return out


def search_data() -> dict:
    """Recorded Retrieve responses and the search page, for the search scene."""
    rec = CACHE / "search_demo.json"
    if not rec.exists():
        sys.exit("missing demo/.cache/search_demo.json; run demo/capture_search.py first")
    data = json.loads(rec.read_text())
    if data["search"] != SEARCH:
        sys.exit("SEARCH in storyboard.py changed since the last capture; run demo/capture_search.py again")
    page = (HERE / "search_ui" / "index.html").read_text(encoding="utf-8")
    page = page.replace("<script>", "<script>window.REPLAY = true;", 1)
    return {"search": {k: data[k] for k in ("info", "first", "second")} | {"query": SEARCH["query"], "n": SEARCH["n"],
                                                                          "agency": SEARCH["agency"]},
            "searchHtml": page}


# ---- terminal ----------------------------------------------------------------------------
def dry_run_lines() -> list[dict]:
    cached = CACHE / "dry_run.txt"
    if not cached.exists():
        py = ROOT / ".venv" / "bin" / "python"
        if not py.exists():
            sys.exit("needs the project venv (.venv) to capture scripts/dry_run.py output; see README")
        out = subprocess.run([str(py), "scripts/dry_run.py"], cwd=ROOT, check=True, capture_output=True, text=True)
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(out.stdout)
    lines, group, skip = [], "round1", 0
    for raw in cached.read_text().splitlines():
        if raw.startswith("sample sidecar"):
            skip = 2
        if skip:
            skip -= 1
            continue
        if not raw.strip():
            continue
        m = re.match(r"== round (\d)", raw)
        if m:
            group = f"round{m.group(1)}"
        s = html.escape(raw)
        s = re.sub(r"^(== .*)$", r'<span class="h">\1</span>', s)
        s = re.sub(r"\b(create)\b", r'<span class="g">\1</span>', s)
        s = re.sub(r"\b(skip)\b|(\(unchanged content\))|(v-)", lambda x: f'<span class="d">{x.group(0)}</span>', s)
        s = re.sub(r"(\(content changed\)|withdrawn \d+ document\(s\)|'withdrawn': \d+)", r'<span class="w">\1</span>', s)
        lines.append({"html": s, "group": group})
    return lines


# ---- output ------------------------------------------------------------------------------
def srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def write_wav(path: Path, pcm: bytes) -> None:
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)


def render(player: Path, times: list[float], fps: int, mp4: Path | None, wav: Path | None,
           stills: list[tuple[float, Path]]) -> None:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
        errors = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(player.as_uri())
        page.wait_for_function("typeof window.seek === 'function' && window.__ready === true", timeout=30000)
        page.evaluate("document.fonts.ready.then(() => true)")
        if errors:
            sys.exit("player errors: " + "; ".join(errors))
        space = page.evaluate("window.__insetSpace")
        for iid, h in page.evaluate("window.__insetHeights"):
            if h > space - 10:
                print(f"  WARNING inset {iid} is {h}px tall, panel has {space}px", file=sys.stderr)
        cdp = page.context.new_cdp_session(page)

        def grab(t: float, fmt: str = "jpeg") -> bytes:
            page.evaluate(f"seek({t:.4f})")
            opts = {"format": fmt} | ({"quality": 92} if fmt == "jpeg" else {})
            return base64.b64decode(cdp.send("Page.captureScreenshot", opts)["data"])

        for t, path in stills:
            path.write_bytes(grab(t, "png"))
            print(f"  still {t:7.2f}s -> {path.relative_to(HERE)}")
        if mp4:
            cmd = [FF, "-y", "-v", "error", "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "-",
                   "-i", str(wav), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                   "-vf", "scale=in_range=pc:out_range=tv,format=yuv420p", "-color_range", "tv", "-c:v", "libx264", "-preset", "medium",
                   "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                   "-movflags", "+faststart", "-shortest", str(mp4)]
            ff = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            start = time.time()
            for i, t in enumerate(times):
                ff.stdin.write(grab(t))
                if i % (fps * 10) == 0:
                    print(f"  frame {i}/{len(times)}  {time.time() - start:6.0f}s elapsed", flush=True)
            ff.stdin.close()
            if ff.wait():
                sys.exit("ffmpeg failed")
        if errors:
            sys.exit("player errors: " + "; ".join(errors))
        browser.close()


def make_gif(timeline: dict) -> None:
    """Silent GIF of one scene for the README; the burned-in subtitles carry the narration."""
    mp4 = OUT / "crawl2rag-demo.mp4"
    if not mp4.exists():
        sys.exit("render the video first: demo/.venv/bin/python demo/build.py")
    sc = next(s for s in timeline["scenes"] if s["id"] == GIF_SCENE)
    t0, t1 = sc["t0"], sc["t1"] - 0.3  # stop before the cross-fade into the next scene
    graph = (f"fps={GIF_FPS},scale={GIF_WIDTH}:-1:flags=lanczos,split[a][b];"
             "[a]palettegen=max_colors=160:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle")
    subprocess.run([FF, "-v", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}", "-i", str(mp4),
                    "-filter_complex", graph, str(GIF)], check=True)
    print(f"wrote {GIF.relative_to(ROOT)} ({GIF.stat().st_size / 1e6:.1f} MB, {t1 - t0:.0f} s)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", default="global", help="AWS profile for Amazon Polly")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--frames", help="comma-separated times in seconds: write preview stills only")
    ap.add_argument("--gif", action="store_true", help=f"write {GIF.relative_to(ROOT)} (the {GIF_SCENE} scene) "
                    "from the rendered MP4, then stop")
    args = ap.parse_args()

    OUT.mkdir(exist_ok=True)
    timeline, pcm = build_timeline(args.profile)
    if args.gif:
        return make_gif(timeline)
    data = {"timeline": timeline, "svg": video_svg(icon_root()), "edges": resolve_edges(), **search_data(),
            "build": build_times(timeline), "terminal": dry_run_lines(),
            "icons": html_icons()}
    player = OUT / "player.html"
    player.write_text((HERE / "player.html").read_text(encoding="utf-8")
                      .replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")), encoding="utf-8")
    srt = OUT / "crawl2rag-demo.srt"
    srt.write_text("\n".join(f"{i}\n{srt_time(s['t0'])} --> {srt_time(s['t1'])}\n{s['text']}\n"
                             for i, s in enumerate(timeline["subtitles"], 1)), encoding="utf-8")
    wav = OUT / "narration.wav"
    write_wav(wav, pcm)
    total = timeline["duration"]
    print(f"timeline {total:.1f}s, {len(timeline['subtitles'])} subtitle lines -> {player.relative_to(HERE)}")

    if args.frames:
        times = [float(x) for x in args.frames.split(",")]
        render(player, [], args.fps, None, None, [(t, OUT / f"still_{t:07.2f}.png") for t in times])
        return
    poster_t = next(s for s in timeline["scenes"] if s["id"] == "step4")["t1"] - 1.5
    frames = [i / args.fps for i in range(int(total * args.fps))]
    mp4 = OUT / "crawl2rag-demo.mp4"
    render(player, frames, args.fps, mp4, wav, [(poster_t, OUT / "poster.png")])
    print(f"wrote {mp4.relative_to(HERE)} ({mp4.stat().st_size / 1e6:.1f} MB), {srt.name}, poster.png")


if __name__ == "__main__":
    main()
