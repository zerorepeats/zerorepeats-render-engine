"""ZeroRepeats visual engine: schema normalization, progressive-reveal 16:9 slides,
hard visual QA gate, clean high-CTR thumbnails, and TTS pronunciation fixes.
"""
from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

PALETTES: dict[str, dict[str, str]] = {
    "vivid_blue_orange": {"primary": "#38bdf8", "secondary": "#fb923c", "bg": "#080f1f", "card": "#0f172a"},
    "deep_teal_yellow": {"primary": "#2dd4bf", "secondary": "#facc15", "bg": "#061923", "card": "#0c2533"},
    "electric_purple_green": {"primary": "#a78bfa", "secondary": "#34d399", "bg": "#110d24", "card": "#1b1536"},
    "fire_red_cyan": {"primary": "#f43f5e", "secondary": "#22d3ee", "bg": "#160a14", "card": "#231120"},
    "slate_gold": {"primary": "#94a3b8", "secondary": "#fbbf24", "bg": "#0c1220", "card": "#161f33"},
}

MODULE_ALIASES = {
    "stat_punch": "stat_callout",
    "metric": "stat_callout",
    "comparison_grid": "comparison_split",
    "before_after": "comparison_split",
    "timeline_flow": "network_flow",
    "pipeline_flow": "network_flow",
    "kinetic_slam": "hero_title",
    "dm_cta": "cta_endcard",
    "ai_art": "broll_focus",
    "bullets": "bullet_board",
}

BANNED_PLACEHOLDERS = (
    "key metric",
    "traditional approach with common limitations",
    "optimized solution with measurable improvements",
    "security configuration requires immediate review",
    "deployment automation needs validation",
    "critical performance impact detected",
    "you won't believe how",
)

TTS_FIXES: list[tuple[str, str, int]] = [
    (r"\bzerorepeats\.pages\.dev\b", "Zero Repeats dot pages dot dev", re.IGNORECASE),
    (r"\bJSON-?RPC\b", "J-son R-P-C", re.IGNORECASE),
    (r"\bAPIs\b", "A-P-eyes", 0),
    (r"\bAPI\b", "A-P-I", 0),
    (r"\bPydantic\b", "pie-dantic", re.IGNORECASE),
    (r"\bpytest\b", "pie-test", re.IGNORECASE),
    (r"\bmypy\b", "my-pie", re.IGNORECASE),
    (r"\bGraphQL\b", "graph-Q-L", re.IGNORECASE),
    (r"\bOAuth\b", "oh-auth", re.IGNORECASE),
    (r"\bCORS\b", "cores", 0),
    (r"\bCI/CD\b", "C-I-C-D", 0),
    (r"\bSaaS\b", "sass", 0),
    (r"\bSDKs\b", "S D Ks", 0),
    (r"\bSDK\b", "S-D-K", 0),
    (r"\bUIs\b", "U Is", 0),
    (r"\bUI\b", "U-I", 0),
    (r"\bURLs\b", "U R Ls", 0),
    (r"\bURL\b", "U-R-L", 0),
    (r"\bLLMs\b", "L L Ms", 0),
    (r"\bLLM\b", "L-L-M", 0),
    (r"\bSQLite\b", "sequel-lite", re.IGNORECASE),
    (r"\bPostgreSQL\b", "postgres-Q-L", re.IGNORECASE),
    (r"\bFastAPI\b", "fast-A-P-I", re.IGNORECASE),
    (r"\bvLLM\b", "V-L-L-M", re.IGNORECASE),
    (r"\bYAML\b", "yammel", re.IGNORECASE),
    (r"\bYML\b", "Y-M-L", 0),
    (r"\bCLI\b", "C-L-I", 0),
    (r"\bRAG\b", "rag", 0),
    (r"\bLoRA\b", "lora", 0),
    (r"\bCUDA\b", "cuda", 0),
    (r"\bnginx\b", "engine-x", re.IGNORECASE),
    (r"\bdev\.to\b", "dev dot T-O", re.IGNORECASE),
    (r"\.io\b", " dot I-O", re.IGNORECASE),
    (r"\bGB/s\b", "gigabytes per second", 0),
    (r"(?:(?<=\d)|\b)k/mo\b", "kay per month", 0),
]


def esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def normalize_for_tts_v2(text: str) -> str:
    out = re.sub(r"https?://", "", str(text or ""), flags=re.IGNORECASE)
    out = re.sub(r"[*_`]+", "", out)
    out = re.sub(r"^\s*hook\s*[&:-]\s*", "", out, flags=re.IGNORECASE)
    for pat, repl, flags in TTS_FIXES:
        out = re.sub(pat, repl, out, flags=flags)
    return re.sub(r"\s{2,}", " ", out).strip()


