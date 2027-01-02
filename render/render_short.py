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
_RENDER_DIR = Path(__file__).resolve().parent
if str(_RENDER_DIR) not in sys.path:
    sys.path.insert(0, str(_RENDER_DIR))
import audio_engine
import visual_engine
from typing import Any

import edge_tts
import requests
from playwright.sync_api import Browser, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = ROOT / "work"
DIST_DIR = ROOT / "dist"

FPS = 24

EDGE_VOICE_MAP = {
    "sharp_analyst": "en-US-AndrewMultilingualNeural",
    "energetic_engineer": "en-US-AndrewMultilingualNeural",
    "calm_architect": "en-US-BrianMultilingualNeural",
}

ELEVENLABS_PREFERRED_NAMES = ["liam", "will", "eric", "chris", "brian", "adam", "george", "josh"]

# Fallback pronunciation fixes when re-rendering older scripts without tts_narration
# (pattern, replacement, regex_flags)
PRONUNCIATION_RULES: list[tuple[str, Any, int]] = [
    (r"\bdev\.to\b", "dev dot T-O", re.IGNORECASE),
    (r"(?<=[A-Za-z0-9])\.io\b", " dot I-O", re.IGNORECASE),
    (r"(?<=[A-Za-z0-9])\.ai\b", " dot A-I", re.IGNORECASE),
    (r"(?<=[A-Za-z0-9])\.dev\b", " dot dev", re.IGNORECASE),
    (r"(?<=[A-Za-z0-9])\.sh\b", " dot S-H", re.IGNORECASE),
    (r"\bCNAME\b", "C-name", 0),
    (r"\bUUIDs?\b", lambda m: "U-U-I-Ds" if m.group(0).endswith("s") else "U-U-I-D", 0),
    (r"\bOAuth\b", "oh-auth", re.IGNORECASE),
    (r"\bnginx\b", "Engine-X", re.IGNORECASE),
    (r"\bSaaS\b", "sass", 0),
    (r"\bPaaS\b", "pass", 0),
    (r"\bCLI\b", "C-L-I", 0),
    (r"\bAPIs?\b", lambda m: "A-P-Is" if m.group(0).endswith("s") else "A-P-I", 0),
    (r"\bJSON\b", "J-son", 0),
    (r"\bYAML\b", "yammel", 0),
    (r"\bSQLite\b", "sequel-lite", re.IGNORECASE),
    (r"\bSQL\b", "sequel", 0),
    (r"\bGraphQL\b", "graph-Q-L", re.IGNORECASE),
    (r"\bJWT\b", "J-W-T", 0),
    (r"\bVPS\b", "V-P-S", 0),
    (r"\bLLMs?\b", lambda m: "L-L-Ms" if m.group(0).endswith("s") else "L-L-M", 0),
    (r"\bGPUs?\b", lambda m: "G-P-Us" if m.group(0).endswith("s") else "G-P-U", 0),
    (r"\bCPUs?\b", lambda m: "C-P-Us" if m.group(0).endswith("s") else "C-P-U", 0),
    (r"\bHTTPS\b", "H-T-T-P-S", 0),
    (r"\bHTTP\b", "H-T-T-P", 0),
    (r"\bDNS\b", "D-N-S", 0),
    (r"\bSSH\b", "S-S-H", 0),
    (r"\bSDKs?\b", lambda m: "S-D-Ks" if m.group(0).endswith("s") else "S-D-K", 0),
    (r"\bMCP\b", "M-C-P", 0),
    (r"\bnpm\b", "N-P-M", 0),
    (r"\bPyPI\b", "pie-P-I", re.IGNORECASE),
    (r"\bmitmproxy\b", "mit-em-proxy", re.IGNORECASE),
    (r"\bkubectl\b", "kube-control", re.IGNORECASE),
    (r"\bMiB\b", "megabytes", 0),
    (r"\bGiB\b", "gigabytes", 0),
]


def normalize_for_tts(text: str) -> str:
    out = visual_engine.normalize_for_tts_v2(text)

    # Apply original pronunciation rules
    for pattern, repl, flags in PRONUNCIATION_RULES:
        out = re.sub(pattern, repl, out, flags=flags)
    
    return out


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
    return max(0.7, float(out))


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


def initial_job_id() -> str:
    """Resolve job_id before load_job() so failure callbacks can identify the job on fetch errors."""
    raw_payload = os.getenv("JOB_PAYLOAD_JSON", "").strip()
    if raw_payload and raw_payload != "null":
        try:
            payload = json.loads(raw_payload)
            if isinstance(payload, dict) and payload.get("job_id"):
                return str(payload["job_id"]).strip()
        except json.JSONDecodeError:
            pass
    return os.getenv("JOB_ID_INPUT", "").strip()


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


# ---------------- Voice Layer (ElevenLabs Primary -> Edge-TTS Fallback) ----------------

def resolve_elevenlabs_voice_id(api_key: str) -> str | None:
    override = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
    if override:
        return override
    try:
        res = requests.get(
            "https://api.elevenlabs.io/v1/voices",
            headers={"xi-api-key": api_key},
            timeout=15,
        )
        if not res.ok:
            print(f"[tts] ElevenLabs voices lookup returned HTTP {res.status_code}")
            return None
        voices = res.json().get("voices") or []
        by_name = {(v.get("name") or "").strip().lower(): v.get("voice_id") for v in voices if v.get("voice_id")}
        for pref in ELEVENLABS_PREFERRED_NAMES:
            for name, vid in by_name.items():
                if name == pref or name.startswith(pref + " "):
                    print(f"[tts] Selected ElevenLabs voice '{name}' ({vid})")
                    return vid
        if voices and voices[0].get("voice_id"):
            print(f"[tts] Selected ElevenLabs fallback voice '{voices[0].get('name')}'")
            return voices[0]["voice_id"]
    except Exception as exc:
        print(f"[tts] ElevenLabs voice lookup warning: {exc}")
    return None


def chars_to_word_timings(alignment: dict[str, Any]) -> list[dict[str, Any]]:
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    n = min(len(chars), len(starts), len(ends))
    words: list[dict[str, Any]] = []
    buf: list[str] = []
    w_start: float | None = None
    w_end = 0.0

    for i in range(n):
        ch = chars[i]
        if ch.isspace():
            if buf and w_start is not None:
                words.append({"text": "".join(buf), "start": w_start, "end": max(w_start + 0.06, w_end)})
                buf = []
                w_start = None
        else:
            if w_start is None:
                w_start = float(starts[i])
            w_end = float(ends[i])
            buf.append(ch)
    if buf and w_start is not None:
        words.append({"text": "".join(buf), "start": w_start, "end": max(w_start + 0.06, w_end)})
    return words


def synthesize_elevenlabs(text: str, out_mp3: Path, api_key: str, voice_id: str, 
                          stability: float = 0.42, style: float = 0.25) -> list[dict[str, Any]]:
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
    payload = {
        "text": text,
        "model_id": "eleven_flash_v2_5",
        "voice_settings": {
            "stability": stability,
            "similarity_boost": 0.78,
            "style": style,
            "use_speaker_boost": True,
        },
    }
    res = requests.post(
        url,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=35,
    )
    try:
        import usage_tracker as _ut
        _ut.record_elevenlabs(api_key, chars=len(text) if res.ok else 0, status=res.status_code)
    except Exception:
        pass
    if not res.ok:
        raise RuntimeError(f"HTTP {res.status_code}: {res.text[:220]}")
    data = res.json()
    audio_b64 = data.get("audio_base64")
    if not audio_b64:
        raise RuntimeError("ElevenLabs response missing audio_base64")
    out_mp3.write_bytes(base64.b64decode(audio_b64))
    align = data.get("alignment") or data.get("normalized_alignment") or {}
    return chars_to_word_timings(align)


async def _synthesize_edge_once(text: str, out_mp3: Path, voice: str, rate: str) -> list[dict[str, Any]]:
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
                words.append({"text": chunk["text"], "start": start, "end": start + max(0.07, dur)})
    if not out_mp3.exists() or out_mp3.stat().st_size <= 100:
        raise RuntimeError("edge-tts produced an empty audio file")
    return words


FALLBACK_EDGE_VOICES = (
    "en-US-AndrewNeural",
    "en-US-BrianNeural",
    "en-US-AriaNeural",
    "en-GB-RyanNeural",
    "en-US-ChristopherNeural",
)


async def synthesize_edge(text: str, out_mp3: Path, voice: str, rate: str) -> list[dict[str, Any]]:
    voices = [voice]
    for v in FALLBACK_EDGE_VOICES:
        if v not in voices:
            voices.append(v)
    last_exc: Exception | None = None
    for v_idx, candidate_voice in enumerate(voices):
        for attempt in range(2):
            try:
                words = await _synthesize_edge_once(text, out_mp3, candidate_voice, rate)
                try:
                    import usage_tracker as _ut
                    _ut.record_edge_tts(ok=True, fallback_voice=candidate_voice if v_idx > 0 else None)
                except Exception:
                    pass
                if v_idx > 0:
                    print(f"[render] TTS recovered using fallback voice={candidate_voice}")
                return words
            except Exception as exc:
                last_exc = exc
                msg = str(exc)
                is_1006 = "1006" in msg or "turn.start" in msg
                wait_s = (6.0 * (attempt + 1)) if is_1006 else (2.0 * (attempt + 1))
                try:
                    import usage_tracker as _ut
                    _ut.record_edge_tts(ok=False, is_1006=is_1006, error=msg)
                except Exception:
                    pass
                print(f"[render] TTS voice={candidate_voice} attempt={attempt + 1} failed ({exc}); sleeping {wait_s:.1f}s")
                if attempt == 0:
                    await asyncio.sleep(wait_s)
    raise RuntimeError(f"edge-tts failed across {len(voices)} voices: {last_exc}") from last_exc


