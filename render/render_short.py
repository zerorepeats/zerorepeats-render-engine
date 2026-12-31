import asyncio
from array import array
import base64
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
        return [0.22] * num_frames

    samples = array("h")
    samples.frombytes(res.stdout)
    total = len(samples)
    if total == 0:
        return [0.22] * num_frames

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
    prev = 0.12
    for v in raw_vals:
        norm = min(1.0, (v / peak) ** 0.72)
        cur = 0.58 * norm + 0.42 * prev
        smoothed.append(round(max(0.08, cur), 3))
        prev = cur
    return smoothed


def generate_soundtrack_wav(
    total_sec: float,
    cut_times: list[float],
    beat_times: list[float],
    out_wav: Path,
) -> None:
    """Synthesizes a 124 BPM dark-tech bass groove, hi-hats, pre-cut risers, whooshes, and UI clicks."""
    sr = 22050
    total_samples = max(sr, int(round((total_sec + 0.5) * sr)))
    two_pi = 2.0 * math.pi
    rng = random.Random(1337)

    # 8-beat loop at 124 BPM (~3.871s)
    beat_dur = 60.0 / 124.0
    loop_sec = beat_dur * 8.0
    loop_n = int(round(loop_sec * sr))
    loop_buf = [0.0] * loop_n

    # D-minor tech bass progression (Hz) per beat
    bass_notes = [73.42, 73.42, 87.31, 98.00, 110.00, 98.00, 87.31, 65.41]
    arp_notes = [293.66, 349.23, 440.00, 523.25, 440.00, 349.23, 329.63, 293.66]

    prev_hat = 0.0
    for i in range(loop_n):
        t = i / sr
        beat_idx = int(t / beat_dur) % 8
        bt = t % beat_dur
        sub_t = t % (beat_dur * 0.5)
        sixteenth_t = t % (beat_dur * 0.25)

        # Warm pulsing bassline with subtle 2nd harmonic
        f0 = bass_notes[beat_idx]
        bass_env = (1.0 - math.exp(-bt * 45.0)) * math.exp(-bt * 4.2)
        bass = (0.72 * math.sin(two_pi * f0 * t) + 0.28 * math.sin(two_pi * f0 * 2.0 * t)) * bass_env * 0.11

        # Muffled tight kick on every beat
        kick = 0.0
        if bt < 0.13:
            k_env = math.exp(-bt * 30.0)
            k_freq = 105.0 * math.exp(-bt * 16.0) + 46.0
            kick = math.sin(two_pi * k_freq * bt) * k_env * 0.13

        # Subtle glassy tech pluck on 8th-note offbeats
        arp_f = arp_notes[(int(t / (beat_dur * 0.5))) % 8]
        pluck = 0.0
        if sub_t < 0.12:
            pluck = math.sin(two_pi * arp_f * sub_t) * math.exp(-sub_t * 28.0) * 0.022

        # Crisp soft hi-hat on 16ths (high-passed noise)
        hat = 0.0
        if sixteenth_t < 0.022:
            n = rng.uniform(-1.0, 1.0)
            hp = n - prev_hat
            prev_hat = n
            hat = hp * math.exp(-sixteenth_t * 170.0) * 0.018

        loop_buf[i] = bass + kick + pluck + hat

    buf = array("f", [0.0] * total_samples)
    for i in range(total_samples):
        buf[i] = loop_buf[i % loop_n]

    # Stamp pre-cut riser + crisp whoosh + pitched UI hit at each scene cut
    riser_len = int(0.32 * sr)
    for ct in cut_times:
        start_idx = max(0, int(round((ct - 0.22) * sr)))
        prev_lp = 0.0
        for j in range(riser_len):
            idx = start_idx + j
            if idx >= total_samples:
                break
            u = j / riser_len
            raw_n = rng.uniform(-1.0, 1.0)
            prev_lp = 0.65 * prev_lp + 0.35 * raw_n
            # Rises into u=0.72 then drops cleanly
            env = (u / 0.72) ** 2.2 if u < 0.72 else math.exp(-(u - 0.72) * 14.0)
            whoosh = prev_lp * env * 0.18

            hit = 0.0
            if 0.68 <= u <= 0.90:
                ht = (u - 0.68) * 0.32
                hit = math.sin(two_pi * (780.0 * math.exp(-ht * 18.0) + 180.0) * ht) * math.exp(-ht * 34.0) * 0.16

            buf[idx] += whoosh + hit

    # Crisp subtle UI ticks for bullet reveals
    click_len = int(0.04 * sr)
    for bt in beat_times:
        start_idx = max(0, int(round(bt * sr)))
        for j in range(click_len):
            idx = start_idx + j
            if idx >= total_samples:
                break
            pt = j / sr
            buf[idx] += math.sin(two_pi * 1320.0 * pt) * math.exp(-pt * 125.0) * 0.06

    fade_n = int(0.28 * sr)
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


def choose_visual_module(scene: dict[str, Any], idx: int, total: int, prev_mod: str) -> str:
    """Maps scene metadata to a distinct animated focal module so no two back-to-back scenes look identical."""
    vtype = (scene.get("visual_type") or "").lower().strip()
    nar = (scene.get("narration") or "").lower()
    metric = (scene.get("highlight_metric") or "").strip()

    if idx == total - 1 or vtype == "cta_card":
        return "dm_phone_cta"
    if idx == 0 or vtype == "title_card":
        return "radar_alert"
    if vtype == "code_snippet":
        return "code_xray"
    if vtype == "terminal_demo":
        return "terminal_live"
    if vtype in ("comparison", "pros_cons"):
        return "vs_split"
    if vtype == "stat_card":
        return "telemetry_gauge"
    if vtype == "workflow_steps":
        return "network_flow"

    # Intelligent fallback based on content + anti-repetition
    candidates = []
    if re.search(r"\d", metric):
        candidates.append("telemetry_gauge")
    if any(k in nar for k in ("track", "proxy", "api", "server", "upload", "beacon", "cloak", "route", "network")):
        candidates.append("network_flow")
    if any(k in nar for k in ("code", "config", "flag", "json", "uuid", "script", "cache")):
        candidates.append("code_xray")
    if any(k in nar for k in ("terminal", "command", "audit", "lab", "cpu", "memory")):
        candidates.append("terminal_live")
    candidates.extend(["network_flow", "telemetry_gauge", "code_xray", "vs_split", "terminal_live"])

    for c in candidates:
        if c != prev_mod:
            return c
    return "network_flow"


def extract_number_parts(text: str) -> tuple[str, float, str]:
    """Splits e.g. '75+ Params' into ('', 75.0, '+ Params') for odometer animations."""
    m = re.search(r"([^\d]*)(\d+(?:\.\d+)?)(.*)", text or "")
    if not m:
        return ("", 0.0, text or "")
    return (m.group(1), float(m.group(2)), m.group(3))


