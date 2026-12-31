import asyncio
from array import array
import base64
import html
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import edge_tts
import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = ROOT / "work"
DIST_DIR = ROOT / "dist"

FPS = 24

VOICE_MAP = {
    "sharp_analyst": "en-US-AndrewNeural",
    "energetic_engineer": "en-US-GuyNeural",
    "calm_architect": "en-US-BrianNeural",
}

PACE_CONFIG = {
    "fast": {"rate": "+14%", "pad": 0.14},
    "punchy": {"rate": "+10%", "pad": 0.18},
    "analytical": {"rate": "+4%", "pad": 0.24},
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
            raise RuntimeError("Missing script payload and cannot fetch from Worker")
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
    return [{"text": tok, "start": i * step, "end": (i + 1) * step} for i, tok in enumerate(tokens)]


def extract_audio_envelope(audio_path: Path, num_frames: int) -> list[float]:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(audio_path), "-f", "s16le", "-ac", "1", "-ar", "8000", "pipe:1"],
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        return [0.2] * num_frames

    samples = array("h")
    samples.frombytes(res.stdout)
    total = len(samples)
    if total == 0:
        return [0.2] * num_frames

    raw_vals: list[float] = []
    for f in range(num_frames):
        s0 = int((f / num_frames) * total)
        s1 = max(s0 + 1, int(((f + 1) / num_frames) * total))
        chunk = samples[s0:s1]
        if not chunk:
            raw_vals.append(0.0)
            continue
        rms = math.sqrt(sum(v * v for v in chunk) / len(chunk))
        raw_vals.append(rms)

    peak = max(raw_vals) or 1.0
    smoothed: list[float] = []
    prev = 0.1
    for v in raw_vals:
        norm = min(1.0, (v / peak) ** 0.75)
        cur = 0.55 * norm + 0.45 * prev
        smoothed.append(round(max(0.06, cur), 3))
        prev = cur
    return smoothed