def map_timings_to_display_words(display_text: str, tts_words: list[dict[str, Any]], raw_dur: float) -> list[dict[str, Any]]:
    """Keeps accurate technical spelling (e.g. CNAME) in captions while preserving spoken timestamps."""
    orig_tokens = [t for t in display_text.split() if t.strip()]
    if not orig_tokens:
        return []
    if tts_words and len(tts_words) == len(orig_tokens):
        return [
            {"text": orig_tokens[i], "start": tts_words[i]["start"], "end": tts_words[i]["end"]}
            for i in range(len(orig_tokens))
        ]
    span_start = tts_words[0]["start"] if tts_words else 0.0
    span_end = tts_words[-1]["end"] if tts_words else raw_dur
    span = max(0.4, span_end - span_start)
    weights = [max(2, len(re.sub(r"[^A-Za-z0-9]", "", tok))) for tok in orig_tokens]
    total_w = float(sum(weights))
    cursor = span_start
    mapped: list[dict[str, Any]] = []
    for tok, w in zip(orig_tokens, weights):
        dur = span * (w / total_w)
        mapped.append({"text": tok, "start": cursor, "end": cursor + dur})
        cursor += dur
    return mapped


# ---------------- Real Media Layer (Pixabay B-Roll, Cloudflare FLUX Art, Live Receipts) ----------------

def fetch_pixabay_broll(query: str, out_mp4: Path, scene_idx: int) -> Path | None:
    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not api_key:
        return None
    queries = [query.strip(), "dark technology coding", "abstract cyber neon"]
    for q in [x for x in queries if x]:
        try:
            res = requests.get(
                "https://pixabay.com/api/videos/",
                params={"key": api_key, "q": q[:90], "per_page": 8, "safesearch": "true"},
                timeout=20,
            )
            try:
                import usage_tracker as _ut
                _ut.record_pixabay(getattr(res, "headers", None), status=res.status_code)
            except Exception:
                pass
            if not res.ok:
                print(f"[media] Pixabay HTTP {res.status_code} for '{q}'")
                continue
            hits = res.json().get("hits") or []
            if not hits:
                continue
            hit = hits[scene_idx % len(hits)]
            vids = hit.get("videos") or {}
            vid_url = (
                (vids.get("medium") or {}).get("url")
                or (vids.get("small") or {}).get("url")
                or (vids.get("large") or {}).get("url")
            )
            if not vid_url:
                continue
            dl = requests.get(vid_url, timeout=40)
            if dl.ok and len(dl.content) > 40_000:
                out_mp4.write_bytes(dl.content)
                print(f"[media] Pixabay B-roll downloaded for '{q}' ({len(dl.content)//1024} KB)")
                return out_mp4
        except Exception as exc:
            print(f"[media] Pixabay warning for '{q}': {exc}")
    return None


def fetch_cloudflare_flux_art(prompt: str, out_jpg: Path) -> str | None:
    account_id = os.getenv("CF_ACCOUNT_ID", "").strip()
    token = os.getenv("CF_AI_TOKEN", "").strip()
    if not (account_id and token):
        return None
    styled_prompt = (
        f"{prompt.strip()}, moody dark cyber-editorial illustration, dramatic neon rim lighting, "
        f"ultra crisp minimalist composition, vertical poster framing, no text, no letters, no watermark"
    )
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    try:
        res = requests.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"prompt": styled_prompt, "steps": 4},
            timeout=45,
        )
        try:
            import usage_tracker as _ut
            _ut.record_cloudflare_ai(neurons_est=65.0 if res.ok else 0.0, status=res.status_code)
        except Exception:
            pass
        if not res.ok:
            print(f"[media] Cloudflare FLUX HTTP {res.status_code}: {res.text[:200]}")
            return None
        ctype = (res.headers.get("content-type") or "").lower()
        img_bytes: bytes | None = None
        if "application/json" in ctype:
            b64 = ((res.json().get("result") or {}).get("image")) or ""
            if b64:
                img_bytes = base64.b64decode(b64)
        elif "image/" in ctype:
            img_bytes = res.content

        if img_bytes and len(img_bytes) > 8_000:
            out_jpg.write_bytes(img_bytes)
            print(f"[media] FLUX editorial art generated ({len(img_bytes)//1024} KB)")
            return "data:image/jpeg;base64," + base64.b64encode(img_bytes).decode("ascii")
    except Exception as exc:
        print(f"[media] Cloudflare FLUX warning: {exc}")
    return None


def capture_source_receipt(browser: Browser, url: str) -> str | None:
    if not url or not url.startswith("http"):
        return None
    page = None
    try:
        page = browser.new_page(
            viewport={"width": 1100, "height": 820},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        )
        page.goto(url, wait_until="domcontentloaded", timeout=12000)
        page.wait_for_timeout(800)
        # Hide common sticky cookie/modal overlays so the article headline & content show cleanly
        page.evaluate(
            """() => {
              document.querySelectorAll('[id*="cookie" i],[class*="cookie" i],[class*="consent" i],[class*="modal" i]')
                .forEach(el => { if (getComputedStyle(el).position === 'fixed') el.style.display = 'none'; });
            }"""
        )
        jpg = page.screenshot(type="jpeg", quality=78)
        print(f"[media] Captured live source receipt ({url[:60]}...)")
        return "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii")
    except Exception as exc:
        print(f"[media] Receipt capture fallback for {url[:50]}: {exc}")
        return None
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass


# ---------------- Audio Envelope & Mood-Adaptive Procedural Soundtrack ----------------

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
    mood: str,
    out_wav: Path,
) -> None:
    sr = 22050
    total_samples = max(sr, int(round((total_sec + 0.5) * sr)))
    two_pi = 2.0 * math.pi
    rng = random.Random(2027)

    bpm = {"fast_tech": 128.0, "lo_fi_code": 96.0}.get(mood, 122.0)
    beat_dur = 60.0 / bpm
    loop_sec = beat_dur * 8.0
    loop_n = int(round(loop_sec * sr))
    loop_buf = [0.0] * loop_n

    bass_notes = [73.42, 73.42, 87.31, 98.00, 110.00, 98.00, 87.31, 65.41]
    arp_notes = [293.66, 349.23, 440.00, 523.25, 440.00, 349.23, 329.63, 293.66]

    prev_hat = 0.0
    for i in range(loop_n):
        t = i / sr
        beat_idx = int(t / beat_dur) % 8
        bt = t % beat_dur
        sub_t = t % (beat_dur * 0.5)
        sixteenth_t = t % (beat_dur * 0.25)

        f0 = bass_notes[beat_idx]
        bass_env = (1.0 - math.exp(-bt * 42.0)) * math.exp(-bt * 4.0)
        bass = (0.72 * math.sin(two_pi * f0 * t) + 0.28 * math.sin(two_pi * f0 * 2.0 * t)) * bass_env * 0.14

        kick = 0.0
        if bt < 0.12:
            k_env = math.exp(-bt * 30.0)
            k_freq = 110.0 * math.exp(-bt * 16.0) + 46.0
            kick = math.sin(two_pi * k_freq * bt) * k_env * 0.16

        arp_f = arp_notes[(int(t / (beat_dur * 0.5))) % 8]
        pluck = 0.0
        if sub_t < 0.11:
            pluck = math.sin(two_pi * arp_f * sub_t) * math.exp(-sub_t * 28.0) * 0.028

        hat = 0.0
        if sixteenth_t < 0.02:
            n = rng.uniform(-1.0, 1.0)
            hp = n - prev_hat
            prev_hat = n
            hat = hp * math.exp(-sixteenth_t * 175.0) * 0.022

        loop_buf[i] = bass + kick + pluck + hat

    buf = array("f", [0.0] * total_samples)
    for i in range(total_samples):
        buf[i] = loop_buf[i % loop_n]

    # Punchy pre-cut riser + crisp whoosh/pop on every micro-beat cut
    riser_len = int(0.28 * sr)
    for ct in cut_times:
        start_idx = max(0, int(round((ct - 0.18) * sr)))
        prev_lp = 0.0
        for j in range(riser_len):
            idx = start_idx + j
            if idx >= total_samples:
                break
            u = j / riser_len
            raw_n = rng.uniform(-1.0, 1.0)
            prev_lp = 0.62 * prev_lp + 0.38 * raw_n
            env = (u / 0.68) ** 2.1 if u < 0.68 else math.exp(-(u - 0.68) * 15.0)
            whoosh = prev_lp * env * 0.22

            hit = 0.0
            if 0.64 <= u <= 0.88:
                ht = (u - 0.64) * 0.28
                hit = math.sin(two_pi * (860.0 * math.exp(-ht * 20.0) + 190.0) * ht) * math.exp(-ht * 36.0) * 0.18

            buf[idx] += whoosh + hit

    fade_n = int(0.22 * sr)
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


# ---------------- Beat Normalization (v4 Native + Legacy Script Compatibility) ----------------

