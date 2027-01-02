"""Procedural stereo soundtrack & SFX generator (pure stdlib, copyright-free).

Generates short seamless stereo loop WAVs (48 kHz, 16-bit PCM) plus crisp UI/transition
SFX cues so long-form videos have real, audible, genome-selectable music without external
downloads or copyright claims.
"""
from __future__ import annotations

import array
import math
import random
import wave
from pathlib import Path

SR = 48000
TWO_PI = 2.0 * math.pi


def _midi_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def _clamp16(val: float) -> int:
    if val > 0.96:
        val = 0.96
    elif val < -0.96:
        val = -0.96
    return int(val * 32767.0)


def _write_stereo_wav(path: Path, left: list[float], right: list[float]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = min(len(left), len(right))
    # 12 ms seamless tail-to-head cross-blend to prevent loop clicks
    fade = min(int(SR * 0.012), n // 10)
    if fade > 0:
        for i in range(fade):
            w = i / fade
            left[i] = left[i] * w + left[n - fade + i] * (1.0 - w)
            right[i] = right[i] * w + right[n - fade + i] * (1.0 - w)
        left = left[: n - fade]
        right = right[: n - fade]

    inter = array.array("h")
    for l_s, r_s in zip(left, right):
        inter.append(_clamp16(l_s))
        inter.append(_clamp16(r_s))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(inter.tobytes())
    return path


def _soft_saw(phase: float) -> float:
    # Band-limited warm 4-harmonic saw approximation (smooth, never harsh)
    return (
        math.sin(phase) * 0.56
        + math.sin(2.0 * phase) * 0.25
        + math.sin(3.0 * phase) * 0.13
        + math.sin(4.0 * phase) * 0.06
    )


def _soft_tri(phase: float) -> float:
    return math.sin(phase) * 0.82 - math.sin(3.0 * phase) * 0.12 + math.sin(5.0 * phase) * 0.04


MUSIC_PROFILES: dict[str, dict] = {
    "synthwave_dark": {
        "bpm": 100.0,
        "chords": [[45, 52, 57, 60], [41, 48, 53, 57], [48, 55, 60, 64], [43, 50, 55, 59]],  # Am F C G
        "arp": [0, 1, 2, 3, 2, 1, 2, 0],
        "cutoff": 0.16,
        "kick_amt": 0.20,
        "hat_amt": 0.055,
        "bass_amt": 0.28,
        "pad_amt": 0.19,
        "arp_amt": 0.11,
        "swing": 0.0,
    },
    "lofi_focus": {
        "bpm": 82.0,
        "chords": [[50, 57, 60, 64], [43, 50, 55, 59], [48, 55, 59, 64], [45, 52, 55, 60]],  # Dm7 G Cmaj7 Am7
        "arp": [0, 2, 1, 3, 2, 0, 3, 1],
        "cutoff": 0.10,
        "kick_amt": 0.18,
        "hat_amt": 0.032,
        "bass_amt": 0.24,
        "pad_amt": 0.22,
        "arp_amt": 0.08,
        "swing": 0.03,
    },
    "fast_electro": {
        "bpm": 118.0,
        "chords": [[40, 47, 52, 55], [48, 55, 60, 64], [43, 50, 55, 59], [50, 57, 62, 66]],  # Em C G D
        "arp": [0, 1, 2, 1, 3, 2, 1, 2],
        "cutoff": 0.22,
        "kick_amt": 0.24,
        "hat_amt": 0.068,
        "bass_amt": 0.30,
        "pad_amt": 0.15,
        "arp_amt": 0.13,
        "swing": 0.0,
    },
    "minimal_tension": {
        "bpm": 88.0,
        "chords": [[48, 55, 60, 63], [44, 51, 56, 60], [51, 58, 63, 67], [46, 53, 58, 62]],  # Cm Ab Eb Bb
        "arp": [0, 2, 3, 2, 0, 1, 2, 1],
        "cutoff": 0.11,
        "kick_amt": 0.14,
        "hat_amt": 0.028,
        "bass_amt": 0.26,
        "pad_amt": 0.20,
        "arp_amt": 0.07,
        "swing": 0.0,
    },
}


def generate_music_bed(out_wav: Path, style: str = "synthwave_dark", seed: int = 42) -> Path:
    """Synthesize a seamless 4-chord (16-beat) stereo music bed loop."""
    cfg = MUSIC_PROFILES.get(style) or MUSIC_PROFILES["synthwave_dark"]
    rng = random.Random(seed)
    beat_sec = 60.0 / cfg["bpm"]
    chord_beats = 4
    total_beats = len(cfg["chords"]) * chord_beats
    total_samples = int(round(total_beats * beat_sec * SR))

    chord_hz = [[_midi_hz(m) for m in ch] for ch in cfg["chords"]]
    arp_idx_seq = cfg["arp"]

    left: list[float] = [0.0] * total_samples
    right: list[float] = [0.0] * total_samples

    lp_l = 0.0
    lp_r = 0.0
    hp_prev = 0.0
    hp_out = 0.0
    alpha = cfg["cutoff"]

    for i in range(total_samples):
        t = i / SR
        beat_pos = t / beat_sec
        ch_i = int(beat_pos // chord_beats) % len(chord_hz)
        beat_in_bar = beat_pos % chord_beats
        beat_frac = beat_pos % 1.0
        sub_step = int((beat_pos * 2.0) % len(arp_idx_seq))
        step_frac = (beat_pos * 2.0) % 1.0

        freqs = chord_hz[ch_i]
        # Pad chords (gentle stereo detune + slow swell)
        pad_env = min(1.0, beat_in_bar / 0.18) * (1.0 - 0.12 * max(0.0, (beat_in_bar - 3.6) / 0.4))
        pad_l = 0.0
        pad_r = 0.0
        for j, f in enumerate(freqs):
            det = 1.0 + (0.0025 if j % 2 == 0 else -0.0025)
            pad_l += _soft_tri(TWO_PI * f * t) * 0.25
            pad_r += _soft_tri(TWO_PI * (f * det) * t + 0.35 * j) * 0.25
        pad_l *= cfg["pad_amt"] * pad_env
        pad_r *= cfg["pad_amt"] * pad_env

        # Pulsing sidechain-style bassline
        bass_f = freqs[0] * 0.5
        bass_env = (0.35 + 0.65 * math.exp(-step_frac * 3.8))
        bass = _soft_saw(TWO_PI * bass_f * t) * cfg["bass_amt"] * bass_env

        # Light arpeggio sparkle (octave up, panned alternately)
        arp_f = freqs[arp_idx_seq[sub_step] % len(freqs)] * 2.0
        arp_env = math.exp(-step_frac * 5.2) * (0.65 + 0.35 * math.sin(TWO_PI * t / (total_beats * beat_sec)))
        arp_sig = math.sin(TWO_PI * arp_f * t) * cfg["arp_amt"] * arp_env
        pan_l = 0.72 if sub_step % 2 == 0 else 0.38
        pan_r = 1.0 - pan_l + 0.15

        # Soft punch kick on beats 0, 1, 2, 3
        kick_env = math.exp(-beat_frac * 18.0) if beat_frac < 0.35 else 0.0
        kick_f = 48.0 + 78.0 * math.exp(-beat_frac * 34.0)
        kick = math.sin(TWO_PI * kick_f * (beat_frac * beat_sec)) * cfg["kick_amt"] * kick_env

        # Crisp offbeat filtered hat/shaker
        hat_pos = (beat_pos + 0.5 + cfg["swing"]) % 1.0
        hat_env = math.exp(-hat_pos * 42.0) if hat_pos < 0.18 else 0.0
        raw_noise = rng.uniform(-1.0, 1.0)
        hp_out = 0.85 * (hp_out + raw_noise - hp_prev)
        hp_prev = raw_noise
        hat = hp_out * cfg["hat_amt"] * hat_env

        mix_l = pad_l + bass + arp_sig * pan_l + kick + hat * 0.85
        mix_r = pad_r + bass + arp_sig * pan_r + kick + hat * 1.0

        # Smooth one-pole lowpass for warm non-fatiguing voice bed
        lp_l += alpha * (mix_l - lp_l)
        lp_r += alpha * (mix_r - lp_r)
        left[i] = lp_l + kick * 0.45 + hat * 0.45
        right[i] = lp_r + kick * 0.45 + hat * 0.45

    return _write_stereo_wav(out_wav, left, right)


def generate_sfx_pack(sfx_dir: Path) -> dict[str, Path]:
    """Generate 4 crisp copyright-free stereo SFX cues."""
    sfx_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(101)
    paths: dict[str, Path] = {}

    # 1. whoosh (0.42s) — chapter transition air sweep
    n = int(SR * 0.42)
    l_buf, r_buf = [0.0] * n, [0.0] * n
    lp = 0.0
    for i in range(n):
        u = i / n
        env = math.sin(math.pi * u) ** 1.6
        a = 0.03 + 0.25 * math.sin(math.pi * u)
        ns = rng.uniform(-1.0, 1.0)
        lp += a * (ns - lp)
        sw = math.sin(TWO_PI * (140.0 - 75.0 * u) * (i / SR)) * 0.08 * env
        l_buf[i] = (lp * 0.50 * env + sw) * (1.0 - 0.35 * u)
        r_buf[i] = (lp * 0.50 * env + sw) * (0.65 + 0.35 * u)
    paths["whoosh"] = _write_stereo_wav(sfx_dir / "whoosh.wav", l_buf, r_buf)

    # 2. pop (0.12s) — reveal / stat emphasis
    n = int(SR * 0.12)
    l_buf, r_buf = [0.0] * n, [0.0] * n
    for i in range(n):
        t = i / SR
        u = i / n
        freq = 320.0 + 360.0 * math.exp(-u * 14.0)
        sig = math.sin(TWO_PI * freq * t) * math.exp(-u * 18.0) * 0.36
        l_buf[i] = sig
        r_buf[i] = sig
    paths["pop"] = _write_stereo_wav(sfx_dir / "pop.wav", l_buf, r_buf)

    # 3. key_blip (0.06s) — code/terminal reveal tick
    n = int(SR * 0.06)
    l_buf, r_buf = [0.0] * n, [0.0] * n
    for i in range(n):
        t = i / SR
        u = i / n
        sig = (math.sin(TWO_PI * 1120.0 * t) * 0.12 + rng.uniform(-0.08, 0.08)) * math.exp(-u * 26.0)
        l_buf[i] = sig
        r_buf[i] = sig
    paths["key_blip"] = _write_stereo_wav(sfx_dir / "key_blip.wav", l_buf, r_buf)

    # 4. sting (0.55s) — punchline / warning bass drop + soft bell
    n = int(SR * 0.55)
    l_buf, r_buf = [0.0] * n, [0.0] * n
    for i in range(n):
        t = i / SR
        u = i / n
        sub = math.sin(TWO_PI * (120.0 - 72.0 * u) * t) * math.exp(-u * 5.2) * 0.38
        bell = math.sin(TWO_PI * 523.25 * t) * math.exp(-u * 8.0) * 0.09
        l_buf[i] = sub + bell * 0.9
        r_buf[i] = sub + bell * 1.1
    paths["sting"] = _write_stereo_wav(sfx_dir / "sting.wav", l_buf, r_buf)

    return paths