def generate_soundtrack_wav(
    total_sec: float,
    cut_times: list[float],
    beat_times: list[float],
    out_wav: Path,
) -> None:
    """Synthesizes a subtle dark-tech ambient pulse bed + transition whooshes & UI micro-ticks."""
    sr = 22050
    total_samples = max(sr, int(round((total_sec + 0.5) * sr)))

    # 1. Precompute a seamless 4-second dark-tech synth & sub-pulse loop (120 BPM)
    loop_sec = 4.0
    loop_n = int(loop_sec * sr)
    loop_buf = [0.0] * loop_n
    two_pi = 2.0 * math.pi
    for i in range(loop_n):
        t = i / sr
        # Warm D-minor dark pad (D2=73.5, A2=110.0, E3=165.0, F3=174.5) with slow breathing LFO
        lfo = 0.75 + 0.25 * math.sin(two_pi * 0.25 * t)
        pad = (
            0.42 * math.sin(two_pi * 73.5 * t)
            + 0.28 * math.sin(two_pi * 110.0 * t)
            + 0.16 * math.sin(two_pi * 165.0 * t)
            + 0.12 * math.sin(two_pi * 174.5 * t)
        ) * 0.055 * lfo

        # Subtle muffled tech pulse every 0.5s (120 BPM)
        beat_t = t % 0.5
        kick = 0.0
        if beat_t < 0.14:
            env = math.exp(-beat_t * 28.0)
            freq = 92.0 * math.exp(-beat_t * 14.0) + 46.0
            kick = math.sin(two_pi * freq * beat_t) * env * 0.085

        # Soft high-tech shimmer pulse on off-beats
        off_t = (t + 0.25) % 0.5
        tick = 0.0
        if off_t < 0.03:
            tick = math.sin(two_pi * 880.0 * off_t) * math.exp(-off_t * 120.0) * 0.015

        loop_buf[i] = pad + kick + tick

    buf = array("f", [0.0] * total_samples)
    for i in range(total_samples):
        buf[i] = loop_buf[i % loop_n]

    # 2. Stamp transition whoosh + UI pop at every scene cut
    rng = random.Random(42)
    whoosh_len = int(0.24 * sr)
    for ct in cut_times:
        start_idx = max(0, int(round((ct - 0.08) * sr)))
        prev_noise = 0.0
        for j in range(whoosh_len):
            idx = start_idx + j
            if idx >= total_samples:
                break
            u = j / whoosh_len
            # Bell-shaped filtered noise sweep
            env = math.sin(math.pi * u) ** 1.6
            raw_n = rng.uniform(-1.0, 1.0)
            prev_noise = 0.72 * prev_noise + 0.28 * raw_n
            whoosh = prev_noise * env * 0.14

            # Tight pitched UI pop right at the cut point
            pop = 0.0
            if 0.28 <= u <= 0.58:
                pt = (u - 0.28) * 0.24
                pop = math.sin(two_pi * (520.0 + 480.0 * (1.0 - pt / 0.08)) * pt) * math.exp(-pt * 48.0) * 0.12

            buf[idx] += whoosh + pop

    # 3. Stamp crisp subtle micro-click when bullet cards appear
    click_len = int(0.045 * sr)
    for bt in beat_times:
        start_idx = max(0, int(round(bt * sr)))
        for j in range(click_len):
            idx = start_idx + j
            if idx >= total_samples:
                break
            pt = j / sr
            buf[idx] += math.sin(two_pi * 1180.0 * pt) * math.exp(-pt * 110.0) * 0.055

    # Fade in/out edges and export 16-bit PCM WAV
    fade_n = int(0.3 * sr)
    pcm = array("h", [0] * total_samples)
    for i in range(total_samples):
        g = 1.0
        if i < fade_n:
            g = i / fade_n
        elif i > total_samples - fade_n:
            g = max(0.0, (total_samples - i) / fade_n)
        val = max(-0.95, min(0.95, buf[i] * g))
        pcm[i] = int(val * 32767)

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def build_kinetic_scene_html(
    scene: dict[str, Any],
    idx: int,
    total: int,
    pillar: str,
    accent: str,
    dm_keyword: str,
) -> str:
    r, g, b = hex_to_rgb(accent)
    vtype = (scene.get("visual_type") or "stat_card").lower()
    headline_words = [html.escape(w) for w in (scene.get("headline") or "").split() if w.strip()]
    metric = html.escape(scene.get("highlight_metric") or "")
    raw_bullets = [str(x).strip() for x in (scene.get("bullets") or []) if str(x).strip()]
    pillar_esc = html.escape((pillar or "tech-workflow").upper())

    headline_spans = " ".join(
        f'<span class="hword" data-widx="{i}">{w}</span>' for i, w in enumerate(headline_words)
    )

    if vtype in ("code_snippet", "terminal_demo"):
        prompt = "$ " if vtype == "terminal_demo" else "> "
        win_title = "bash — local-audit" if vtype == "terminal_demo" else "inspect.ts — live"
        lines_html = "".join(
            f'<div class="term-line" data-full="{html.escape(line, quote=True)}">'
            f'<span class="prompt">{prompt}</span><span class="typed"></span><span class="cursor"></span></div>'
            for line in raw_bullets
        )
        body_html = f"""
        <div class="terminal anim-shell">
          <div class="term-bar">
            <span class="dot red"></span><span class="dot yellow"></span><span class="dot green"></span>
            <span class="term-title">{win_title}</span>
            <span class="live-pill">LIVE</span>
          </div>
          <div class="term-body">
            {f'<div class="term-flag" data-full="FLAG: {metric}"></div>' if metric else ''}
            {lines_html}
          </div>
        </div>"""
    elif vtype == "workflow_steps":
        steps_html = "".join(
            f'<div class="step reveal-item" data-ridx="{i}">'
            f'<div class="step-num">0{i + 1}</div>'
            f'<div class="step-txt">{html.escape(line)}</div></div>'
            for i, line in enumerate(raw_bullets)
        )
        body_html = f'<div class="steps">{steps_html}</div>'
    elif vtype == "cta_card":
        kw = html.escape(dm_keyword or "STACK")
        sub_html = "".join(
            f'<div class="cta-sub reveal-item" data-ridx="{i}">→ {html.escape(line)}</div>'
            for i, line in enumerate(raw_bullets)
        )
        body_html = f"""
        <div class="cta-box anim-shell">
          <div class="cta-label">COMMENT BELOW TO UNLOCK</div>
          <div class="cta-kw" id="ctaKw">{kw}</div>
          <div class="cta-subs">{sub_html}</div>
        </div>"""
    else:
        cards_html = "".join(
            f'<div class="bullet-card reveal-item" data-ridx="{i}">'
            f'<span class="bar"></span><span>{html.escape(line)}</span></div>'
            for i, line in enumerate(raw_bullets)
        )
        body_html = f'<div class="bullets">{cards_html}</div>'

    eq_bars = "".join(f'<div class="eq-bar" data-b="{i}"></div>' for i in range(28))
    show_badge = bool(metric) and vtype not in ("code_snippet", "terminal_demo", "cta_card")

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1080px; height: 1920px; overflow: hidden;
    background: linear-gradient(180deg, #060912 0%, #0b1120 55%, #050810 100%);
    color: #f8fafc;
    font-family: 'DejaVu Sans', 'Liberation Sans', system-ui, sans-serif;
    position: relative;
  }}
  .orb {{
    position: absolute; border-radius: 50%; pointer-events: none;
    background: radial-gradient(circle, rgba({r},{g},{b},0.30) 0%, transparent 68%);
  }}
  #orb1 {{ width: 920px; height: 920px; top: -120px; left: 80px; }}
  #orb2 {{ width: 720px; height: 720px; bottom: 180px; right: -160px; opacity: 0.7; }}
  .grid-overlay {{
    position: absolute; inset: -128px;
    background-image:
      linear-gradient(rgba(255,255,255,0.045) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255,255,255,0.045) 1px, transparent 1px);
    background-size: 68px 68px;
    mask-image: linear-gradient(180deg, rgba(0,0,0,0.9), rgba(0,0,0,0.12));
  }}
  .scanline {{
    position: absolute; left: 0; right: 0; height: 3px;
    background: linear-gradient(90deg, transparent, rgba({r},{g},{b},0.7), transparent);
    pointer-events: none;
  }}
  .frame {{
    position: relative; z-index: 2;
    width: 100%; height: 100%;
    padding: 84px 72px 540px 72px;
    display: flex; flex-direction: column;
  }}
  .top-bar {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 22px;
  }}
  .brand {{
    font-size: 27px; font-weight: 900; letter-spacing: 0.14em; color: #e2e8f0;
  }}
  .brand span {{ color: {accent}; }}
  .meta-right {{ display: flex; align-items: center; gap: 14px; }}
  .scene-tag {{
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 21px; font-weight: 700; color: #94a3b8;
  }}
  .pillar {{
    font-size: 20px; font-weight: 800; letter-spacing: 0.1em;
    color: {accent}; background: rgba({r},{g},{b},0.16);
    border: 1px solid rgba({r},{g},{b},0.5);
    padding: 9px 20px; border-radius: 999px;
  }}
  .progress-track {{
    width: 100%; height: 7px; border-radius: 999px;
    background: rgba(255,255,255,0.12); overflow: hidden; margin-bottom: 64px;
  }}
  #progressFill {{
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, {accent}, #ffffff);
  }}
  #stage {{
    flex: 1; display: flex; flex-direction: column; justify-content: center; gap: 36px;
    transform-origin: center center;
  }}
  .badge {{
    align-self: flex-start;
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 32px; font-weight: 800; letter-spacing: 0.04em;
    color: #ffffff;
    background: rgba({r},{g},{b},0.25);
    border: 2px solid {accent};
    padding: 14px 28px; border-radius: 16px;
    box-shadow: 0 0 32px rgba({r},{g},{b},0.35);
    opacity: 0;
  }}
  h1 {{
    font-size: 86px; line-height: 1.07; font-weight: 900;
    letter-spacing: -0.025em; color: #ffffff;
    text-shadow: 0 10px 30px rgba(0,0,0,0.7);
  }}
  .hword {{ display: inline-block; opacity: 0; margin-right: 12px; }}
  .bullets, .steps {{ display: flex; flex-direction: column; gap: 24px; margin-top: 8px; }}
  .bullet-card {{
    display: flex; align-items: center; gap: 24px;
    background: rgba(15, 23, 42, 0.88);
    border: 2px solid rgba(255,255,255,0.12);
    border-radius: 22px; padding: 30px 34px;
    font-size: 38px; font-weight: 700; line-height: 1.28; color: #f1f5f9;
    opacity: 0;
  }}
  .bullet-card.active {{
    border-color: {accent};
    background: rgba({r},{g},{b},0.16);
  }}
  .bullet-card .bar {{
    width: 10px; min-height: 52px; align-self: stretch;
    border-radius: 999px; background: {accent};
  }}
  .step {{
    display: flex; align-items: center; gap: 26px;
    background: rgba(15, 23, 42, 0.90);
    border: 2px solid rgba({r},{g},{b},0.30);
    border-radius: 22px; padding: 28px 32px;
    opacity: 0;
  }}
  .step.active {{
    border-color: {accent};
    background: rgba({r},{g},{b},0.18);
  }}
  .step-num {{
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 34px; font-weight: 900; color: #060912;
    background: {accent}; padding: 12px 18px; border-radius: 14px;
  }}
  .step-txt {{ font-size: 37px; font-weight: 700; color: #f8fafc; line-height: 1.25; }}
  .terminal {{
    background: #0d1117; border: 2px solid rgba({r},{g},{b},0.65);
    border-radius: 24px; overflow: hidden;
    box-shadow: 0 24px 60px rgba(0,0,0,0.7);
    opacity: 0;
  }}
  .term-bar {{
    display: flex; align-items: center; gap: 12px;
    background: #161b22; padding: 20px 26px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }}
  .dot {{ width: 17px; height: 17px; border-radius: 50%; display: inline-block; }}
  .dot.red {{ background: #ef4444; }}
  .dot.yellow {{ background: #f59e0b; }}
  .dot.green {{ background: #22c55e; }}
  .term-title {{
    margin-left: 12px; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 24px; color: #94a3b8; flex: 1;
  }}
  .live-pill {{
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 18px; font-weight: 800; color: #060912;
    background: {accent}; padding: 4px 12px; border-radius: 6px;
  }}
  .term-body {{
    padding: 36px 34px; font-family: 'DejaVu Sans Mono', monospace;
    display: flex; flex-direction: column; gap: 22px; min-height: 240px;
  }}
  .term-flag {{
    font-size: 31px; font-weight: 800; color: {accent};
    background: rgba({r},{g},{b},0.16); padding: 14px 20px; border-radius: 12px;
  }}
  .term-line {{ font-size: 33px; line-height: 1.38; color: #e2e8f0; min-height: 46px; }}
  .prompt {{ color: {accent}; font-weight: 900; }}
  .cursor {{
    display: inline-block; width: 14px; height: 32px;
    background: {accent}; vertical-align: middle; margin-left: 4px; opacity: 0;
  }}
  .cta-box {{
    background: linear-gradient(135deg, rgba({r},{g},{b},0.25), rgba(15,23,42,0.94));
    border: 3px solid {accent}; border-radius: 28px;
    padding: 48px 42px; text-align: center;
    box-shadow: 0 0 60px rgba({r},{g},{b},0.38);
    opacity: 0;
  }}
  .cta-label {{
    font-size: 25px; font-weight: 800; letter-spacing: 0.16em; color: #cbd5e1;
    margin-bottom: 18px;
  }}
  .cta-kw {{
    font-size: 112px; font-weight: 900; letter-spacing: 0.08em;
    color: {accent}; margin-bottom: 24px;
    text-shadow: 0 0 42px rgba({r},{g},{b},0.7);
  }}
  .cta-subs {{ display: flex; flex-direction: column; gap: 14px; }}
  .cta-sub {{ font-size: 34px; font-weight: 700; color: #f8fafc; opacity: 0; }}
  .eq-wrap {{
    position: absolute; left: 90px; right: 90px; bottom: 455px; height: 76px;
    display: flex; align-items: center; justify-content: center; gap: 12px; z-index: 3;
  }}
  .eq-bar {{
    width: 14px; height: 14px; border-radius: 999px;
    background: linear-gradient(180deg, #ffffff, {accent});
    opacity: 0.85;
  }}
</style>
</head>
<body>
  <div class="orb" id="orb1"></div>
  <div class="orb" id="orb2"></div>
  <div class="grid-overlay" id="grid"></div>
  <div class="scanline" id="scan"></div>

  <div class="frame">
    <div class="top-bar">
      <div class="brand">ZERO<span>REPEATS</span></div>
      <div class="meta-right">
        <div class="scene-tag">0{idx + 1}/0{total}</div>
        <div class="pillar">{pillar_esc}</div>
      </div>
    </div>
    <div class="progress-track"><div id="progressFill"></div></div>

    <div id="stage">
      {f'<div class="badge" id="badge">{metric}</div>' if show_badge else ''}
      <h1>{headline_spans}</h1>
      {body_html}
    </div>
  </div>

  <div class="eq-wrap">{eq_bars}</div>

<script>
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const easeOutBack = (x) => {{
    const c1 = 1.70158, c3 = c1 + 1;
    return 1 + c3 * Math.pow(x - 1, 3) + c1 * Math.pow(x - 1, 2);
  }};
  const easeOutCubic = (x) => 1 - Math.pow(1 - x, 3);

  const gridEl = document.getElementById("grid");
  const scanEl = document.getElementById("scan");
  const orb1 = document.getElementById("orb1");
  const orb2 = document.getElementById("orb2");
  const fillEl = document.getElementById("progressFill");
  const stageEl = document.getElementById("stage");
  const badgeEl = document.getElementById("badge");
  const hwords = Array.from(document.querySelectorAll(".hword"));
  const reveals = Array.from(document.querySelectorAll(".reveal-item"));
  const shells = Array.from(document.querySelectorAll(".anim-shell"));
  const termLines = Array.from(document.querySelectorAll(".term-line"));
  const termFlag = document.querySelector(".term-flag");
  const ctaKw = document.getElementById("ctaKw");
  const eqBars = Array.from(document.querySelectorAll(".eq-bar"));

  window.renderFrame = function(t, dur, amp, globalProg) {{
    // 1. Living background & global progress
    const driftY = (t * 28) % 68;
    const driftX = (t * 14) % 68;
    gridEl.style.transform = `translate3d(${{-driftX}}px, ${{driftY}}px, 0)`;
    scanEl.style.top = `${{((t * 360) % 1920)}}px`;
    orb1.style.transform = `translate3d(${{Math.sin(t * 1.1) * 45}}px, ${{Math.cos(t * 0.9) * 35}}px, 0) scale(${{1 + amp * 0.14}})`;
    orb2.style.transform = `translate3d(${{Math.cos(t * 0.8) * 40}}px, ${{Math.sin(t * 1.2) * 30}}px, 0)`;
    fillEl.style.width = `${{clamp(globalProg * 100, 0, 100).toFixed(2)}}%`;

    // 2. Whip-in entrance & subtle exit punch
    const enterP = clamp(t / 0.24, 0, 1);
    const exitP = clamp((dur - t) / 0.14, 0, 1);
    const enterEase = easeOutCubic(enterP);
    const tx = (1 - enterEase) * 90;
    const scale = (0.94 + 0.06 * enterEase) * (0.96 + 0.04 * exitP);
    stageEl.style.transform = `translate3d(${{tx.toFixed(1)}}px, 0, 0) scale(${{scale.toFixed(4)}})`;
    stageEl.style.opacity = `${{(enterEase * Math.min(1, exitP * 1.5)).toFixed(3)}}`;

    // 3. Badge pop-in
    if (badgeEl) {{
      const bp = clamp((t - 0.04) / 0.24, 0, 1);
      const bs = easeOutBack(bp);
      badgeEl.style.opacity = bp.toFixed(3);
      badgeEl.style.transform = `scale(${{bs.toFixed(3)}})`;
    }}

    // 4. Staggered kinetic headline words
    hwords.forEach((el, i) => {{
      const wp = clamp((t - (0.06 + i * 0.065)) / 0.22, 0, 1);
      const we = easeOutBack(wp);
      el.style.opacity = wp.toFixed(3);
      el.style.transform = `translateY(${{((1 - we) * 32).toFixed(1)}}px)`;
    }});

    // 5. Shell containers (terminal / CTA)
    shells.forEach((el) => {{
      const sp = clamp((t - 0.22) / 0.28, 0, 1);
      const se = easeOutCubic(sp);
      el.style.opacity = sp.toFixed(3);
      el.style.transform = `translateY(${{((1 - se) * 44).toFixed(1)}}px)`;
    }});

    // 6. Live typing for terminal/code scenes
    if (termFlag) {{
      const full = termFlag.dataset.full || "";
      const fp = clamp((t - 0.28) / 0.45, 0, 1);
      termFlag.textContent = full.slice(0, Math.ceil(full.length * fp));
    }}
    if (termLines.length > 0) {{
      const totalChars = termLines.reduce((acc, el) => acc + (el.dataset.full || "").length, 0) || 1;
      const typeWindow = Math.max(1.2, dur * 0.58);
      let budget = Math.floor(clamp((t - 0.45) / typeWindow, 0, 1) * totalChars);
      let cursorPlaced = false;
      termLines.forEach((el) => {{
        const full = el.dataset.full || "";
        const typedEl = el.querySelector(".typed");
        const curEl = el.querySelector(".cursor");
        const take = clamp(budget, 0, full.length);
        typedEl.textContent = full.slice(0, take);
        budget -= full.length;
        const isActiveLine = !cursorPlaced && (take < full.length || el === termLines[termLines.length - 1]);
        if (isActiveLine) {{
          cursorPlaced = true;
          curEl.style.opacity = (Math.floor(t * 4) % 2 === 0) ? "1" : "0";
        }} else {{
          curEl.style.opacity = "0";
        }}
      }});
    }}

    // 7. Progressive bullet/step card reveals synchronized across scene
    const nRev = reveals.length;
    reveals.forEach((el, i) => {{
      const startFrac = 0.16 + (i * 0.46 / Math.max(1, nRev));
      const startT = Math.max(0.32, startFrac * dur);
      const rp = clamp((t - startT) / 0.26, 0, 1);
      const re = easeOutBack(rp);
      el.style.opacity = rp.toFixed(3);
      el.style.transform = `translateY(${{((1 - re) * 40).toFixed(1)}}px) scale(${{(0.95 + 0.05 * re).toFixed(3)}})`;

      const nextFrac = 0.16 + ((i + 1) * 0.46 / Math.max(1, nRev));
      const nextT = (i === nRev - 1) ? dur + 1 : Math.max(0.32, nextFrac * dur);
      if (t >= startT && t < nextT) {{
        el.classList.add("active");
      }} else {{
        el.classList.remove("active");
      }}
    }});

    // 8. CTA keyword pulse
    if (ctaKw) {{
      const pulse = 1 + 0.045 * Math.sin(t * 6.5) + amp * 0.05;
      ctaKw.style.transform = `scale(${{pulse.toFixed(3)}})`;
    }}

    // 9. Voice-reactive 28-bar waveform equalizer
    const mid = (eqBars.length - 1) / 2;
    eqBars.forEach((bar, i) => {{
      const dist = 1 - Math.abs(i - mid) / (mid + 1);
      const wave = 0.5 + 0.5 * Math.sin(t * 14 + i * 0.7);
      const h = 10 + (amp * 62 * dist * (0.45 + 0.55 * wave));
      bar.style.height = `${{h.toFixed(1)}}px`;
    }});
  }};
</script>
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
Style: Default,DejaVu Sans,74,&H00FFFFFF,&H0000FFFF,&H00000000,&H90000000,1,0,0,0,100,100,0,0,1,7,3,2,65,65,285,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]

    chunk_size = 3
    for i in range(0, len(all_words), chunk_size):
        group = all_words[i : i + chunk_size]
        for active_idx, w in enumerate(group):
            start_t = w["start"]
            end_t = group[active_idx + 1]["start"] if active_idx + 1 < len(group) else w["end"]
            if end_t <= start_t:
                end_t = start_t + 0.10

            parts = []
            for j, token in enumerate(group):
                safe = token["text"].replace("{", "").replace("}", "").replace("\\", "").upper()
                if j == active_idx:
                    parts.append(f"{{\\c{accent_bgr}\\fscx114\\fscy114}}{safe}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    parts.append(safe)
            lines.append(
                f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{' '.join(parts)}\n"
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
        f"ZeroRepeats v2 Kinetic Preview\n\n"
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

        # 1. Pre-synthesize TTS audio + compute durations & amplitude envelopes for all scenes
        scene_meta: list[dict[str, Any]] = []
        total_video_dur = 0.0
        for idx, scene in enumerate(scenes):
            narration = (scene.get("narration") or scene.get("headline") or "").strip()
            audio_path = WORK_DIR / f"audio_{idx:02d}.mp3"
            words = asyncio.run(synthesize_scene(narration, audio_path, voice, pace["rate"]))
            raw_dur = probe_duration(audio_path)
            if not words:
                words = fallback_word_timings(narration, raw_dur)

            clip_frames = max(FPS, int(round((raw_dur + pace["pad"]) * FPS)))
            clip_dur = clip_frames / float(FPS)
            envelope = extract_audio_envelope(audio_path, clip_frames)
            scene_meta.append({
                "scene": scene,
                "audio_path": audio_path,
                "words": words,
                "clip_frames": clip_frames,
                "clip_dur": clip_dur,
                "envelope": envelope,
            })
            total_video_dur += clip_dur

        print(f"[render] Synthesized {len(scene_meta)} scenes ({total_video_dur:.1f}s total). Rendering {FPS}fps kinetic motion...")

        # 2. Stream live 24fps kinetic frames from Playwright Chromium directly into FFmpeg
        clip_paths: list[Path] = []
        all_words: list[dict[str, Any]] = []
        cut_times: list[float] = []
        beat_times: list[float] = []
        cursor_sec = 0.0

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
            cdp = page.context.new_cdp_session(page)

            for idx, meta in enumerate(scene_meta):
                scene = meta["scene"]
                clip_frames = meta["clip_frames"]
                clip_dur = meta["clip_dur"]
                envelope = meta["envelope"]

                if idx > 0:
                    cut_times.append(cursor_sec)

                n_bullets = len([x for x in (scene.get("bullets") or []) if str(x).strip()])
                vtype = (scene.get("visual_type") or "").lower()
                if vtype not in ("code_snippet", "terminal_demo") and n_bullets > 0:
                    for bi in range(n_bullets):
                        frac = 0.16 + (bi * 0.46 / max(1, n_bullets))
                        beat_times.append(cursor_sec + max(0.32, frac * clip_dur))

                for w in meta["words"]:
                    all_words.append({
                        "text": w["text"],
                        "start": cursor_sec + w["start"],
                        "end": cursor_sec + min(w["end"], clip_dur),
                    })

                html_str = build_kinetic_scene_html(scene, idx, len(scenes), pillar, accent, dm_keyword)
                page.set_content(html_str, wait_until="load")

                clip_path = WORK_DIR / f"clip_{idx:02d}.mp4"
                ff_log = WORK_DIR / f"ffmpeg_{idx:02d}.log"
                with ff_log.open("wb") as log_f:
                    proc = subprocess.Popen(
                        [
                            "ffmpeg", "-y", "-loglevel", "error",
                            "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(FPS), "-i", "pipe:0",
                            "-i", str(meta["audio_path"]),
                            "-af", f"apad=pad_dur={pace['pad']}",
                            "-t", f"{clip_dur:.3f}",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                            str(clip_path),
                        ],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=log_f,
                    )
                    assert proc.stdin is not None
                    for f in range(clip_frames):
                        t = f / float(FPS)
                        gprog = (cursor_sec + t) / max(0.1, total_video_dur)
                        page.evaluate(
                            "([t, d, a, gp]) => window.renderFrame(t, d, a, gp)",
                            [t, clip_dur, envelope[f], gprog],
                        )
                        shot = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 82})
                        proc.stdin.write(base64.b64decode(shot["data"]))

                    proc.stdin.close()
                    ret = proc.wait()

                if ret != 0:
                    err_txt = ff_log.read_text(encoding="utf-8", errors="ignore")
                    raise RuntimeError(f"Scene {idx} FFmpeg failed:\n{err_txt[-1000:]}")

                print(f"[render] Rendered scene {idx + 1}/{len(scenes)} ({clip_frames} frames)")
                clip_paths.append(clip_path)
                cursor_sec += clip_dur

            browser.close()

        # 3. Synthesize ambient tech beat + SFX track, burn pop captions, and master audio
        soundtrack_wav = WORK_DIR / "soundtrack.wav"
        generate_soundtrack_wav(cursor_sec, cut_times, beat_times, soundtrack_wav)

        ass_path = WORK_DIR / "captions.ass"
        write_ass_subtitles(all_words, accent, ass_path)

        concat_inputs: list[str] = []
        filter_streams = []
        for i, cp in enumerate(clip_paths):
            concat_inputs.extend(["-i", str(cp)])
            filter_streams.append(f"[{i}:v][{i}:a]")
        sfx_idx = len(clip_paths)
        concat_inputs.extend(["-i", str(soundtrack_wav)])

        filter_complex = (
            f"{''.join(filter_streams)}concat=n={len(clip_paths)}:v=1:a=1[vcat][acat];"
            f"[vcat]subtitles=captions.ass[vout];"
            f"[acat]loudnorm=I=-14:TP=-1.5:LRA=11[vvoice];"
            f"[{sfx_idx}:a]aresample=44100,aformat=channel_layouts=stereo[bg];"
            f"[vvoice][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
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