def normalize_scene_module(scene: dict[str, Any], idx: int, total: int, dm_keyword: str) -> tuple[str, dict[str, Any]]:
    mod = (scene.get("visual_module") or "").strip().lower()
    payload = dict(scene.get("visual_payload") or {}) if isinstance(scene.get("visual_payload"), dict) else {}

    if mod:
        if mod == "dm_cta":
            payload.setdefault("keyword", dm_keyword)
            payload.setdefault("dm_preview", "Sent you the full setup + checklist!")
        return mod, payload

    # Legacy v1-v3 script adapter
    vtype = (scene.get("visual_type") or "").lower()
    headline = scene.get("headline") or ""
    metric = scene.get("highlight_metric") or ""
    bullets = [str(x).strip() for x in (scene.get("bullets") or []) if str(x).strip()]

    if idx == total - 1 or vtype == "cta_card":
        return "dm_cta", {"keyword": dm_keyword, "dm_preview": "Sent you the full guide + checklist!"}
    if idx == 0 or vtype == "title_card":
        return "kinetic_slam", {"words": headline.split()[:5] or ["CHECK", "THIS", "OUT"], "subtag": metric}
    if vtype == "terminal_demo":
        return "terminal_live", {
            "command": bullets[0] if bullets else "curl -I https://api.local",
            "output_line": bullets[1] if len(bullets) > 1 else (metric or "200 OK — trace active"),
        }
    if vtype == "code_snippet":
        return "code_xray", {
            "filename": "inspect.config.json",
            "lines": bullets[:3] or [metric or "telemetry: enabled"],
            "flag_label": metric[:16] or "DETECTED",
        }
    if vtype == "workflow_steps":
        return "network_flow", {"nodes": (bullets[:2] + [metric])[:3] or ["Client", "Intercept", "Remote"]}
    if re.search(r"\d", metric):
        return "stat_punch", {"number": metric, "label": headline[:24], "context": bullets[0] if bullets else ""}
    return "broll_focus", {"pexels_query": "dark developer coding screen", "big_label": headline, "sub_label": bullets[0] if bullets else metric}


# ---------------- v4 Playwright Motion-Graphics Template ----------------

HTML_TEMPLATE = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 1080px; height: 1920px; overflow: hidden;
    background: #050811;
    color: #f8fafc;
    font-family: 'DejaVu Sans', 'Liberation Sans', system-ui, sans-serif;
    position: relative;
  }
  body.transparent { background: transparent !important; }
  #bgCanvas { position: absolute; inset: 0; width: 1080px; height: 1920px; z-index: 0; }
  #artLayer {
    position: absolute; inset: 0; z-index: 1; overflow: hidden; display: none;
  }