HTML_TEMPLATE = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    width: 1080px; height: 1920px; overflow: hidden;
    background: #050811;
    color: #f8fafc;
    font-family: 'DejaVu Sans', 'Liberation Sans', system-ui, sans-serif;
    position: relative;
  }
  #bgCanvas {
    position: absolute; inset: 0; width: 1080px; height: 1920px; z-index: 0;
  }
  #flashOverlay {
    position: absolute; inset: 0; z-index: 20; pointer-events: none;
    background: radial-gradient(circle at 50% 45%, rgba(__ACCENT_RGB__, 0.55), transparent 72%);
    opacity: 0;
  }
  .frame {
    position: relative; z-index: 2;
    width: 100%; height: 100%;
    padding: 76px 64px 480px 64px;
    display: flex; flex-direction: column;
  }
  .top-bar {
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 18px;
  }
  .brand {
    font-size: 26px; font-weight: 900; letter-spacing: 0.14em; color: #e2e8f0;
    display: flex; align-items: center; gap: 10px;
  }
  .brand-dot {
    width: 14px; height: 14px; border-radius: 50%;
    background: __ACCENT__; box-shadow: 0 0 18px __ACCENT__;
  }
  .brand span { color: __ACCENT__; }
  .meta-right { display: flex; align-items: center; gap: 14px; }
  .scene-tag {
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 21px; font-weight: 800; color: #94a3b8;
  }
  .pillar {
    font-size: 19px; font-weight: 800; letter-spacing: 0.1em;
    color: __ACCENT__; background: rgba(__ACCENT_RGB__, 0.16);
    border: 1.5px solid rgba(__ACCENT_RGB__, 0.55);
    padding: 8px 18px; border-radius: 999px;
  }
  .progress-track {
    width: 100%; height: 7px; border-radius: 999px;
    background: rgba(255,255,255,0.12); overflow: hidden; margin-bottom: 34px;
  }
  #progressFill {
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, __ACCENT__, #ffffff);
  }
  #camera {
    flex: 1; display: flex; flex-direction: column; justify-content: space-between;
    transform-origin: 50% 45%;
  }
  .head-block { display: flex; flex-direction: column; gap: 16px; }
  .badge {
    align-self: flex-start;
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 26px; font-weight: 800; letter-spacing: 0.05em;
    color: #ffffff; background: rgba(__ACCENT_RGB__, 0.24);
    border: 2px solid __ACCENT__;
    padding: 10px 22px; border-radius: 12px;
    opacity: 0;
  }
  h1 {
    font-size: 72px; line-height: 1.07; font-weight: 900;
    letter-spacing: -0.025em; color: #ffffff;
    text-shadow: 0 8px 28px rgba(0,0,0,0.75);
  }
  .hword { display: inline-block; opacity: 0; margin-right: 12px; }

  /* Dedicated Animated Focal Graphic Stage */
  #heroStage {
    position: relative;
    width: 100%;
    height: 690px;
    margin: 22px 0;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  /* Compact kinetic bullet strip below hero visual */
  .strip { display: flex; flex-direction: column; gap: 14px; }
  .strip-item {
    display: flex; align-items: center; gap: 18px;
    background: rgba(15, 23, 42, 0.86);
    border: 2px solid rgba(255,255,255,0.12);
    border-radius: 18px; padding: 20px 24px;
    font-size: 31px; font-weight: 700; color: #e2e8f0;
    opacity: 0;
  }
  .strip-item.active {
    border-color: __ACCENT__;
    background: rgba(__ACCENT_RGB__, 0.18);
    color: #ffffff;
  }
  .strip-bar {
    width: 8px; height: 34px; border-radius: 99px; background: __ACCENT__; flex-shrink: 0;
  }

  /* Module 1: Radar Alert */
  .radar-wrap {
    position: relative; width: 640px; height: 640px;
    display: flex; align-items: center; justify-content: center;
  }
  .radar-svg { width: 620px; height: 620px; overflow: visible; }
  .radar-chip {
    position: absolute; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 23px; font-weight: 800; color: #ffffff;
    background: rgba(10, 16, 30, 0.94); border: 2px solid __ACCENT__;
    padding: 12px 20px; border-radius: 14px;
    box-shadow: 0 12px 30px rgba(0,0,0,0.65);
    opacity: 0;
  }
  .radar-chip.c0 { top: 44px; left: -90px; }
  .radar-chip.c1 { bottom: 64px; right: -90px; }

  /* Module 2: Network Flow */
  .net-wrap { width: 100%; height: 100%; position: relative; }
  .net-svg { width: 100%; height: 100%; overflow: visible; }

  /* Module 3: Telemetry Gauge + Bars */
  .gauge-wrap {
    width: 100%; height: 100%;
    background: rgba(12, 19, 34, 0.88);
    border: 2px solid rgba(__ACCENT_RGB__, 0.45);
    border-radius: 28px; padding: 36px;
    display: flex; flex-direction: column; justify-content: space-between;
  }
  .gauge-top { display: flex; align-items: center; justify-content: space-between; gap: 28px; }
  .gauge-ring-box { position: relative; width: 310px; height: 310px; flex-shrink: 0; }
  .gauge-num {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center;
  }
  .gauge-big {
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 72px; font-weight: 900; color: #ffffff; line-height: 1;
  }
  .gauge-sub { font-size: 22px; font-weight: 700; color: __ACCENT__; margin-top: 8px; }
  .gauge-bars { flex: 1; display: flex; flex-direction: column; gap: 20px; }
  .gbar-row { display: flex; flex-direction: column; gap: 8px; }
  .gbar-lbl {
    display: flex; justify-content: space-between;
    font-family: 'DejaVu Sans Mono', monospace; font-size: 22px; color: #cbd5e1; font-weight: 700;
  }
  .gbar-track { height: 18px; border-radius: 99px; background: rgba(255,255,255,0.10); overflow: hidden; }
  .gbar-fill { height: 100%; width: 0%; border-radius: 99px; background: linear-gradient(90deg, __ACCENT__, #ffffff); }
  .gauge-foot {
    display: flex; gap: 16px; padding-top: 22px; border-top: 1px solid rgba(255,255,255,0.10);
  }
  .g-pill {
    flex: 1; background: rgba(__ACCENT_RGB__, 0.14); border: 1.5px solid rgba(__ACCENT_RGB__, 0.45);
    border-radius: 16px; padding: 18px; text-align: center;
    font-size: 26px; font-weight: 800; color: #f8fafc;
  }

  /* Module 4 & 5: IDE Code X-Ray + Live Terminal */
  .ide-win {
    width: 100%; height: 100%;
    background: #0b101b; border: 2px solid rgba(__ACCENT_RGB__, 0.65);
    border-radius: 26px; overflow: hidden;
    display: flex; flex-direction: column;
    box-shadow: 0 26px 70px rgba(0,0,0,0.75);
    position: relative;
  }
  .ide-bar {
    display: flex; align-items: center; gap: 12px;
    background: #141c2c; padding: 20px 26px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }
  .dot { width: 16px; height: 16px; border-radius: 50%; }
  .dot.r { background: #ef4444; } .dot.y { background: #f59e0b; } .dot.g { background: #22c55e; }
  .ide-title {
    margin-left: 10px; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 23px; color: #94a3b8; flex: 1;
  }
  .ide-pill {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 18px; font-weight: 900;
    color: #050811; background: __ACCENT__; padding: 5px 14px; border-radius: 8px;
  }
  .ide-body {
    flex: 1; padding: 30px 28px; position: relative;
    font-family: 'DejaVu Sans Mono', monospace;
    display: flex; flex-direction: column; justify-content: center; gap: 22px;
  }
  .scan-beam {
    position: absolute; left: 0; right: 0; height: 68px;
    background: linear-gradient(90deg, rgba(__ACCENT_RGB__, 0.28), rgba(__ACCENT_RGB__, 0.06));
    border-left: 6px solid __ACCENT__; pointer-events: none; top: 40px;
  }
  .code-row {
    position: relative; z-index: 2;
    display: flex; align-items: center; gap: 18px;
    font-size: 29px; line-height: 1.35; opacity: 0;
  }
  .ln { color: #475569; width: 42px; text-align: right; flex-shrink: 0; }
  .kw { color: #c084fc; font-weight: 700; }
  .fn { color: __ACCENT__; font-weight: 800; }
  .str { color: #86efac; }
  .warn-tag {
    margin-left: auto; font-size: 19px; font-weight: 900;
    color: #ffffff; background: __ACCENT__; padding: 6px 14px; border-radius: 8px;
  }
  .term-row {
    font-size: 29px; line-height: 1.35; color: #e2e8f0; min-height: 44px;
  }
  .term-prompt { color: __ACCENT__; font-weight: 900; }
  .term-log {
    font-size: 25px; padding: 14px 18px; border-radius: 12px;
    background: rgba(__ACCENT_RGB__, 0.14); border-left: 5px solid __ACCENT__;
    color: #f8fafc; opacity: 0;
  }
  .cursor {
    display: inline-block; width: 14px; height: 30px; background: __ACCENT__;
    vertical-align: middle; margin-left: 4px; opacity: 0;
  }

  /* Module 6: VS Split */
  .vs-wrap {
    width: 100%; height: 100%; display: flex; flex-direction: column;
    justify-content: center; gap: 26px; position: relative;
  }
  .vs-card {
    flex: 1; border-radius: 26px; padding: 34px 36px;
    display: flex; flex-direction: column; justify-content: center; gap: 16px;
    opacity: 0;
  }
  .vs-card.bad {
    background: linear-gradient(135deg, rgba(239,68,68,0.22), rgba(15,23,42,0.92));
    border: 2.5px solid #ef4444;
  }
  .vs-card.good {
    background: linear-gradient(135deg, rgba(__ACCENT_RGB__,0.24), rgba(15,23,42,0.92));
    border: 2.5px solid __ACCENT__;
  }
  .vs-tag {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 23px; font-weight: 900; letter-spacing: 0.12em;
  }
  .vs-card.bad .vs-tag { color: #f87171; }
  .vs-card.good .vs-tag { color: __ACCENT__; }
  .vs-txt { font-size: 40px; font-weight: 800; line-height: 1.2; color: #ffffff; }
  .vs-badge {
    position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
    width: 96px; height: 96px; border-radius: 50%;
    background: #050811; border: 3px solid #ffffff;
    display: flex; align-items: center; justify-content: center;
    font-size: 34px; font-weight: 900; color: #ffffff; z-index: 5;
  }

  /* Module 7: Simulated Comment -> Auto-DM Phone CTA */
  .phone-wrap {
    width: 100%; height: 100%; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 28px;
  }
  .dm-notif {
    width: 860px; background: rgba(15, 23, 42, 0.96);
    border: 2.5px solid __ACCENT__; border-radius: 26px;
    padding: 26px 30px; display: flex; align-items: center; gap: 22px;
    box-shadow: 0 24px 60px rgba(__ACCENT_RGB__, 0.35);
    opacity: 0;
  }
  .dm-icon {
    width: 72px; height: 72px; border-radius: 20px; background: __ACCENT__;
    color: #050811; font-size: 38px; font-weight: 900;
    display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  }
  .dm-meta { flex: 1; }
  .dm-app { font-size: 22px; font-weight: 800; color: __ACCENT__; letter-spacing: 0.08em; }
  .dm-msg { font-size: 31px; font-weight: 700; color: #ffffff; margin-top: 6px; }
  .comment-mock {
    width: 860px; background: #0d1322; border: 2px solid rgba(255,255,255,0.16);
    border-radius: 28px; padding: 34px; display: flex; flex-direction: column; gap: 22px;
  }
  .cm-lbl {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 22px; color: #94a3b8; font-weight: 700;
  }
  .cm-bar {
    display: flex; align-items: center; gap: 18px;
    background: #060a14; border: 2px solid __ACCENT__; border-radius: 999px;
    padding: 18px 22px 18px 34px;
  }
  #cmTyped {
    flex: 1; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 48px; font-weight: 900; letter-spacing: 0.1em; color: #ffffff;
  }
  #cmSend {
    background: __ACCENT__; color: #050811; font-size: 26px; font-weight: 900;
    padding: 16px 32px; border-radius: 999px;
  }

  /* Voice-reactive EQ */
  .eq-wrap {
    position: absolute; left: 96px; right: 96px; bottom: 425px; height: 64px;
    display: flex; align-items: center; justify-content: center; gap: 11px; z-index: 4;
  }
  .eq-bar {
    width: 12px; height: 10px; border-radius: 999px;
    background: linear-gradient(180deg, #ffffff, __ACCENT__);
    opacity: 0.9;
  }
</style>
</head>
<body>
  <canvas id="bgCanvas" width="1080" height="1920"></canvas>
  <div id="flashOverlay"></div>

  <div class="frame">
    <div class="top-bar">
      <div class="brand"><span class="brand-dot"></span>ZERO<span>REPEATS</span></div>
      <div class="meta-right">
        <div class="scene-tag" id="sceneTag"></div>
        <div class="pillar" id="pillarTag"></div>
      </div>
    </div>
    <div class="progress-track"><div id="progressFill"></div></div>

    <div id="camera">
      <div class="head-block">
        <div class="badge" id="badgeEl"></div>
        <h1 id="headlineEl"></h1>
      </div>
      <div id="heroStage"></div>
      <div class="strip" id="stripEl"></div>
    </div>
  </div>

  <div class="eq-wrap" id="eqWrap"></div>

<script>
(() => {
  const CFG = __SCENE_CFG__;
  window.__SCENE_IDX = CFG.idx;

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const easeOutCubic = (x) => 1 - Math.pow(1 - clamp(x, 0, 1), 3);
  const easeOutBack = (x) => {
    const u = clamp(x, 0, 1);
    const c1 = 1.70158, c3 = c1 + 1;
    return 1 + c3 * Math.pow(u - 1, 3) + c1 * Math.pow(u - 1, 2);
  };
  const esc = (s) => String(s || "").replace(/[&<>"]/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[m]));

  // Populate top chrome
  document.getElementById("sceneTag").textContent = `0${CFG.idx + 1}/0${CFG.total}`;
  document.getElementById("pillarTag").textContent = (CFG.pillar || "TECH").toUpperCase();

  const badgeEl = document.getElementById("badgeEl");
  if (CFG.metric) {
    badgeEl.textContent = CFG.metric;
  } else {
    badgeEl.style.display = "none";
  }

  const headlineEl = document.getElementById("headlineEl");
  const hWords = (CFG.headline || "").split(/\s+/).filter(Boolean);
  headlineEl.innerHTML = hWords.map((w) => `<span class="hword">${esc(w)}</span>`).join(" ");
  const hwordEls = Array.from(headlineEl.querySelectorAll(".hword"));

  // Build EQ bars
  const eqWrap = document.getElementById("eqWrap");
  eqWrap.innerHTML = Array.from({ length: 30 }, () => `<div class="eq-bar"></div>`).join("");
  const eqBars = Array.from(eqWrap.querySelectorAll(".eq-bar"));

  // Build bottom compact strip (hidden on modules that already showcase bullets inside hero)
  const stripEl = document.getElementById("stripEl");
  const bullets = CFG.bullets || [];
  const showStrip = !["vs_split", "code_xray", "terminal_live", "dm_phone_cta"].includes(CFG.module);
  if (showStrip && bullets.length) {
    stripEl.innerHTML = bullets.slice(0, 2).map((b) =>
      `<div class="strip-item"><span class="strip-bar"></span><span>${esc(b)}</span></div>`
    ).join("");
  } else {
    stripEl.style.display = "none";
  }
  const stripItems = Array.from(stripEl.querySelectorAll(".strip-item"));

  // Build Hero Module DOM
  const hero = document.getElementById("heroStage");
  const mod = CFG.module;
  const accent = CFG.accent;
  const [ar, ag, ab] = CFG.rgb;

  if (mod === "radar_alert") {
    const b0 = bullets[0] || "LIVE SIGNAL DETECTED";
    const b1 = bullets[1] || "DEEP AUDIT ACTIVE";
    hero.innerHTML = `
      <div class="radar-wrap">
        <svg class="radar-svg" viewBox="0 0 600 600">
          <defs>
            <radialGradient id="rg" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stop-color="rgba(${ar},${ag},${ab},0.32)"/>
              <stop offset="100%" stop-color="rgba(${ar},${ag},${ab},0)"/>
            </radialGradient>
            <linearGradient id="sweepG" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stop-color="rgba(${ar},${ag},${ab},0)"/>
              <stop offset="100%" stop-color="rgba(${ar},${ag},${ab},0.65)"/>
            </linearGradient>
          </defs>
          <circle cx="300" cy="300" r="270" fill="url(#rg)"/>
          <circle cx="300" cy="300" r="260" fill="none" stroke="rgba(${ar},${ag},${ab},0.35)" stroke-width="2" stroke-dasharray="10 10"/>
          <circle cx="300" cy="300" r="190" fill="none" stroke="rgba(255,255,255,0.16)" stroke-width="2"/>
          <circle cx="300" cy="300" r="120" fill="none" stroke="rgba(${ar},${ag},${ab},0.55)" stroke-width="2.5"/>
          <line x1="30" y1="300" x2="570" y2="300" stroke="rgba(255,255,255,0.12)" stroke-width="1.5"/>
          <line x1="300" y1="30" x2="300" y2="570" stroke="rgba(255,255,255,0.12)" stroke-width="1.5"/>
          <g id="radarSweep" transform="rotate(0 300 300)">
            <path d="M300 300 L300 40 A260 260 0 0 1 484 116 Z" fill="url(#sweepG)"/>
            <line x1="300" y1="300" x2="300" y2="40" stroke="${accent}" stroke-width="4"/>
          </g>
          <circle id="pulseRing" cx="300" cy="300" r="70" fill="none" stroke="${accent}" stroke-width="4" opacity="0.8"/>
          <rect x="242" y="242" width="116" height="116" rx="24" fill="#0b1222" stroke="${accent}" stroke-width="4"/>
          <path d="M300 266 L332 280 L332 308 C332 328 318 342 300 348 C282 342 268 328 268 308 L268 280 Z"
                fill="rgba(${ar},${ag},${ab},0.28)" stroke="#ffffff" stroke-width="3.5"/>
          <circle id="blip1" cx="420" cy="195" r="10" fill="${accent}"/>
          <circle id="blip2" cx="185" cy="395" r="9" fill="#ffffff"/>
          <circle id="blip3" cx="405" cy="410" r="8" fill="${accent}"/>
        </svg>
        <div class="radar-chip c0" id="rChip0">${esc(b0.slice(0, 26))}</div>
        <div class="radar-chip c1" id="rChip1">${esc(b1.slice(0, 26))}</div>
      </div>`;
  } else if (mod === "network_flow") {
    const n1 = (bullets[0] || "LOCAL CLIENT").slice(0, 28);
    const n2 = (CFG.metric || "HIDDEN LAYER").slice(0, 28);
    const n3 = (bullets[1] || "REMOTE ENDPOINT").slice(0, 28);
    hero.innerHTML = `
      <div class="net-wrap">
        <svg class="net-svg" viewBox="0 0 952 680">
          <defs>
            <linearGradient id="pipeG" x1="0%" y1="0%" x2="0%" y2="100%">
              <stop offset="0%" stop-color="${accent}" stop-opacity="0.9"/>
              <stop offset="100%" stop-color="#ffffff" stop-opacity="0.8"/>
            </linearGradient>
          </defs>
          <!-- Connecting vertical & curved spine paths -->
          <path d="M 476 155 L 476 285" stroke="rgba(${ar},${ag},${ab},0.35)" stroke-width="8" stroke-dasharray="14 10"/>
          <path d="M 476 415 L 476 545" stroke="rgba(${ar},${ag},${ab},0.35)" stroke-width="8" stroke-dasharray="14 10"/>
          <path id="wire1" d="M 476 155 L 476 285" stroke="url(#pipeG)" stroke-width="8" stroke-dasharray="130" stroke-dashoffset="130"/>
          <path id="wire2" d="M 476 415 L 476 545" stroke="url(#pipeG)" stroke-width="8" stroke-dasharray="130" stroke-dashoffset="130"/>

          <!-- Animated data packets -->
          <circle id="pkt1" cx="476" cy="155" r="13" fill="#ffffff" stroke="${accent}" stroke-width="5"/>
          <circle id="pkt2" cx="476" cy="415" r="13" fill="#ffffff" stroke="${accent}" stroke-width="5"/>

          <!-- Node 1 -->
          <g id="node0" opacity="0">
            <rect x="76" y="25" width="800" height="130" rx="24" fill="#0d1526" stroke="${accent}" stroke-width="3"/>
            <rect x="104" y="55" width="70" height="70" rx="16" fill="rgba(${ar},${ag},${ab},0.22)" stroke="${accent}" stroke-width="2"/>
            <text x="139" y="102" text-anchor="middle" fill="${accent}" font-size="30" font-weight="900" font-family="DejaVu Sans Mono">01</text>
            <text x="200" y="80" fill="#94a3b8" font-size="21" font-weight="800" letter-spacing="2">STAGE 01 • SOURCE</text>
            <text x="200" y="122" fill="#ffffff" font-size="33" font-weight="800">${esc(n1)}</text>
          </g>

          <!-- Node 2 -->
          <g id="node1" opacity="0">
            <rect x="76" y="285" width="800" height="130" rx="24" fill="#131c31" stroke="#ffffff" stroke-width="3"/>
            <rect x="104" y="315" width="70" height="70" rx="16" fill="${accent}"/>
            <text x="139" y="362" text-anchor="middle" fill="#050811" font-size="30" font-weight="900" font-family="DejaVu Sans Mono">02</text>
            <text x="200" y="340" fill="${accent}" font-size="21" font-weight="800" letter-spacing="2">STAGE 02 • INTERCEPT</text>
            <text x="200" y="382" fill="#ffffff" font-size="33" font-weight="800">${esc(n2)}</text>
          </g>

          <!-- Node 3 -->
          <g id="node2" opacity="0">
            <rect x="76" y="545" width="800" height="130" rx="24" fill="#0d1526" stroke="${accent}" stroke-width="3"/>
            <rect x="104" y="575" width="70" height="70" rx="16" fill="rgba(${ar},${ag},${ab},0.22)" stroke="${accent}" stroke-width="2"/>
            <text x="139" y="622" text-anchor="middle" fill="${accent}" font-size="30" font-weight="900" font-family="DejaVu Sans Mono">03</text>
            <text x="200" y="600" fill="#94a3b8" font-size="21" font-weight="800" letter-spacing="2">STAGE 03 • IMPACT</text>
            <text x="200" y="642" fill="#ffffff" font-size="33" font-weight="800">${esc(n3)}</text>
          </g>
        </svg>
      </div>`;
  } else if (mod === "telemetry_gauge") {
    const label1 = (bullets[0] || "Telemetry Signals").slice(0, 22);
    const label2 = (bullets[1] || "Identity Correlation").slice(0, 22);
    hero.innerHTML = `
      <div class="gauge-wrap">
        <div class="gauge-top">
          <div class="gauge-ring-box">
            <svg viewBox="0 0 300 300" width="310" height="310">
              <circle cx="150" cy="150" r="124" fill="none" stroke="rgba(255,255,255,0.10)" stroke-width="22"/>
              <circle id="gaugeArc" cx="150" cy="150" r="124" fill="none" stroke="${accent}" stroke-width="22"
                      stroke-linecap="round" stroke-dasharray="779" stroke-dashoffset="779" transform="rotate(-90 150 150)"/>
            </svg>
            <div class="gauge-num">
              <div class="gauge-big" id="gaugeVal">0</div>
              <div class="gauge-sub" id="gaugeSub">${esc(CFG.num_suffix || "MEASURED")}</div>
            </div>
          </div>
          <div class="gauge-bars">
            <div class="gbar-row">
              <div class="gbar-lbl"><span>SIGNAL DENSITY</span><span id="gp0">0%</span></div>
              <div class="gbar-track"><div class="gbar-fill" id="gf0"></div></div>
            </div>
            <div class="gbar-row">
              <div class="gbar-lbl"><span>EXPOSURE INDEX</span><span id="gp1">0%</span></div>
              <div class="gbar-track"><div class="gbar-fill" id="gf1"></div></div>
            </div>
            <div class="gbar-row">
              <div class="gbar-lbl"><span>PAYLOAD RATE</span><span id="gp2">0%</span></div>
              <div class="gbar-track"><div class="gbar-fill" id="gf2"></div></div>
            </div>
          </div>
        </div>
        <div class="gauge-foot">
          <div class="g-pill">${esc(label1)}</div>
          <div class="g-pill">${esc(label2)}</div>
        </div>
      </div>`;
  } else if (mod === "code_xray") {
    const flag = CFG.metric || "device_telemetry_v2";
    const c1 = bullets[0] || "Collect hardware fingerprint";
    const c2 = bullets[1] || "Transmit telemetry payload";
    hero.innerHTML = `
      <div class="ide-win">
        <div class="ide-bar">
          <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
          <span class="ide-title">audit-inspect.ts — ZeroRepeats</span>
          <span class="ide-pill">X-RAY</span>
        </div>
        <div class="ide-body">
          <div class="scan-beam" id="scanBeam"></div>
          <div class="code-row" data-ci="0"><span class="ln">01</span><span><span class="kw">const</span> <span class="fn">target</span> = <span class="str">"${esc(flag.slice(0, 26))}"</span>;</span></div>
          <div class="code-row" data-ci="1"><span class="ln">02</span><span><span class="kw">await</span> <span class="fn">capture</span>(<span class="str">"${esc(c1.slice(0, 28))}"</span>);</span></div>
          <div class="code-row" data-ci="2"><span class="ln">03</span><span><span class="kw">await</span> <span class="fn">dispatch</span>(<span class="str">"${esc(c2.slice(0, 28))}"</span>);</span></div>
          <div class="code-row" data-ci="3"><span class="ln">04</span><span><span class="kw">status</span>: <span class="fn">ACTIVE_BEACON</span></span><span class="warn-tag">FLAGGED</span></div>
        </div>
      </div>`;
  } else if (mod === "terminal_live") {
    const cmd1 = bullets[0] || "mitmproxy --mode transparent";
    const cmd2 = bullets[1] || "inspect --payload headers";
    const tag = CFG.metric || "LIVE TRACE";
    hero.innerHTML = `
      <div class="ide-win">
        <div class="ide-bar">
          <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
          <span class="ide-title">zsh — security-audit</span>
          <span class="ide-pill">LIVE</span>
        </div>
        <div class="ide-body">
          <div class="term-row" data-full="${esc(cmd1)}"><span class="term-prompt">$ </span><span class="t-out"></span><span class="cursor"></span></div>
          <div class="term-log" data-ti="0">[TRACE] ${esc(tag)} — packet intercepted</div>
          <div class="term-row" data-full="${esc(cmd2)}"><span class="term-prompt">$ </span><span class="t-out"></span><span class="cursor"></span></div>
          <div class="term-log" data-ti="1">[AUDIT] Outbound payload verified &amp; logged</div>
        </div>
      </div>`;
  } else if (mod === "vs_split") {
    const badTxt = bullets[0] || "Default Black-Box Wrappers";
    const goodTxt = bullets[1] || "Audited Zero-Fluff Stack";
    hero.innerHTML = `
      <div class="vs-wrap">
        <div class="vs-card bad" id="vsBad">
          <div class="vs-tag">✕ DEFAULT / RISK</div>
          <div class="vs-txt">${esc(badTxt)}</div>
        </div>
        <div class="vs-badge" id="vsBadge">VS</div>
        <div class="vs-card good" id="vsGood">
          <div class="vs-tag">✓ ENGINEERED FIX</div>
          <div class="vs-txt">${esc(goodTxt)}</div>
        </div>
      </div>`;
  } else {
    // dm_phone_cta
    const kw = (CFG.dm_keyword || "STACK").toUpperCase();
    const sub = bullets[0] || "Instant guide + full local checklist";
    hero.innerHTML = `
      <div class="phone-wrap">
        <div class="dm-notif" id="dmNotif">
          <div class="dm-icon">✓</div>
          <div class="dm-meta">
            <div class="dm-app">ZEROREPEATS • INSTANT DM SENT</div>
            <div class="dm-msg">${esc(sub.slice(0, 44))}</div>
          </div>
        </div>
        <div class="comment-mock">
          <div class="cm-lbl">ADD A COMMENT BELOW...</div>
          <div class="cm-bar">
            <div id="cmTyped"></div>
            <div id="cmSend">POST</div>
          </div>
        </div>
      </div>`;
  }

  // Live Canvas Background Engine (3D perspective grid + particles + constellation + voice orb)
  const canvas = document.getElementById("bgCanvas");
  const ctx = canvas.getContext("2d");
  const particles = Array.from({ length: 34 }, (_, i) => ({
    x: ((i * 197 + CFG.idx * 73) % 1080),
    y: ((i * 313 + CFG.idx * 131) % 1920),
    vx: ((i % 2 === 0 ? 1 : -1) * (12 + (i % 5) * 7)),
    vy: -(18 + (i % 7) * 9),
    r: 2.2 + (i % 4) * 1.4,
  }));

  function drawBackground(t, amp) {
    // Base dark gradient
    const bg = ctx.createLinearGradient(0, 0, 0, 1920);
    bg.addColorStop(0, "#050812");
    bg.addColorStop(0.5, "#0a1122");
    bg.addColorStop(1, "#04060d");
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, 1080, 1920);

    // Voice-reactive top ambient glow
    const orbX = 540 + Math.sin(t * 1.3 + CFG.idx) * 120;
    const orbY = 520 + Math.cos(t * 0.9) * 80;
    const orbR = 460 + amp * 130;
    const g1 = ctx.createRadialGradient(orbX, orbY, 20, orbX, orbY, orbR);
    g1.addColorStop(0, `rgba(${ar},${ag},${ab},${(0.26 + amp * 0.14).toFixed(3)})`);
    g1.addColorStop(1, `rgba(${ar},${ag},${ab},0)`);
    ctx.fillStyle = g1;
    ctx.fillRect(0, 0, 1080, 1920);

    // Subtle 3D perspective scrolling floor grid at bottom
    const horizon = 1320;
    ctx.strokeStyle = `rgba(${ar},${ag},${ab},0.15)`;
    ctx.lineWidth = 1.5;
    for (let i = -8; i <= 8; i++) {
      ctx.beginPath();
      ctx.moveTo(540 + i * 38, horizon);
      ctx.lineTo(540 + i * 240, 1920);
      ctx.stroke();
    }
    for (let j = 0; j < 10; j++) {
      const p = ((j / 10) + (t * 0.35) % 1) % 1;
      const y = horizon + Math.pow(p, 1.9) * (1920 - horizon);
      ctx.strokeStyle = `rgba(${ar},${ag},${ab},${(0.05 + p * 0.22).toFixed(3)})`;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(1080, y);
      ctx.stroke();
    }

    // Floating particles + connecting lines
    const pts = particles.map((pt) => ({
      x: ((pt.x + pt.vx * t) % 1080 + 1080) % 1080,
      y: ((pt.y + pt.vy * t) % 1920 + 1920) % 1920,
      r: pt.r,
    }));
    ctx.strokeStyle = `rgba(${ar},${ag},${ab},0.11)`;
    ctx.lineWidth = 1.2;
    for (let i = 0; i < pts.length; i++) {
      for (let j = i + 1; j < pts.length; j++) {
        const dx = pts[i].x - pts[j].x;
        const dy = pts[i].y - pts[j].y;
        if (dx * dx + dy * dy < 32000) {
          ctx.beginPath();
          ctx.moveTo(pts[i].x, pts[i].y);
          ctx.lineTo(pts[j].x, pts[j].y);
          ctx.stroke();
        }
      }
    }
    for (const pt of pts) {
      ctx.fillStyle = `rgba(${ar},${ag},${ab},0.55)`;
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  const flashEl = document.getElementById("flashOverlay");
  const fillEl = document.getElementById("progressFill");
  const cameraEl = document.getElementById("camera");

  function renderFrame(t, dur, amp, globalProg) {
    drawBackground(t, amp);
    fillEl.style.width = `${clamp(globalProg * 100, 0, 100).toFixed(2)}%`;

    // Impact flash + energetic whip-in camera on scene cut
    const flash = Math.max(0, 1 - t / 0.16);
    flashEl.style.opacity = (flash * 0.65).toFixed(3);

    const enter = easeOutCubic(t / 0.22);
    const shake = t < 0.18 ? Math.sin(t * 95) * (1 - t / 0.18) * 7 : 0;
    const tx = (1 - enter) * 70 + shake;
    const sc = (0.94 + 0.06 * enter) * (1 + (t / Math.max(1, dur)) * 0.025);
    cameraEl.style.transform = `translate3d(${tx.toFixed(1)}px, 0, 0) scale(${sc.toFixed(4)})`;
    cameraEl.style.opacity = enter.toFixed(3);

    // Badge + kinetic headline words
    if (badgeEl.style.display !== "none") {
      const bp = clamp((t - 0.03) / 0.22, 0, 1);
      badgeEl.style.opacity = bp.toFixed(3);
      badgeEl.style.transform = `scale(${easeOutBack(bp).toFixed(3)})`;
    }
    hwordEls.forEach((el, i) => {
      const wp = clamp((t - (0.05 + i * 0.055)) / 0.20, 0, 1);
      el.style.opacity = wp.toFixed(3);
      el.style.transform = `translateY(${((1 - easeOutBack(wp)) * 28).toFixed(1)}px)`;
    });

    // Bottom strip items
    stripItems.forEach((el, i) => {
      const startT = Math.max(0.45, (0.20 + i * 0.34) * dur);
      const rp = clamp((t - startT) / 0.25, 0, 1);
      el.style.opacity = rp.toFixed(3);
      el.style.transform = `translateY(${((1 - easeOutBack(rp)) * 30).toFixed(1)}px)`;
      const nextT = i === stripItems.length - 1 ? dur + 1 : Math.max(0.45, (0.20 + (i + 1) * 0.34) * dur);
      el.classList.toggle("active", t >= startT && t < nextT);
    });

    // Module-specific live animations
    if (mod === "radar_alert") {
      const sweep = document.getElementById("radarSweep");
      const ring = document.getElementById("pulseRing");
      const angle = (t * 140) % 360;
      sweep.setAttribute("transform", `rotate(${angle.toFixed(1)} 300 300)`);
      const pr = 65 + ((t * 130) % 195);
      ring.setAttribute("r", pr.toFixed(1));
      ring.setAttribute("opacity", (1 - (pr - 65) / 195).toFixed(2));
      ["blip1", "blip2", "blip3"].forEach((id, k) => {
        const b = document.getElementById(id);
        b.setAttribute("opacity", (0.35 + 0.65 * Math.abs(Math.sin(t * 5 + k * 1.9))).toFixed(2));
      });
      ["rChip0", "rChip1"].forEach((id, k) => {
        const ch = document.getElementById(id);
        const cp = clamp((t - (0.35 + k * 0.45)) / 0.26, 0, 1);
        ch.style.opacity = cp.toFixed(3);
        ch.style.transform = `translateY(${((1 - easeOutBack(cp)) * 26).toFixed(1)}px)`;
      });
    } else if (mod === "network_flow") {
      [0, 1, 2].forEach((k) => {
        const nd = document.getElementById(`node${k}`);
        const np = clamp((t - (0.12 + k * 0.42)) / 0.28, 0, 1);
        nd.setAttribute("opacity", np.toFixed(3));
      });
      const w1 = easeOutCubic((t - 0.30) / 0.40);
      const w2 = easeOutCubic((t - 0.72) / 0.40);
      document.getElementById("wire1").setAttribute("stroke-dashoffset", (130 * (1 - w1)).toFixed(1));
      document.getElementById("wire2").setAttribute("stroke-dashoffset", (130 * (1 - w2)).toFixed(1));
      const p1 = (t * 1.15) % 1;
      const p2 = ((t * 1.15) + 0.5) % 1;
      document.getElementById("pkt1").setAttribute("cy", (155 + p1 * 130).toFixed(1));
      document.getElementById("pkt2").setAttribute("cy", (415 + p2 * 130).toFixed(1));
    } else if (mod === "telemetry_gauge") {
      const p = easeOutCubic((t - 0.12) / Math.min(1.6, dur * 0.55));
      const targetVal = CFG.num_val || 88;
      const curVal = Math.round(targetVal * p);
      document.getElementById("gaugeVal").textContent = `${CFG.num_prefix || ""}${curVal}`;
      document.getElementById("gaugeArc").setAttribute("stroke-dashoffset", (779 * (1 - 0.82 * p)).toFixed(1));
      const targets = [92, 78, 86];
      targets.forEach((tv, k) => {
        const bp = easeOutCubic((t - (0.25 + k * 0.22)) / 0.75);
        const wobble = Math.sin(t * 7 + k) * 3 * amp;
        const pct = clamp(tv * bp + wobble, 0, 99);
        document.getElementById(`gf${k}`).style.width = `${pct.toFixed(1)}%`;
        document.getElementById(`gp${k}`).textContent = `${Math.round(pct)}%`;
      });
    } else if (mod === "code_xray") {
      const rows = Array.from(hero.querySelectorAll(".code-row"));
      rows.forEach((row, k) => {
        const rp = clamp((t - (0.18 + k * 0.32)) / 0.25, 0, 1);
        row.style.opacity = rp.toFixed(3);
        row.style.transform = `translateX(${((1 - easeOutCubic(rp)) * 34).toFixed(1)}px)`;
      });
      const beam = document.getElementById("scanBeam");
      const activeRow = Math.min(rows.length - 1, Math.floor((t / Math.max(1, dur)) * rows.length));
      beam.style.top = `${115 + activeRow * 108}px`;
    } else if (mod === "terminal_live") {
      const tRows = Array.from(hero.querySelectorAll(".term-row"));
      const tLogs = Array.from(hero.querySelectorAll(".term-log"));
      tRows.forEach((row, k) => {
        const full = row.dataset.full || "";
        const startT = k === 0 ? 0.18 : Math.min(dur * 0.48, 2.0);
        const chars = Math.floor(clamp((t - startT) / 0.95, 0, 1) * full.length);
        row.querySelector(".t-out").textContent = full.slice(0, chars);
        const cur = row.querySelector(".cursor");
        const active = t >= startT && (chars < full.length || k === tRows.length - 1);
        cur.style.opacity = active && (Math.floor(t * 4) % 2 === 0) ? "1" : "0";
      });
      tLogs.forEach((lg, k) => {
        const startT = k === 0 ? 1.15 : Math.min(dur * 0.68, 3.0);
        const lp = clamp((t - startT) / 0.25, 0, 1);
        lg.style.opacity = lp.toFixed(3);
        lg.style.transform = `translateX(${((1 - easeOutCubic(lp)) * 28).toFixed(1)}px)`;
      });
    } else if (mod === "vs_split") {
      const p1 = clamp((t - 0.15) / 0.30, 0, 1);
      const p2 = clamp((t - 0.55) / 0.30, 0, 1);
      const bad = document.getElementById("vsBad");
      const good = document.getElementById("vsGood");
      const vs = document.getElementById("vsBadge");
      bad.style.opacity = p1.toFixed(3);
      bad.style.transform = `translateX(${((1 - easeOutBack(p1)) * -80).toFixed(1)}px)`;
      good.style.opacity = p2.toFixed(3);
      good.style.transform = `translateX(${((1 - easeOutBack(p2)) * 80).toFixed(1)}px)`;
      vs.style.transform = `translate(-50%, -50%) scale(${(0.85 + 0.15 * easeOutBack(p2) + amp * 0.08).toFixed(3)})`;
    } else if (mod === "dm_phone_cta") {
      const kw = (CFG.dm_keyword || "STACK").toUpperCase();
      const typedN = Math.floor(clamp((t - 0.25) / 0.75, 0, 1) * kw.length);
      document.getElementById("cmTyped").textContent = kw.slice(0, typedN);
      const sendBtn = document.getElementById("cmSend");
      const sent = t >= 1.15;
      sendBtn.textContent = sent ? "SENT ✓" : "POST";
      sendBtn.style.transform = sent ? `scale(${(1 + 0.06 * Math.sin(t * 7)).toFixed(3)})` : "scale(1)";
      const notif = document.getElementById("dmNotif");
      const np = clamp((t - 1.25) / 0.32, 0, 1);
      notif.style.opacity = np.toFixed(3);
      notif.style.transform = `translateY(${((1 - easeOutBack(np)) * -50).toFixed(1)}px)`;
    }

    // Voice-reactive 30-bar EQ
    const mid = (eqBars.length - 1) / 2;
    eqBars.forEach((bar, i) => {
      const dist = 1 - Math.abs(i - mid) / (mid + 1);
      const wave = 0.45 + 0.55 * Math.sin(t * 15 + i * 0.65);
      const h = 8 + amp * 54 * dist * wave;
      bar.style.height = `${h.toFixed(1)}px`;
    });
  }

  window.renderFrame = renderFrame;
})();
</script>
</body>
</html>
"""


def build_v3_scene_html(cfg: dict[str, Any]) -> str:
    r, g, b = cfg["rgb"]
    safe_json = json.dumps(cfg).replace("</", "<\\/")
    return (
        HTML_TEMPLATE
        .replace("__SCENE_CFG__", safe_json)
        .replace("__ACCENT__", cfg["accent"])
        .replace("__ACCENT_RGB__", f"{r},{g},{b}")
    )


def chunk_scene_words(words: list[dict[str, Any]], max_chars: int = 18, max_words: int = 3) -> list[list[dict[str, Any]]]:
    """Groups words within a single scene so captions never clip horizontally or bleed across cuts."""
    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_len = 0

    for w in words:
        txt = (w.get("text") or "").strip()
        if not txt:
            continue
        add_len = len(txt) + (1 if cur else 0)
        if cur and (len(cur) >= max_words or cur_len + add_len > max_chars):
            groups.append(cur)
            cur = []
            cur_len = 0

        cur.append(w)
        cur_len += len(txt) + (1 if len(cur) > 1 else 0)

        if txt[-1] in ".?!,:;":
            groups.append(cur)
            cur = []
            cur_len = 0

    if cur:
        groups.append(cur)
    return groups


def write_ass_subtitles(scene_word_lists: list[list[dict[str, Any]]], accent_hex: str, ass_path: Path) -> None:
    accent_bgr = hex_to_ass_bgr(accent_hex)
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,58,&H00FFFFFF,&H0000FFFF,&H00000000,&HA0000000,1,0,0,0,100,100,0,0,1,6,3,2,90,90,260,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]

    for scene_words in scene_word_lists:
        for group in chunk_scene_words(scene_words, max_chars=18, max_words=3):
            for active_idx, w in enumerate(group):
                start_t = w["start"]
                end_t = group[active_idx + 1]["start"] if active_idx + 1 < len(group) else w["end"]
                if end_t <= start_t:
                    end_t = start_t + 0.10

                parts = []
                for j, token in enumerate(group):
                    safe = token["text"].replace("{", "").replace("}", "").replace("\\", "").upper()
                    if j == active_idx:
                        parts.append(f"{{\\c{accent_bgr}\\fscx110\\fscy110}}{safe}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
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
        f"ZeroRepeats v3 Motion-Graphics Preview\n\n"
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
        rgb = list(hex_to_rgb(accent))
        voice = VOICE_MAP.get(vdir.get("voice_style", ""), "en-US-AndrewNeural")
        pace = PACE_CONFIG.get(vdir.get("pacing", ""), PACE_CONFIG["punchy"])
        pillar = script.get("topic_pillar", "ai-workflow")
        dm_keyword = script.get("dm_keyword", "STACK")

        print(f"[render] Job={job_id} | Slug={slug} | Scenes={len(scenes)} | Accent={accent} | Voice={voice}")

        if WORK_DIR.exists():
            shutil.rmtree(WORK_DIR)
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        DIST_DIR.mkdir(parents=True, exist_ok=True)

        # 1. Pre-synthesize TTS audio + envelopes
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

        print(f"[render] Synthesized {len(scene_meta)} scenes ({total_video_dur:.1f}s total). Rendering v3 motion graphics...")

        # 2. Render each scene in its OWN isolated Chromium page (prevents JS scope collisions)
        clip_paths: list[Path] = []
        scene_word_lists: list[list[dict[str, Any]]] = []
        cut_times: list[float] = []
        beat_times: list[float] = []
        cursor_sec = 0.0
        prev_mod = ""

        with sync_playwright() as p:
            browser = p.chromium.launch()

            for idx, meta in enumerate(scene_meta):
                scene = meta["scene"]
                clip_frames = meta["clip_frames"]
                clip_dur = meta["clip_dur"]
                envelope = meta["envelope"]

                if idx > 0:
                    cut_times.append(cursor_sec)

                mod = choose_visual_module(scene, idx, len(scenes), prev_mod)
                prev_mod = mod

                bullets = [str(x).strip() for x in (scene.get("bullets") or []) if str(x).strip()]
                for bi in range(min(2, len(bullets))):
                    beat_times.append(cursor_sec + max(0.45, (0.20 + bi * 0.34) * clip_dur))

                # Keep word timings strictly inside this scene's time slice
                scene_words = []
                for w in meta["words"]:
                    scene_words.append({
                        "text": w["text"],
                        "start": cursor_sec + min(w["start"], clip_dur - 0.06),
                        "end": cursor_sec + min(w["end"], clip_dur - 0.02),
                    })
                scene_word_lists.append(scene_words)

                num_prefix, num_val, num_suffix = extract_number_parts(scene.get("highlight_metric") or "")
                cfg = {
                    "idx": idx,
                    "total": len(scenes),
                    "pillar": pillar,
                    "accent": accent,
                    "rgb": rgb,
                    "module": mod,
                    "headline": scene.get("headline") or "",
                    "metric": scene.get("highlight_metric") or "",
                    "bullets": bullets,
                    "dm_keyword": dm_keyword,
                    "num_prefix": num_prefix.strip(),
                    "num_val": num_val,
                    "num_suffix": num_suffix.strip()[:16],
                }

                page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
                cdp = page.context.new_cdp_session(page)
                page.set_content(build_v3_scene_html(cfg), wait_until="load")

                mounted_idx = page.evaluate("window.__SCENE_IDX")
                if mounted_idx != idx:
                    raise RuntimeError(f"Scene {idx} failed to mount cleanly (got {mounted_idx})")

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

                page.close()

                if ret != 0:
                    err_txt = ff_log.read_text(encoding="utf-8", errors="ignore")
                    raise RuntimeError(f"Scene {idx} FFmpeg failed:\n{err_txt[-1000:]}")

                print(f"[render] Scene {idx + 1}/{len(scenes)} [{mod}] rendered ({clip_frames} frames)")
                clip_paths.append(clip_path)
                cursor_sec += clip_dur

            browser.close()

        # 3. Synthesize soundtrack + burn zero-clip captions + master audio
        soundtrack_wav = WORK_DIR / "soundtrack.wav"
        generate_soundtrack_wav(cursor_sec, cut_times, beat_times, soundtrack_wav)

        ass_path = WORK_DIR / "captions.ass"
        write_ass_subtitles(scene_word_lists, accent, ass_path)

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