_STOP_END_WORDS = {
    "a", "an", "the", "and", "or", "but", "to", "of", "in", "on",
    "for", "with", "that", "as", "by", "at", "is", "are", "into", "from",
}


def _clip_words(text: str, limit: int = 74) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    clause = re.split(r"[,;—–]", s, maxsplit=1)[0].strip()
    if 24 <= len(clause) <= limit:
        return clause
    cut = s[:limit].rsplit(" ", 1)[0].strip(" ,;:-—–.")
    words = cut.split()
    while len(words) > 3 and words[-1].lower() in _STOP_END_WORDS:
        words.pop()
    out = " ".join(words).strip(" ,;:-—–.")
    return f"{out}…" if out else s[:limit].strip()


def _as_str_list(val: Any, limit: int = 5) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()][:limit]
    if isinstance(val, str) and val.strip():
        parts = [p.strip(" -•\t") for p in re.split(r"[\n;|]+", val) if p.strip(" -•\t")]
        return parts[:limit]
    return []


def clean_chapter_title(title: str) -> str:
    t = re.sub(r"^\s*\d{1,2}:\d{2}\s*", "", str(title or "")).strip()
    t = re.sub(r"^(hook|intro|introduction|outro|conclusion|stakes)\s*[&:/\-–—]\s*", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*[&:/\-–—]\s*(hook|intro|outro)\s*$", "", t, flags=re.IGNORECASE).strip()
    return t or str(title or "Section").strip()


def normalize_beat(beat: dict[str, Any], ch_title: str) -> tuple[str, dict[str, Any], str]:
    raw_mod = str(beat.get("visual_module") or "bullet_board").strip().lower()
    mod = MODULE_ALIASES.get(raw_mod, raw_mod)
    p = dict(beat.get("visual_payload")) if isinstance(beat.get("visual_payload"), dict) else {}
    head = clean_chapter_title(str(beat.get("headline") or p.get("headline") or p.get("heading") or ch_title).strip())

    if mod == "comparison_split":
        left_items = _as_str_list(
            p.get("left_items") or p.get("before_items") or p.get("before") or p.get("left") or p.get("old_items"), 4
        )
        right_items = _as_str_list(
            p.get("right_items") or p.get("after_items") or p.get("after") or p.get("right") or p.get("new_items"), 4
        )
        p["left_title"] = str(p.get("left_title") or p.get("before_title") or p.get("option_a") or "Before").strip()
        p["right_title"] = str(p.get("right_title") or p.get("after_title") or p.get("option_b") or "After").strip()
        p["left_items"] = left_items
        p["right_items"] = right_items
        if not left_items or not right_items:
            # Repair from narration sentences rather than rendering blank boxes
            nar = str(beat.get("narration") or "").strip()
            chunks = [s.strip() for s in re.split(r"(?<=[.!?])\s+", nar) if s.strip()]
            if chunks:
                p["items"] = [_clip_words(c, 74) for c in chunks[:3]]
                p["heading"] = head
                return "bullet_board", p, head

    elif mod == "network_flow":
        raw_nodes = p.get("nodes") or p.get("steps") or p.get("stages") or p.get("items") or []
        norm_nodes: list[dict[str, str]] = []
        if isinstance(raw_nodes, list):
            for idx, n in enumerate(raw_nodes[:4]):
                if isinstance(n, dict):
                    t = str(n.get("title") or n.get("label") or n.get("name") or f"Step {idx + 1}").strip()
                    s = str(n.get("sub") or n.get("desc") or n.get("description") or n.get("detail") or "").strip()
                    norm_nodes.append({"title": t, "sub": s})
                elif str(n).strip():
                    norm_nodes.append({"title": str(n).strip(), "sub": ""})
        p["nodes"] = norm_nodes
        if not norm_nodes:
            nar = str(beat.get("narration") or "").strip()
            chunks = [s.strip() for s in re.split(r"(?<=[.!?])\s+", nar) if s.strip()]
            p["items"] = [_clip_words(c, 74) for c in chunks[:3]] or [head]
            p["heading"] = head
            return "bullet_board", p, head

    elif mod == "stat_callout":
        num = str(p.get("number") or p.get("stat") or p.get("metric") or p.get("value") or "").strip()
        if not num or num.lower() in BANNED_PLACEHOLDERS:
            # Fallback to punchy kinetic headline card instead of printing "KEY METRIC"
            p["headline"] = head
            p["subline"] = str(p.get("context") or p.get("label") or "").strip()
            return "hero_title", p, head
        p["number"] = num
        p["label"] = str(p.get("label") or p.get("title") or "").strip()
        p["context"] = str(p.get("context") or p.get("subtext") or p.get("detail") or "").strip()

    elif mod == "bullet_board":
        items = _as_str_list(p.get("items") or p.get("bullets") or p.get("points") or p.get("lines"), 5)
        if not items:
            nar = str(beat.get("narration") or "").strip()
            items = [_clip_words(s, 74) for s in re.split(r"(?<=[.!?])\s+", nar) if s.strip()][:3] or [head]
        p["items"] = items

    elif mod == "code_xray":
        raw_lines = p.get("lines") or p.get("code") or p.get("snippet") or []
        p["lines"] = _as_str_list(raw_lines, 9) or ["// inspect configuration"]

    elif mod == "terminal_live":
        p["command"] = str(p.get("command") or p.get("cmd") or "").strip()
        p["output_lines"] = _as_str_list(p.get("output_lines") or p.get("output") or p.get("output_line"), 6)

    elif mod == "source_receipt":
        p["source_url"] = str(p.get("source_url") or p.get("url") or "").strip()
        p["source_name"] = str(p.get("source_name") or p.get("source") or "").strip()
        p["quote"] = str(p.get("quote") or p.get("takeaway") or p.get("excerpt") or head).strip()

    return mod, p, head


def audit_beat_visual(html_doc: str, mod: str) -> list[str]:
    issues: list[str] = []
    low = html_doc.lower()
    for tok in BANNED_PLACEHOLDERS:
        if tok in low:
            issues.append(f"placeholder leaked: '{tok}'")
    # Strip style/script and tags to measure actual visible words
    visible = re.sub(r"<style[\s\S]*?</style>|<script[\s\S]*?</script>", " ", html_doc, flags=re.IGNORECASE)
    visible = re.sub(r"<[^>]+>", " ", visible)
    visible = re.sub(r"\s+", " ", visible).strip()
    if len(visible.split()) < 4:
        issues.append(f"slide too sparse ({len(visible.split())} visible words) in module '{mod}'")
    return issues


def _font_scale(text: str, base_px: int, thresholds: tuple[tuple[int, int], ...]) -> int:
    n = len(text or "")
    for limit, size in thresholds:
        if n > limit:
            base_px = min(base_px, size)
    return base_px


def build_stage_shell(
    body_inner: str,
    accent: str,
    ch_num: int,
    ch_total: int,
    ch_title: str,
    progress_pct: float,
    bg_uri: str = "",
    humor_note: str = "",
    stage: int = 2,
) -> str:
    bg_css = (
        f"background-image: linear-gradient(135deg, rgba(6,11,24,0.88), rgba(10,16,32,0.80)), url('{bg_uri}'); background-size: cover; background-position: center;"
        if bg_uri
        else "background: radial-gradient(circle at 14% 18%, rgba(56,189,248,0.16), transparent 46%), radial-gradient(circle at 86% 80%, rgba(168,85,247,0.12), transparent 48%), linear-gradient(160deg, #050914 0%, #0b1326 100%);"
    )
    humor_pill = (
        f'<div class="humor-pill">{esc(humor_note)}</div>'
        if humor_note and stage >= 1
        else ""
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1920px; height: 1080px; overflow: hidden;
    {bg_css}
    color: #f8fafc; font-family: "Liberation Sans", "DejaVu Sans", sans-serif;
    position: relative;
  }}
  .grid-overlay {{
    position: absolute; inset: 0; pointer-events: none;
    background-image: linear-gradient(rgba(148,163,184,0.055) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(148,163,184,0.055) 1px, transparent 1px);
    background-size: 64px 64px;
  }}
  .glow-orb {{
    position: absolute; right: -120px; top: -120px; width: 620px; height: 620px;
    border-radius: 50%; background: radial-gradient(circle, {accent}2e 0%, transparent 70%);
    pointer-events: none;
  }}
  .topbar {{
    position: absolute; top: 42px; left: 72px; right: 72px;
    display: flex; justify-content: space-between; align-items: center; z-index: 5;
  }}
  .brand {{
    display: inline-flex; align-items: center; gap: 14px;
    font-size: 24px; font-weight: 800; letter-spacing: 0.1em; text-transform: uppercase; color: #e2e8f0;
  }}
  .dot {{ width: 14px; height: 14px; border-radius: 50%; background: {accent}; box-shadow: 0 0 22px {accent}; }}
  .ch-pill {{
    background: rgba(15,23,42,0.92); border: 1.5px solid rgba(148,163,184,0.32);
    padding: 10px 24px; border-radius: 999px; font-size: 22px; font-weight: 600; color: #cbd5e1;
  }}
  .ch-pill strong {{ color: {accent}; margin-right: 10px; }}
  .stage {{
    position: absolute; top: 128px; bottom: 88px; left: 96px; right: 96px;
    display: flex; flex-direction: column; justify-content: center; z-index: 3;
  }}
  .kicker {{
    font-size: 24px; font-weight: 800; letter-spacing: 0.14em; text-transform: uppercase;
    color: {accent}; margin-bottom: 18px;
  }}
  .big-title {{ font-size: 82px; line-height: 1.07; font-weight: 900; letter-spacing: -0.025em; max-width: 1560px; overflow-wrap: break-word; }}
  .subline {{ font-size: 36px; line-height: 1.38; color: #cbd5e1; margin-top: 24px; max-width: 1380px; overflow-wrap: break-word; }}
  .card {{
    background: rgba(12,19,36,0.92); border: 1.5px solid rgba(148,163,184,0.28);
    border-radius: 26px; padding: 48px 56px; box-shadow: 0 28px 80px rgba(0,0,0,0.52);
  }}
  .accent-bar {{ width: 112px; height: 7px; border-radius: 99px; background: {accent}; margin-bottom: 26px; }}
  .bullets {{ list-style: none; display: flex; flex-direction: column; gap: 22px; margin-top: 24px; }}
  .bullets li {{
    font-size: 36px; line-height: 1.32; color: #e2e8f0;
    padding-left: 38px; position: relative; overflow-wrap: break-word;
  }}
  .bullets li::before {{
    content: ""; width: 15px; height: 15px; border-radius: 4px; background: {accent};
    position: absolute; left: 0; top: 17px; box-shadow: 0 0 12px {accent}aa;
  }}
  .dim {{ opacity: 0.14; transform: translateY(10px); }}
  .hot {{ border-color: {accent} !important; box-shadow: 0 0 36px {accent}33, 0 28px 80px rgba(0,0,0,0.52); }}
  .codebox {{
    background: #0a1020; border: 1.5px solid rgba(148,163,184,0.3); border-radius: 22px; overflow: hidden;
    box-shadow: 0 24px 64px rgba(0,0,0,0.55);
  }}
  .codehead {{
    display: flex; justify-content: space-between; align-items: center;
    background: #131e36; padding: 18px 30px; font-family: "Liberation Mono", "DejaVu Sans Mono", monospace;
    font-size: 24px; color: #94a3b8;
  }}
  .badge {{
    background: {accent}; color: #050811; padding: 6px 16px; border-radius: 999px;
    font-weight: 800; font-size: 18px; text-transform: uppercase; font-family: "Liberation Sans", sans-serif;
  }}
  pre {{
    padding: 36px 42px; font-family: "Liberation Mono", "DejaVu Sans Mono", monospace;
    font-size: 30px; line-height: 1.52; color: #e2e8f0; white-space: pre-wrap; word-break: break-word;
    min-height: 420px;
  }}
  .split {{ display: grid; grid-template-columns: 1fr 1fr; gap: 38px; margin-top: 12px; }}
  .split h3 {{ font-size: 34px; font-weight: 800; margin-bottom: 20px; color: {accent}; }}
  .flow {{ display: flex; align-items: center; justify-content: space-between; gap: 20px; margin-top: 34px; }}
  .node {{
    flex: 1; background: rgba(15,23,42,0.94); border: 2px solid rgba(148,163,184,0.3);
    border-top: 6px solid {accent}; border-radius: 20px; padding: 34px 24px; text-align: center;
  }}
  .node-title {{ font-size: 30px; font-weight: 800; margin-bottom: 10px; overflow-wrap: break-word; }}
  .node-sub {{ font-size: 23px; color: #94a3b8; line-height: 1.3; overflow-wrap: break-word; }}
  .arrow {{ font-size: 46px; color: {accent}; font-weight: 900; }}
  .stat-num {{ font-size: 168px; font-weight: 900; color: {accent}; line-height: 0.98; letter-spacing: -0.03em; text-shadow: 0 0 42px {accent}55; }}
  .humor-pill {{
    position: absolute; bottom: 28px; left: 96px; z-index: 6;
    background: rgba(251,191,36,0.16); border: 1.5px solid #fbbf24;
    color: #fde68a; padding: 10px 22px; border-radius: 14px; font-size: 23px; font-weight: 700;
  }}
  .progress-wrap {{ position: absolute; bottom: 0; left: 0; right: 0; height: 10px; background: rgba(148,163,184,0.18); z-index: 5; }}
  .progress-fill {{ height: 100%; width: {max(1.0, min(100.0, progress_pct)):.1f}%; background: {accent}; box-shadow: 0 0 14px {accent}; }}
</style></head>
<body>
  <div class="grid-overlay"></div>
  <div class="glow-orb"></div>
  <div class="topbar">
    <div class="brand"><span class="dot"></span>ZeroRepeats</div>
    <div class="ch-pill"><strong>{ch_num:02d}/{ch_total:02d}</strong>{esc(clean_chapter_title(ch_title))}</div>
  </div>
  <div class="stage">{body_inner}</div>
  {humor_pill}
  <div class="progress-wrap"><div class="progress-fill"></div></div>
</body></html>"""


def render_beat_stage_html(
    beat: dict[str, Any],
    accent: str,
    ch_num: int,
    ch_total: int,
    ch_title: str,
    progress_pct: float,
    bg_uri: str = "",
    stage: int = 2,
) -> tuple[str, list[str]]:
    """Build progressive-reveal HTML for stage 0 (intro), 1 (build), or 2 (full)."""
    mod, p, head = normalize_beat(beat, ch_title)
    humor_note = str(beat.get("aside_badge") or p.get("aside_badge") or "").strip()[:70]

    if mod == "hero_title":
        hl = str(p.get("headline") or head)
        sub_raw = str(p.get("subline") or "").strip()
        if not sub_raw:
            nar_first = re.split(r"(?<=[.!?])\s+", str(beat.get("narration") or "").strip())[0]
            sub_raw = _clip_words(nar_first, 76) if nar_first else ""
        fs = _font_scale(hl, 84, ((38, 72), (56, 62)))
        sub_cls = " dim" if stage == 0 else ""
        inner = (
            f'<div class="kicker">{esc(p.get("kicker") or clean_chapter_title(ch_title))}</div>'
            f'<div class="big-title" style="font-size:{fs}px;">{esc(hl)}</div>'
            f'<div class="subline{sub_cls}">{esc(sub_raw)}</div>'
        )
    elif mod == "source_receipt":
        url = str(p.get("source_url") or "")
        domain = urllib.parse.urlparse(url).netloc or str(p.get("source_name") or "Reference")
        q = str(p.get("quote") or head)
        fs = _font_scale(q, 58, ((75, 48), (110, 40)))
        url_cls = " dim" if stage == 0 else ""
        inner = (
            f'<div class="card{" hot" if stage == 2 else ""}"><div class="accent-bar"></div>'
            f'<div class="kicker">SOURCE &bull; {esc(p.get("source_name") or domain)}</div>'
            f'<div class="big-title" style="font-size:{fs}px;">&ldquo;{esc(q)}&rdquo;</div>'
            f'<div class="subline{url_cls}" style="font-size:27px;font-family:\'Liberation Mono\',monospace;color:#cbd5e1;">{esc(url[:96])}</div>'
            f'</div>'
        )
    elif mod == "stat_callout":
        num = str(p["number"])
        fs_num = _font_scale(num, 168, ((7, 134), (12, 108)))
        sub_cls = " dim" if stage == 0 else ""
        inner = (
            f'<div class="kicker">{esc(head)}</div>'
            f'<div class="stat-num" style="font-size:{fs_num}px;">{esc(num)}</div>'
            f'<div class="big-title{sub_cls}" style="font-size:56px;margin-top:20px;">{esc(p.get("label") or "")}</div>'
            f'<div class="subline{" dim" if stage < 2 else ""}">{esc(p.get("context") or "")}</div>'
        )
    elif mod == "code_xray":
        lines = p["lines"]
        cut = max(1, (len(lines) + 2) // 3) if stage == 0 else (max(2, (len(lines) * 2) // 3) if stage == 1 else len(lines))
        code = "\n".join(lines[:cut])
        fs = _font_scale(code, 30, ((180, 26), (320, 22)))
        inner = (
            f'<div class="kicker">{esc(head)}</div>'
            f'<div class="codebox{" hot" if stage == 2 else ""}">'
            f'<div class="codehead"><span>{esc(p.get("filename") or "snippet.py")}</span><span class="badge">{esc(p.get("badge") or "CODE")}</span></div>'
            f'<pre style="font-size:{fs}px;">{esc(code)}</pre></div>'
        )
    elif mod == "terminal_live":
        cmd = p["command"]
        out = p["output_lines"]
        if stage == 0:
            block = f"$ {cmd} ▌"
        elif stage == 1:
            block = f"$ {cmd}\n\n" + "\n".join(out[: max(1, len(out) // 2)]) + " ▌"
        else:
            block = f"$ {cmd}\n\n" + "\n".join(out)
        inner = (
            f'<div class="kicker">{esc(head)}</div>'
            f'<div class="codebox"><div class="codehead"><span>terminal &mdash; bash</span><span class="badge">LIVE</span></div>'
            f'<pre style="color:#86efac;">{esc(block)}</pre></div>'
        )
    elif mod == "comparison_split":
        l_items = "".join(f"<li>{esc(x)}</li>" for x in p["left_items"])
        r_cls = " dim" if stage == 0 else (" hot" if stage == 2 else "")
        r_items = "".join(f"<li>{esc(x)}</li>" for x in p["right_items"])
        inner = (
            f'<div class="kicker">{esc(head)}</div>'
            f'<div class="split">'
            f'<div class="card" style="border-top:6px solid #f87171;"><h3 style="color:#f87171;">{esc(p["left_title"])}</h3><ul class="bullets" style="gap:18px;">{l_items}</ul></div>'
            f'<div class="card{r_cls}" style="border-top:6px solid {accent};"><h3>{esc(p["right_title"])}</h3><ul class="bullets" style="gap:18px;">{r_items}</ul></div>'
            f'</div>'
        )
    elif mod == "network_flow":
        nodes = p["nodes"]
        vis_n = max(1, (len(nodes) + 1) // 2) if stage == 0 else (max(2, len(nodes) - 1) if stage == 1 else len(nodes))
        cards = []
        for idx, n in enumerate(nodes):
            cls = " dim" if idx >= vis_n else (" hot" if idx == vis_n - 1 else "")
            cards.append(f'<div class="node{cls}"><div class="node-title">{esc(n["title"])}</div><div class="node-sub">{esc(n["sub"])}</div></div>')
        inner = f'<div class="kicker">{esc(p.get("heading") or head)}</div><div class="flow">{"<div class=arrow>&rarr;</div>".join(cards)}</div>'
    elif mod == "cta_endcard":
        inner = (
            f'<div class="card hot" style="text-align:center;border:2px solid {accent};padding:70px;">'
            f'<div class="kicker">NEXT STEP</div>'
            f'<div class="big-title" style="margin:0 auto;font-size:74px;">{esc(p.get("headline") or "Grab the Full Guide")}</div>'
            f'<div class="subline" style="margin:24px auto 0;">{esc(p.get("subline") or "Check the description for links and templates.")}</div>'
            f'<div style="display:inline-block;margin-top:40px;background:{accent};color:#050811;padding:20px 44px;border-radius:16px;font-size:34px;font-weight:900;">{esc(p.get("url_display") or "zerorepeats.pages.dev")}</div>'
            f'</div>'
        )
    elif mod == "broll_focus":
        hl = str(p.get("headline") or head)
        fs = _font_scale(hl, 80, ((34, 68), (52, 58)))
        inner = (
            f'<div class="accent-bar"></div>'
            f'<div class="big-title" style="font-size:{fs}px;text-shadow:0 8px 34px rgba(0,0,0,0.88);">{esc(hl)}</div>'
            f'<div class="subline{" dim" if stage == 0 else ""}" style="text-shadow:0 4px 24px rgba(0,0,0,0.92);">{esc(p.get("subline") or "")}</div>'
        )
    else:  # bullet_board
        items = p["items"]
        vis_n = max(1, (len(items) + 1) // 3) if stage == 0 else (max(2, len(items) - 1) if stage == 1 else len(items))
        lis = "".join(f'<li class="{"dim" if i >= vis_n else ""}">{esc(x)}</li>' for i, x in enumerate(items))
        inner = (
            f'<div class="card"><div class="accent-bar"></div>'
            f'<div class="kicker">{esc(p.get("heading") or head)}</div>'
            f'<ul class="bullets">{lis}</ul></div>'
        )

    doc = build_stage_shell(inner, accent, ch_num, ch_total, ch_title, progress_pct, bg_uri=bg_uri, humor_note=humor_note, stage=stage)
    issues = audit_beat_visual(doc, mod) if stage == 2 else []
    return doc, issues


def render_clean_thumbnail_html(variant: dict[str, Any], palette_name: str, archetype: str, video_title: str = "") -> str:
    """High-CTR, mobile-legible 1280x720 thumbnail HTML with zero dummy copy and safe bottom-right."""
    pal = PALETTES.get(palette_name) or PALETTES["vivid_blue_orange"]
    pri, sec, bg, card = pal["primary"], pal["secondary"], pal["bg"], pal["card"]

    kicker = str(variant.get("thumb_kicker") or variant.get("badge") or "").strip()[:18]
    headline = str(variant.get("thumb_headline") or variant.get("headline") or video_title or "FULL BREAKDOWN").strip()[:42]
    badge = str(variant.get("thumb_badge") or "").strip()[:18]
    subtext = str(variant.get("thumb_subtext") or variant.get("subtag") or "").strip()[:38]
    visual_cue = str(variant.get("visual_cue") or "").strip()[:36]

    hl_fs = _font_scale(headline, 118, ((16, 102), (24, 88), (34, 74)))
    top_brand = (
        '<div style="position:absolute;top:28px;left:42px;display:flex;align-items:center;gap:10px;'
        'font-size:22px;font-weight:900;letter-spacing:0.12em;color:rgba(248,250,252,0.92);">'
        f'<span style="width:12px;height:12px;border-radius:50%;background:{pri};box-shadow:0 0 14px {pri};"></span>ZEROREPEATS</div>'
    )
    # Bottom-right (right: 0..180px, bottom: 0..110px) is intentionally left empty for YouTube duration badge.
    base_css = f"""
      * {{ box-sizing: border-box; margin: 0; padding: 0; }}
      body {{ width: 1280px; height: 720px; overflow: hidden; color: #f8fafc;
              font-family: "Liberation Sans", "DejaVu Sans", sans-serif; position: relative; }}
    """

    if archetype == "big_metric_shock":
        m = re.search(r"\$?\d[\d.,]*[xX%kKmMbB/+]*", f"{badge} {subtext} {headline}")
        hero_stat = m.group(0) if m else (badge or headline.split()[0])
        stat_fs = _font_scale(hero_stat, 196, ((5, 158), (8, 128)))
        return f"""<!doctype html><html><head><meta charset="utf-8"><style>{base_css}
          body {{ background: radial-gradient(circle at 25% 50%, {pri}44, transparent 58%), radial-gradient(circle at 80% 35%, {sec}33, transparent 55%), {bg};
                  display:flex; flex-direction:column; justify-content:center; padding: 72px 84px 110px; }}
          .kick {{ display:inline-block; align-self:flex-start; background:{sec}; color:#050811; font-size:28px; font-weight:900; padding:10px 26px; border-radius:12px; letter-spacing:0.1em; margin-bottom:20px; }}
          .stat {{ font-size:{stat_fs}px; font-weight:900; line-height:0.95; color:{pri}; text-shadow:0 12px 40px rgba(0,0,0,0.75); }}
          .hl {{ font-size:{min(hl_fs, 88)}px; font-weight:900; line-height:1.02; max-width:960px; margin-top:16px; text-shadow:0 8px 26px rgba(0,0,0,0.8); }}
          .sub {{ font-size:34px; font-weight:700; color:#e2e8f0; margin-top:16px; max-width:860px; }}
        </style></head><body>{top_brand}
          {f'<div class="kick">{esc(kicker)}</div>' if kicker else ''}
          <div class="stat">{esc(hero_stat)}</div>
          <div class="hl">{esc(headline)}</div>
          {f'<div class="sub">{esc(subtext)}</div>' if subtext else ''}
        </body></html>"""

    if archetype == "split_compare":
        left_lbl, right_lbl = (p.strip() for p in visual_cue.split("|", 1)) if "|" in visual_cue else ("OLD", "NEW")
        l_sub, r_sub = (s.strip() for s in subtext.split("|", 1)) if "|" in subtext else ("", subtext)
        return f"""<!doctype html><html><head><meta charset="utf-8"><style>{base_css}
          body {{ background: linear-gradient(108deg, #2a0d16 0%, #2a0d16 49%, {bg} 51%, #08272e 100%); }}
          .hl {{ position:absolute; top:86px; left:60px; right:60px; text-align:center; font-size:{min(hl_fs, 96)}px; font-weight:900;
                 line-height:1.02; text-transform:uppercase; text-shadow:0 10px 34px rgba(0,0,0,0.92); -webkit-text-stroke: 2px #050811; }}
          .grid {{ position:absolute; top:270px; left:68px; right:68px; bottom:128px; display:grid; grid-template-columns:1fr 1fr; gap:44px; }}
          .box {{ border-radius:26px; padding:42px; display:flex; flex-direction:column; justify-content:center; align-items:center; text-align:center;
                  background:rgba(9,14,26,0.78); box-shadow:0 20px 55px rgba(0,0,0,0.5); }}
          .lbl {{ font-size:66px; font-weight:900; letter-spacing:0.04em; text-transform:uppercase; }}
          .vs {{ position:absolute; left:50%; top:432px; transform:translate(-50%,-50%); width:92px; height:92px; border-radius:50%;
                 background:{sec}; color:#050811; display:flex; align-items:center; justify-content:center; font-size:36px; font-weight:900; box-shadow:0 10px 30px rgba(0,0,0,0.6); }}
          .sub {{ margin-top:18px; font-size:34px; font-weight:700; color:#e2e8f0; line-height:1.2; }}
        </style></head><body>{top_brand}
          <div class="hl">{esc(headline)}</div>
          <div class="grid">
            <div class="box" style="border:4px solid #f43f5e;"><div class="lbl" style="color:#fb7185;">{esc(left_lbl[:16])}</div>{f'<div class="sub">{esc(l_sub[:28])}</div>' if l_sub else ''}</div>
            <div class="box" style="border:4px solid {pri};"><div class="lbl" style="color:{pri};">{esc(right_lbl[:16])}</div>{f'<div class="sub">{esc(r_sub[:28])}</div>' if r_sub else ''}</div>
          </div>
          <div class="vs">VS</div>
        </body></html>"""

    if archetype == "verdict_stamp":
        stamp = (kicker or badge or "TESTED").upper()
        return f"""<!doctype html><html><head><meta charset="utf-8"><style>{base_css}
          body {{ background: linear-gradient(135deg, {bg} 0%, {card} 100%); display:flex; flex-direction:column; justify-content:center; padding:88px 84px 120px; }}
          .stamp {{ position:absolute; top:96px; right:88px; transform:rotate(8deg); border:7px solid {sec}; color:{sec};
                    font-size:52px; font-weight:900; letter-spacing:0.12em; padding:12px 32px; border-radius:16px; background:rgba(5,8,17,0.75); }}
          .hl {{ font-size:{min(hl_fs, 114)}px; font-weight:900; line-height:1.02; max-width:920px; text-transform:uppercase; text-shadow:0 10px 32px rgba(0,0,0,0.75); }}
          .sub {{ margin-top:26px; font-size:38px; font-weight:800; color:{pri}; max-width:860px; }}
        </style></head><body>{top_brand}
          <div class="stamp">{esc(stamp)}</div>
          <div class="hl">{esc(headline)}</div>
          {f'<div class="sub">{esc(subtext)}</div>' if subtext else ''}
        </body></html>"""

    if archetype == "code_diff_reveal":
        cue = visual_cue or subtext or headline
        return f"""<!doctype html><html><head><meta charset="utf-8"><style>{base_css}
          body {{ background: #070c17; display:flex; flex-direction:column; justify-content:center; padding:90px 84px 120px; }}
          .bar {{ display:inline-flex; gap:14px; align-self:flex-start; margin-bottom:26px; }}
          .pill {{ background:{pri}; color:#050811; padding:10px 24px; border-radius:10px; font-size:26px; font-weight:900; letter-spacing:0.08em; }}
          .hl {{ font-size:{min(hl_fs, 106)}px; font-weight:900; line-height:1.02; max-width:1040px; text-transform:uppercase; }}
          .diff {{ margin-top:34px; display:flex; gap:24px; max-width:960px; font-family:"Liberation Mono", monospace; font-size:34px; font-weight:800; }}
          .chip {{ flex:1; padding:24px 30px; border-radius:16px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
        </style></head><body>{top_brand}
          <div class="bar"><div class="pill">{esc(kicker or "CODE FIX")}</div>{f'<div class="pill" style="background:{sec};">{esc(badge)}</div>' if badge else ''}</div>
          <div class="hl">{esc(headline)}</div>
          <div class="diff">
            <div class="chip" style="background:#3f1219;border:3px solid #f43f5e;color:#fda4af;">&minus; {esc(cue[:24])}</div>
            <div class="chip" style="background:#0a2e22;border:3px solid #34d399;color:#6ee7b7;">+ {esc((subtext or cue)[:24])}</div>
          </div>
        </body></html>"""

    # warning_banner (zero hardcoded security bullets!)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{base_css}
      body {{ background: repeating-linear-gradient(-45deg, {bg}, {bg} 44px, #16101f 44px, #16101f 88px);
              display:flex; flex-direction:column; justify-content:center; padding:88px 84px 124px; }}
      .tag {{ display:inline-block; align-self:flex-start; background:#f43f5e; color:#fff; font-size:30px; font-weight:900;
              letter-spacing:0.12em; padding:12px 28px; border-radius:12px; margin-bottom:26px; box-shadow:0 0 36px rgba(244,63,94,0.45); }}
      .hl {{ font-size:{min(hl_fs, 114)}px; font-weight:900; line-height:1.02; max-width:980px; text-transform:uppercase;
             text-shadow:0 10px 36px rgba(0,0,0,0.92); }}
      .sub {{ margin-top:26px; font-size:40px; font-weight:800; color:{sec}; max-width:860px; }}
    </style></head><body>{top_brand}
      <div class="tag">&#9888; {esc(kicker or badge or "WARNING")}</div>
      <div class="hl">{esc(headline)}</div>
      {f'<div class="sub">{esc(subtext)}</div>' if subtext else ''}
    </body></html>"""