#artImg {
    width: 112%; height: 112%; object-fit: cover;
    position: absolute; top: -6%; left: -6%;
    filter: contrast(1.08) saturate(1.14) brightness(0.86);
  }
  .art-vignette {
    position: absolute; inset: 0;
    background: linear-gradient(180deg, rgba(5,8,17,0.68) 0%, rgba(5,8,17,0.12) 40%, rgba(5,8,17,0.82) 84%, rgba(5,8,17,0.94) 100%);
  }
  #brollScrim {
    position: absolute; inset: 0; z-index: 1; display: none;
    background: linear-gradient(180deg, rgba(5,8,17,0.52) 0%, rgba(5,8,17,0.08) 42%, rgba(5,8,17,0.74) 84%, rgba(5,8,17,0.92) 100%);
  }
  #flashOverlay {
    position: absolute; inset: 0; z-index: 30; pointer-events: none;
    background: radial-gradient(circle at 50% 42%, rgba(__ACCENT_RGB__, 0.55), transparent 72%);
    opacity: 0;
  }

  /* Minimal sleek creator HUD (no cluttered dashboard chrome) */
  .top-prog {
    position: absolute; top: 0; left: 0; right: 0; height: 9px;
    background: rgba(255,255,255,0.12); z-index: 25;
  }
  #progressFill {
    height: 100%; width: 0%;
    background: linear-gradient(90deg, __ACCENT__, #ffffff);
  }
  .hud {
    position: absolute; top: 52px; left: 56px; right: 56px; z-index: 20;
    display: flex; justify-content: space-between; align-items: center;
  }
  .wm {
    display: flex; align-items: center; gap: 10px;
    font-size: 22px; font-weight: 900; letter-spacing: 0.14em;
    color: rgba(248,250,252,0.86);
    background: rgba(5,8,17,0.52); border: 1px solid rgba(255,255,255,0.14);
    padding: 9px 18px; border-radius: 999px;
  }
  .wm-dot { width: 11px; height: 11px; border-radius: 50%; background: __ACCENT__; box-shadow: 0 0 14px __ACCENT__; }
  .wm span { color: __ACCENT__; }
  .pillar-pill {
    font-family: 'DejaVu Sans Mono', monospace;
    font-size: 19px; font-weight: 800; letter-spacing: 0.1em;
    color: #ffffff; background: rgba(__ACCENT_RGB__, 0.24);
    border: 1.5px solid __ACCENT__; padding: 9px 18px; border-radius: 999px;
  }

  /* First Frame Hook - visible only at 0.0s */
  #firstFrameHook {
    position: absolute; top: 200px; left: 56px; right: 56px; z-index: 40;
    font-size: 72px; font-weight: 900; line-height: 1.08; letter-spacing: -0.02em;
    color: #ffffff; text-transform: uppercase; text-align: center;
    text-shadow: 0 8px 32px rgba(0,0,0,0.85);
    opacity: 0; /* Initially hidden, shown only at frame 0 of scene 1 */
    display: flex; flex-direction: row; flex-wrap: wrap; justify-content: center; align-items: center; gap: 10px;
  }
  .hook-word {
    background: linear-gradient(135deg, __ACCENT__, #ffffff);
    -webkit-background-clip: text; background-clip: text;
    color: transparent; padding: 0 10px;
  }

  /* Main center-upper safe zone (leaves bottom 490px clean for YT/IG UI + crisp captions) */
  #camera {
    position: absolute; top: 136px; left: 56px; right: 56px; bottom: 480px; z-index: 10;
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    transform-origin: 50% 48%;
  }

  /* Module 1: Kinetic Slam */
  .slam-wrap {
    width: 100%; display: flex; flex-direction: column; align-items: center; text-align: center; gap: 22px;
  }
  .slam-sub {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 28px; font-weight: 900;
    letter-spacing: 0.12em; color: #050811; background: __ACCENT__;
    padding: 12px 26px; border-radius: 12px; opacity: 0;
  }
  .slam-stack { display: flex; flex-direction: column; align-items: center; gap: 10px; width: 100%; }
  .slam-word {
    font-size: 118px; font-weight: 900; line-height: 0.98; letter-spacing: -0.03em;
    color: #ffffff; text-transform: uppercase;
    text-shadow: 0 14px 40px rgba(0,0,0,0.85);
    opacity: 0;
  }
  .slam-word.accent { color: __ACCENT__; text-shadow: 0 0 46px rgba(__ACCENT_RGB__, 0.7); }

  /* Module 2: Live Source Receipt */
  .receipt-wrap {
    width: 100%; display: flex; flex-direction: column; gap: 28px; align-items: center;
  }
  .browser-card {
    width: 100%; background: #0d1322; border: 2.5px solid rgba(__ACCENT_RGB__, 0.7);
    border-radius: 26px; overflow: hidden;
    box-shadow: 0 32px 80px rgba(0,0,0,0.8);
    transform-origin: center center;
  }
  .b-chrome {
    display: flex; align-items: center; gap: 10px;
    background: #161f33; padding: 16px 22px;
    border-bottom: 1px solid rgba(255,255,255,0.1);
  }
  .dot { width: 14px; height: 14px; border-radius: 50%; }
  .dot.r { background: #ef4444; } .dot.y { background: #f59e0b; } .dot.g { background: #22c55e; }
  .b-url {
    margin-left: 10px; flex: 1; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 21px; color: #cbd5e1; background: rgba(5,8,17,0.65);
    padding: 8px 16px; border-radius: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .b-shot {
    position: relative; width: 100%; height: 610px; overflow: hidden; background: #090e1a;
  }
  .b-shot img { width: 100%; height: 100%; object-fit: cover; object-position: top center; filter: brightness(0.92) contrast(1.06); }
  .b-fallback {
    width: 100%; height: 100%; padding: 48px;
    display: flex; flex-direction: column; justify-content: center; gap: 22px;
    background: radial-gradient(circle at 20% 20%, rgba(__ACCENT_RGB__, 0.2), #090e1a 70%);
  }
  .b-fb-src { font-family: 'DejaVu Sans Mono', monospace; font-size: 26px; font-weight: 800; color: __ACCENT__; }
  .b-fb-title { font-size: 52px; font-weight: 900; line-height: 1.15; color: #ffffff; }
  .hl-overlay {
    position: absolute; left: 26px; right: 26px; bottom: 26px;
    background: rgba(5, 8, 17, 0.92); border: 2px solid __ACCENT__;
    border-radius: 20px; padding: 24px 28px;
    box-shadow: 0 16px 40px rgba(0,0,0,0.75);
  }
  .hl-tag {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 20px; font-weight: 900;
    color: __ACCENT__; letter-spacing: 0.12em; margin-bottom: 10px;
  }
  .hl-quote {
    position: relative; display: inline; font-size: 36px; font-weight: 800; line-height: 1.3; color: #ffffff;
    background-image: linear-gradient(120deg, rgba(__ACCENT_RGB__, 0.48), rgba(__ACCENT_RGB__, 0.48));
    background-repeat: no-repeat; background-position: 0 85%; background-size: 0% 42%;
    padding: 2px 6px;
  }

  /* Module 3 & 4: B-Roll Focus & AI Art Overlay */
  .media-card {
    width: 100%; display: flex; flex-direction: column; align-items: center; text-align: center; gap: 26px;
  }
  .media-tag {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 25px; font-weight: 900;
    letter-spacing: 0.12em; color: #050811; background: __ACCENT__;
    padding: 10px 24px; border-radius: 12px; opacity: 0;
  }
  .media-big {
    font-size: 84px; font-weight: 900; line-height: 1.04; letter-spacing: -0.025em;
    color: #ffffff; text-shadow: 0 12px 36px rgba(0,0,0,0.92);
    opacity: 0;
  }
  .media-sub {
    background: rgba(8, 13, 25, 0.80); border: 2px solid rgba(__ACCENT_RGB__, 0.65);
    border-radius: 20px; padding: 22px 32px;
    font-size: 36px; font-weight: 700; color: #f1f5f9;
    box-shadow: 0 18px 46px rgba(0,0,0,0.65);
    opacity: 0;
  }

  /* Module 5: Stat Punch (Verified Real Number Only) */
  .stat-wrap {
    width: 100%; background: rgba(10, 16, 30, 0.88);
    border: 2.5px solid rgba(__ACCENT_RGB__, 0.6); border-radius: 32px;
    padding: 54px 44px; display: flex; flex-direction: column; align-items: center; text-align: center; gap: 24px;
    box-shadow: 0 28px 80px rgba(0,0,0,0.75);
  }
  .stat-ring-wrap { position: relative; width: 420px; height: 420px; display: flex; align-items: center; justify-content: center; }
  .stat-big {
    position: absolute; font-family: 'DejaVu Sans Mono', monospace;
    font-size: 112px; font-weight: 900; color: #ffffff;
    text-shadow: 0 0 36px rgba(__ACCENT_RGB__, 0.75);
  }
  .stat-lbl { font-size: 52px; font-weight: 900; color: __ACCENT__; line-height: 1.1; }
  .stat-ctx { font-size: 33px; font-weight: 600; color: #cbd5e1; max-width: 820px; }

  /* Module 6 & 7: Terminal Live & Code X-Ray */
  .ide-win {
    width: 100%; background: #0a0f1a; border: 2.5px solid rgba(__ACCENT_RGB__, 0.7);
    border-radius: 26px; overflow: hidden;
    box-shadow: 0 30px 80px rgba(0,0,0,0.8);
  }
  .ide-bar {
    display: flex; align-items: center; gap: 11px;
    background: #141d2e; padding: 20px 26px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }
  .ide-title { margin-left: 10px; font-family: 'DejaVu Sans Mono', monospace; font-size: 23px; color: #94a3b8; flex: 1; }
  .ide-badge {
    font-family: 'DejaVu Sans Mono', monospace; font-size: 19px; font-weight: 900;
    color: #050811; background: __ACCENT__; padding: 6px 14px; border-radius: 8px;
  }
  .ide-body {
    padding: 42px 32px; position: relative; min-height: 460px;
    font-family: 'DejaVu Sans Mono', monospace;
    display: flex; flex-direction: column; justify-content: center; gap: 28px;
  }
  .scan-beam {
    position: absolute; left: 0; right: 0; height: 76px;
    background: linear-gradient(90deg, rgba(__ACCENT_RGB__, 0.28), rgba(__ACCENT_RGB__, 0.04));
    border-left: 6px solid __ACCENT__; top: 60px; pointer-events: none;
  }
  .code-row {
    position: relative; z-index: 2; display: flex; align-items: center; gap: 18px;
    font-size: 32px; line-height: 1.35; color: #f1f5f9; opacity: 0;
  }
  .ln { color: #475569; width: 42px; text-align: right; flex-shrink: 0; }
  .term-cmd { font-size: 34px; line-height: 1.38; color: #ffffff; word-break: break-word; }
  .term-p { color: __ACCENT__; font-weight: 900; }
  .term-out {
    font-size: 29px; padding: 20px 24px; border-radius: 14px;
    background: rgba(__ACCENT_RGB__, 0.16); border-left: 6px solid __ACCENT__;
    color: #f8fafc; opacity: 0; word-break: break-word;
  }
  .cursor {
    display: inline-block; width: 15px; height: 34px; background: __ACCENT__;
    vertical-align: middle; margin-left: 4px; opacity: 0;
  }

  /* Module 8: Network Flow */
  .net-wrap { width: 100%; height: 760px; }

  /* Module 9: Simulated Comment -> Instant DM CTA */
  .cta-wrap { width: 100%; display: flex; flex-direction: column; align-items: center; gap: 32px; }
  .cta-head { font-size: 64px; font-weight: 900; text-align: center; color: #ffffff; line-height: 1.08; }
  .dm-notif {
    width: 100%; background: rgba(14, 22, 39, 0.96);
    border: 2.5px solid __ACCENT__; border-radius: 26px;
    padding: 28px 30px; display: flex; align-items: center; gap: 22px;
    box-shadow: 0 24px 64px rgba(__ACCENT_RGB__, 0.35); opacity: 0;
  }
  .dm-ico {
    width: 72px; height: 72px; border-radius: 20px; background: __ACCENT__;
    color: #050811; font-size: 38px; font-weight: 900;
    display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  }
  .dm-app { font-family: 'DejaVu Sans Mono', monospace; font-size: 21px; font-weight: 900; color: __ACCENT__; letter-spacing: 0.08em; }
  .dm-msg { font-size: 32px; font-weight: 700; color: #ffffff; margin-top: 6px; }
  .cm-box {
    width: 100%; background: #0d1322; border: 2px solid rgba(255,255,255,0.18);
    border-radius: 28px; padding: 34px; display: flex; flex-direction: column; gap: 20px;
  }
  .cm-lbl { font-family: 'DejaVu Sans Mono', monospace; font-size: 22px; color: #94a3b8; font-weight: 700; }
  .cm-bar {
    display: flex; align-items: center; gap: 18px;
    background: #050811; border: 2.5px solid __ACCENT__; border-radius: 999px;
    padding: 18px 20px 18px 34px;
  }
  #cmTyped { flex: 1; font-family: 'DejaVu Sans Mono', monospace; font-size: 52px; font-weight: 900; letter-spacing: 0.1em; color: #ffffff; }
  #cmSend { background: __ACCENT__; color: #050811; font-size: 26px; font-weight: 900; padding: 16px 34px; border-radius: 999px; }
</style>
</head>
<body>
  <canvas id="bgCanvas" width="1080" height="1920"></canvas>
  <div id="artLayer"><img id="artImg" /><div class="art-vignette"></div></div>
  <div id="brollScrim"></div>
  <div id="flashOverlay"></div>

  <div class="top-prog"><div id="progressFill"></div></div>
  <div class="hud">
    <div class="wm"><span class="wm-dot"></span>ZERO<span>REPEATS</span></div>
    <div class="pillar-pill" id="pillarPill"></div>
  </div>

  <div id="camera"></div>
  <div id="firstFrameHook"></div>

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

  const accent = CFG.accent;
  const [ar, ag, ab] = CFG.rgb;
  const mod = CFG.module;
  const p = CFG.payload || {};

  document.getElementById("pillarPill").textContent = (CFG.pillar || "TECH").toUpperCase();

  // Configure background layer mode
  const canvas = document.getElementById("bgCanvas");
  const ctx = canvas.getContext("2d");
  const artLayer = document.getElementById("artLayer");
  const artImg = document.getElementById("artImg");
  const brollScrim = document.getElementById("brollScrim");

  if (CFG.transparent_bg) {
    document.body.classList.add("transparent");
    canvas.style.display = "none";
    brollScrim.style.display = "block";
  } else if (CFG.art_img) {
    canvas.style.display = "none";
    artImg.src = CFG.art_img;
    artLayer.style.display = "block";
  }

  // Mount module-specific DOM
  const cam = document.getElementById("camera");

  if (mod === "kinetic_slam") {
    const words = (Array.isArray(p.words) && p.words.length ? p.words : (CFG.headline || "CHECK THIS OUT").split(/\s+/)).slice(0, 5);
    const subtag = p.subtag || CFG.metric || "";
    cam.innerHTML = `
      <div class="slam-wrap">
        ${subtag ? `<div class="slam-sub" id="slamSub">${esc(subtag)}</div>` : ""}
        <div class="slam-stack">
          ${words.map((w, i) => `<div class="slam-word ${i === words.length - 1 ? "accent" : ""}" data-si="${i}">${esc(w)}</div>`).join("")}
        </div>
      </div>`;
  } else if (mod === "source_receipt") {
    const urlStr = p.source_url || "https://news.ycombinator.com";
    const srcName = p.source_name || "VERIFIED SOURCE";
    const quote = p.highlight_quote || CFG.headline || "Live technical receipt";
    const shotHtml = CFG.receipt_img
      ? `<img src="${CFG.receipt_img}" />`
      : `<div class="b-fallback"><div class="b-fb-src">LIVE RECEIPT • ${esc(srcName.toUpperCase())}</div><div class="b-fb-title">${esc(CFG.headline)}</div></div>`;
    cam.innerHTML = `
      <div class="receipt-wrap">
        <div class="browser-card" id="bCard">
          <div class="b-chrome">
            <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
            <div class="b-url">${esc(urlStr)}</div>
          </div>
          <div class="b-shot">
            ${shotHtml}
            <div class="hl-overlay">
              <div class="hl-tag">RECEIPT • ${esc(srcName.toUpperCase())}</div>
              <div><span class="hl-quote" id="hlQuote">${esc(quote)}</span></div>
            </div>
          </div>
        </div>
      </div>`;
  } else if (mod === "broll_focus" || mod === "ai_art") {
    const tag = p.overlay_tag || CFG.metric || "";
    const big = p.big_label || CFG.headline || "";
    const sub = p.sub_label || (CFG.bullets && CFG.bullets[0]) || "";
    cam.innerHTML = `
      <div class="media-card">
        ${tag ? `<div class="media-tag" id="mTag">${esc(tag)}</div>` : ""}
        <div class="media-big" id="mBig">${esc(big)}</div>
        ${sub ? `<div class="media-sub" id="mSub">${esc(sub)}</div>` : ""}
      </div>`;
  } else if (mod === "stat_punch") {
    const numStr = String(p.number || CFG.metric || "").trim();
    const lbl = p.label || CFG.headline || "";
    const ctxTxt = p.context || (CFG.bullets && CFG.bullets[0]) || "";
    cam.innerHTML = `
      <div class="stat-wrap">
        <div class="stat-ring-wrap">
          <svg viewBox="0 0 360 360" width="420" height="420">
            <circle cx="180" cy="180" r="154" fill="none" stroke="rgba(255,255,255,0.1)" stroke-width="20"/>
            <circle id="statArc" cx="180" cy="180" r="154" fill="none" stroke="${accent}" stroke-width="20"
                    stroke-linecap="round" stroke-dasharray="968" stroke-dashoffset="968" transform="rotate(-90 180 180)"/>
          </svg>
          <div class="stat-big" id="statVal">${esc(numStr || "!")}</div>
        </div>
        <div class="stat-lbl">${esc(lbl)}</div>
        ${ctxTxt ? `<div class="stat-ctx">${esc(ctxTxt)}</div>` : ""}
      </div>`;
  } else if (mod === "terminal_live") {
    const cmd = p.command || (CFG.bullets && CFG.bullets[0]) || "mitmproxy --mode regular";
    const out = p.output_line || (CFG.bullets && CFG.bullets[1]) || "[LIVE] outbound traffic captured";
    cam.innerHTML = `
      <div class="ide-win">
        <div class="ide-bar">
          <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
          <div class="ide-title">zsh — zerorepeats</div>
          <div class="ide-badge">TERMINAL</div>
        </div>
        <div class="ide-body">
          <div class="term-cmd"><span class="term-p">$ </span><span id="tCmd"></span><span class="cursor" id="tCur"></span></div>
          <div class="term-out" id="tOut">${esc(out)}</div>
        </div>
      </div>`;
  } else if (mod === "code_xray") {
    const fname = p.filename || "inspect.json";
    const flag = p.flag_label || "FLAGGED";
    const lines = (Array.isArray(p.lines) && p.lines.length ? p.lines : (CFG.bullets || [CFG.headline])).slice(0, 4);
    cam.innerHTML = `
      <div class="ide-win">
        <div class="ide-bar">
          <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
          <div class="ide-title">${esc(fname)}</div>
          <div class="ide-badge">${esc(flag)}</div>
        </div>
        <div class="ide-body">
          <div class="scan-beam" id="scanBeam"></div>
          ${lines.map((ln, i) => `<div class="code-row" data-ci="${i}"><span class="ln">0${i + 1}</span><span>${esc(ln)}</span></div>`).join("")}
        </div>
      </div>`;
  } else if (mod === "network_flow") {
    const nodes = (Array.isArray(p.nodes) && p.nodes.length >= 2 ? p.nodes : [CFG.headline, CFG.metric || "Hidden Layer", (CFG.bullets && CFG.bullets[0]) || "Remote Endpoint"]).slice(0, 3);
    while (nodes.length < 3) nodes.push("Result");
    cam.innerHTML = `
      <div class="net-wrap">
        <svg viewBox="0 0 968 740" width="100%" height="100%">
          <path d="M 484 165 L 484 305" stroke="rgba(${ar},${ag},${ab},0.35)" stroke-width="8" stroke-dasharray="14 10"/>
          <path d="M 484 445 L 484 585" stroke="rgba(${ar},${ag},${ab},0.35)" stroke-width="8" stroke-dasharray="14 10"/>
          <path id="wire1" d="M 484 165 L 484 305" stroke="${accent}" stroke-width="8" stroke-dasharray="140" stroke-dashoffset="140"/>
          <path id="wire2" d="M 484 445 L 484 585" stroke="${accent}" stroke-width="8" stroke-dasharray="140" stroke-dashoffset="140"/>
          <circle id="pkt1" cx="484" cy="165" r="14" fill="#ffffff" stroke="${accent}" stroke-width="5"/>
          <circle id="pkt2" cx="484" cy="445" r="14" fill="#ffffff" stroke="${accent}" stroke-width="5"/>
          ${nodes.map((txt, k) => {
            const y = 30 + k * 275;
            const hi = k === 1;
            return `<g id="nd${k}" opacity="0">
              <rect x="64" y="${y}" width="840" height="135" rx="24" fill="${hi ? "#141f36" : "#0c1324"}" stroke="${hi ? "#ffffff" : accent}" stroke-width="3"/>
              <rect x="92" y="${y + 32}" width="72" height="72" rx="16" fill="${hi ? accent : `rgba(${ar},${ag},${ab},0.22)`}"/>
              <text x="128" y="${y + 80}" text-anchor="middle" fill="${hi ? "#050811" : accent}" font-size="30" font-weight="900" font-family="DejaVu Sans Mono">0${k + 1}</text>
              <text x="192" y="${y + 80}" fill="#ffffff" font-size="36" font-weight="800">${esc(String(txt).slice(0, 32))}</text>
            </g>`;
          }).join("")}
        </svg>
      </div>`;
  } else {
    const kw = String(p.keyword || CFG.dm_keyword || "STACK").toUpperCase();
    const dmPrev = p.dm_preview || "Just sent you the full checklist + script!";
    cam.innerHTML = `
      <div class="cta-wrap">
        <div class="cta-head">${esc(CFG.headline || "Want the exact setup?")}</div>
        <div class="dm-notif" id="dmNotif">
          <div class="dm-ico">✓</div>
          <div>
            <div class="dm-app">ZEROREPEATS • AUTO-DM</div>
            <div class="dm-msg">${esc(dmPrev)}</div>
          </div>
        </div>
        <div class="cm-box">
          <div class="cm-lbl">COMMENT BELOW TO GET IT INSTANTLY</div>
          <div class="cm-bar">
            <div id="cmTyped"></div>
            <div id="cmSend">POST</div>
          </div>
        </div>
      </div>`;
  }

  // Animated 3D Canvas fallback world (used when neither Pixabay B-roll nor FLUX art is active)
  const particles = Array.from({ length: 28 }, (_, i) => ({
    x: (i * 211 + CFG.idx * 89) % 1080,
    y: (i * 337 + CFG.idx * 127) % 1920,
    vx: (i % 2 === 0 ? 1 : -1) * (14 + (i % 5) * 6),
    vy: -(20 + (i % 6) * 9),
    r: 2.2 + (i % 3) * 1.4,
  }));

  function drawCanvasBg(t, amp) {
    const bg = ctx.createLinearGradient(0, 0, 0, 1920);
    bg.addColorStop(0, "#050812");
    bg.addColorStop(0.5, "#0a1122");
    bg.addColorStop(1, "#04060d");
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, 1080, 1920);

    const orbX = 540 + Math.sin(t * 1.4 + CFG.idx) * 140;
    const orbY = 620 + Math.cos(t * 1.0) * 90;
    const g1 = ctx.createRadialGradient(orbX, orbY, 20, orbX, orbY, 480 + amp * 150);
    g1.addColorStop(0, `rgba(${ar},${ag},${ab},${(0.24 + amp * 0.14).toFixed(3)})`);
    g1.addColorStop(1, `rgba(${ar},${ag},${ab},0)`);
    ctx.fillStyle = g1;
    ctx.fillRect(0, 0, 1080, 1920);

    const horizon = 1340;
    ctx.strokeStyle = `rgba(${ar},${ag},${ab},0.16)`;
    ctx.lineWidth = 1.5;
    for (let i = -8; i <= 8; i++) {
      ctx.beginPath();
      ctx.moveTo(540 + i * 38, horizon);
      ctx.lineTo(540 + i * 240, 1920);
      ctx.stroke();
    }
    for (let j = 0; j < 9; j++) {
      const prog = ((j / 9) + (t * 0.42) % 1) % 1;
      const y = horizon + Math.pow(prog, 1.9) * (1920 - horizon);
      ctx.strokeStyle = `rgba(${ar},${ag},${ab},${(0.05 + prog * 0.22).toFixed(3)})`;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(1080, y);
      ctx.stroke();
    }

    for (const pt of particles) {
      const px = ((pt.x + pt.vx * t) % 1080 + 1080) % 1080;
      const py = ((pt.y + pt.vy * t) % 1920 + 1920) % 1920;
      ctx.fillStyle = `rgba(${ar},${ag},${ab},0.52)`;
      ctx.beginPath();
      ctx.arc(px, py, pt.r, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  // Setup first frame hook
  const firstFrameHook = document.getElementById("firstFrameHook");
  if (CFG.first_frame_hook) {
    const words = CFG.first_frame_hook.split(/\s+/).slice(0, 7); // 3-7 words
    firstFrameHook.innerHTML = words.map(w => `<span class="hook-word">${esc(w)}</span>`).join("");
  }

  const flashEl = document.getElementById("flashOverlay");
  const fillEl = document.getElementById("progressFill");

  window.renderFrame = function(t, dur, amp, globalProg) {
    // First frame hook: visible only at scene 0 (idx == 0) and at t == 0.0, fades out quickly
    if (firstFrameHook && CFG.first_frame_hook && CFG.is_first_scene) {
      if (t === 0) {
        firstFrameHook.style.opacity = "1";
        firstFrameHook.style.display = "flex";
      } else if (t < 0.12) {
        firstFrameHook.style.opacity = (1 - t / 0.12).toFixed(3);
      } else {
        firstFrameHook.style.display = "none";
      }
    }
    
    if (!CFG.transparent_bg && !CFG.art_img) {
      drawCanvasBg(t, amp);
    } else if (CFG.art_img) {
      const z = 1.0 + (t / Math.max(1, dur)) * 0.11;
      const panX = Math.sin(t * 0.7 + CFG.idx) * 18;
      artImg.style.transform = `translate3d(${panX.toFixed(1)}px, 0, 0) scale(${z.toFixed(4)})`;
    }

    fillEl.style.width = `${clamp(globalProg * 100, 0, 100).toFixed(2)}%`;

    // Crisp punch flash + micro-shake on beat cut
    const flash = Math.max(0, 1 - t / 0.13);
    flashEl.style.opacity = (flash * 0.55).toFixed(3);

    const enter = easeOutCubic(t / 0.18);
    const shake = t < 0.14 ? Math.sin(t * 105) * (1 - t / 0.14) * 8 : 0;
    const sc = (0.93 + 0.07 * enter) * (1 + (t / Math.max(1, dur)) * 0.035);
    cam.style.transform = `translate3d(${((1 - enter) * 52 + shake).toFixed(1)}px, 0, 0) scale(${sc.toFixed(4)})`;
    cam.style.opacity = enter.toFixed(3);

    if (mod === "kinetic_slam") {
      const sub = document.getElementById("slamSub");
      if (sub) {
        const sp = clamp((t - 0.02) / 0.18, 0, 1);
        sub.style.opacity = sp.toFixed(3);
        sub.style.transform = `scale(${easeOutBack(sp).toFixed(3)})`;
      }
      const ws = Array.from(cam.querySelectorAll(".slam-word"));
      const gap = Math.min(0.26, (dur * 0.55) / Math.max(1, ws.length));
      ws.forEach((el, i) => {
        const wp = clamp((t - (0.04 + i * gap)) / 0.18, 0, 1);
        const s = 1.45 - 0.45 * easeOutBack(wp);
        el.style.opacity = wp.toFixed(3);
        el.style.transform = `scale(${s.toFixed(3)})`;
      });
    } else if (mod === "source_receipt") {
      const card = document.getElementById("bCard");
      const tilt = (1 - enter) * -3.5 + Math.sin(t * 1.1) * 0.8;
      card.style.transform = `rotate(${tilt.toFixed(2)}deg)`;
      const hl = document.getElementById("hlQuote");
      const hp = easeOutCubic((t - 0.25) / Math.min(1.1, dur * 0.45));
      hl.style.backgroundSize = `${(hp * 100).toFixed(1)}% 42%`;
    } else if (mod === "broll_focus" || mod === "ai_art") {
      const tag = document.getElementById("mTag");
      const big = document.getElementById("mBig");
      const sub = document.getElementById("mSub");
      if (tag) {
        const tp = clamp((t - 0.04) / 0.2, 0, 1);
        tag.style.opacity = tp.toFixed(3);
        tag.style.transform = `scale(${easeOutBack(tp).toFixed(3)})`;
      }
      if (big) {
        const bp = clamp((t - 0.08) / 0.24, 0, 1);
        big.style.opacity = bp.toFixed(3);
        big.style.transform = `translateY(${((1 - easeOutBack(bp)) * 34).toFixed(1)}px)`;
      }
      if (sub) {
        const sp = clamp((t - 0.34) / 0.26, 0, 1);
        sub.style.opacity = sp.toFixed(3);
        sub.style.transform = `translateY(${((1 - easeOutBack(sp)) * 28).toFixed(1)}px)`;
      }
    } else if (mod === "stat_punch") {
      const prog = easeOutCubic((t - 0.06) / Math.min(1.1, dur * 0.55));
      document.getElementById("statArc").setAttribute("stroke-dashoffset", (968 * (1 - 0.84 * prog)).toFixed(1));
      if (CFG.has_num) {
        const cur = CFG.num_is_float ? (CFG.num_val * prog).toFixed(1) : Math.round(CFG.num_val * prog);
        document.getElementById("statVal").textContent = `${CFG.num_prefix}${cur}${CFG.num_suffix}`;
      }
    } else if (mod === "terminal_live") {
      const fullCmd = String(p.command || "");
      const chars = Math.floor(clamp((t - 0.08) / Math.min(1.1, dur * 0.45), 0, 1) * fullCmd.length);
      document.getElementById("tCmd").textContent = fullCmd.slice(0, chars);
      document.getElementById("tCur").style.opacity = (Math.floor(t * 5) % 2 === 0) ? "1" : "0";
      const outEl = document.getElementById("tOut");
      const op = clamp((t - Math.min(1.25, dur * 0.52)) / 0.22, 0, 1);
      outEl.style.opacity = op.toFixed(3);
      outEl.style.transform = `translateX(${((1 - easeOutCubic(op)) * 26).toFixed(1)}px)`;
    } else if (mod === "code_xray") {
      const rows = Array.from(cam.querySelectorAll(".code-row"));
      rows.forEach((row, k) => {
        const rp = clamp((t - (0.08 + k * 0.22)) / 0.22, 0, 1);
        row.style.opacity = rp.toFixed(3);
        row.style.transform = `translateX(${((1 - easeOutCubic(rp)) * 28).toFixed(1)}px)`;
      });
      const beam = document.getElementById("scanBeam");
      const active = Math.min(rows.length - 1, Math.floor((t / Math.max(0.8, dur)) * rows.length));
      beam.style.top = `${95 + active * 92}px`;
    } else if (mod === "network_flow") {
      [0, 1, 2].forEach((k) => {
        const np = clamp((t - (0.06 + k * 0.30)) / 0.22, 0, 1);
        document.getElementById(`nd${k}`).setAttribute("opacity", np.toFixed(3));
      });
      document.getElementById("wire1").setAttribute("stroke-dashoffset", (140 * (1 - easeOutCubic((t - 0.18) / 0.32))).toFixed(1));
      document.getElementById("wire2").setAttribute("stroke-dashoffset", (140 * (1 - easeOutCubic((t - 0.48) / 0.32))).toFixed(1));
      document.getElementById("pkt1").setAttribute("cy", (165 + ((t * 1.4) % 1) * 140).toFixed(1));
      document.getElementById("pkt2").setAttribute("cy", (445 + ((t * 1.4 + 0.5) % 1) * 140).toFixed(1));
    } else if (mod === "dm_cta") {
      const kw = String(p.keyword || CFG.dm_keyword || "STACK").toUpperCase();
      const typedN = Math.floor(clamp((t - 0.12) / 0.55, 0, 1) * kw.length);
      document.getElementById("cmTyped").textContent = kw.slice(0, typedN);
      const sendBtn = document.getElementById("cmSend");
      const sent = t >= 0.78;
      sendBtn.textContent = sent ? "SENT ✓" : "POST";
      sendBtn.style.transform = sent ? `scale(${(1 + 0.06 * Math.sin(t * 8)).toFixed(3)})` : "scale(1)";
      const notif = document.getElementById("dmNotif");
      const np = clamp((t - 0.85) / 0.28, 0, 1);
      notif.style.opacity = np.toFixed(3);
      notif.style.transform = `translateY(${((1 - easeOutBack(np)) * -44).toFixed(1)}px)`;
    }
  };
})();
</script>
</body>
</html>
"""


def build_v4_scene_html(cfg: dict[str, Any], is_first_scene: bool = False) -> str:
    r, g, b = cfg["rgb"]
    # Get first_frame_hook from script or generate from headline
    first_frame_hook = cfg.get("first_frame_hook") or ""
    if not first_frame_hook and cfg.get("headline"):
        words = cfg["headline"].split()[:5]  # 3-7 words from headline
        first_frame_hook = " ".join(words)
    
    # Add first_frame_hook to cfg along with is_first_scene flag
    cfg_with_hook = cfg.copy()
    cfg_with_hook["first_frame_hook"] = first_frame_hook
    cfg_with_hook["is_first_scene"] = is_first_scene
    
    safe_json = json.dumps(cfg_with_hook).replace("</", "<\\/")
    return (
        HTML_TEMPLATE
        .replace("__SCENE_CFG__", safe_json)
        .replace("__ACCENT__", cfg["accent"])
        .replace("__ACCENT_RGB__", f"{r},{g},{b}")
    )


def extract_stat_number(raw: str) -> tuple[bool, str, float, str, bool]:
    m = re.search(r"([^\d]*)(\d+(?:\.\d+)?)(.*)", raw or "")
    if not m:
        return (False, "", 0.0, "", False)
    return (True, m.group(1), float(m.group(2)), m.group(3), "." in m.group(2))


# ---------------- Scene-Locked, Zero-Clip Captions ----------------

def chunk_scene_words(words: list[dict[str, Any]], max_chars: int = 16, max_words: int = 3) -> list[list[dict[str, Any]]]:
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


def write_ass_subtitles(
    scene_word_lists: list[list[dict[str, Any]]],
    accent_hex: str,
    caption_style: str,
    ass_path: Path,
) -> None:
    accent_bgr = hex_to_ass_bgr(accent_hex)
    if caption_style == "highlight_box":
        style_line = "Style: Default,DejaVu Sans,54,&H00FFFFFF,&H0000FFFF,&H00000000,&HB0000000,1,0,0,0,100,100,0,0,3,10,0,2,85,85,290,1"
    elif caption_style == "minimal_bold":
        style_line = "Style: Default,DejaVu Sans,54,&H00FFFFFF,&H0000FFFF,&H00000000,&H60000000,1,0,0,0,100,100,0,0,1,4,2,2,85,85,290,1"
    else:
        style_line = "Style: Default,DejaVu Sans,60,&H00FFFFFF,&H0000FFFF,&H00000000,&HA0000000,1,0,0,0,100,100,0,0,1,7,3,2,85,85,295,1"

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for scene_words in scene_word_lists:
        for group in chunk_scene_words(scene_words, max_chars=16, max_words=3):
            for active_idx, w in enumerate(group):
                start_t = w["start"]
                end_t = group[active_idx + 1]["start"] if active_idx + 1 < len(group) else w["end"]
                if end_t <= start_t:
                    end_t = start_t + 0.09

                parts = []
                for j, token in enumerate(group):
                    safe = token["text"].replace("{", "").replace("}", "").replace("\\", "").upper()
                    if j == active_idx:
                        parts.append(f"{{\\c{accent_bgr}\\fscx112\\fscy112}}{safe}{{\\c&H00FFFFFF&\\fscx100\\fscy100}}")
                    else:
                        parts.append(safe)
                lines.append(
                    f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},Default,,0,0,0,,{' '.join(parts)}\n"
                )

    ass_path.write_text("".join(lines), encoding="utf-8")


# ---------------- Callbacks ----------------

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
        
        # Create sentinel file when failure notification succeeds (HTTP 2xx)
        if status == "failed" and 200 <= res.status_code < 300:
            sentinel_path = DIST_DIR / ".failure_notified"
            try:
                DIST_DIR.mkdir(parents=True, exist_ok=True)
                sentinel_path.write_text(f"Job {job_id} failure notified at {res.status_code}")
                print(f"[worker] Created sentinel file at {sentinel_path}")
            except Exception as exc:
                print(f"[worker] Warning: Could not create sentinel file: {exc}")
    except Exception as exc:
        print(f"[worker] Callback warning: {exc}")


def send_telegram_video(mp4_path: Path, script: dict[str, Any], run_url: str, voice_engine: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat_id):
        print("[telegram] Bot credentials missing — skipping preview upload.")
        return

    caption = (
        f"ZeroRepeats v4 Preview ({voice_engine} • {script.get('genome_version', 'v1.0.0')})\n\n"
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


# ---------------- Main Render Pipeline ----------------

def render_pipeline() -> int:
    job_id = initial_job_id()
    run_url = os.getenv("GITHUB_RUN_URL", "").strip() or None
    try:
        job_id, slug, script = load_job()
        scenes = script["scenes"]
        
        # Get render_profile with safe defaults for older jobs
        render_profile = script.get("render_profile") or {}
        visual_dir = script.get("visual_direction") or {}
        
        # Merge render_profile into visual_dir for backward compatibility
        vdir = {**visual_dir, **render_profile}
        
        accent = sanitize_hex(vdir.get("accent_hex"))
        rgb = list(hex_to_rgb(accent))
        pillar = script.get("topic_pillar", "ai-workflow")
        dm_keyword = (script.get("dm_keyword") or "STACK").upper()
        
        # Render profile settings with defaults
        tts_rate = str(vdir.get("tts_rate") or "+12%")
        pad_sec = float(vdir.get("pause_ms_between_scenes") or 100) / 1000.0  # Convert ms to seconds
        caption_style = str(vdir.get("caption_style") or "pop_center")
        music_mood = str(vdir.get("music_mood") or "cyber_dark")
        edge_voice = str(vdir.get("edge_voice") or EDGE_VOICE_MAP.get(vdir.get("voice_style", ""), "en-US-AndrewMultilingualNeural"))
        
        # Voice settings with render_profile overrides
        voice_rate = str(render_profile.get("rate") or tts_rate)
        voice_pitch = str(render_profile.get("pitch") or "default")
        edge_voice = str(render_profile.get("edge_voice") or edge_voice)
        
        # ElevenLabs settings if available
        elevenlabs_stability = float(render_profile.get("elevenlabs_stability") or 0.42)
        elevenlabs_style = float(render_profile.get("elevenlabs_style") or 0.25)
        elevenlabs_voice_id = str(render_profile.get("elevenlabs_voice_id") or "").strip()
        
        # Accent palette for visual elements
        accent_palette = render_profile.get("accent_palette") or [accent]
        if isinstance(accent_palette, str):
            accent_palette = [accent_palette]
        
        # Ambient gain for audio mastering
        ambient_gain_db = float(render_profile.get("ambient_gain_db") or 0.0)
        music_bed = str(render_profile.get("music_bed") or "").strip().lower()
        sfx_density = str(render_profile.get("sfx_density") or "medium").strip().lower()
        raw_mg = render_profile.get("music_gain_db")
        music_gain_db = max(-18.0, min(-5.0, float(raw_mg if raw_mg is not None else -12.0)))

        el_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
        el_voice_id = (elevenlabs_voice_id or resolve_elevenlabs_voice_id(el_key)) if el_key else None
        use_elevenlabs = bool(el_key and el_voice_id)
        voice_engine = "ElevenLabs" if use_elevenlabs else "Edge-TTS"

        print(
            f"[render] Job={job_id} | Slug={slug} | Beats={len(scenes)} | Accent={accent} "
            f"| Voice={voice_engine} ({edge_voice}) | Rate={voice_rate} | CaptionStyle={caption_style}"
        )
        
        if render_profile:
            print(f"[render] Render Profile: {json.dumps(render_profile, indent=2)}")

        if WORK_DIR.exists():
            shutil.rmtree(WORK_DIR)
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        DIST_DIR.mkdir(parents=True, exist_ok=True)

        # 1. Synthesize neural voiceover for every beat + extract amplitude envelopes
        scene_meta: list[dict[str, Any]] = []
        total_video_dur = 0.0

        for idx, scene in enumerate(scenes):
            display_nar = (scene.get("narration") or scene.get("headline") or "").strip()
            tts_nar = (scene.get("tts_narration") or normalize_for_tts(display_nar)).strip()
            audio_path = WORK_DIR / f"audio_{idx:02d}.mp3"

            tts_words: list[dict[str, Any]] = []
            if use_elevenlabs and el_voice_id:
                try:
                    tts_words = synthesize_elevenlabs(
                        tts_nar, audio_path, el_key, el_voice_id,
                        stability=elevenlabs_stability,
                        style=elevenlabs_style
                    )
                except Exception as exc:
                    print(f"[tts] ElevenLabs failed on beat {idx + 1} ({exc}) — falling back to Edge-TTS")
                    use_elevenlabs = False
                    voice_engine = "Edge-TTS"
                    tts_words = asyncio.run(synthesize_edge(tts_nar, audio_path, edge_voice, voice_rate))
            else:
                tts_words = asyncio.run(synthesize_edge(tts_nar, audio_path, edge_voice, voice_rate))

            raw_dur = probe_duration(audio_path)
            words = map_timings_to_display_words(display_nar, tts_words, raw_dur)
            clip_frames = max(int(FPS * 0.9), int(round((raw_dur + pad_sec) * FPS)))
            clip_dur = clip_frames / float(FPS)
            envelope = extract_audio_envelope(audio_path, clip_frames)
            mod, payload = normalize_scene_module(scene, idx, len(scenes), dm_keyword)

            scene_meta.append({
                "scene": scene,
                "module": mod,
                "payload": payload,
                "audio_path": audio_path,
                "words": words,
                "clip_frames": clip_frames,
                "clip_dur": clip_dur,
                "envelope": envelope,
            })
            total_video_dur += clip_dur

        print(f"[render] Synthesized {len(scene_meta)} beats ({total_video_dur:.1f}s total) via {voice_engine}.")

        # 2. Fetch real media + render each beat in an isolated Chromium page
        clip_paths: list[Path] = []
        scene_word_lists: list[list[dict[str, Any]]] = []
        cut_times: list[float] = []
        cursor_sec = 0.0
        flux_used = 0

        with sync_playwright() as p:
            browser = p.chromium.launch()

            for idx, meta in enumerate(scene_meta):
                scene = meta["scene"]
                mod = meta["module"]
                payload = meta["payload"]
                clip_frames = meta["clip_frames"]
                clip_dur = meta["clip_dur"]
                envelope = meta["envelope"]

                if idx > 0:
                    cut_times.append(cursor_sec)

                # Keep caption timings strictly locked inside this beat
                scene_words = []
                for w in meta["words"]:
                    scene_words.append({
                        "text": w["text"],
                        "start": cursor_sec + min(w["start"], clip_dur - 0.05),
                        "end": cursor_sec + min(w["end"], clip_dur - 0.01),
                    })
                scene_word_lists.append(scene_words)

                # Acquire real media tailored to the module (with $0 fallbacks)
                broll_mp4: Path | None = None
                art_uri: str | None = None
                receipt_uri: str | None = None

                if mod == "broll_focus":
                    query = str(payload.get("pexels_query") or payload.get("query") or scene.get("headline") or "dark tech coding")
                    broll_mp4 = fetch_pixabay_broll(query, WORK_DIR / f"broll_{idx:02d}.mp4", idx)
                    if not broll_mp4 and flux_used < 2:
                        art_uri = fetch_cloudflare_flux_art(f"{query}, dark tech cinematic scene", WORK_DIR / f"art_{idx:02d}.jpg")
                        if art_uri:
                            flux_used += 1
                elif mod == "ai_art" and flux_used < 3:
                    prompt = str(payload.get("image_prompt") or scene.get("headline") or "futuristic dark server room")
                    art_uri = fetch_cloudflare_flux_art(prompt, WORK_DIR / f"art_{idx:02d}.jpg")
                    if art_uri:
                        flux_used += 1
                elif mod == "source_receipt":
                    receipt_uri = capture_source_receipt(browser, str(payload.get("source_url") or ""))

                has_num, num_prefix, num_val, num_suffix, num_is_float = extract_stat_number(str(payload.get("number") or ""))

                cfg = {
                    "idx": idx,
                    "total": len(scenes),
                    "pillar": pillar,
                    "accent": accent,
                    "rgb": rgb,
                    "module": mod,
                    "payload": payload,
                    "headline": scene.get("headline") or "",
                    "metric": scene.get("highlight_metric") or "",
                    "bullets": [str(x).strip() for x in (scene.get("bullets") or []) if str(x).strip()],
                    "dm_keyword": dm_keyword,
                    "transparent_bg": bool(broll_mp4),
                    "art_img": art_uri,
                    "receipt_img": receipt_uri,
                    "has_num": has_num,
                    "num_prefix": num_prefix,
                    "num_val": num_val,
                    "num_suffix": num_suffix,
                    "num_is_float": num_is_float,
                }

                page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
                cdp = page.context.new_cdp_session(page)
                page.set_content(build_v4_scene_html(cfg, is_first_scene=(idx == 0)), wait_until="load")

                if page.evaluate("window.__SCENE_IDX") != idx:
                    raise RuntimeError(f"Beat {idx} failed to mount cleanly")

                clip_path = WORK_DIR / f"clip_{idx:02d}.mp4"
                ff_log = WORK_DIR / f"ffmpeg_{idx:02d}.log"

                if broll_mp4:
                    broll_dur = probe_duration(broll_mp4)
                    if broll_dur >= clip_dur + 2.0:
                        broll_in = ["-ss", "1.5", "-i", str(broll_mp4)]
                    elif broll_dur >= clip_dur + 0.8:
                        broll_in = ["-ss", "0.6", "-i", str(broll_mp4)]
                    else:
                        broll_in = ["-stream_loop", "-1", "-i", str(broll_mp4)]

                    ff_cmd = [
                        "ffmpeg", "-y", "-loglevel", "error",
                        *broll_in,
                        "-f", "image2pipe", "-vcodec", "png", "-framerate", str(FPS), "-i", "pipe:0",
                        "-i", str(meta["audio_path"]),
                        "-filter_complex",
                        f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                        f"eq=brightness=-0.03:contrast=1.12:saturation=0.95,fps={FPS},format=rgba[bg];"
                        f"[bg][1:v]overlay=0:0:shortest=1,format=yuv420p[vout]",
                        "-map", "[vout]", "-map", "2:a",
                        "-af", f"apad=pad_dur={pad_sec}",
                        "-t", f"{clip_dur:.3f}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                        str(clip_path),
                    ]
                    shot_params = {"format": "png", "omitBackground": True}
                else:
                    ff_cmd = [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(FPS), "-i", "pipe:0",
                        "-i", str(meta["audio_path"]),
                        "-af", f"apad=pad_dur={pad_sec}",
                        "-t", f"{clip_dur:.3f}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                        str(clip_path),
                    ]
                    shot_params = {"format": "jpeg", "quality": 84}

                with ff_log.open("wb") as log_f:
                    proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log_f)
                    assert proc.stdin is not None
                    for f in range(clip_frames):
                        t = f / float(FPS)
                        gprog = (cursor_sec + t) / max(0.1, total_video_dur)
                        page.evaluate(
                            "([t, d, a, gp]) => window.renderFrame(t, d, a, gp)",
                            [t, clip_dur, envelope[f], gprog],
                        )
                        shot = cdp.send("Page.captureScreenshot", shot_params)
                        proc.stdin.write(base64.b64decode(shot["data"]))

                    proc.stdin.close()
                    ret = proc.wait()

                page.close()
                if ret != 0:
                    err_txt = ff_log.read_text(encoding="utf-8", errors="ignore")
                    raise RuntimeError(f"Beat {idx} FFmpeg failed:\n{err_txt[-1000:]}")

                media_note = "broll" if broll_mp4 else ("flux" if art_uri else ("receipt" if receipt_uri else "vector"))
                print(f"[render] Beat {idx + 1}/{len(scenes)} [{mod}:{media_note}] rendered ({clip_frames}f)")
                clip_paths.append(clip_path)
                cursor_sec += clip_dur

            browser.close()

        # 3. Synthesize mood-matched soundtrack + sidechain-ducked audio mix + zero-clip captions
        soundtrack_wav = WORK_DIR / "soundtrack.wav"
        bg_gain_db = ambient_gain_db
        if music_bed in audio_engine.MUSIC_PROFILES:
            bed_loop_wav = WORK_DIR / "music_bed_loop.wav"
            audio_engine.generate_music_bed(bed_loop_wav, style=music_bed)
            sfx_pack = audio_engine.generate_sfx_pack(WORK_DIR / "sfx")
            bed_dur = max(1.0, cursor_sec + 0.5)
            sfx_cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-stream_loop", "-1", "-t", f"{bed_dur:.3f}", "-i", str(bed_loop_wav),
            ]
            sfx_filters = [
                f"[0:a]aresample=48000,aformat=channel_layouts=stereo,volume={music_gain_db:.1f}dB[bed]"
            ]
            mix_labels = ["[bed]"]
            if sfx_density != "off":
                whoosh_vol = {"low": 0.24, "medium": 0.36, "high": 0.48}.get(sfx_density, 0.36)
                valid_cuts = [float(t) for t in (cut_times or []) if 0.05 < float(t) < cursor_sec - 0.1][:14]
                for c_idx, ct in enumerate(valid_cuts, start=1):
                    delay_ms = max(0, int(round(ct * 1000)))
                    sfx_cmd.extend(["-i", str(sfx_pack["whoosh"])])
                    sfx_filters.append(
                        f"[{c_idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                        f"volume={whoosh_vol:.3f},adelay={delay_ms}|{delay_ms}[w{c_idx}]"
                    )
                    mix_labels.append(f"[w{c_idx}]")
            if len(mix_labels) > 1:
                sfx_filters.append(
                    f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:"
                    "dropout_transition=0:normalize=0,alimiter=limit=0.95[sout]"
                )
            else:
                sfx_filters.append(f"{mix_labels[0]}alimiter=limit=0.95[sout]")
            sfx_cmd.extend([
                "-filter_complex", ";".join(sfx_filters),
                "-map", "[sout]", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
                str(soundtrack_wav),
            ])
            run_cmd(sfx_cmd)
            bg_gain_db = 0.0
            print(f"[render] Using audio_engine bed={music_bed} ({music_gain_db:.1f}dB) | sfx={sfx_density}")
        else:
            generate_soundtrack_wav(cursor_sec, cut_times, music_mood, soundtrack_wav)

        ass_path = WORK_DIR / "captions.ass"
        write_ass_subtitles(scene_word_lists, accent, caption_style, ass_path)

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
            f"[acat]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo,"
            f"afade=t=in:st=0:d=0.15,afade=t=out:st={max(0.1, cursor_sec - 0.2)}:d=0.2,asplit=2[voice_main][voice_sc];"
            f"[{sfx_idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume={10**(bg_gain_db/20)}[bg_raw];"
            f"[bg_raw][voice_sc]sidechaincompress=threshold=0.03:ratio=4.5:attack=15:release=220:makeup=1[bg_duck];"
            f"[voice_main][bg_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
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
                "-c:a", "aac", "-ar", "48000", "-b:a", "192k",
                "-movflags", "+faststart",
                str(final_mp4),
            ],
            cwd=WORK_DIR,
        )

        size_mb = final_mp4.stat().st_size / (1024 * 1024)
        print(f"[render] Exported {final_mp4} ({size_mb:.2f} MB, {cursor_sec:.1f}s)")

        send_telegram_video(final_mp4, script, run_url or "", voice_engine)
        (DIST_DIR / "render_meta.json").write_text(
            json.dumps({"job_id": job_id, "slug": slug}), encoding="utf-8"
        )
        if os.getenv("DEFER_SUCCESS_CALLBACK", "").lower() != "true":
            notify_worker(job_id, status="review", artifact_url=run_url)
        return 0

    except Exception as exc:
        print(f"[render] FATAL: {exc}", file=sys.stderr)
        notify_worker(job_id, status="failed", artifact_url=run_url, error_message=str(exc)[:400])
        return 1


if __name__ == "__main__":
    sys.exit(render_pipeline())