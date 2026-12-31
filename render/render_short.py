import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import edge_tts
import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = ROOT / "work"
DIST_DIR = ROOT / "dist"

VOICE_MAP = {
    "sharp_analyst": "en-US-AndrewNeural",
    "energetic_engineer": "en-US-GuyNeural",
    "calm_architect": "en-US-BrianNeural",
}

PACE_CONFIG = {
    "fast": {"rate": "+12%", "pad": 0.16},
    "punchy": {"rate": "+8%", "pad": 0.22},
    "analytical": {"rate": "+2%", "pad": 0.30},
}


def run_cmd(cmd: list[str], cwd: Path | None = None) -> str:
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}):\n{res.stderr[-1500:]}")
    return res.stdout.strip()


def probe_duration(audio_path: Path) -> float:
    out = run_cmd([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ])
    return max(0.8, float(out))


def sanitize_hex(value: str | None) -> str:
    if value and re.fullmatch(r"#[0-9a-fA-F]{6}", value.strip()):
        return value.strip()
    return "#38bdf8"


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def hex_to_ass_bgr(hex_color: str) -> str:
    r, g, b = hex_to_rgb(hex_color)
    return f"&H00{b:02X}{g:02X}{r:02X}&"


def format_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    if cs >= 100:
        s += 1
        cs = 0
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def load_job() -> tuple[str, str, dict[str, Any]]:
    raw_payload = os.getenv("JOB_PAYLOAD_JSON", "").strip()
    payload: dict[str, Any] = {}
    if raw_payload and raw_payload != "null":
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            payload = {}

    job_id = (payload.get("job_id") or os.getenv("JOB_ID_INPUT", "")).strip()
    slug = (payload.get("slug") or "").strip()
    script = payload.get("script")

    if not script:
        worker_url = os.getenv("WORKER_URL", "").rstrip("/")
        secret = os.getenv("INTERNAL_API_SECRET", "").strip()
        if not (job_id and worker_url and secret):
            raise RuntimeError("Missing script payload and cannot fetch from Worker (need JOB_ID + WORKER_URL + INTERNAL_API_SECRET)")
        print(f"[render] Fetching job {job_id} from Worker D1...")
        res = requests.get(
            f"{worker_url}/api/jobs/{job_id}",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=25,
        )
        res.raise_for_status()
        job = res.json()["job"]
        slug = slug or job.get("slug") or f"short-{job_id[:8]}"
        script = job.get("script")

    if not isinstance(script, dict) or not script.get("scenes"):
        raise ValueError("Job has no valid script.scenes to render")

    slug = re.sub(r"[^a-z0-9_-]+", "-", (slug or script.get("title", "short")).lower()).strip("-")[:50] or "short"
    return job_id, slug, script


async def synthesize_scene(text: str, out_mp3: Path, voice: str, rate: str) -> list[dict[str, Any]]:
    try:
        comm = edge_tts.Communicate(text, voice=voice, rate=rate, boundary="WordBoundary")
    except TypeError:
        comm = edge_tts.Communicate(text, voice=voice, rate=rate)

    words: list[dict[str, Any]] = []
    with out_mp3.open("wb") as f:
        async for chunk in comm.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                f.write(chunk["data"])
            elif ctype == "WordBoundary":
                start = chunk["offset"] / 10_000_000.0
                dur = chunk["duration"] / 10_000_000.0
                words.append({"text": chunk["text"], "start": start, "end": start + max(0.08, dur)})
    return words


def fallback_word_timings(text: str, duration: float) -> list[dict[str, Any]]:
    tokens = [t for t in text.split() if t.strip()]
    if not tokens:
        return []
    step = duration / len(tokens)
    return [
        {"text": tok, "start": i * step, "end": (i + 1) * step}
        for i, tok in enumerate(tokens)
    ]


