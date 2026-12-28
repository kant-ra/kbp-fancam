#!/usr/bin/env python3
"""fancam.py - tools for turning audience-filmed concert clips into a fancam.

Subcommands
  detect <folder> [--songs-per-file 1,2,1,1]
      Find where the music starts and ends in every clip (step 1).
      Writes <folder>/_fancam/{cuts.json, plots/, preview/}.

  settings show | settings set key=value [key=value ...] | settings reset
      Render settings, stored in ../settings.json (defaults live in code).
  render <folder> [--dry-run]
      Cut one segment per song (quiet gaps between songs are removed), fade through black between segments, join, and write
      "<who> - <event>.<ext>", timestamps.txt and render.json into <folder>/_fancam/.
      Needs <folder>/_fancam/cuts.json (from detect) and <folder>/_fancam/job.json:
        {"who": "Artist name", "event": "Event name",
         "files": [{"file": "4T8A0040.MP4", "songs": ["Song A", "Song B"]}, ...]}
      "files" must list exactly the files of cuts.json, in the same order, with one
      title per song in that file's cuts.json "songs" list.

Stabilization (setting stabilize_percent, 0-100, default 15, 0 = off): libvidstab two-pass per segment using the
ffmpeg-full build; transforms are cached in <folder>/_fancam/stab/. Needs /opt/homebrew/opt/ffmpeg-full.

The thumbnail step plugs in by adding a function and one line in SUBCOMMANDS below.

Run with the skill venv:
  /Users/kantra/.claude/skills/kbp-fancam/.venv/bin/python fancam.py detect <folder>
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import shutil
from concurrent.futures import ThreadPoolExecutor

FFMPEG = "/opt/homebrew/bin/ffmpeg"
FFPROBE = "/opt/homebrew/bin/ffprobe"
# libvidstab is only in this second build (the default ffmpeg has none); used only when stabilize_percent > 0
FFMPEG_FULL = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mts", ".mkv"}

# ---- detection parameters (see report; tuned on the 4 test clips) ----------
SR = 4000                 # analysis sample rate (Hz)
NFFT, HOP = 256, 128      # 64 ms window, 32 ms hop at 4 kHz
BASS_LO, BASS_HI = 40, 160
SMOOTH_S = 2.0            # median smoothing for the state decision
HYST_DB = 2.0             # Schmitt trigger half-width around the threshold
MIN_GAP_S = 5.0           # a non-music run shorter than this is bridged
MIN_MUSIC_S = 8.0         # a music run shorter than this is dropped
MIN_SPLIT_GAP_S = 5.0     # shortest gap eligible as a song boundary
MIN_CONTRAST_DB = 8.0     # below this the clip has no usable music/non-music split


# ---------------------------------------------------------------- utilities
def list_videos(folder):
    names = []
    for n in os.listdir(folder):
        p = os.path.join(folder, n)
        if not os.path.isfile(p) or n.startswith((".", "_")):
            continue
        if os.path.splitext(n)[1].lower() in VIDEO_EXT:
            names.append(n)
    return sorted(names, key=lambda s: s.lower())


def probe_duration(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def decode_audio(path, wav):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", path, "-vn", "-ac", "1", "-ar", str(SR),
                    "-c:a", "pcm_s16le", wav], check=True)


def has_audio(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", path], capture_output=True, text=True)
    return bool(out.stdout.strip())


def fallback_res(duration, note):
    """Whole clip treated as one stretch of music (nothing usable to detect)."""
    return {"cls": None, "marks": [], "gaps": [], "chosen": [], "music_start": 0.0, "music_end": float(duration),
            "songs": [{"start": 0.0, "end": float(duration)}], "starts_mid": True, "ends_mid": True,
            "confidence": "low", "notes": note, "fallback": True}


def r2(x):
    return round(float(x), 2)


# ----------------------------------------------------------------- features
def features(wav):
    """Return dict: t (frame centre times), bass (dB), beat (periodicity 0..1, per 0.5 s), bt."""
    import numpy as np
    import scipy.io.wavfile as wf
    import scipy.signal as sg
    sr, x = wf.read(wav)
    x = x.astype(np.float32) / 32768.0
    if len(x) < sr * 1.0:
        raise ValueError("clip shorter than 1 s")
    f, t, S = sg.stft(x, sr, nperseg=NFFT, noverlap=NFFT - HOP, boundary=None, padded=False)
    P = np.abs(S) ** 2
    bass_p = P[(f >= BASS_LO) & (f < BASS_HI)].sum(0)
    bass = 10 * np.log10(bass_p + 1e-12)
    # second cue: periodicity of the low-frequency onset envelope (beat), 6 s windows
    low = P[(f >= BASS_LO) & (f < 400)].sum(0)
    env = np.log(low + 1e-10)
    ons = np.maximum(np.diff(env), 0.0)
    hop = HOP / sr
    W, step = int(6 / hop), int(0.5 / hop)
    lo_l, hi_l = int(0.3 / hop), int(1.0 / hop)
    beat, bt = [], []
    for a in range(0, max(1, len(ons) - W), step):
        seg = ons[a:a + W]
        seg = seg - seg.mean()
        ac = np.correlate(seg, seg, "full")[len(seg) - 1:]
        ac = ac / (ac[0] + 1e-9)
        beat.append(ac[lo_l:hi_l].max())
        bt.append((a + W / 2) * hop)
    return {"t": t, "bass": bass, "beat": np.array(beat), "bt": np.array(bt), "hop": hop}


# ---------------------------------------------------------------- detection
def two_means(v, iters=50):
    import numpy as np
    lo, hi = np.percentile(v, 5), np.percentile(v, 75)
    for _ in range(iters):
        thr = (lo + hi) / 2
        a, b = v[v < thr], v[v >= thr]
        if len(a) == 0 or len(b) == 0:
            break
        nlo, nhi = a.mean(), b.mean()
        if abs(nlo - lo) + abs(nhi - hi) < 1e-4:
            break
        lo, hi = nlo, nhi
    return lo, hi


def runs(mask):
    """Yield (state, start_idx, end_idx_exclusive) for a boolean array."""
    out, s = [], 0
    for i in range(1, len(mask) + 1):
        if i == len(mask) or mask[i] != mask[s]:
            out.append((bool(mask[s]), s, i))
            s = i
    return out


def classify(feat):
    """Frame-wise music state with hysteresis and duration filters."""
    import numpy as np
    from scipy.ndimage import median_filter
    bass, hop = feat["bass"], feat["hop"]
    sm = median_filter(bass, size=int(SMOOTH_S / hop) | 1, mode="nearest")
    lo, hi = two_means(sm)
    thr = (lo + hi) / 2
    # Schmitt trigger
    state = np.zeros(len(sm), bool)
    cur = sm[0] > thr
    for i, v in enumerate(sm):
        if cur and v < thr - HYST_DB:
            cur = False
        elif (not cur) and v > thr + HYST_DB:
            cur = True
        state[i] = cur
    # bridge short non-music, then drop short music
    for _ in range(2):
        for st, a, b in runs(state):
            if not st and (b - a) * hop < MIN_GAP_S and a > 0 and b < len(state):
                state[a:b] = True
        for st, a, b in runs(state):
            if st and (b - a) * hop < MIN_MUSIC_S:
                state[a:b] = False
    return {"sm": sm, "lo": lo, "hi": hi, "thr": thr, "state": state}


def refine_edge(feat, cls, idx, rising):
    """Move a coarse edge (frame idx) to where a lightly smoothed curve crosses the threshold."""
    import numpy as np
    from scipy.ndimage import median_filter
    hop = feat["hop"]
    fine = median_filter(feat["bass"], size=int(0.4 / hop) | 1, mode="nearest")
    a, b = max(0, idx - int(4 / hop)), min(len(fine), idx + int(4 / hop))
    seg = fine[a:b] > cls["thr"]
    if rising:   # first frame of the final sustained 'above' stretch
        best = None
        for st, x, y in runs(seg):
            if st and (y - x) * hop >= 0.8:
                best = x if best is None or abs(a + x - idx) < abs(a + best - idx) else best
        return (a + best) if best is not None else idx
    best = None
    for st, x, y in runs(seg):
        if st and (y - x) * hop >= 0.8:
            best = y if best is None or abs(a + y - idx) < abs(a + best - idx) else best
    return (a + best) if best is not None else idx


def edge_quality(feat, cls, t_edge, rising):
    """(contrast_dB, transition_width_s) of the music/non-music edge at time t_edge."""
    import numpy as np
    from scipy.ndimage import median_filter
    t, hop = feat["t"], feat["hop"]
    fine = median_filter(feat["bass"], size=int(0.3 / hop) | 1, mode="nearest")
    i = int(round(t_edge / hop))
    n = len(fine)
    k3 = int(3 / hop)
    if rising:
        out_seg = fine[max(0, i - int(0.5 / hop) - k3):max(1, i - int(0.5 / hop))]
        in_seg = fine[min(n - 1, i + int(1 / hop)):min(n, i + int(1 / hop) + k3)]
    else:
        in_seg = fine[max(0, i - int(1 / hop) - k3):max(1, i - int(1 / hop))]
        out_seg = fine[min(n - 1, i + int(0.5 / hop)):min(n, i + int(0.5 / hop) + k3)]
    if len(in_seg) == 0 or len(out_seg) == 0:
        return 0.0, 99.0
    c_in, c_out = float(np.median(in_seg)), float(np.median(out_seg))
    c = c_in - c_out
    a, b = max(0, i - int(4 / hop)), min(n, i + int(4 / hop))
    w = fine[a:b]
    l20, l80 = c_out + 0.2 * c, c_out + 0.8 * c
    if c <= 0:
        return c, 99.0
    if rising:
        i20 = np.argmax(w >= l20) if (w >= l20).any() else None
        i80 = np.argmax(w >= l80) if (w >= l80).any() else None
    else:
        i20 = len(w) - 1 - np.argmax(w[::-1] >= l20) if (w >= l20).any() else None
        i80 = len(w) - 1 - np.argmax(w[::-1] >= l80) if (w >= l80).any() else None
    if i20 is None or i80 is None:
        return c, 99.0
    return c, abs(i80 - i20) * hop


def rank(c, w):
    if c >= 12 and w <= 2.5:
        return 2
    if c >= MIN_CONTRAST_DB and w <= 6:
        return 1
    return 0


LEVELS = ["low", "medium", "high"]


def beat_support(feat, t0, t1):
    import numpy as np
    m = (feat["bt"] >= t0) & (feat["bt"] <= t1)
    return float(np.median(feat["beat"][m])) if m.any() else float("nan")


def detect_file(feat, duration, n_songs):
    import numpy as np
    hop = feat["hop"]
    cls = classify(feat)
    state = cls["state"]
    notes = []
    res = {"cls": cls, "marks": [], "gaps": []}
    contrast_global = cls["hi"] - cls["lo"]
    segs = [(a, b) for st, a, b in runs(state) if st]
    if not segs or contrast_global < MIN_CONTRAST_DB:
        fb = fallback_res(duration, f"No usable music/non-music split (bass levels {cls['lo']:.0f} vs {cls['hi']:.0f} dB, "
                          f"contrast {contrast_global:.1f} dB): whole clip kept as music. It is either all music or all "
                          f"noise; check by ear." + (f" Asked for {n_songs} songs but cannot split." if n_songs > 1 else ""))
        fb["cls"] = cls
        return fb
    first_a, last_b = segs[0][0], segs[-1][1]
    n = len(state)
    one_s = int(1 / hop)
    starts_mid = bool(state[min(n - 1, one_s)]) and first_a == 0
    ends_mid = bool(state[max(0, n - 1 - one_s)]) and last_b == n

    # boundaries (seconds)
    ms_idx = 0 if starts_mid else refine_edge(feat, cls, first_a, True)
    me_idx = (n - 1) if ends_mid else refine_edge(feat, cls, last_b, False)
    music_start = 0.0 if starts_mid else ms_idx * hop
    music_end = duration if ends_mid else me_idx * hop
    music_end = min(music_end, duration)

    # internal gaps inside the music span
    gaps = []
    for (a0, b0), (a1, b1) in zip(segs[:-1], segs[1:]):
        g0 = refine_edge(feat, cls, b0, False) * hop
        g1 = refine_edge(feat, cls, a1, True) * hop
        if g1 - g0 >= MIN_SPLIT_GAP_S:
            depth = float(np.median(feat["bass"][int(g0 / hop):int(g1 / hop)]))
            level = float(np.median(feat["bass"][max(0, int((g0 - 5) / hop)):int(g0 / hop)]))
            gaps.append({"start": g0, "end": g1, "len": g1 - g0, "depth_db": level - depth})
    for g in gaps:
        g["score"] = g["len"] * max(g["depth_db"], 1.0) / 10.0
    gaps_sorted = sorted(gaps, key=lambda g: -g["score"])
    chosen = sorted(gaps_sorted[:max(0, n_songs - 1)], key=lambda g: g["start"])
    unchosen = [g for g in gaps if g not in chosen]
    songs, cur = [], music_start
    for g in chosen:
        songs.append({"start": cur, "end": g["start"]})
        cur = g["end"]
    songs.append({"start": cur, "end": music_end})
    res.update(music_start=music_start, music_end=music_end, songs=songs, starts_mid=starts_mid,
               ends_mid=ends_mid, gaps=gaps, chosen=chosen)

    if len(chosen) < n_songs - 1:
        notes.append(f"asked for {n_songs} songs but only {len(chosen) + 1} could be separated "
                     f"(no more gaps >= {MIN_SPLIT_GAP_S:.0f} s)")

    # per-edge quality
    edges = []
    if not starts_mid:
        edges.append(("music_start", music_start, True))
    if not ends_mid:
        edges.append(("music_end", music_end, False))
    for g in chosen:
        edges.append(("song_end", g["start"], False))
        edges.append(("song_start", g["end"], True))
    ranks, parts = [], []
    for name, te, rising in edges:
        c, w = edge_quality(feat, cls, te, rising)
        r = rank(c, w)
        ranks.append(r)
        parts.append(f"{name} {te:.1f}s: {c:.0f} dB step over {w:.1f}s")
    level = min(ranks) if ranks else 0
    if starts_mid:
        notes.append("music already playing in the first second (start mark is the file start, not a real onset)")
    if ends_mid:
        notes.append("music still playing in the last second (end mark is the file end, not a real stop)")
    # second cue: beat periodicity inside music vs outside, as support only
    inside = beat_support(feat, music_start, music_end)
    notes.append(f"bass {cls['lo']:.0f}/{cls['hi']:.0f} dB (non-music/music), beat score in music {inside:.2f}")
    notes.extend(parts)
    ambiguous = [g for g in unchosen if g["len"] >= 8.0]
    if ambiguous:
        level = min(level, 1)
        notes.append("unused dips inside the span treated as part of the music: " +
                     ", ".join(f"{g['start']:.1f}-{g['end']:.1f}s" for g in ambiguous) +
                     " (a break inside one song, or a song boundary? check by ear or pass --songs-per-file)")
    res.update(confidence=LEVELS[level], notes="; ".join(notes))
    return res


# -------------------------------------------------------------------- plots
def make_plot(path, name, feat, duration, res, n_songs):
    import numpy as np
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    cls = res["cls"]
    t = feat["t"]
    fig, ax = plt.subplots(2, 1, figsize=(16, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1.3]})
    a = ax[0]
    a.plot(t, feat["bass"], color="#9ecae1", lw=0.5, label=f"bass {BASS_LO}-{BASS_HI} Hz (dB)")
    a.plot(t, cls["sm"], color="#08519c", lw=1.4, label=f"median-smoothed ({SMOOTH_S:.0f} s)")
    a.axhline(cls["thr"], color="orange", ls="--", lw=1.2, label=f"threshold {cls['thr']:.1f} dB (midpoint of {cls['lo']:.0f}/{cls['hi']:.0f})")
    st = cls["state"]
    for s_, i0, i1 in runs(st):
        if s_:
            a.axvspan(i0 * feat["hop"], i1 * feat["hop"], color="#31a354", alpha=0.10)
    ymin, ymax = a.get_ylim()
    if res["music_start"] is not None:
        a.axvline(res["music_start"], color="green", lw=2, label=f"music_start {res['music_start']:.2f}s")
        a.axvline(res["music_end"], color="red", lw=2, label=f"music_end {res['music_end']:.2f}s")
        for g in res.get("chosen", []):
            a.axvline(g["start"], color="purple", ls="--", lw=1.5)
            a.axvline(g["end"], color="purple", ls="--", lw=1.5, label="song boundary")
        for g in res.get("gaps", []):
            if g not in res.get("chosen", []):
                a.axvspan(g["start"], g["end"], color="red", alpha=0.12)
    a.set_ylabel("dB")
    a.set_title(f"{name}  ({duration:.1f}s)  confidence={res['confidence']}  songs={n_songs}  "
                "[green shading = music state, red shading = unused internal gap]")
    a.legend(loc="lower right", fontsize=8, ncol=2)
    a.grid(alpha=0.3)
    b = ax[1]
    b.plot(feat["bt"], feat["beat"], color="#756bb1", lw=1)
    b.set_ylabel("beat periodicity\n(support cue)")
    b.set_xlabel("seconds from start of file")
    b.set_xticks(np.arange(0, duration + 1, 10))
    b.set_xlim(0, duration)
    b.grid(alpha=0.3)
    if res["music_start"] is not None:
        b.axvline(res["music_start"], color="green", lw=2)
        b.axvline(res["music_end"], color="red", lw=2)
    plt.tight_layout()
    fig.savefig(path, dpi=80)
    plt.close(fig)


# ----------------------------------------------------------------- previews
def make_preview(src, out, cut, duration, marker_len=0.5, win=5.0):
    start = max(0.0, cut - win)
    end = min(duration, cut + win)
    rel = cut - start
    box = (f"drawbox=x=0:y=0:w=iw:h=ih:color=red@0.9:t=28:"
           f"enable='between(t,{rel:.3f},{rel + marker_len:.3f})'")
    vf = f"scale=540:-2,{box}"
    cmd = [FFMPEG, "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", src,
           "-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", "1500k", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True)


# ------------------------------------------------------------------- detect
def cmd_detect(args):
    t_run = time.time()
    folder = os.path.abspath(args.folder)
    names = list_videos(folder)
    if not names:
        sys.exit(f"no video files in {folder}")
    counts = [1] * len(names)
    if args.songs_per_file:
        try:
            given = [int(x) for x in args.songs_per_file.split(",") if x.strip()]
        except ValueError:
            sys.exit("--songs-per-file must be comma-separated integers, e.g. 1,2,1,1")
        if len(given) != len(names):
            print(f"warning: --songs-per-file has {len(given)} values for {len(names)} files; "
                  f"missing ones default to 1, extras ignored", file=sys.stderr)
        for i, v in enumerate(given[:len(names)]):
            counts[i] = max(1, v)
    out_dir = os.path.join(folder, "_fancam")
    os.makedirs(os.path.join(out_dir, "plots"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "preview"), exist_ok=True)
    cp = os.path.join(out_dir, "cuts.json")
    if os.path.exists(cp):
        bk = os.path.join(out_dir, "cuts.backup-" + time.strftime("%Y%m%d-%H%M%S") + ".json")
        shutil.copy2(cp, bk)
        print(f"existing cuts.json backed up to {bk}", flush=True)
    tmp = tempfile.mkdtemp(prefix="fancam_")
    try:
        paths = [os.path.join(folder, n) for n in names]
        wavs = [os.path.join(tmp, f"{i}.wav") for i in range(len(names))]
        print(f"decoding audio for {len(names)} files ...", flush=True)

        def prep(a):
            path, wav = a
            try:
                if not has_audio(path):
                    return "no audio"
                decode_audio(path, wav)
                return None
            except Exception as e:
                return f"could not decode audio ({type(e).__name__})"
        with ThreadPoolExecutor(max_workers=4) as ex:
            prep_err = list(ex.map(prep, zip(paths, wavs)))
        t_decode = time.time() - t_run
        files_out, results = [], []
        for n, p, w, k, perr in zip(names, paths, wavs, counts, prep_err):
            f, res, dur = None, None, None
            try:
                dur = probe_duration(p)
            except Exception:
                dur = 0.0
            try:
                if perr:
                    res = fallback_res(dur, f"{perr}: whole clip kept, nothing to detect.")
                else:
                    f = features(w)
                    res = detect_file(f, dur, k)
            except Exception as e:
                f = None
                res = fallback_res(dur, f"clip too short or unreadable for analysis ({type(e).__name__}): "
                                        f"whole clip kept, check by ear.")
            results.append((n, p, dur, f, k, res))
            if f is not None and res.get("cls") is not None:
                try:
                    make_plot(os.path.join(out_dir, "plots", os.path.splitext(n)[0] + ".png"), n, f, dur, res, k)
                except Exception as e:
                    res["notes"] += f"; plot failed ({type(e).__name__})"
            files_out.append({
                "file": n, "duration": r2(dur),
                "music_start": None if res["music_start"] is None else r2(res["music_start"]),
                "music_end": None if res["music_end"] is None else r2(res["music_end"]),
                "songs": [{"start": r2(s["start"]), "end": r2(s["end"])} for s in res["songs"]],
                "starts_mid_music": res["starts_mid"], "ends_mid_music": res["ends_mid"],
                "confidence": res["confidence"], "notes": res["notes"],
                "internal_gaps": [{"start": r2(g["start"]), "end": r2(g["end"])} for g in res.get("gaps", [])],
            })
            print(f"  {n}: {res['music_start']} -> {res['music_end']}  [{res['confidence']}]", flush=True)
        # previews (parallel; hardware encoder)
        jobs = []
        for n, p, dur, f, k, res in results:
            if res["music_start"] is None or res.get("fallback") or dur <= 0:
                continue
            base = os.path.splitext(n)[0]
            jobs.append((p, os.path.join(out_dir, "preview", base + "_start.mp4"), res["music_start"], dur))
            jobs.append((p, os.path.join(out_dir, "preview", base + "_end.mp4"), res["music_end"], dur))

        def prev(j):
            try:
                make_preview(*j)
            except Exception as e:
                print(f"  preview failed for {os.path.basename(j[1])}: {type(e).__name__}", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(prev, jobs))
        with open(os.path.join(out_dir, "cuts.json"), "w") as fh:
            json.dump({"version": 1, "folder": folder, "files": files_out}, fh, indent=2)
        total = time.time() - t_run
        print(f"wrote {os.path.join(out_dir, 'cuts.json')}")
        print(f"total run time {total:.1f}s (audio decode {t_decode:.1f}s)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ----------------------------------------------------------------- settings
from fractions import Fraction
import re
import math

SETTINGS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.json")
DEFAULTS = {
    "container": "mp4", "video_codec": "hevc", "video_bitrate_mbps": 20, "audio_bitrate_kbps": 320,
    "resolution": "source", "fps": "source", "encoder": "hardware",
    "head_pad_seconds": 1.0, "tail_pad_seconds": 3.0, "transition_seconds": 1.0,
    "fade_in_at_start": True, "fade_out_at_end": True,
    "stabilize_percent": 15,
    # read by the skill and by youtube.py, not by the render itself
    "youtube_auto_upload": False, "youtube_privacy": "private",
}


def _num(v, lo, hi, integer=False):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"must be a number, got {v!r}")
    if not (lo <= x <= hi) or math.isnan(x):
        raise ValueError(f"must be between {lo} and {hi}, got {v!r}")
    return int(x) if integer else x


def _bool(v):
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in ("true", "yes", "on", "1"):
        return True
    if t in ("false", "no", "off", "0"):
        return False
    raise ValueError(f"must be true or false, got {v!r}")


def _choice(*opts):
    def f(v):
        t = str(v).strip().lower()
        if t not in opts:
            raise ValueError(f"must be one of {'|'.join(opts)}, got {v!r}")
        return t
    return f


def _fps(v):
    t = str(v).strip().lower()
    if t == "source":
        return t
    return _num(t, 1, 240)


VALIDATORS = {
    "container": _choice("mp4", "mov"), "video_codec": _choice("h264", "hevc", "prores"),
    "video_bitrate_mbps": lambda v: _num(v, 0.5, 1000), "audio_bitrate_kbps": lambda v: _num(v, 32, 576, True),
    "resolution": _choice("source", "1080p", "1440p", "2160p"), "fps": _fps,
    "encoder": _choice("hardware", "software"),
    "head_pad_seconds": lambda v: _num(v, 0, 600), "tail_pad_seconds": lambda v: _num(v, 0, 600),
    "transition_seconds": lambda v: _num(v, 0, 30),
    "fade_in_at_start": _bool, "fade_out_at_end": _bool,
    "stabilize_percent": lambda v: (lambda x: int(x) if x == int(x) else x)(_num(v, 0, 100)),
    "youtube_auto_upload": _bool, "youtube_privacy": _choice("private", "unlisted", "public"),
}


def load_settings():
    cur = dict(DEFAULTS)
    if os.path.exists(SETTINGS_PATH):
        try:
            saved = json.load(open(SETTINGS_PATH))
        except Exception as e:
            sys.exit(f"cannot read {SETTINGS_PATH}: {e} (run 'settings reset' to fix)")
        for k, v in saved.items():
            if k in VALIDATORS:
                try:
                    cur[k] = VALIDATORS[k](v)
                except ValueError:
                    pass
    return cur


def combo_error(S):
    if S["video_codec"] == "prores" and S["container"] == "mp4":
        return ("video_codec=prores cannot go in an mp4 container; set container=mov as well "
                "(e.g. settings set video_codec=prores container=mov)")
    return None


def fmt_val(v):
    return str(v).lower() if isinstance(v, bool) else str(v)


def cmd_settings(args):
    act = args.action
    if act == "show":
        cur = load_settings()
        for k in DEFAULTS:
            mark = "" if cur[k] == DEFAULTS[k] else f"   (default {fmt_val(DEFAULTS[k])})"
            print(f"{k} = {fmt_val(cur[k])}{mark}")
        print(f"[{SETTINGS_PATH}{'' if os.path.exists(SETTINGS_PATH) else ' - not created yet, using defaults'}]")
        # not a setting: the channel uploads are locked to (set by youtube.py auth)
        ch = os.path.expanduser("~/.config/kbp-fancam/channel.json")
        try:
            c = json.load(open(ch, encoding="utf-8"))
            print(f"youtube channel = {c.get('title', '?')} ({c['channel_id']})   [locked in {ch}]")
        except (OSError, ValueError, KeyError):
            print("youtube channel = none yet (run youtube.py auth)")
    elif act == "reset":
        if os.path.exists(SETTINGS_PATH):
            os.remove(SETTINGS_PATH)
        print("settings reset to defaults")
    elif act == "set":
        if not args.pairs:
            sys.exit("usage: settings set key=value [key=value ...]")
        cur, errs = load_settings(), []
        for pr in args.pairs:
            if "=" not in pr:
                errs.append(f"'{pr}' is not key=value")
                continue
            k, v = pr.split("=", 1)
            k = k.strip()
            if k not in VALIDATORS:
                errs.append(f"unknown setting '{k}'. Valid keys: {', '.join(DEFAULTS)}")
                continue
            try:
                cur[k] = VALIDATORS[k](v)
            except ValueError as e:
                errs.append(f"{k}: {e}")
        if not errs and combo_error(cur):
            errs.append(combo_error(cur))
        if errs:
            sys.exit("settings not changed:\n  " + "\n  ".join(errs))
        with open(SETTINGS_PATH, "w") as fh:
            json.dump(cur, fh, indent=2)
        print("saved:")
        for pr in args.pairs:
            k = pr.split("=", 1)[0].strip()
            print(f"  {k} = {fmt_val(cur[k])}")
    else:
        sys.exit("settings: use show | set key=value ... | reset")


# ------------------------------------------------------------------- render
STD_RATES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
             Fraction(50), Fraction(60000, 1001), Fraction(60)]


def snap_rate(fr, tol=0.01):
    """Nearest standard frame rate if within tol (relative), else None."""
    if not fr or float(fr) <= 0:
        return None
    best = min(STD_RATES, key=lambda x: abs(float(x) - float(fr)))
    return best if abs(float(best) - float(fr)) / float(best) <= tol else None


def _frac(txt):
    try:
        f = Fraction(txt)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def probe_stream_info(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError("ffprobe could not read the file")
    d = json.loads(out.stdout)
    vs = [x for x in d.get("streams", []) if x.get("codec_type") == "video"]
    if not vs:
        raise RuntimeError("no video stream")
    st = vs[0]
    au = [x for x in d.get("streams", []) if x.get("codec_type") == "audio"]
    fmt = d.get("format", {})
    rot = 0
    for sd in st.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(round(float(sd["rotation"])))
    sar = Fraction(1)
    sr_txt = st.get("sample_aspect_ratio", "1:1")
    if sr_txt and sr_txt not in ("0:1", "N/A"):
        sar = _frac(sr_txt.replace(":", "/")) or Fraction(1)
    w, h = st["width"], st["height"]
    rotated = abs(rot) % 180 == 90
    if sar != 1:
        if rotated:
            h = int(round(h * float(sar)))
        else:
            w = int(round(w * float(sar)))
    if rotated:
        w, h = h, w
    avg, nom = _frac(st.get("avg_frame_rate")), _frac(st.get("r_frame_rate"))
    fps = snap_rate(avg) or snap_rate(nom) or nom or avg or Fraction(25)
    fstart = float(fmt.get("start_time") or 0)
    vstart = float(st.get("start_time") or fstart)
    vdur = float(st.get("duration") or fmt.get("duration") or 0)
    hdr = (st.get("color_transfer") in ("arib-std-b67", "smpte2084") or st.get("color_primaries") == "bt2020")
    return {"w": w, "h": h, "fps": fps, "sar": float(sar), "rotated": rotated,
            "matrix": st.get("color_space") or ("bt709" if min(w, h) >= 720 else "bt601"),
            "v_end": vstart - fstart + vdur, "has_audio": bool(au), "hdr": hdr}


def sanitize(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return name


def fmt_ts(sec, hours):
    sec = int(math.floor(sec + 1e-6))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if hours else f"{m + h * 60}:{s:02d}"


def fnum(x):
    return f"{x:.6f}".rstrip("0").rstrip(".") or "0"


def load_job(folder, cuts):
    jp = os.path.join(folder, "_fancam", "job.json")
    if not os.path.exists(jp):
        sys.exit(f"missing {jp}. Schema: {{\"who\": str, \"event\": str, \"files\": [{{\"file\": str, \"songs\": [str, ...]}}]}}")
    try:
        job = json.load(open(jp))
    except Exception as e:
        sys.exit(f"cannot read {jp}: {e}")
    for k in ("who", "event", "files"):
        if k not in job:
            sys.exit(f"job.json is missing '{k}'")
    cf = cuts["files"]
    jf = job["files"]
    if [x.get("file") for x in jf] != [c["file"] for c in cf]:
        sys.exit("job.json files do not match cuts.json.\n  cuts.json: " + ", ".join(c["file"] for c in cf) +
                 "\n  job.json : " + ", ".join(str(x.get("file")) for x in jf))
    missing = [c["file"] for c in cf if not os.path.isfile(os.path.join(folder, c["file"]))]
    if missing:
        sys.exit("listed in cuts.json but missing from the folder: " + ", ".join(missing) +
                 " (re-run detect or restore the files)")
    for x, c in zip(jf, cf):
        if len(x.get("songs", [])) != len(c["songs"]):
            sys.exit(f"{c['file']}: job.json has {len(x.get('songs', []))} song title(s) but cuts.json has "
                     f"{len(c['songs'])} song(s)")
    for c in cf:
        if c["music_start"] is None or c["music_end"] is None or not c["songs"]:
            sys.exit(f"{c['file']}: no music_start/music_end/songs in cuts.json; fix cuts.json first")
        prev_end = 0.0
        for j, sg in enumerate(c["songs"], 1):
            a, b = sg.get("start"), sg.get("end")
            if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
                sys.exit(f"{c['file']}: song {j} has no numeric start/end")
            if a >= b:
                sys.exit(f"{c['file']}: song {j} has start {a} >= end {b}")
            if a < 0 or b > c["duration"] + 0.05:
                sys.exit(f"{c['file']}: song {j} ({a}-{b}) is outside the clip (0-{c['duration']})")
            if a < prev_end - 1e-6:
                sys.exit(f"{c['file']}: song {j} starts at {a} before the previous song ends ({prev_end}); "
                         f"songs must be ascending and must not overlap")
            prev_end = b
    return job


def build_plan(folder, cuts, job, S):
    infos = []
    for c in cuts["files"]:
        try:
            infos.append(probe_stream_info(os.path.join(folder, c["file"])))
        except Exception as e:
            sys.exit(f"{c['file']}: cannot read ({e})")
    hdr = [c["file"] for c, i in zip(cuts["files"], infos) if i["hdr"]]
    if hdr:
        sys.exit("HDR clips are not supported yet (no tone mapping): " + ", ".join(hdr) +
                 ". Nothing was encoded.")
    first = infos[0]
    # output fps
    if S["fps"] == "source":
        fps = first["fps"]
    else:
        fps = snap_rate(Fraction(str(S["fps"])), tol=0.001) or Fraction(str(S["fps"])).limit_denominator(1001)
    # output size (displayed dims of clip 1, short side capped)
    w0, h0 = first["w"], first["h"]
    short = min(w0, h0)
    if S["resolution"] != "source":
        target = int(S["resolution"][:-1])
        if target < short:
            sc = target / short
            w0, h0 = w0 * sc, h0 * sc
    W, H = int(round(w0 / 2) * 2), int(round(h0 / 2) * 2)
    SR_ = 48000
    trans = S["transition_seconds"]
    half_f = int(round(trans / 2 * float(fps)))      # frames per half fade
    # one segment per song; quiet gaps between songs are cut out
    segs = []
    for c, info, jf in zip(cuts["files"], infos, job["files"]):
        sl = c["songs"]
        for j, sg in enumerate(sl):
            s_in = max(0.0, sg["start"] - S["head_pad_seconds"])
            s_out = min(c["duration"], info["v_end"], sg["end"] + S["tail_pad_seconds"])
            segs.append({"c": c, "info": info, "title": jf["songs"][j], "song": sg, "in": s_in, "out": s_out,
                         "first_in_file": j == 0, "last_in_file": j == len(sl) - 1})
    for a_, b_ in zip(segs[:-1], segs[1:]):
        if a_["c"] is b_["c"] and a_["out"] > b_["in"]:
            mid = (a_["song"]["end"] + b_["song"]["start"]) / 2
            a_["out"] = min(a_["out"], mid)
            b_["in"] = max(b_["in"], mid)
    n = len(segs)
    clips, off_f = [], 0
    for i, sg in enumerate(segs):
        c, info = sg["c"], sg["info"]
        in_f = int(round(sg["in"] * float(fps)))
        n_f = int(round(sg["out"] * float(fps))) - in_f
        if n_f <= 0:
            sys.exit(f"{c['file']}: empty trim range for '{sg['title']}'")
        t_in = float(Fraction(in_f) / fps)
        length = float(Fraction(n_f) / fps)
        fi = half_f if (i > 0 or S["fade_in_at_start"]) else 0
        fo = half_f if (i < n - 1 or S["fade_out_at_end"]) else 0
        if fi + fo > n_f:      # very short segment: shorten the fades to fit
            fi = min(fi, n_f // 2)
            fo = min(fo, n_f - fi)
        clips.append({"file": c["file"], "title": sg["title"], "in": round(t_in, 6), "out": round(t_in + length, 6),
                      "in_frame": in_f, "frames": n_f, "length": round(length, 6),
                      "offset": round(float(Fraction(off_f) / fps), 6), "offset_frame": off_f,
                      "fade_in_frames": fi, "fade_out_frames": fo, "matrix": info["matrix"],
                      "has_audio": info["has_audio"], "sar": info["sar"], "rotated": info["rotated"],
                      "src_size": f"{info['w']}x{info['h']}", "src_fps": float(info["fps"])})
        off_f += n_f
    total = float(Fraction(off_f) / fps)
    hours = total >= 3600
    lines = [f"[Fancam] {job['who']} - Full Stage @ {job['event']}", ""]
    stamps = []
    for clip in clips:
        stamps.append({"time": round(clip["offset"], 3), "title": clip["title"]})
        lines.append(f"{fmt_ts(clip['offset'], hours)}    {clip['title']}")
    tags = (job.get("hashtags") or "#" + re.sub(r"[^0-9A-Za-z]+", "", job["who"])).strip()
    lines += ["", tags]
    return {"fps": fps, "W": W, "H": H, "clips": clips, "total": total, "total_frames": off_f,
            "timestamps": "\n".join(lines) + "\n", "stamps": stamps, "SR": SR_}


def _input_args(folder, c):
    """Input options for one segment. Shared by the render and the stabilizer analysis so both decode the same frames."""
    return ["-ss", fnum(c["in"]), "-t", fnum(c["length"] + 0.5), "-i", os.path.join(folder, c["file"])]


def _vchain(src, c, plan, prores):
    """Video filter chain of one segment up to (not including) the fades: rotation/scale/pad/fps normalisation and the
    exact frame count. The one place this is defined; the render and the stabilizer analysis both call it."""
    W, H, fps = plan["W"], plan["H"], plan["fps"]
    fpsf = f"{fps.numerator}/{fps.denominator}"
    pix = "yuv422p10le" if prores else "yuv420p"
    mat = "bt709" if c["matrix"] in ("bt709", "unknown", "reserved") else ("bt601" if c["matrix"] in ("smpte170m", "bt470bg", "bt601") else "bt709")
    sq = ""
    if abs(c["sar"] - 1) > 1e-3:
        sq = (f"scale=iw:ih*{c['sar']:.6f}," if c["rotated"] else f"scale=iw*{c['sar']:.6f}:ih,") + "setsar=1,"
    return (f"[{src}]{sq}scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos"
            f":in_color_matrix={mat}:out_color_matrix=bt709:out_range=tv,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format={pix},"
            f"fps={fpsf}:start_time=0,tpad=stop=-1:stop_mode=clone,trim=end_frame={c['frames']},setpts=PTS-STARTPTS")


def _fesc(path):
    """Escape a path for use as a filter option value inside -filter_complex (option level, then graph level)."""
    t = path.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
    out = []
    for ch in t:
        out.append("\\" + ch if ch in "\\'[],;" else ch)
    return "".join(out)


def build_command(folder, plan, S, out_path, stab=None):
    """stab = {"bin": ffmpeg path, "smoothing": int, "trf": [path per clip]} to stabilize, else None (unchanged render)."""
    fps, SR_ = plan["fps"], plan["SR"]
    prores = S["video_codec"] == "prores"
    pix = "yuv422p10le" if prores else "yuv420p"
    cmd = [stab["bin"] if stab else FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error",
           "-progress", "pipe:1", "-nostats"]
    fc = []
    for i, c in enumerate(plan["clips"]):
        cmd += _input_args(folder, c)
        v = _vchain(f"{i}:v:0", c, plan, prores)
        if stab:
            if prores:      # libvidstab is 8-bit planar; do the conversion here, visibly, not by auto-inserted scaler
                v += ",format=yuv422p"
            v += (f",vidstabtransform@seg{i}=input={_fesc(stab['trf'][i])}:smoothing={stab['smoothing']}:optzoom=1:zoom=0"
                  f":interpol=bilinear:crop=keep:relative=1")
            if prores:
                v += f",format={pix}"
        if c["fade_in_frames"]:
            v += f",fade=t=in:s=0:n={c['fade_in_frames']}"
        if c["fade_out_frames"]:
            v += f",fade=t=out:s={c['frames'] - c['fade_out_frames']}:n={c['fade_out_frames']}"
        fc.append(v + f"[v{i}]")
        nsamp = int(round(c["frames"] / float(fps) * SR_))
        if c["has_audio"]:
            a = (f"[{i}:a:0]aresample={SR_}:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                 f"apad=whole_len={nsamp},atrim=end_sample={nsamp},asetpts=PTS-STARTPTS")
        else:
            a = f"anullsrc=r={SR_}:cl=stereo,atrim=end_sample={nsamp},asetpts=PTS-STARTPTS"
        if c["fade_in_frames"]:
            a += f",afade=t=in:st=0:d={fnum(c['fade_in_frames'] / float(fps))}"
        if c["fade_out_frames"]:
            d = c["fade_out_frames"] / float(fps)
            a += f",afade=t=out:st={fnum(c['frames'] / float(fps) - d)}:d={fnum(d)}"
        fc.append(a + f"[a{i}]")
    n = len(plan["clips"])
    fc.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vout][aout]")
    fpsf = f"{fps.numerator}/{fps.denominator}"
    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]"]
    hw = S["encoder"] == "hardware"
    if prores:
        cmd += ["-c:v", "prores_videotoolbox" if hw else "prores_ks", "-profile:v", "3"]
        cmd += ["-c:a", "pcm_s24le"] if S["container"] == "mov" else ["-c:a", "aac", "-b:a", f"{S['audio_bitrate_kbps']}k"]
    else:
        codec = {("h264", True): "h264_videotoolbox", ("hevc", True): "hevc_videotoolbox",
                 ("h264", False): "libx264", ("hevc", False): "libx265"}[(S["video_codec"], hw)]
        cmd += ["-c:v", codec, "-b:v", f"{fnum(S['video_bitrate_mbps'])}M"]
        if S["video_codec"] == "hevc":
            cmd += ["-tag:v", "hvc1"]
            if not hw:
                cmd += ["-x265-params", "log-level=error"]
        if hw:
            cmd += ["-allow_sw", "0"]
        cmd += ["-c:a", "aac", "-b:a", f"{S['audio_bitrate_kbps']}k"]
    cmd += ["-r", fpsf, "-fps_mode", "cfr", "-pix_fmt", pix, "-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-map_metadata", "-1"]
    if S["container"] == "mp4":
        cmd += ["-movflags", "+faststart"]
    cmd += [out_path]
    return cmd


# ---------------------------------------------------------------- stabilization
# libvidstab, two passes per segment.
#   shakiness 5   default; handheld at 4K 50 fps, 1-10 scale of how violent the shake is expected to be
#   accuracy 15   maximum (must be >= shakiness)
#   stepsize 6    default; search step in pixels around each measuring field
#   mincontrast 0.25  default; fields with less contrast are ignored (dark stage, flat curtains)
# vidstabdetect at the full 2160x3840 canvas runs at ~1 fps (hours for a fancam), so the analysis frames are
# box-downscaled to a ~540 px short side (about 70+ fps) and the measured field positions/vectors are scaled back up to
# the render canvas when the transforms are stored. The render pass always runs vidstabtransform at full canvas.
STAB_DETECT = {"shakiness": 5, "accuracy": 15, "stepsize": 6, "mincontrast": 0.25}
STAB_ANALYSIS_SHORT_SIDE = 540
STAB_SMOOTH_SECONDS = 2.0     # 100% = this many seconds of smoothing on each side of a frame
STAB_ZOOM = {"optzoom": 1, "zoom": 0, "interpol": "bilinear", "crop": "keep", "relative": 1}


def stab_smoothing(percent, fps):
    return max(1, int(round(percent / 100.0 * STAB_SMOOTH_SECONDS * float(fps))))


def stab_prepare(S):
    """Return the ffmpeg-full path and its version line, or exit before anything is done."""
    if not os.path.isfile(FFMPEG_FULL) or not os.access(FFMPEG_FULL, os.X_OK):
        sys.exit(f"stabilize_percent is {fmt_val(S['stabilize_percent'])} but ffmpeg-full is missing ({FFMPEG_FULL}).\n"
                 "Either install it:   brew install ffmpeg-full\n"
                 "or turn stabilization off:   settings set stabilize_percent=0\n"
                 "Nothing was done.")
    r = subprocess.run([FFMPEG_FULL, "-hide_banner", "-version"], capture_output=True, text=True)
    ver = (r.stdout.splitlines() or [""])[0]
    f = subprocess.run([FFMPEG_FULL, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    if "vidstabdetect" not in f or "vidstabtransform" not in f:
        sys.exit(f"{FFMPEG_FULL} has no vidstabdetect/vidstabtransform. Install the full build or "
                 "run 'settings set stabilize_percent=0'. Nothing was done.")
    return FFMPEG_FULL, ver


def stab_analysis_size(plan):
    """Size of the frames the detector sees: the canvas divided by an integer K so that the short side is ~540."""
    W, H = plan["W"], plan["H"]
    K = max(1, int(round(min(W, H) / STAB_ANALYSIS_SHORT_SIDE)))
    return K, max(2, W // K), max(2, H // K)


def _stab_detect_filter(trf, plan):
    K, aw, ah = stab_analysis_size(plan)
    opts = ":".join(f"{k}={v}" for k, v in STAB_DETECT.items())
    sc = f"scale={aw}:{ah}:flags=area," if K > 1 else ""
    return f"{sc}vidstabdetect={opts}:fileformat=1:result={_fesc(trf)}"


_LM = re.compile(r"\(LM (-?\d+) (-?\d+) (-?\d+) (-?\d+) (-?\d+) ")


def stab_rescale_trf(src, dst, plan):
    """Scale an analysis-resolution transforms file up to the render canvas (positions, sizes and vectors, in pixels)."""
    K, aw, ah = stab_analysis_size(plan)
    fx, fy = plan["W"] / aw, plan["H"] / ah

    def sub(m):
        dx, dy, x, y, sz = (int(g) for g in m.groups())
        return f"(LM {int(round(dx * fx))} {int(round(dy * fy))} {int(round(x * fx))} {int(round(y * fy))} {int(round(sz * fx))} "
    with open(src) as fi, open(dst, "w") as fo:
        for line in fi:
            fo.write(_LM.sub(sub, line) if line.startswith("Frame ") else line)
            if line.startswith("VID.STAB"):
                fo.write(f"# analysed at {aw}x{ah}, scaled x{fx:g},{fy:g} to canvas {plan['W']}x{plan['H']}\n")


def stab_key(folder, c, plan, S, ver):
    """Cache key: everything that changes the transforms. The chain string embeds canvas, fps, frame count, rotation,
    sar and colour matrix; the input args embed the in point; the source file's size+mtime guard against edits."""
    prores = S["video_codec"] == "prores"
    st = os.stat(os.path.join(folder, c["file"]))
    blob = json.dumps({"ffmpeg": ver, "input": _input_args(folder, c)[:-1] + [c["file"]],
                       "file": [c["file"], st.st_size, st.st_mtime_ns], "chain": _vchain("0:v:0", c, plan, prores),
                       "in_frame": c["in_frame"], "frames": c["frames"], "canvas": [plan["W"], plan["H"]],
                       "fps": f"{plan['fps'].numerator}/{plan['fps'].denominator}", "detect": STAB_DETECT,
                       "analysis": list(stab_analysis_size(plan))},
                      sort_keys=True)
    import hashlib
    return hashlib.sha1(blob.encode()).hexdigest()[:16], blob


