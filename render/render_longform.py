import asyncio
import base64
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import edge_tts
import requests
from playwright.sync_api import sync_playwright

DIST_DIR = Path(__file__).resolve().parent.parent / "dist"
WORK_DIR = Path(__file__).resolve().parent.parent / "work_longform"
WIDTH, HEIGHT = 1920, 1080


def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def ffprobe_duration(path: Path) -> float:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
        timeout=20,
    ).strip()
    return float(out or 0.0)


def fmt_yt_ts(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h > 0 else f"{m:02d}:{ss:02d}"


def fmt_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms_total, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def fetch_job_from_worker(job_id: str) -> dict[str, Any]:
    worker_url = os.environ["WORKER_URL"].rstrip("/")
    secret = os.environ["INTERNAL_API_SECRET"].strip()
    res = requests.get(
        f"{worker_url}/api/jobs/{job_id}",
        headers={"Authorization": f"Bearer {secret}"},
        timeout=25,
    )
    res.raise_for_status()
    return res.json()["job"]


def fetch_pixabay_data_uri(query: str, cache: dict[str, str]) -> str:
    key = os.getenv("PIXABAY_API_KEY", "").strip()
    q = (query or "").strip().lower()
    if not key or not q:
        return ""
    if q in cache:
        return cache[q]
    try:
        res = requests.get(
            "https://pixabay.com/api/",
            params={
                "key": key,
                "q": q[:80],
                "image_type": "photo",
                "orientation": "horizontal",
                "safesearch": "true",
                "per_page": 5,
            },
            timeout=15,
        )
        if not res.ok:
            cache[q] = ""
            return ""
        hits = res.json().get("hits") or []
        if not hits:
            cache[q] = ""
            return ""
        img_url = hits[0].get("largeImageURL") or hits[0].get("webformatURL")
        if not img_url:
            cache[q] = ""
            return ""
        img_res = requests.get(img_url, timeout=20)
        if not img_res.ok or len(img_res.content) > 4_000_000:
            cache[q] = ""
            return ""
        ctype = img_res.headers.get("content-type", "image/jpeg").split(";")[0]
        uri = f"data:{ctype};base64,{base64.b64encode(img_res.content).decode('ascii')}"
        cache[q] = uri
        return uri
    except Exception:
        cache[q] = ""
        return ""


async def _tts_save(text: str, voice: str, rate: str, out_path: Path) -> None:
    for attempt in range(4):
        try:
            comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
            await comm.save(str(out_path))
            if out_path.exists() and out_path.stat().st_size > 100:
                return
        except Exception as exc:
            if attempt == 3:
                raise RuntimeError(f"edge-tts failed after 4 tries: {exc}") from exc
            await asyncio.sleep(1.5 * (attempt + 1))


FALLBACK_EDGE_VOICES = (
    "en-US-AndrewNeural",
    "en-US-BrianNeural",
    "en-US-AriaNeural",
    "en-GB-RyanNeural",
    "en-US-ChristopherNeural",
)


def synthesize_beat_audio(text: str, voice: str, rate: str, mp3_path: Path, wav_path: Path,
                          lead_s: float = 0.14, tail_s: float = 0.30,
                          apply_loudnorm: bool = True, ambient_gain_db: float = 0.0) -> tuple[float, float]:
    voices = [voice]
    for v in FALLBACK_EDGE_VOICES:
        if v not in voices:
            voices.append(v)
    last_exc: Exception | None = None
    for v_idx, candidate_voice in enumerate(voices):
        for attempt in range(2):
            try:
                asyncio.run(_tts_save(text, candidate_voice, rate, mp3_path))
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                is_1006 = "1006" in msg or "turn.start" in msg
                wait_s = (6.0 * (attempt + 1)) if is_1006 else (2.0 * (attempt + 1))
                print(f"[longform-render] TTS voice={candidate_voice} attempt={attempt + 1} failed ({exc}); sleeping {wait_s:.1f}s")
                if attempt == 0:
                    import time
                    time.sleep(wait_s)
        if last_exc is None:
            if v_idx > 0:
                print(f"[longform-render] TTS recovered using fallback voice={candidate_voice}")
            break
    if last_exc is not None:
        raise last_exc
    raw_dur = ffprobe_duration(mp3_path)
    delay_ms = int(round(lead_s * 1000))
    
    # Build audio filter chain
    filter_chain = f"adelay={delay_ms}|{delay_ms}"
    
    # Add ambient gain if specified
    if ambient_gain_db != 0.0:
        filter_chain += f",volume={ambient_gain_db}dB"
    
    # Add fade in/out
    filter_chain += f",afade=t=in:st=0:d=0.1,afade=t=out:st={raw_dur + lead_s - 0.1}:d=0.1"
    
    # Add loudnorm mastering if enabled
    if apply_loudnorm:
        filter_chain += ",loudnorm=I=-14:TP=-1.5:LRA=11"
    
    # Add final processing
    filter_chain += f",apad=pad_dur={tail_s:.3f},aresample=48000"
    
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(mp3_path),
            "-af", filter_chain,
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
            str(wav_path),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return raw_dur, ffprobe_duration(wav_path)


def make_silence_wav(duration_s: float, wav_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "anullsrc=r=48000:cl=stereo",
            "-t", f"{duration_s:.3f}",
            "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
            str(wav_path),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def build_base_html(body_inner: str, accent: str, ch_num: int, ch_total: int, ch_title: str, progress_pct: float, bg_uri: str = "") -> str:
    bg_css = (
        f"background-image: linear-gradient(rgba(7,11,20,0.82), rgba(7,11,20,0.92)), url('{bg_uri}'); background-size:cover; background-position:center;"
        if bg_uri else
        "background: radial-gradient(circle at 80% 20%, rgba(56,189,248,0.14), transparent 42%), radial-gradient(circle at 15% 85%, rgba(168,85,247,0.10), transparent 45%), #070b14;"
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {WIDTH}px; height: {HEIGHT}px; overflow: hidden;
    {bg_css}
    color: #f1f5f9;
    font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    position: relative;
  }}
  .grid-overlay {{
    position: absolute; inset: 0; pointer-events: none;
    background-image: linear-gradient(rgba(148,163,184,0.05) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(148,163,184,0.05) 1px, transparent 1px);
    background-size: 64px 64px;
  }}
  .topbar {{
    position: absolute; top: 44px; left: 72px; right: 72px;
    display: flex; justify-content: space-between; align-items: center;
    z-index: 3;
  }}
  .brand {{
    display: inline-flex; align-items: center; gap: 14px;
    font-size: 24px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: #e2e8f0;
  }}
  .dot {{ width: 14px; height: 14px; border-radius: 50%; background: {accent}; box-shadow: 0 0 18px {accent}; }}
  .ch-pill {{
    background: rgba(15,23,42,0.88); border: 1px solid rgba(148,163,184,0.28);
    padding: 10px 22px; border-radius: 999px; font-size: 22px; color: #cbd5e1;
  }}
  .ch-pill strong {{ color: {accent}; margin-right: 10px; }}
  .stage {{
    position: absolute; top: 130px; bottom: 72px; left: 96px; right: 96px;
    display: flex; flex-direction: column; justify-content: center; z-index: 2;
  }}
  .kicker {{
    font-size: 24px; font-weight: 700; letter-spacing: 0.14em; text-transform: uppercase;
    color: {accent}; margin-bottom: 20px;
  }}
  .big-title {{ font-size: 84px; line-height: 1.06; font-weight: 800; letter-spacing: -0.02em; max-width: 1480px; }}
  .subline {{ font-size: 36px; line-height: 1.38; color: #cbd5e1; margin-top: 26px; max-width: 1320px; }}
  .card {{
    background: rgba(15,23,42,0.88); border: 1px solid rgba(148,163,184,0.24);
    border-radius: 26px; padding: 52px 58px; box-shadow: 0 24px 70px rgba(0,0,0,0.45);
  }}
  .accent-bar {{ width: 110px; height: 7px; border-radius: 99px; background: {accent}; margin-bottom: 28px; }}
  .bullets {{ list-style: none; display: flex; flex-direction: column; gap: 24px; margin-top: 28px; }}
  .bullets li {{
    font-size: 38px; line-height: 1.3; color: #e2e8f0;
    padding-left: 36px; position: relative;
  }}
  .bullets li::before {{
    content: ""; width: 14px; height: 14px; border-radius: 4px; background: {accent};
    position: absolute; left: 0; top: 18px;
  }}
  .codebox {{
    background: #0b1120; border: 1px solid rgba(148,163,184,0.28); border-radius: 22px; overflow: hidden;
  }}
  .codehead {{
    display: flex; justify-content: space-between; align-items: center;
    background: #111a2e; padding: 18px 30px; font-family: "Liberation Mono", "DejaVu Sans Mono", monospace;
    font-size: 24px; color: #94a3b8;
  }}
  .badge {{
    background: {accent}; color: #050811; padding: 6px 16px; border-radius: 999px;
    font-weight: 800; font-size: 18px; text-transform: uppercase; font-family: "Liberation Sans", sans-serif;
  }}
  pre {{
    padding: 40px 44px; font-family: "Liberation Mono", "DejaVu Sans Mono", monospace;
    font-size: 32px; line-height: 1.55; color: #e2e8f0; white-space: pre-wrap; word-break: break-word;
  }}
  .split {{ display: grid; grid-template-columns: 1fr 1fr; gap: 40px; margin-top: 12px; }}
  .split h3 {{ font-size: 34px; margin-bottom: 22px; color: {accent}; }}
  .split.left-head {{ color: #f87171; }}
  .flow {{ display: flex; align-items: center; justify-content: space-between; gap: 22px; margin-top: 38px; }}
  .node {{
    flex: 1; background: rgba(15,23,42,0.92); border: 2px solid rgba(148,163,184,0.28);
    border-top: 6px solid {accent}; border-radius: 20px; padding: 36px 26px; text-align: center;
  }}
  .node-title {{ font-size: 31px; font-weight: 800; margin-bottom: 12px; }}
  .node-sub {{ font-size: 23px; color: #94a3b8; line-height: 1.3; }}
  .arrow {{ font-size: 46px; color: {accent}; font-weight: 800; }}
  .stat-num {{ font-size: 164px; font-weight: 900; color: {accent}; line-height: 1; letter-spacing: -0.03em; }}
  .progress-wrap {{
    position: absolute; bottom: 0; left: 0; right: 0; height: 10px; background: rgba(148,163,184,0.18); z-index: 4;
  }}
  .progress-fill {{ height: 100%; width: {max(1.0, min(100.0, progress_pct)):.1f}%; background: {accent}; }}
</style></head>
<body>
  <div class="grid-overlay"></div>
  <div class="topbar">
    <div class="brand"><span class="dot"></span>ZeroRepeats</div>
    <div class="ch-pill"><strong>{ch_num:02d}/{ch_total:02d}</strong>{esc(ch_title)}</div>
  </div>
  <div class="stage">{body_inner}</div>
  <div class="progress-wrap"><div class="progress-fill"></div></div>
</body></html>"""


def render_beat_html(beat: dict[str, Any], accent: str, ch_num: int, ch_total: int, ch_title: str, progress_pct: float, bg_uri: str) -> str:
    mod = str(beat.get("visual_module") or "bullet_board").lower()
    p = beat.get("visual_payload") if isinstance(beat.get("visual_payload"), dict) else {}
    fb_head = str(beat.get("headline") or ch_title)

    if mod == "hero_title":
        inner = (
            f'<div class="kicker">{esc(p.get("kicker") or f"CHAPTER {ch_num:02d}")}</div>'
            f'<div class="big-title">{esc(p.get("headline") or fb_head)}</div>'
            f'<div class="subline">{esc(p.get("subline") or "")}</div>'
        )
    elif mod == "source_receipt":
        url = str(p.get("source_url") or "")
        domain = urllib.parse.urlparse(url).netloc or str(p.get("source_name") or "Source")
        inner = (
            f'<div class="card"><div class="accent-bar"></div>'
            f'<div class="kicker">SOURCE &bull; {esc(p.get("source_name") or domain)}</div>'
            f'<div class="big-title" style="font-size:60px;">&ldquo;{esc(p.get("quote") or fb_head)}&rdquo;</div>'
            f'<div class="subline" style="font-size:26px;font-family:\'Liberation Mono\',monospace;color:#94a3b8;">{esc(url[:92])}</div>'
            f'</div>'
        )
    elif mod == "stat_callout":
        inner = (
            f'<div class="kicker">{esc(fb_head)}</div>'
            f'<div class="stat-num">{esc(p.get("number") or "KEY METRIC")}</div>'
            f'<div class="big-title" style="font-size:56px;margin-top:20px;">{esc(p.get("label") or "")}</div>'
            f'<div class="subline">{esc(p.get("context") or "")}</div>'
        )
    elif mod == "code_xray":
        lines = p.get("lines") if isinstance(p.get("lines"), list) else [str(p.get("lines") or "// example")]
        code = "\n".join(str(x) for x in lines[:8])
        inner = (
            f'<div class="kicker">{esc(fb_head)}</div>'
            f'<div class="codebox">'
            f'<div class="codehead"><span>{esc(p.get("filename") or "config.yml")}</span><span class="badge">{esc(p.get("badge") or "INSPECT")}</span></div>'
            f'<pre>{esc(code)}</pre></div>'
        )
    elif mod == "terminal_live":
        cmd = str(p.get("command") or "")
        out = p.get("output_lines") if isinstance(p.get("output_lines"), list) else [str(p.get("output_line") or "")]
        block = f"$ {cmd}\n\n" + "\n".join(str(x) for x in out[:6])
        inner = (
            f'<div class="kicker">{esc(fb_head)}</div>'
            f'<div class="codebox">'
            f'<div class="codehead"><span>terminal &mdash; bash</span><span class="badge">LIVE CMD</span></div>'
            f'<pre style="color:#86efac;">{esc(block)}</pre></div>'
        )
    elif mod == "comparison_split":
        l_items = "".join(f"<li>{esc(x)}</li>" for x in (p.get("left_items") or [])[:4])
        r_items = "".join(f"<li>{esc(x)}</li>" for x in (p.get("right_items") or [])[:4])
        inner = (
            f'<div class="kicker">{esc(fb_head)}</div>'
            f'<div class="split">'
            f'<div class="card" style="border-top:6px solid #ef4444;"><h3 style="color:#f87171;">{esc(p.get("left_title") or "Before")}</h3><ul class="bullets" style="gap:18px;">{l_items}</ul></div>'
            f'<div class="card" style="border-top:6px solid {accent};"><h3>{esc(p.get("right_title") or "After")}</h3><ul class="bullets" style="gap:18px;">{r_items}</ul></div>'
            f'</div>'
        )
    elif mod == "network_flow":
        raw_nodes = p.get("nodes") if isinstance(p.get("nodes"), list) else []
        cards = []
        for idx, n in enumerate(raw_nodes[:4]):
            if isinstance(n, dict):
                t, s = n.get("title") or f"Step {idx+1}", n.get("sub") or ""
            else:
                t, s = str(n), ""
            cards.append(f'<div class="node"><div class="node-title">{esc(t)}</div><div class="node-sub">{esc(s)}</div></div>')
        flow_html = '<div class="arrow">&rarr;</div>'.join(cards)
        inner = f'<div class="kicker">{esc(p.get("heading") or fb_head)}</div><div class="flow">{flow_html}</div>'
    elif mod == "cta_endcard":
        inner = (
            f'<div class="card" style="text-align:center;border:2px solid {accent};padding:74px;">'
            f'<div class="kicker">NEXT STEP</div>'
            f'<div class="big-title" style="margin:0 auto;font-size:74px;">{esc(p.get("headline") or "Get the Full Guide")}</div>'
            f'<div class="subline" style="margin:26px auto 0;">{esc(p.get("subline") or "Check the description below for every link and checklist.")}</div>'
            f'<div style="display:inline-block;margin-top:42px;background:{accent};color:#050811;padding:20px 44px;border-radius:16px;font-size:34px;font-weight:800;">{esc(p.get("url_display") or "zerorepeats.pages.dev")}</div>'
            f'</div>'
        )
    elif mod == "broll_focus":
        inner = (
            f'<div class="accent-bar"></div>'
            f'<div class="big-title" style="font-size:80px;text-shadow:0 8px 34px rgba(0,0,0,0.85);">{esc(p.get("headline") or fb_head)}</div>'
            f'<div class="subline" style="text-shadow:0 4px 24px rgba(0,0,0,0.9);">{esc(p.get("subline") or "")}</div>'
        )
    else:  # bullet_board
        items = p.get("items") if isinstance(p.get("items"), list) else [fb_head]
        lis = "".join(f"<li>{esc(x)}</li>" for x in items[:5])
        inner = (
            f'<div class="card"><div class="accent-bar"></div>'
            f'<div class="kicker">{esc(p.get("heading") or fb_head)}</div>'
            f'<ul class="bullets">{lis}</ul></div>'
        )

    return build_base_html(inner, accent, ch_num, ch_total, ch_title, progress_pct, bg_uri=bg_uri)


def render_chapter_card_html(ch_num: int, ch_total: int, ch_title: str, accent: str, progress_pct: float) -> str:
    inner = (
        f'<div style="text-align:center;">'
        f'<div class="kicker" style="font-size:32px;">CHAPTER {ch_num:02d} OF {ch_total:02d}</div>'
        f'<div class="big-title" style="margin:0 auto;font-size:94px;">{esc(ch_title)}</div>'
        f'<div class="accent-bar" style="margin:40px auto 0;width:180px;"></div>'
        f'</div>'
    )
    return build_base_html(inner, accent, ch_num, ch_total, ch_title, progress_pct)


def render_thumbnail_html(thumb: dict[str, Any], accent: str, bg_uri: str = "") -> str:
    bg_css = (
        f"background-image: linear-gradient(125deg, rgba(6,10,19,0.92) 45%, rgba(6,10,19,0.60)), url('{bg_uri}'); background-size:cover; background-position:center;"
        if bg_uri else
        f"background: radial-gradient(circle at 82% 28%, {accent}55, transparent 42%), #060a13;"
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden; {bg_css}
    color: #fff; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    padding: 68px 76px; display: flex; flex-direction: column; justify-content: center;
    border-left: 16px solid {accent};
  }}
  .badge {{
    display: inline-block; align-self: flex-start;
    background: {accent}; color: #050811; font-weight: 900; font-size: 28px;
    padding: 10px 24px; border-radius: 10px; letter-spacing: 0.08em; text-transform: uppercase;
    margin-bottom: 28px;
  }}
  h1 {{ font-size: 112px; line-height: 0.98; font-weight: 900; letter-spacing: -0.03em; max-width: 1050px; text-shadow: 0 10px 30px rgba(0,0,0,0.6); }}
  .sub {{ font-size: 44px; font-weight: 700; color: #cbd5e1; margin-top: 26px; letter-spacing: 0.04em; text-transform: uppercase; }}
  .stamp {{ position: absolute; right: 54px; bottom: 42px; font-size: 26px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75); }}
</style></head>
<body>
  <div class="badge">{esc(thumb.get("badge") or "DEEP DIVE")}</div>
  <h1>{esc(thumb.get("headline") or "FULL BREAKDOWN")}</h1>
  <div class="sub">{esc(thumb.get("subtag") or "")}</div>
  <div class="stamp">ZEROREPEATS</div>
</body></html>"""


def render_thumbnail_variant_html(variant: dict[str, Any], palette: dict[str, str], archetype: str) -> str:
    """Render a thumbnail variant using one of 5 high-contrast HTML/CSS templates."""
    primary = palette["primary"]
    secondary = palette["secondary"]
    bg = palette["bg"]
    
    # Extract variant fields with defaults
    kicker = variant.get("thumb_kicker") or variant.get("badge") or "DEEP DIVE"
    headline = variant.get("thumb_headline") or variant.get("headline") or "FULL BREAKDOWN"
    badge = variant.get("thumb_badge") or ""
    subtext = variant.get("thumb_subtext") or variant.get("subtag") or ""
    visual_cue = variant.get("visual_cue") or ""
    
    # Safe margin for bottom-right duration stamp: right: 180px, bottom: 110px
    safe_margin = "right: 180px; bottom: 110px;"
    
    if archetype == "split_compare":
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden;
    background: linear-gradient(135deg, {bg} 0%, #1a1f2e 100%);
    color: #fff; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    display: flex; align-items: center; padding: 0 80px;
  }}
  .split-container {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 60px; width: 100%;
  }}
  .side {{
    padding: 50px 40px; border-radius: 24px; position: relative;
  }}
  .side.left {{ background: linear-gradient(135deg, {primary}22, {primary}11); border: 3px solid {primary}; }}
  .side.right {{ background: linear-gradient(135deg, {secondary}22, {secondary}11); border: 3px solid {secondary}; }}
  .side-label {{
    position: absolute; top: -16px; left: 30px;
    background: {primary}; color: #050811; font-weight: 900; font-size: 22px;
    padding: 8px 20px; border-radius: 999px; letter-spacing: 0.1em;
  }}
  .side.right .side-label {{ background: {secondary}; }}
  .side-title {{
    font-size: 68px; font-weight: 900; line-height: 1.05; margin-bottom: 24px;
    text-shadow: 0 6px 20px rgba(0,0,0,0.5);
  }}
  .side-desc {{
    font-size: 32px; font-weight: 600; line-height: 1.3; color: #cbd5e1;
  }}
  .main-headline {{
    position: absolute; top: 60px; left: 0; right: 0; text-align: center;
    font-size: 74px; font-weight: 900; letter-spacing: -0.02em;
    color: #fff; text-shadow: 0 8px 24px rgba(0,0,0,0.7);
  }}
  .brand-stamp {{
    position: absolute; {safe_margin}
    font-size: 24px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75);
  }}
</style></head>
<body>
  <div class="main-headline">{esc(headline)}</div>
  <div class="split-container">
    <div class="side left">
      <div class="side-label">BEFORE</div>
      <div class="side-title">{esc(visual_cue.split('|')[0] if '|' in visual_cue else "Legacy")}</div>
      <div class="side-desc">Traditional approach with common limitations</div>
    </div>
    <div class="side right">
      <div class="side-label">AFTER</div>
      <div class="side-title">{esc(visual_cue.split('|')[1] if '|' in visual_cue and len(visual_cue.split('|')) > 1 else "Modern")}</div>
      <div class="side-desc">Optimized solution with measurable improvements</div>
    </div>
  </div>
  <div class="brand-stamp">ZEROREPEATS</div>
</body></html>"""
    
    elif archetype == "big_metric_shock":
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden;
    background: radial-gradient(circle at 30% 30%, {primary}33, transparent 50%),
                radial-gradient(circle at 70% 70%, {secondary}22, transparent 50%),
                {bg};
    color: #fff; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    padding: 80px;
  }}
  .metric-badge {{
    background: {primary}; color: #050811; font-weight: 900; font-size: 32px;
    padding: 12px 28px; border-radius: 16px; letter-spacing: 0.12em;
    text-transform: uppercase; margin-bottom: 40px;
  }}
  .shock-number {{
    font-size: 164px; font-weight: 900; line-height: 0.9; color: {secondary};
    text-shadow: 0 0 40px {secondary}88; margin-bottom: 20px;
  }}
  .shock-label {{
    font-size: 72px; font-weight: 800; line-height: 1.05; text-align: center;
    max-width: 1000px; margin-bottom: 30px; text-shadow: 0 4px 16px rgba(0,0,0,0.6);
  }}
  .context-line {{
    font-size: 38px; font-weight: 600; color: #cbd5e1; text-align: center;
    max-width: 900px; line-height: 1.3;
  }}
  .brand-stamp {{
    position: absolute; {safe_margin}
    font-size: 24px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75);
  }}
</style></head>
<body>
  <div class="metric-badge">{esc(kicker)}</div>
  <div class="shock-number">{esc(badge or "87%")}</div>
  <div class="shock-label">{esc(headline)}</div>
  <div class="context-line">{esc(subtext)}</div>
  <div class="brand-stamp">ZEROREPEATS</div>
</body></html>"""
    
    elif archetype == "verdict_stamp":
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden;
    background: linear-gradient(135deg, {bg} 0%, #0d1422 100%);
    color: #fff; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    padding: 80px;
  }}
  .verdict-container {{
    position: relative; width: 100%; max-width: 1100px;
    background: linear-gradient(135deg, {primary}11, {secondary}11);
    border: 4px solid {primary}; border-radius: 32px; padding: 70px 60px;
    box-shadow: 0 20px 60px rgba(0,0,0,0.4);
  }}
  .verdict-stamp {{
    position: absolute; top: -28px; right: 60px;
    background: {secondary}; color: #050811; font-weight: 900; font-size: 36px;
    padding: 16px 40px; border-radius: 12px; transform: rotate(4deg);
    box-shadow: 0 10px 30px rgba(0,0,0,0.3);
  }}
  .verdict-headline {{
    font-size: 82px; font-weight: 900; line-height: 1.05; margin-bottom: 30px;
    text-shadow: 0 6px 20px rgba(0,0,0,0.5);
  }}
  .verdict-evidence {{
    font-size: 38px; font-weight: 600; line-height: 1.4; color: #cbd5e1;
    margin-bottom: 40px; padding-left: 24px; border-left: 4px solid {primary};
  }}
  .verdict-actions {{
    display: flex; gap: 30px; margin-top: 20px;
  }}
  .action-pill {{
    background: {primary}; color: #050811; font-weight: 800; font-size: 28px;
    padding: 16px 36px; border-radius: 999px; flex: 1; text-align: center;
  }}
  .brand-stamp {{
    position: absolute; {safe_margin}
    font-size: 24px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75);
  }}
</style></head>
<body>
  <div class="verdict-container">
    <div class="verdict-stamp">VERDICT</div>
    <div class="verdict-headline">{esc(headline)}</div>
    <div class="verdict-evidence">{esc(subtext)}</div>
    <div class="verdict-actions">
      <div class="action-pill">IMPLEMENT</div>
      <div class="action-pill">DEPLOY</div>
      <div class="action-pill">RESULTS</div>
    </div>
  </div>
  <div class="brand-stamp">ZEROREPEATS</div>
</body></html>"""
    
    elif archetype == "code_diff_reveal":
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden;
    background: #0a0f1a; color: #fff;
    font-family: "Liberation Mono", "DejaVu Sans Mono", monospace;
    display: flex; flex-direction: column; padding: 60px 80px;
  }}
  .header {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 40px;
  }}
  .diff-badge {{
    background: {primary}; color: #050811; font-weight: 900; font-size: 28px;
    padding: 10px 24px; border-radius: 10px; letter-spacing: 0.1em;
  }}
  .filename {{
    font-size: 32px; color: #94a3b8; font-weight: 600;
  }}
  .diff-container {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 40px; flex: 1;
  }}
  .diff-side {{
    background: #111927; border-radius: 20px; padding: 40px;
    border: 2px solid {primary};
  }}
  .diff-side.right {{ border-color: {secondary}; }}
  .diff-title {{
    font-size: 36px; font-weight: 800; margin-bottom: 30px; color: {primary};
  }}
  .diff-side.right .diff-title {{ color: {secondary}; }}
  .code-block {{
    background: #0b1120; border-radius: 12px; padding: 30px;
    font-size: 26px; line-height: 1.5; color: #e2e8f0;
    overflow: hidden;
  }}
  .code-line {{ margin-bottom: 8px; }}
  .code-line.del {{ color: #f87171; }}
  .code-line.add {{ color: #4ade80; }}
  .main-title {{
    font-size: 64px; font-weight: 900; margin-top: 30px; text-align: center;
    text-shadow: 0 4px 16px rgba(0,0,0,0.6);
  }}
  .brand-stamp {{
    position: absolute; {safe_margin}
    font-size: 24px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75);
    font-family: "Liberation Sans", sans-serif;
  }}
</style></head>
<body>
  <div class="header">
    <div class="diff-badge">CODE DIFF</div>
    <div class="filename">{esc(visual_cue or "config.yaml")}</div>
  </div>
  <div class="diff-container">
    <div class="diff-side">
      <div class="diff-title">BEFORE</div>
      <div class="code-block">
        <div class="code-line del"># Legacy configuration</div>
        <div class="code-line del">timeout: 3000</div>
        <div class="code-line del">retries: 1</div>
        <div class="code-line del">cache: false</div>
      </div>
    </div>
    <div class="diff-side right">
      <div class="diff-title">AFTER</div>
      <div class="code-block">
        <div class="code-line add"># Optimized setup</div>
        <div class="code-line add">timeout: 15000</div>
        <div class="code-line add">retries: 3</div>
        <div class="code-line add">cache: true</div>
      </div>
    </div>
  </div>
  <div class="main-title">{esc(headline)}</div>
  <div class="brand-stamp">ZEROREPEATS</div>
</body></html>"""
    
    else:  # warning_banner
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1280px; height: 720px; overflow: hidden;
    background: linear-gradient(135deg, #1a0f0f 0%, {bg} 100%);
    color: #fff; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    padding: 80px;
  }}
  .warning-icon {{
    width: 140px; height: 140px; border-radius: 50%;
    background: {primary}; color: #050811; font-size: 72px;
    display: flex; align-items: center; justify-content: center;
    font-weight: 900; margin-bottom: 40px; box-shadow: 0 0 40px {primary}88;
  }}
  .warning-headline {{
    font-size: 88px; font-weight: 900; line-height: 1.05; text-align: center;
    max-width: 1100px; margin-bottom: 30px; text-shadow: 0 6px 24px rgba(0,0,0,0.7);
  }}
  .warning-subtitle {{
    font-size: 42px; font-weight: 700; color: {secondary}; text-align: center;
    max-width: 1000px; margin-bottom: 50px; letter-spacing: 0.05em;
  }}
  .warning-list {{
    background: rgba(15,23,42,0.7); border: 3px solid {primary};
    border-radius: 24px; padding: 50px; width: 100%; max-width: 1000px;
  }}
  .warning-item {{
    font-size: 36px; font-weight: 600; line-height: 1.4; margin-bottom: 24px;
    padding-left: 40px; position: relative;
  }}
  .warning-item::before {{
    content: "⚠"; position: absolute; left: 0; color: {secondary};
    font-size: 32px;
  }}
  .brand-stamp {{
    position: absolute; {safe_margin}
    font-size: 24px; font-weight: 800; letter-spacing: 0.12em; color: rgba(255,255,255,0.75);
  }}
</style></head>
<body>
  <div class="warning-icon">!</div>
  <div class="warning-headline">{esc(headline)}</div>
  <div class="warning-subtitle">{esc(kicker)}</div>
  <div class="warning-list">
    <div class="warning-item">{esc(subtext or "Critical performance impact detected")}</div>
    <div class="warning-item">Security configuration requires immediate review</div>
    <div class="warning-item">Deployment automation needs validation</div>
  </div>
  <div class="brand-stamp">ZEROREPEATS</div>
</body></html>"""


def encode_segment(png_path: Path, wav_path: Path, dur_s: float, out_mp4: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-loop", "1", "-framerate", "30", "-i", str(png_path),
            "-i", str(wav_path),
            "-t", f"{dur_s:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
            "-crf", "23", "-pix_fmt", "yuv420p", "-r", "30", "-g", "60",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            str(out_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def notify_worker(job_id: str, status: str, error_message: str | None = None) -> None:
    worker_url = os.environ.get("WORKER_URL", "").rstrip("/")
    secret = os.environ.get("INTERNAL_API_SECRET", "").strip()
    if not (job_id and worker_url and secret):
        return
    try:
        res = requests.post(
            f"{worker_url}/webhooks/render-complete",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            json={
                "job_id": job_id,
                "status": status,
                "artifact_url": os.getenv("GITHUB_RUN_URL", "").strip() or None,
                "error_message": error_message,
                "auto_publish": False,
            },
            timeout=20,
        )
        print(f"[longform-render] Callback ({status}) -> HTTP {res.status_code}")
        
        # Create sentinel file when failure notification succeeds (HTTP 2xx)
        if status == "failed" and 200 <= res.status_code < 300:
            sentinel_path = DIST_DIR / ".failure_notified"
            try:
                DIST_DIR.mkdir(parents=True, exist_ok=True)
                sentinel_path.write_text(f"Job {job_id} failure notified at {res.status_code}")
                print(f"[longform-render] Created sentinel file at {sentinel_path}")
            except Exception as exc:
                print(f"[longform-render] Warning: Could not create sentinel file: {exc}")
    except Exception as exc:
        print(f"[longform-render] Callback warning: {exc}")


def concat_escape(path: Path) -> str:
    """Escape single quotes for FFmpeg's single-quoted concat demuxer syntax."""
    p = str(path.resolve())
    if any(c in p for c in ("\n", "\r")):
        raise RuntimeError(f"Unsupported newline in concat path: {p!r}")
    return "file '" + p.replace("'", "'\\''") + "'"


def jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read width/height from JPEG SOF marker without external imaging deps."""
    if not data.startswith(b"\xff\xd8"):
        return None
    i = 2
    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        while i < len(data) and data[i] == 0xFF:
            i += 1
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > len(data):
            break
        seg_len = int.from_bytes(data[i : i + 2], "big")
        if seg_len < 2:
            break
        if marker in sof_markers and i + 7 <= len(data):
            h = int.from_bytes(data[i + 3 : i + 5], "big")
            w = int.from_bytes(data[i + 5 : i + 7], "big")
            return w, h
        i += seg_len
    return None


def write_srt_file(cues: list[tuple[float, float, str]], path: Path) -> None:
    """Write UTF-8 SRT with strictly non-decreasing timestamps and valid cue spans."""
    lines: list[str] = []
    prev_end_ms = 0
    idx = 0
    for start, end, text in cues:
        s_ms = max(0, int(round(start * 1000)))
        e_ms = int(round(end * 1000))
        if e_ms <= s_ms:
            e_ms = s_ms + 40
        if s_ms < prev_end_ms:
            s_ms = prev_end_ms
            if e_ms <= s_ms:
                e_ms = s_ms + 40
        clean_text = str(text).encode("utf-8", errors="replace").decode("utf-8").replace("\n", " ").strip()
        if not clean_text:
            continue
        idx += 1
        lines.append(
            f"{idx}\n{fmt_srt_ts(s_ms / 1000.0)} --> {fmt_srt_ts(e_ms / 1000.0)}\n{clean_text}\n"
        )
        prev_end_ms = e_ms
    path.write_text("\n".join(lines), encoding="utf-8")


def append_srt_cues(cues: list[tuple[float, float, str]], narration: str, start_s: float, speech_dur_s: float) -> None:
    words = narration.split()
    if not words or speech_dur_s <= 0.2:
        return
    chunk_size = 13
    chunks = [" ".join(words[i : i + chunk_size]) for i in range(0, len(words), chunk_size)]
    total_chars = sum(len(c) for c in chunks) or 1
    cursor = start_s
    for c in chunks:
        slice_d = speech_dur_s * (len(c) / total_chars)
        cues.append((cursor, cursor + slice_d, c))
        cursor += slice_d


def render_main() -> int:
    raw = os.getenv("JOB_PAYLOAD_JSON", "").strip()
    payload = json.loads(raw) if raw and raw != "null" else {}
    job_id = str(payload.get("job_id") or os.getenv("JOB_ID_INPUT", "")).strip()
    script = payload.get("script")

    if not script and job_id:
        job = fetch_job_from_worker(job_id)
        script = job.get("script")
    if not isinstance(script, dict):
        raise RuntimeError("Missing script JSON for long-form render")

    chapters = script.get("chapters") or []
    if not chapters:
        raise RuntimeError("Long-form script has no chapters")

    vdir = script.get("visual_direction") or {}
    accent = str(vdir.get("accent_hex") or "#38bdf8").strip()
    if not re.match(r"^#[0-9a-fA-F]{6}$", accent):
        accent = "#38bdf8"
    
    # Read render_profile with safe defaults for older jobs
    render_profile = script.get("render_profile") or {}
    voice = str(render_profile.get("voice") or render_profile.get("edge_voice") or vdir.get("edge_voice") or "en-US-AndrewNeural").strip()
    ambient_gain_db = float(render_profile.get("ambient_gain_db") or -18.0)
    rate = str(render_profile.get("rate") or vdir.get("tts_rate") or "+3%").strip()
    elevenlabs_stability = float(render_profile.get("elevenlabs_stability") or 0.42)
    elevenlabs_style = float(render_profile.get("elevenlabs_style") or 0.25)
    elevenlabs_voice_id = str(render_profile.get("elevenlabs_voice_id") or "").strip() or None
    # Read packaging_variants for thumbnail A/B/C (fall back to single thumbnail for older jobs)
    packaging_variants = script.get("packaging_variants") or []
    if not packaging_variants and script.get("thumbnail"):
        # For older jobs with single thumbnail dict, wrap it in a list
        packaging_variants = [script["thumbnail"]]
    
    # Define thumbnail palette map
    thumbnail_palettes = {
        "vivid_blue_orange": {"primary": "#3b82f6", "secondary": "#f97316", "bg": "#0f172a"},
        "deep_teal_yellow": {"primary": "#0d9488", "secondary": "#eab308", "bg": "#0c4a6e"},
        "electric_purple_green": {"primary": "#8b5cf6", "secondary": "#10b981", "bg": "#1e1b4b"},
        "fire_red_cyan": {"primary": "#ef4444", "secondary": "#06b6d4", "bg": "#450a0a"},
        "slate_gold": {"primary": "#64748b", "secondary": "#fbbf24", "bg": "#1e293b"},
    }
    
    min_dur_sec = float(vdir.get("min_duration_sec") or 490)

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)

    pixabay_cache: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    total_beats = sum(len(c.get("beats") or []) for c in chapters)
    beat_counter = 0

    print(f"[longform-render] Synthesizing {total_beats} beats across {len(chapters)} chapters (voice={voice}, rate={rate})...")
    for ch_idx, ch in enumerate(chapters):
        ch_num = ch_idx + 1
        ch_title = str(ch.get("title") or f"Chapter {ch_num}").strip()
        if ch_idx > 0:
            wav_p = WORK_DIR / f"ch_{ch_num:02d}_bump.wav"
            make_silence_wav(2.0, wav_p)
            items.append({
                "kind": "chapter_card",
                "ch_num": ch_num,
                "ch_title": ch_title,
                "wav": wav_p,
                "speech_dur": 0.0,
                "lead_s": 0.0,
                "dur": 2.0,
                "progress_pct": (beat_counter / max(1, total_beats)) * 100.0,
            })

        for b_idx, beat in enumerate(ch.get("beats") or []):
            beat_counter += 1
            text = str(beat.get("tts_narration") or beat.get("narration") or "").strip()
            if not text:
                continue
            mp3_p = WORK_DIR / f"ch_{ch_num:02d}_b_{b_idx:02d}.mp3"
            wav_p = WORK_DIR / f"ch_{ch_num:02d}_b_{b_idx:02d}.wav"
            speech_dur, full_dur = synthesize_beat_audio(text, voice, rate, mp3_p, wav_p, 
                                                        lead_s=0.14, tail_s=0.30,
                                                        apply_loudnorm=True,
                                                        ambient_gain_db=0.0)
            items.append({
                "kind": "beat",
                "ch_num": ch_num,
                "ch_title": ch_title,
                "beat": beat,
                "wav": wav_p,
                "speech_dur": speech_dur,
                "lead_s": 0.14,
                "dur": full_dur,
                "progress_pct": (beat_counter / max(1, total_beats)) * 100.0,
            })

    total_dur = sum(x["dur"] for x in items)
    print(f"[longform-render] Measured raw duration: {total_dur:.1f}s ({total_dur / 60:.2f} min)")

    # Guarantee min_duration_sec floor cleanly, iterating as many passes as needed (no 1.5s/item cap).
    if total_dur < min_dur_sec and items:
        passes = 0
        while total_dur < min_dur_sec and passes < 8:
            passes += 1
            extra_needed = min_dur_sec - total_dur
            per_item = extra_needed / len(items)
            print(
                f"[longform-render] Padding pass {passes}: adding {per_item:.2f}s hold/item "
                f"to clear {min_dur_sec:.0f}s floor..."
            )
            for x in items:
                padded_wav = x["wav"].with_suffix(f".pad{passes}.wav")
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", str(x["wav"]),
                        "-af", f"apad=pad_dur={per_item:.3f}",
                        "-t", f"{x['dur'] + per_item:.3f}",
                        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
                        str(padded_wav),
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                x["wav"] = padded_wav
                x["dur"] = x["dur"] + per_item
            total_dur = sum(x["dur"] for x in items)
        print(f"[longform-render] Padded duration: {total_dur:.1f}s ({total_dur / 60:.2f} min)")

    # Render PNG slides + thumbnail variants via Playwright (launched once)
    print("[longform-render] Rendering 1920x1080 slides & 1280x720 thumbnail variants...")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})

        for idx, x in enumerate(items):
            png_p = WORK_DIR / f"slide_{idx:03d}.png"
            if x["kind"] == "chapter_card":
                html_doc = render_chapter_card_html(x["ch_num"], len(chapters), x["ch_title"], accent, x["progress_pct"])
            else:
                b = x["beat"]
                bg_uri = ""
                if str(b.get("visual_module") or "") == "broll_focus":
                    bg_uri = fetch_pixabay_data_uri(str(b.get("broll_query") or ""), pixabay_cache)
                html_doc = render_beat_html(b, accent, x["ch_num"], len(chapters), x["ch_title"], x["progress_pct"], bg_uri)
            page.set_content(html_doc, wait_until="load")
            page.screenshot(path=str(png_p), type="png")
            x["png"] = png_p

        # Render thumbnail variants (up to 3)
        t_page = browser.new_page(viewport={"width": 1280, "height": 720})
        archetypes = ["split_compare", "big_metric_shock", "verdict_stamp", "code_diff_reveal", "warning_banner"]
        palette_names = list(thumbnail_palettes.keys())
        
        for i, variant in enumerate(packaging_variants[:3]):
            # Determine archetype for this variant
            archetype = variant.get("thumb_archetype") or ""
            if archetype not in archetypes:
                archetype = archetypes[i % len(archetypes)]
            
            # Determine palette for this variant
            palette_name = variant.get("thumb_palette") or ""
            if palette_name not in thumbnail_palettes:
                palette_name = palette_names[i % len(palette_names)]
            palette = thumbnail_palettes[palette_name]
            
            # Render the thumbnail variant
            html_doc = render_thumbnail_variant_html(variant, palette, archetype)
            t_page.set_content(html_doc, wait_until="load")
            thumb_png = WORK_DIR / f"thumb_{chr(97 + i)}.png"  # thumb_a.png, thumb_b.png, thumb_c.png
            t_page.screenshot(path=str(thumb_png), type="png")
            
            # Convert to JPEG with quality step-down
            thumb_jpg = DIST_DIR / f"thumb_{chr(97 + i)}.jpg"
            max_thumb_bytes = 950 * 1024
            thumb_ok = False
            for quality in (3, 5, 8, 11, 15, 20, 28):
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(thumb_png), "-q:v", str(quality), str(thumb_jpg)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                data = thumb_jpg.read_bytes()
                dims = jpeg_dimensions(data)
                if dims == (1280, 720) and len(data) < max_thumb_bytes:
                    thumb_ok = True
                    break
            
            if not thumb_ok:
                raise RuntimeError(
                    f"Thumbnail variant {i+1} validation failed: expected 1280x720 JPEG < {max_thumb_bytes} bytes, "
                    f"got dims={dims}, size={len(data)} bytes"
                )
            
            print(f"[longform-render] Generated thumbnail variant {chr(97 + i)}: {thumb_jpg.stat().st_size // 1024} KB")
        
        browser.close()

    # Ensure at least thumb_a.jpg exists and copy it to thumbnail.jpg for backward compatibility
    thumb_a = DIST_DIR / "thumb_a.jpg"
    thumb_b = DIST_DIR / "thumb_b.jpg"
    thumb_c = DIST_DIR / "thumb_c.jpg"
    thumb_main = DIST_DIR / "thumbnail.jpg"
    
    if thumb_a.exists():
        shutil.copy2(thumb_a, thumb_main)
        print(f"[longform-render] Copied thumb_a.jpg to thumbnail.jpg ({thumb_main.stat().st_size // 1024} KB)")
    else:
        # Fallback: render a default thumbnail if no variants were provided
        print("[longform-render] No thumbnail variants found, creating default thumbnail...")
        t_bg = fetch_pixabay_data_uri("dark futuristic server code", pixabay_cache)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            t_page = browser.new_page(viewport={"width": 1280, "height": 720})
            t_page.set_content(render_thumbnail_html(script.get("thumbnail") or {}, accent, bg_uri=t_bg), wait_until="load")
            t_page.screenshot(path=str(WORK_DIR / "thumb_fallback.png"), type="png")
            browser.close()
        
        # Convert to JPEG
        max_thumb_bytes = 950 * 1024
        thumb_ok = False
        for quality in (3, 5, 8, 11, 15, 20, 28):
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(WORK_DIR / "thumb_fallback.png"), "-q:v", str(quality), str(thumb_main)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            data = thumb_main.read_bytes()
            dims = jpeg_dimensions(data)
            if dims == (1280, 720) and len(data) < max_thumb_bytes:
                thumb_ok = True
                break
        
        if not thumb_ok:
            raise RuntimeError(
                f"Fallback thumbnail validation failed: expected 1280x720 JPEG < {max_thumb_bytes} bytes, "
                f"got dims={dims}, size={len(data)} bytes"
            )

    # Encode uniform H.264/AAC segments + compute exact chapters.json & captions.srt
    seg_paths: list[Path] = []
    chapters_out: list[dict[str, Any]] = []
    seen_ch: set[int] = set()
    srt_cues: list[tuple[float, float, str]] = []
    cursor = 0.0

    for idx, x in enumerate(items):
        if x["ch_num"] not in seen_ch:
            chapters_out.append({
                "title": x["ch_title"],
                "start_sec": round(cursor, 2),
                "timestamp": "00:00" if not chapters_out else fmt_yt_ts(cursor),
            })
            seen_ch.add(x["ch_num"])

        if x["kind"] == "beat":
            append_srt_cues(srt_cues, str(x["beat"].get("narration") or ""), cursor + x["lead_s"], x["speech_dur"])

        seg_p = WORK_DIR / f"seg_{idx:03d}.mp4"
        encode_segment(x["png"], x["wav"], x["dur"], seg_p)
        seg_paths.append(seg_p)
        cursor += x["dur"]

    concat_txt = WORK_DIR / "concat.txt"
    concat_txt.write_text("\n".join(concat_escape(sp) for sp in seg_paths), encoding="utf-8")
    raw_mp4 = WORK_DIR / "raw_concat.mp4"
    final_mp4 = DIST_DIR / "longform.mp4"

    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(raw_mp4)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    # Subtle copyright-free ambient synth bed mixed under narration (safe fallback to voice-only)
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(raw_mp4),
                "-f", "lavfi", "-t", f"{cursor:.3f}",
                "-i", "aevalsrc='0.016*sin(2*PI*55*t)+0.011*sin(2*PI*82.41*t)|0.016*sin(2*PI*55*t)+0.011*sin(2*PI*110*t)':s=48000",
                "-filter_complex", "[1:a]lowpass=f=220,volume=0.32[bed];[0:a][bed]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]",
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart",
                str(final_mp4),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        print(f"[longform-render] Ambient mix skipped ({exc}); using clean narration.")
        final_mp4.write_bytes(raw_mp4.read_bytes())

    measured_dur = ffprobe_duration(final_mp4)
    if measured_dur < 480.0:
        raise RuntimeError(f"Long-form video below 8-minute floor: {measured_dur:.1f}s < 480.0s")

    # Write chapters.json, captions.srt, and render_meta.json
    (DIST_DIR / "chapters.json").write_text(json.dumps(chapters_out, indent=2), encoding="utf-8")
    write_srt_file(srt_cues, DIST_DIR / "captions.srt")
    (DIST_DIR / "render_meta.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "format": "long",
                "duration_sec": round(cursor, 2),
                "size_mb": round(final_mp4.stat().st_size / (1024 * 1024), 2),
                "chapters_count": len(chapters_out),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"[longform-render] DONE -> {final_mp4} ({cursor / 60:.2f} min, "
        f"{final_mp4.stat().st_size / (1024 * 1024):.1f} MB) | thumb={thumb_jpg.stat().st_size // 1024} KB"
    )
    return 0


def main() -> int:
    initial_job_id = ""
    try:
        raw = os.getenv("JOB_PAYLOAD_JSON", "").strip()
        payload = json.loads(raw) if raw and raw != "null" else {}
        initial_job_id = str(payload.get("job_id") or os.getenv("JOB_ID_INPUT", "")).strip()
    except Exception:
        pass
    try:
        return render_main()
    except Exception as exc:
        print(f"[longform-render] FATAL: {exc}", file=sys.stderr)
        notify_worker(initial_job_id, "failed", error_message=str(exc)[:400])
        return 1


if __name__ == "__main__":
    sys.exit(main())