def build_scene_html(
    scene: dict[str, Any],
    idx: int,
    total: int,
    pillar: str,
    accent: str,
    dm_keyword: str,
) -> str:
    r, g, b = hex_to_rgb(accent)
    vtype = (scene.get("visual_type") or "stat_card").lower()
    headline = html.escape(scene.get("headline") or "")
    metric = html.escape(scene.get("highlight_metric") or "")
    bullets = [html.escape(str(x)) for x in (scene.get("bullets") or []) if str(x).strip()]
    pillar_esc = html.escape((pillar or "tech-workflow").upper())

    progress_bars = "".join(
        f'<div class="seg {"active" if i <= idx else ""}"></div>' for i in range(total)
    )

    metric_html = f'<div class="badge">{metric}</div>' if metric else ""

    if vtype in ("code_snippet", "terminal_demo"):
        prompt = "$ " if vtype == "terminal_demo" else "> "
        win_title = "bash — local-audit" if vtype == "terminal_demo" else "inspect.ts — telemetry"
        lines_html = "".join(
            f'<div class="term-line"><span class="prompt">{prompt}</span>{line}</div>'
            for line in bullets
        )
        body_html = f"""
        <div class="terminal">
          <div class="term-bar">
            <span class="dot red"></span><span class="dot yellow"></span><span class="dot green"></span>
            <span class="term-title">{win_title}</span>
          </div>
          <div class="term-body">
            {f'<div class="term-flag">FLAG: {metric}</div>' if metric else ''}
            {lines_html}
          </div>
        </div>"""
    elif vtype == "workflow_steps":
        steps_html = "".join(
            f'<div class="step"><div class="step-num">0{i + 1}</div><div class="step-txt">{b_txt}</div></div>'
            for i, b_txt in enumerate(bullets)
        )
        body_html = f'<div class="steps">{steps_html}</div>'
    elif vtype == "cta_card":
        kw = html.escape(dm_keyword or "STACK")
        sub_html = "".join(f'<div class="cta-sub">• {b_txt}</div>' for b_txt in bullets)
        body_html = f"""
        <div class="cta-box">
          <div class="cta-label">DROP A COMMENT BELOW</div>
          <div class="cta-kw">{kw}</div>
          <div class="cta-subs">{sub_html}</div>
        </div>"""
    else:
        cards_html = "".join(
            f'<div class="bullet-card"><span class="bar"></span><span>{b_txt}</span></div>'
            for b_txt in bullets
        )
        body_html = f'<div class="bullets">{cards_html}</div>'

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1080px; height: 1920px; overflow: hidden;
    background:
      radial-gradient(circle at 50% 24%, rgba({r},{g},{b},0.22), transparent 58%),
      radial-gradient(circle at 85% 82%, rgba({r},{g},{b},0.10), transparent 45%),
      linear-gradient(180deg, #070b14 0%, #0b1120 60%, #060911 100%);
    color: #f8fafc;
    font-family: 'DejaVu Sans', 'Liberation Sans', system-ui, sans-serif;
    position: relative;
  }}
  .grid-overlay {{
    position: absolute; inset: 0;
    background-image:
      linear-gradient(rgba(255,255,255,0.035) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255,255,255,0.035) 1px, transparent 1px);
    background-size: 64px 64px;
    mask-image: linear-gradient(180deg, rgba(0,0,0,0.85), rgba(0,0,0,0.15));
  }}
  .frame {{
    position: relative; z-index: 2;
    width: 100%; height: 100%;
    padding: 88px 72px 520px 72px;
    display: flex; flex-direction: column;
  }}
  .top-bar {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 26px;
  }}
  .brand {{
    font-size: 26px; font-weight: 800; letter-spacing: 0.14em; color: #cbd5e1;
  }}
  .brand span {{ color: {accent}; }}
  .pillar {{
    font-size: 21px; font-weight: 700; letter-spacing: 0.1em;
    color: {accent}; background: rgba({r},{g},{b},0.14);
    border: 1px solid rgba({r},{g},{b},0.45);
    padding: 10px 22px; border-radius: 999px;
  }}
  .progress {{ display: flex; gap: 10px; margin-bottom: 72px; }}
  .seg {{ flex: 1; height: 6px; border-radius: 999px; background: rgba(255,255,255,0.14); }}
  .seg.active {{ background: {accent}; box-shadow: 0 0 18px rgba({r},{g},{b},0.75); }}
  .center {{
    flex: 1; display: flex; flex-direction: column; justify-content: center; gap: 38px;
  }}
  .badge {{
    align-self: flex-start;
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 32px; font-weight: 800; letter-spacing: 0.04em;
    color: #ffffff;
    background: rgba({r},{g},{b},0.22);
    border: 2px solid {accent};
    padding: 14px 28px; border-radius: 16px;
    box-shadow: 0 0 36px rgba({r},{g},{b},0.35);
  }}
  h1 {{
    font-size: 86px; line-height: 1.08; font-weight: 900;
    letter-spacing: -0.025em; color: #ffffff;
    text-shadow: 0 8px 30px rgba(0,0,0,0.65);
  }}
  .bullets, .steps {{ display: flex; flex-direction: column; gap: 24px; margin-top: 8px; }}
  .bullet-card {{
    display: flex; align-items: center; gap: 24px;
    background: rgba(15, 23, 42, 0.84);
    border: 1px solid rgba(255,255,255,0.12);
    border-radius: 22px; padding: 30px 34px;
    font-size: 38px; font-weight: 600; line-height: 1.3; color: #e2e8f0;
  }}
  .bullet-card .bar {{
    width: 10px; min-height: 52px; align-self: stretch;
    border-radius: 999px; background: {accent};
    box-shadow: 0 0 18px rgba({r},{g},{b},0.8);
  }}
  .step {{
    display: flex; align-items: center; gap: 26px;
    background: rgba(15, 23, 42, 0.88);
    border: 1px solid rgba({r},{g},{b},0.35);
    border-radius: 22px; padding: 28px 32px;
  }}
  .step-num {{
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 34px; font-weight: 800; color: #070b14;
    background: {accent}; padding: 12px 18px; border-radius: 14px;
  }}
  .step-txt {{ font-size: 37px; font-weight: 700; color: #f1f5f9; line-height: 1.25; }}
  .terminal {{
    background: #0d1117; border: 2px solid rgba({r},{g},{b},0.48);
    border-radius: 24px; overflow: hidden;
    box-shadow: 0 24px 60px rgba(0,0,0,0.65);
  }}
  .term-bar {{
    display: flex; align-items: center; gap: 12px;
    background: #161b22; padding: 20px 26px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }}
  .dot {{ width: 18px; height: 18px; border-radius: 50%; display: inline-block; }}
  .dot.red {{ background: #ef4444; }}
  .dot.yellow {{ background: #f59e0b; }}
  .dot.green {{ background: #22c55e; }}
  .term-title {{
    margin-left: 14px; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 24px; color: #94a3b8;
  }}
  .term-body {{
    padding: 36px 34px; font-family: 'DejaVu Sans Mono', monospace;
    display: flex; flex-direction: column; gap: 22px;
  }}
  .term-flag {{
    font-size: 32px; font-weight: 800; color: {accent};
    background: rgba({r},{g},{b},0.14); padding: 14px 20px; border-radius: 12px;
  }}
  .term-line {{ font-size: 34px; line-height: 1.38; color: #e2e8f0; }}
  .prompt {{ color: {accent}; font-weight: 800; }}
  .cta-box {{
    background: linear-gradient(135deg, rgba({r},{g},{b},0.22), rgba(15,23,42,0.92));
    border: 3px solid {accent}; border-radius: 28px;
    padding: 48px 42px; text-align: center;
    box-shadow: 0 0 60px rgba({r},{g},{b},0.35);
  }}
  .cta-label {{
    font-size: 26px; font-weight: 800; letter-spacing: 0.16em; color: #cbd5e1;
    margin-bottom: 18px;
  }}
  .cta-kw {{
    font-size: 108px; font-weight: 900; letter-spacing: 0.08em;
    color: {accent}; margin-bottom: 24px;
    text-shadow: 0 0 40px rgba({r},{g},{b},0.65);
  }}
  .cta-subs {{ display: flex; flex-direction: column; gap: 14px; }}
  .cta-sub {{ font-size: 34px; font-weight: 600; color: #f1f5f9; }}
</style>
</head>
<body>
  <div class="grid-overlay"></div>
  <div class="frame">
    <div class="top-bar">
      <div class="brand">ZERO<span>REPEATS</span></div>
      <div class="pillar">{pillar_esc}</div>
    </div>
    <div class="progress">{progress_bars}</div>
    <div class="center">
      {metric_html if vtype not in ("code_snippet", "terminal_demo", "cta_card") else ""}
      <h1>{headline}</h1>
      {body_html}
    </div>
  </div>
</body>
</html>"""


def write_ass_subtitles(all_words: list[dict[str, Any]], accent_hex: str, ass_path: Path) -> None:
    accent_bgr = hex_to_ass_bgr(accent_hex)
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,68,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,6,2,2,70,70,320,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]

    # Group words into punchy 3-word phrases and highlight the active spoken word
    chunk_size = 3
    for i in range(0, len(all_words), chunk_size):
        group = all_words[i : i + chunk_size]
        for active_idx, w in enumerate(group):
            start_t = w["start"]
            end_t = group[active_idx + 1]["start"] if active_idx + 1 < len(group) else w["end"]
            if end_t <= start_t:
                end_t = start_t + 0.12

            parts = []
            for j, token in enumerate(group):
                safe = token["text"].replace("{", "").replace("}", "").replace("\\", "")
                if j == active_idx:
                    parts.append(f"{{\\c{accent_bgr}\\fscx108\\fscy108}}{safe}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    parts.append(safe)
            text_line = " ".join(parts)
            lines.append(
                f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{text_line}\n"
            )

    ass_path.write_text("".join(lines), encoding="utf-8")


def notify_worker(job_id: str, status: str, artifact_url: str | None = None, error_message: str | None = None) -> None:
    worker_url = os.getenv("WORKER_URL", "").rstrip("/")
    secret = os.getenv("INTERNAL_API_SECRET", "").strip()
    if not (job_id and worker_url and secret):
        return
    try:
        res = requests.post(
            f"{worker_url}/webhooks/render-complete",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            json={
                "job_id": job_id,
                "status": status,
                "artifact_url": artifact_url,
                "error_message": error_message,
            },
            timeout=20,
        )
        print(f"[worker] Callback ({status}) -> HTTP {res.status_code}")
    except Exception as exc:
        print(f"[worker] Callback warning: {exc}")


def send_telegram_video(mp4_path: Path, script: dict[str, Any], run_url: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat_id):
        print("[telegram] Bot credentials missing — skipping video preview upload.")
        return

    caption = (
        f"ZeroRepeats Preview Ready\n\n"
        f"{script.get('title', 'Untitled Short')}\n\n"
        f"{script.get('instagram_caption', '')}\n\n"
        f"Run: {run_url}"
    )[:1020]

    with mp4_path.open("rb") as vid:
        res = requests.post(
            f"https://api.telegram.org/bot{token}/sendVideo",
            data={"chat_id": chat_id, "caption": caption, "supports_streaming": "true"},
            files={"video": (mp4_path.name, vid, "video/mp4")},
            timeout=120,
        )
    if res.ok:
        print("[telegram] Preview MP4 delivered.")
    else:
        print(f"[telegram] Upload warning ({res.status_code}): {res.text[:300]}")


def render_pipeline() -> int:
    job_id = ""
    run_url = os.getenv("GITHUB_RUN_URL", "").strip() or None
    try:
        job_id, slug, script = load_job()
        scenes = script["scenes"]
        vdir = script.get("visual_direction") or {}
        accent = sanitize_hex(vdir.get("accent_hex"))
        voice = VOICE_MAP.get(vdir.get("voice_style", ""), "en-US-AndrewNeural")
        pace = PACE_CONFIG.get(vdir.get("pacing", ""), PACE_CONFIG["punchy"])
        pillar = script.get("topic_pillar", "ai-workflow")
        dm_keyword = script.get("dm_keyword", "STACK")

        print(f"[render] Job={job_id} | Slug={slug} | Scenes={len(scenes)} | Accent={accent} | Voice={voice}")

        if WORK_DIR.exists():
            shutil.rmtree(WORK_DIR)
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        DIST_DIR.mkdir(parents=True, exist_ok=True)

        # 1. Render all scene PNG slides via Playwright
        slide_paths: list[Path] = []
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
            for idx, scene in enumerate(scenes):
                html_str = build_scene_html(scene, idx, len(scenes), pillar, accent, dm_keyword)
                page.set_content(html_str, wait_until="load")
                png_path = WORK_DIR / f"slide_{idx:02d}.png"
                page.screenshot(path=str(png_path))
                slide_paths.append(png_path)
            browser.close()
        print(f"[render] Rendered {len(slide_paths)} HD slides.")

        # 2. Synthesize neural TTS + build motion-animated scene clips
        clip_paths: list[Path] = []
        all_words: list[dict[str, Any]] = []
        cursor_sec = 0.0
        fps = 30

        for idx, scene in enumerate(scenes):
            narration = (scene.get("narration") or scene.get("headline") or "").strip()
            audio_path = WORK_DIR / f"audio_{idx:02d}.mp3"
            words = asyncio.run(synthesize_scene(narration, audio_path, voice, pace["rate"]))
            raw_dur = probe_duration(audio_path)
            if not words:
                words = fallback_word_timings(narration, raw_dur)

            clip_frames = max(fps, int(round((raw_dur + pace["pad"]) * fps)))
            clip_dur = clip_frames / float(fps)

            for w in words:
                all_words.append({
                    "text": w["text"],
                    "start": cursor_sec + w["start"],
                    "end": cursor_sec + min(w["end"], clip_dur),
                })

            zoom_expr = (
                f"1+0.05*on/{clip_frames}" if idx % 2 == 0 else f"1.05-0.05*on/{clip_frames}"
            )
            vf = (
                f"scale=1620:2880,"
                f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"d={clip_frames}:s=1080x1920:fps={fps},format=yuv420p"
            )
            clip_path = WORK_DIR / f"clip_{idx:02d}.mp4"
            run_cmd([
                "ffmpeg", "-y",
                "-loop", "1", "-i", str(slide_paths[idx]),
                "-i", str(audio_path),
                "-vf", vf,
                "-af", f"apad=pad_dur={pace['pad']}",
                "-t", f"{clip_dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                str(clip_path),
            ])
            clip_paths.append(clip_path)
            cursor_sec += clip_dur

        # 3. Generate synced ASS captions + concatenate + burn captions + loudness normalize
        ass_path = WORK_DIR / "captions.ass"
        write_ass_subtitles(all_words, accent, ass_path)

        concat_inputs: list[str] = []
        filter_streams = []
        for i, cp in enumerate(clip_paths):
            concat_inputs.extend(["-i", str(cp)])
            filter_streams.append(f"[{i}:v][{i}:a]")

        filter_complex = (
            f"{''.join(filter_streams)}concat=n={len(clip_paths)}:v=1:a=1[vcat][acat];"
            f"[vcat]subtitles=captions.ass[vout];"
            f"[acat]loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
        )

        final_mp4 = DIST_DIR / f"{slug}.mp4"
        run_cmd(
            [
                "ffmpeg", "-y",
                *concat_inputs,
                "-filter_complex", filter_complex,
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                str(final_mp4),
            ],
            cwd=WORK_DIR,
        )

        size_mb = final_mp4.stat().st_size / (1024 * 1024)
        print(f"[render] Exported {final_mp4} ({size_mb:.2f} MB, {cursor_sec:.1f}s)")

        send_telegram_video(final_mp4, script, run_url or "")
        notify_worker(job_id, status="review", artifact_url=run_url)
        return 0

    except Exception as exc:
        print(f"[render] FATAL: {exc}", file=sys.stderr)
        notify_worker(job_id, status="failed", artifact_url=run_url, error_message=str(exc)[:400])
        return 1


if __name__ == "__main__":
    sys.exit(render_pipeline())