def trf_frames(path):
    n = 0
    try:
        with open(path) as fh:
            for line in fh:
                if line.startswith("Frame "):
                    n += 1
    except OSError:
        return -1
    return n


def stab_paths(folder, plan, S, ver):
    d = os.path.join(folder, "_fancam", "stab")
    out = []
    for c in plan["clips"]:
        k, blob = stab_key(folder, c, plan, S, ver)
        out.append({"trf": os.path.join(d, f"{k}.trf"), "meta": os.path.join(d, f"{k}.json"), "key": k, "blob": blob})
    return d, out


def stab_cached(c, sp):
    """A cache entry is valid only if both files exist and the transforms hold exactly c['frames'] frames."""
    return os.path.exists(sp["meta"]) and trf_frames(sp["trf"]) == c["frames"]


def stab_analyse(folder, plan, S, ffbin, ver, sps, jobs=1):
    """Run vidstabdetect for every clip whose cache entry is missing. Same input args and same video chain as the render."""
    prores = S["video_codec"] == "prores"
    todo = [(i, c) for i, c in enumerate(plan["clips"]) if not stab_cached(c, sps[i])]
    if not todo:
        print("stabilize: all transforms cached, no analysis needed", file=sys.stderr, flush=True)
        return 0.0, 0
    os.makedirs(os.path.dirname(sps[0]["trf"]), exist_ok=True)
    total_s = sum(c["length"] for _, c in todo)
    total_f = sum(c["frames"] for _, c in todo)
    done = {"s": 0.0}
    t0 = time.time()
    lock = __import__("threading").Lock()
    state = {"last": -1}
    n_todo = len(todo)

    def one(k, i, c):
        sp = sps[i]
        part = sp["trf"] + ".partial"
        raw = sp["trf"] + ".raw"
        chain = _vchain("0:v:0", c, plan, prores) + "," + _stab_detect_filter(raw, plan) + "[o]"
        cmd = [ffbin, "-hide_banner", "-nostdin", "-y", "-v", "error", "-progress", "pipe:1", "-nostats"]
        cmd += _input_args(folder, c) + ["-filter_complex", chain, "-map", "[o]", "-an", "-f", "null", "-"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        errs = []
        th = __import__("threading").Thread(target=lambda: errs.extend(p.stderr.readlines()), daemon=True)
        th.start()
        prev = 0.0
        try:
            for line in p.stdout:
                if line.startswith("out_time_us="):
                    try:
                        t = min(int(line.split("=")[1]) / 1e6, c["length"])
                    except ValueError:
                        continue
                    with lock:
                        done["s"] += t - prev
                        prev = t
                        pct = min(100, int(done["s"] / total_s * 100))
                        if pct != state["last"]:
                            state["last"] = pct
                            el = time.time() - t0
                            fr = done["s"] * float(plan["fps"])
                            print(f"stabilize analysis {pct:3d}%  segment {k}/{n_todo}  {fr / max(el, 1e-6):5.1f} fps  "
                                  f"elapsed {el:5.0f}s", file=sys.stderr, flush=True)
        except BaseException:
            p.kill()
            p.wait()
            for f_ in (part, raw):
                if os.path.exists(f_):
                    os.remove(f_)
            raise
        rc = p.wait()
        th.join(timeout=2)
        if rc != 0:
            for f_ in (part, raw):
                if os.path.exists(f_):
                    os.remove(f_)
            sys.exit(f"stabilizer analysis failed for {c['file']} [{c['title']}]:\n" + "".join(errs))
        stab_rescale_trf(raw, part, plan)
        os.remove(raw)
        n = trf_frames(part)
        if n != c["frames"]:
            os.remove(part)
            sys.exit(f"stabilizer analysis for {c['file']} [{c['title']}] produced {n} frames, the render needs "
                     f"{c['frames']}. Nothing was rendered.")
        os.replace(part, sp["trf"])
        with open(sp["meta"], "w") as fh:
            json.dump({"key": sp["key"], "frames": c["frames"], "key_inputs": json.loads(sp["blob"])}, fh, indent=1)

    if jobs <= 1:
        for k, (i, c) in enumerate(todo, 1):
            one(k, i, c)
    else:
        with ThreadPoolExecutor(max_workers=jobs) as ex:
            list(ex.map(lambda kic: one(*kic), [(k, i, c) for k, (i, c) in enumerate(todo, 1)]))
    wall = time.time() - t0
    print(f"stabilize analysis done: {total_f} frames in {wall:.0f}s ({total_f / wall:.1f} fps)", file=sys.stderr, flush=True)
    return wall, total_f


def stab_zooms(folder, plan, S, stab, sps):
    """Zoom (percent) vidstabtransform chose per segment (static optimal zoom). The filter computes it when it opens the
    transforms file, so a 2-frame run of the same chain and options reports it; None where it cannot be read."""
    prores = S["video_codec"] == "prores"
    out = []
    for c, sp in zip(plan["clips"], sps):
        ia = _input_args(folder, c)
        ia[ia.index("-t") + 1] = "0.2"
        fc = (_vchain("0:v:0", c, plan, prores) + (",format=yuv422p" if prores else "") +
              f",vidstabtransform=input={_fesc(sp['trf'])}:smoothing={stab['smoothing']}:optzoom=1:zoom=0"
              f":interpol=bilinear:crop=keep:relative=1[o]")
        try:
            r = subprocess.run([stab["bin"], "-hide_banner", "-nostdin", "-y", "-v", "info"] + ia +
                               ["-filter_complex", fc, "-map", "[o]", "-frames:v", "2", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=300)
            m = re.search(r"Final zoom: ([-0-9.]+)", r.stderr)
            out.append(float(m.group(1)) if m else None)
        except Exception:
            out.append(None)
    return out


def pick_outputs(out_dir, base, ext):
    """First free "<base>[ (n)]" where the video, timestamps and render.json names are all unused."""
    k = 1
    while True:
        sfx = "" if k == 1 else f" ({k})"
        v = os.path.join(out_dir, f"{base}{sfx}.{ext}")
        t = os.path.join(out_dir, f"timestamps{sfx}.txt")
        r = os.path.join(out_dir, f"render{sfx}.json")
        if not (os.path.exists(v) or os.path.exists(t) or os.path.exists(r)):
            return v, t, r
        k += 1


def run_with_progress(cmd, total):
    t0 = time.time()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errs = []
    import threading
    th = threading.Thread(target=lambda: errs.extend(p.stderr.readlines()), daemon=True)
    th.start()
    last = -1
    try:
        _pump(p, total, t0, last)
    except BaseException:
        p.kill()
        p.wait()
        raise
    rc = p.wait()
    th.join(timeout=2)
    if rc != 0:
        sys.exit("ffmpeg failed:\n" + "".join(errs))
    return time.time() - t0


def _pump(p, total, t0, last):
    for line in p.stdout:
        if line.startswith("out_time_us="):
            try:
                t = int(line.split("=")[1]) / 1e6
            except ValueError:
                continue
            pct = min(100, int(t / total * 100))
            if pct != last:
                last = pct
                el = time.time() - t0
                print(f"render {pct:3d}%  {t:7.1f}/{total:.1f}s  elapsed {el:5.0f}s", file=sys.stderr, flush=True)


def cmd_render(args):
    folder = os.path.abspath(args.folder)
    cp = os.path.join(folder, "_fancam", "cuts.json")
    if not os.path.exists(cp):
        sys.exit(f"missing {cp}; run detect first")
    cuts = json.load(open(cp))
    S = load_settings()
    if combo_error(S):
        sys.exit(f"invalid settings in {SETTINGS_PATH}: {combo_error(S)}")
    pct = S["stabilize_percent"]
    ffbin, ffver = (stab_prepare(S) if pct > 0 else (FFMPEG, None))     # fail before doing any work
    job = load_job(folder, cuts)
    plan = build_plan(folder, cuts, job, S)
    ext = "mov" if S["container"] == "mov" else "mp4"
    base = sanitize(f"{job['who']} - {job['event']}") or "fancam"
    out_dir = os.path.join(folder, "_fancam")
    out_path, ts_path, rj_path = pick_outputs(out_dir, base, ext)
    tmp_path = os.path.join(out_dir, f".partial-{os.getpid()}.{ext}")
    stab, sps = None, None
    if pct > 0:
        smooth = stab_smoothing(pct, plan["fps"])
        _, sps = stab_paths(folder, plan, S, ffver)
        stab = {"bin": ffbin, "smoothing": smooth, "trf": [sp["trf"] for sp in sps]}
    cmd = build_command(folder, plan, S, out_path, stab)
    print(f"output   : {out_path}")
    print(f"canvas   : {plan['W']}x{plan['H']} @ {float(plan['fps']):.3f} fps, {S['video_codec']} "
          f"({S['encoder']}), {S['container']}")
    for c in plan["clips"]:
        print(f"  {c['file']} [{c['title']}]: in {c['in']:.3f}  out {c['out']:.3f}  len {c['length']:.3f}  "
              f"at {c['offset']:.3f}  fades in/out {c['fade_in_frames']}/{c['fade_out_frames']} frames")
    print(f"total    : {plan['total']:.3f} s ({plan['total_frames']} frames)")
    if stab:
        print(f"stabilize: {fmt_val(pct)}% -> smoothing {stab['smoothing']} frames each side, static optimal zoom, "
              f"bilinear; ffmpeg {ffbin} ({ffver})")
        for c, sp in zip(plan["clips"], sps):
            print(f"  transforms {os.path.relpath(sp['trf'], folder)}: "
                  f"{'cached, analysis skipped' if stab_cached(c, sp) else 'not cached, will be analysed'}")
    print("timestamps.txt:\n" + plan["timestamps"])
    print("ffmpeg   : " + " ".join(shlex_quote(x) for x in cmd))
    if args.dry_run:
        return
    run_cmd = cmd[:-1] + [tmp_path]
    an_wall, an_frames, zooms = 0.0, 0, None
    if stab:
        an_wall, an_frames = stab_analyse(folder, plan, S, ffbin, ffver, sps)
        for c, sp in zip(plan["clips"], sps):      # the guarantee: re-checked right before the render pass
            if not stab_cached(c, sp):
                sys.exit(f"transforms for {c['file']} [{c['title']}] do not hold {c['frames']} frames; not rendering")
    try:
        wall = run_with_progress(run_cmd, plan["total"])
        os.replace(tmp_path, out_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    if stab:
        zooms = stab_zooms(folder, plan, S, stab, sps)
    with open(ts_path, "w") as fh:
        fh.write(plan["timestamps"])
    rj = {"output": out_path, "timestamps": ts_path, "who": job["who"], "event": job["event"],
          "settings": S, "canvas": {"width": plan["W"], "height": plan["H"], "fps": float(plan["fps"])},
          "total_seconds": plan["total"], "total_frames": plan["total_frames"],
          "clips": plan["clips"], "timestamp_entries": plan["stamps"],
          "ffmpeg_command": cmd, "render_wall_seconds": round(wall, 1),
          "ffmpeg_binary": ffbin, "ffmpeg_version": ffver, "stabilize_percent": pct,
          "stabilize_smoothing_frames": stab["smoothing"] if stab else None}
    if stab:
        rj["stabilize"] = {"detect": STAB_DETECT, "transform": STAB_ZOOM, "analysis_wall_seconds": round(an_wall, 1),
                           "analysis_frames": an_frames,
                           "segments": [{"file": c["file"], "title": c["title"], "transforms": sp["trf"],
                                         "zoom_percent": (zooms[i] if zooms else None)}
                                        for i, (c, sp) in enumerate(zip(plan["clips"], sps))]}
    with open(rj_path, "w") as fh:
        json.dump(rj, fh, indent=2)
    print(f"done in {wall:.0f}s -> {out_path}")


def shlex_quote(x):
    import shlex
    return shlex.quote(x)


SUBCOMMANDS = {"detect": cmd_detect, "settings": cmd_settings, "render": cmd_render}   # add "thumbnail" here later


def main():
    ap = argparse.ArgumentParser(prog="fancam.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("detect", help="find where music starts/ends in each clip")
    d.add_argument("folder")
    d.add_argument("--songs-per-file", default="", help="comma list, e.g. 1,2,1,1 (default 1 each)")
    st = sub.add_parser("settings", help="show | set key=value ... | reset")
    st.add_argument("action", choices=["show", "set", "reset"])
    st.add_argument("pairs", nargs="*")
    r = sub.add_parser("render", help="trim, fade-join and encode the clips")
    r.add_argument("folder")
    r.add_argument("--dry-run", action="store_true", help="print the plan and command, do not encode")
    args = ap.parse_args()
    SUBCOMMANDS[args.cmd](args)


if __name__ == "__main__":
    main()
