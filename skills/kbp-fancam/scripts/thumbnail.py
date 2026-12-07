#!/usr/bin/env python3
"""YouTube thumbnail generator for the kbp-fancam tool.

  thumbnail.py candidates <folder> [--count 12]
  thumbnail.py build <folder> --pick N --title "..." --subtitle "..." [options]

Re-creates the hand-made cover template in code: a 16:9 crop of a portrait
video frame, a mild colour grade, a lavender rounded frame, a big title and a
smaller subtitle (Chalkboard, lavender fill, dark-grey inner stroke, white
outer outline, thin black edge).

Run with the skill's venv: .venv/bin/python scripts/thumbnail.py ...
Needs: pillow, numpy, opencv-python-headless (4.x, for Haar fallback), and on
macOS pyobjc-framework-Vision (+ Quartz) for the better face/eye detector.
"""
import argparse
import concurrent.futures as cf
import json
import math
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont

W, H = 1920, 1080

# --------------------------------------------------------------------------
# Template measurements (from the PSD layer exports and the finished cover)
# --------------------------------------------------------------------------
TPL = {
    "frame": {
        "outer": (47, 44, 1872, 1037),   # [x0,y0,x1,y1) outer edge of the ring
        "stroke": 7,
        "radius": 102,                   # outer corner radius
        "color": (205, 153, 236),
    },
    "title": {
        "size": 150, "x": 135, "baseline": 845,
        "fill": (220, 166, 250),
    },
    "subtitle": {
        "size": 75, "x": 131.5, "baseline": 970,
        "fill": (234, 205, 250),
    },
    # stroke widths measured on the cover at 150 px / 75 px: constant, so they
    # are scaled by size / ref size only when the text is shrunk to fit.
    "grey": (80, 79, 80), "grey_w": 5.8,
    "white_w": 12.0,                     # white outline, outside the grey stroke
    "black_w": 2.0,                      # thin black edge outside the white
    # template gap from the frame's inner edge to the title's outermost edge
    "left_gap": 68,
}

FONT_CANDIDATES = [
    ("/System/Library/Fonts/Supplemental/Chalkboard.ttc", 0),
    ("/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf", 0),
    ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0),
]
LABEL_FONTS = [
    ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0),
    ("/System/Library/Fonts/Helvetica.ttc", 1),
]

# face placement in the 16:9 crop, taken from the finished cover (Vision box centre)
FACE_TARGET = (0.453, 0.39)

FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".mkv")


def die(msg):
    print("error: " + msg, file=sys.stderr)
    sys.exit(1)


def load_font(size, candidates=FONT_CANDIDATES):
    for path, idx in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, int(round(size)), index=idx)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=int(size))
    except Exception:
        return ImageFont.load_default()


# --------------------------------------------------------------------------
# Face detection (Apple Vision if available, Haar cascades otherwise)
# --------------------------------------------------------------------------
class FaceFinder:
    def __init__(self):
        self.kind = None
        try:
            import Vision  # noqa
            from Foundation import NSData  # noqa
            self.Vision, self.NSData = Vision, NSData
            self.kind = "vision"
        except Exception:
            import cv2
            base = cv2.data.haarcascades
            self.casc = [cv2.CascadeClassifier(base + "haarcascade_frontalface_alt2.xml"),
                         cv2.CascadeClassifier(base + "haarcascade_frontalface_default.xml")]
            if not hasattr(cv2, "CascadeClassifier") or self.casc[0].empty():
                die("no face detector available (install pyobjc-framework-Vision or opencv 4.x)")
            self.kind = "haar"

    def detect(self, bgr):
        """Return [{x,y,w,h,eyes}] in pixel coords of bgr (eyes: open ratio or None)."""
        return self._vision(bgr) if self.kind == "vision" else self._haar(bgr)

    def _vision(self, bgr):
        import cv2
        Hh, Ww = bgr.shape[:2]
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
        data = self.NSData.dataWithBytes_length_(buf.tobytes(), len(buf))
        handler = self.Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        req = self.Vision.VNDetectFaceLandmarksRequest.alloc().init()
        req.setUsesCPUOnly_(True)  # the GPU/ANE path crashes in some sandboxes
        handler.performRequests_error_([req], None)
        out = []
        for o in req.results() or []:
            bb = o.boundingBox()
            w, h = bb.size.width * Ww, bb.size.height * Hh
            x, y = bb.origin.x * Ww, Hh - (bb.origin.y + bb.size.height) * Hh
            ratios = []
            try:
                lm = o.landmarks()
                for eye in (lm.leftEye(), lm.rightEye()):
                    if eye is None:
                        continue
                    pts = eye.normalizedPoints()
                    p = np.array([[pts[i].x, pts[i].y] for i in range(eye.pointCount())])
                    dx = p[:, 0].max() - p[:, 0].min()
                    if dx > 1e-6:
                        ratios.append((p[:, 1].max() - p[:, 1].min()) / dx)
            except Exception:
                pass
            out.append({"x": float(x), "y": float(y), "w": float(w), "h": float(h),
                        "eyes": float(np.mean(ratios)) if ratios else None})
        return out

    def _haar(self, bgr):
        import cv2
        g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        mn = max(24, int(min(g.shape) * 0.04))
        for c in self.casc:
            r = c.detectMultiScale(g, 1.1, 5, minSize=(mn, mn))
            if len(r):
                return [{"x": float(x), "y": float(y), "w": float(w), "h": float(h), "eyes": None}
                        for x, y, w, h in r]
        return []


def pick_performer(faces, frame_w):
    """The performer is one person, usually centred: favour big and central."""
    best, bs = None, -1
    for f in faces:
        cx = (f["x"] + f["w"] / 2) / frame_w
        s = f["w"] * (1.0 - 0.7 * min(1.0, abs(cx - 0.5) * 2))
        if s > bs:
            best, bs = f, s
    return best


# --------------------------------------------------------------------------
# Video helpers
# --------------------------------------------------------------------------
def probe(path):
    """Displayed (rotation-aware) size and duration."""
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height:stream_side_data=rotation:format=duration",
                        "-of", "json", path], capture_output=True, text=True)
    j = json.loads(r.stdout or "{}")
    st = (j.get("streams") or [{}])[0]
    w, h = int(st.get("width", 0)), int(st.get("height", 0))
    rot = 0
    for sd in st.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if abs(rot) % 180 == 90:
        w, h = h, w
    return w, h, float(j.get("format", {}).get("duration", 0) or 0)


def list_clips(folder):
    names = sorted(n for n in os.listdir(folder)
                   if n.lower().endswith(VIDEO_EXT) and not n.startswith("."))
    return names


def clip_spans(folder, names):
    """[(name, start, end)] limited to each clip's music span (whole clip if unknown)."""
    cuts = {}
    cp = os.path.join(folder, "_fancam", "cuts.json")
    if os.path.exists(cp):
        try:
            for f in json.load(open(cp)).get("files", []):
                cuts[f["file"]] = f
        except Exception as e:
            print("warning: could not read cuts.json (%s); using whole clips" % e)
    spans = []
    for n in names:
        _, _, dur = probe(os.path.join(folder, n))
        c = cuts.get(n)
        s, e = 0.0, dur
        if c and c.get("music_start") is not None and c.get("music_end") is not None:
            s, e = float(c["music_start"]), float(c["music_end"])
        s, e = s + 0.5, e - 0.5
        if e - s > 2:
            spans.append((n, s, min(e, dur)))
    return spans


def _frame_to_gray_var(gray):
    import cv2
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def scan_clip(job):
    """Worker: decode keyframes of a span at low res, score cheaply, find faces."""
    import cv2
    path, t0, t1, step, scan_w, idx = job
    w, h, _ = probe(path)
    sw = scan_w
    sh = int(round(h * sw / w / 2.0)) * 2
    fb = sw * sh * 3
    log = tempfile.NamedTemporaryFile(prefix="thumbscan_", suffix=".log", delete=False)
    cmd = [FFMPEG, "-v", "info", "-nostdin", "-skip_frame", "nokey", "-ss", "%.3f" % t0,
           "-t", "%.3f" % (t1 - t0), "-i", path, "-fps_mode", "passthrough",
           "-vf", "scale=%d:%d,showinfo" % (sw, sh), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log)
    frames = []
    ff = FaceFinder()
    n = 0
    while True:
        buf = p.stdout.read(fb)
        if len(buf) < fb:
            break
        if n % step == 0:
            rgb = np.frombuffer(buf, np.uint8).reshape(sh, sw, 3)
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            rec = {"idx": n, "sharp_g": _frame_to_gray_var(gray), "face": None}
            faces = ff.detect(bgr)
            f = pick_performer(faces, sw) if faces else None
            if f:
                x0, y0 = max(0, int(f["x"])), max(0, int(f["y"]))
                x1, y1 = min(sw, int(f["x"] + f["w"])), min(sh, int(f["y"] + f["h"]))
                if x1 - x0 > 8 and y1 - y0 > 8:
                    crop = gray[y0:y1, x0:x1]
                    crop = cv2.resize(crop, (96, 96), interpolation=cv2.INTER_AREA)
                    f["sharp"] = _frame_to_gray_var(crop)
                    f["luma"] = float(gray[y0:y1, x0:x1].mean())
                    f["fw"] = float(f["w"]) / sw
                    f["cx"] = float(f["x"] + f["w"] / 2) / sw
                    f["scan"] = (sw, sh)
                    rec["face"] = f
            rec["nfaces"] = len(faces)
            frames.append(rec)
        n += 1
    p.stdout.close()
    p.wait()
    times = []
    try:
        txt = open(log.name, errors="ignore").read()
        times = [float(m) for m in re.findall(r"pts_time:\s*([0-9.]+)", txt)]
    finally:
        log.close()
        os.unlink(log.name)
    for r in frames:
        i = r["idx"]
        r["time"] = round(t0 + (times[i] if i < len(times) else 0.0), 3)
        r["clip"] = idx
    return frames


def grab_full(path, t, size):
    """One full-resolution frame (rotation applied) as an RGB PIL image."""
    w, h = size
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", "%.3f" % t, "-i", path, "-frames:v", "1",
           "-vf", "format=rgb24", "-f", "rawvideo", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if len(r.stdout) < w * h * 3:
        raise RuntimeError("could not extract frame at %.2fs from %s" % (t, path))
    return Image.fromarray(np.frombuffer(r.stdout[: w * h * 3], np.uint8).reshape(h, w, 3))


# --------------------------------------------------------------------------
# Crop proposal
# --------------------------------------------------------------------------
def propose_crop(fw, fh, face=None, zoom=1.0, shift=(0.0, 0.0)):
    """16:9 crop box (x, y, w, h) in source-frame pixels.

    face: dict(x,y,w,h) in source pixels or None.
    shift: (dx, dy) in OUTPUT pixels (1920x1080): positive moves the picture
    content right / down, i.e. the crop window moves the other way.
    """
    if fw / fh >= 16 / 9:
        ch, cw = fh, fh * 16 / 9
    else:
        cw, ch = fw, fw * 9 / 16
    zoom = max(1.0, float(zoom))
    cw, ch = cw / zoom, ch / zoom
    if face:
        fcx, fcy = face["x"] + face["w"] / 2, face["y"] + face["h"] / 2
        x = fcx - FACE_TARGET[0] * cw
        y = fcy - FACE_TARGET[1] * ch
    else:  # no face: centred horizontally, upper part of the frame
        x = (fw - cw) / 2
        y = 0.12 * (fh - ch) if fh > ch else 0
    k = cw / W
    x -= shift[0] * k
    y -= shift[1] * k
    x = min(max(0.0, x), fw - cw)
    y = min(max(0.0, y), fh - ch)
    return (x, y, cw, ch)


def crop_to_canvas(img, box):
    x, y, cw, ch = box
    return img.resize((W, H), Image.LANCZOS, box=(x, y, x + cw, y + ch))


# --------------------------------------------------------------------------
# Grade
# --------------------------------------------------------------------------
GRADE = {"brightness": 0.045, "contrast": 0.07, "lift": 0.02,
         "mid_shift": (0.012, 0.0, -0.010)}  # warm midtones, like the PSD's colour balance


def apply_grade(img):
    a = np.asarray(img, dtype=np.float32) / 255.0
    a = (a - 0.5) * (1 + GRADE["contrast"]) + 0.5 + GRADE["brightness"]
    a = a * (1 - GRADE["lift"]) + GRADE["lift"]
    w = 4 * np.clip(a, 0, 1) * (1 - np.clip(a, 0, 1))
    a = a + w * np.array(GRADE["mid_shift"], np.float32)
    return Image.fromarray((np.clip(a, 0, 1) * 255 + 0.5).astype(np.uint8))


# --------------------------------------------------------------------------
# Frame and text layers
# --------------------------------------------------------------------------
def frame_layer():
    f = TPL["frame"]
    ss = 4
    x0, y0, x1, y1 = f["outer"]
    im = Image.new("L", (W * ss, H * ss), 0)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((x0 * ss, y0 * ss, x1 * ss - 1, y1 * ss - 1), radius=f["radius"] * ss, fill=255)
    s = f["stroke"]
    d.rounded_rectangle(((x0 + s) * ss, (y0 + s) * ss, (x1 - s) * ss - 1, (y1 - s) * ss - 1),
                        radius=(f["radius"] - s) * ss, fill=0)
    alpha = im.resize((W, H), Image.BOX)
    layer = Image.new("RGBA", (W, H), f["color"] + (0,))
    layer.putalpha(alpha)
    return layer


def text_width(text, size):
    f = load_font(size)
    bb = f.getbbox(text, anchor="ls")
    return bb[2] - bb[0], bb[0]


def fit_size(text, ref_size, x_origin):
    """Largest integer size <= ref_size whose outlined text stays inside the frame."""
    fr = TPL["frame"]
    inner_right = fr["outer"][2] - fr["stroke"]
    limit_right = inner_right - TPL["left_gap"]          # outermost edge allowed
    for size in range(int(ref_size), 11, -1):
        s = size / ref_size
        ext = (TPL["grey_w"] + TPL["white_w"] + TPL["black_w"]) * s
        wd, left = text_width(text, size)
        if x_origin + left + wd + ext <= limit_right:
            return size
    return 12


def text_layer(text, spec, ref_size):
    """Outlined text as a full-canvas RGBA layer. Returns (layer, size_used)."""
    import cv2
    size = fit_size(text, ref_size, spec["x"])
    s = size / ref_size
    gh = TPL["grey_w"] * s          # grey stroke sits OUTSIDE the glyph (fill = bare glyph)
    rw = gh + TPL["white_w"] * s
    rb = rw + TPL["black_w"] * s
    ss = 4
    font = load_font(size * ss)
    pad = int(math.ceil(rb)) + 6
    bb = font.getbbox(text, anchor="ls")
    gx0 = int(math.floor(spec["x"] + bb[0] / ss)) - pad
    gx1 = int(math.ceil(spec["x"] + bb[2] / ss)) + pad
    gy0 = int(math.floor(spec["baseline"] + bb[1] / ss)) - pad
    gy1 = int(math.ceil(spec["baseline"] + bb[3] / ss)) + pad
    w, h = (gx1 - gx0) * ss, (gy1 - gy0) * ss
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).text(((spec["x"] - gx0) * ss, (spec["baseline"] - gy0) * ss), text,
                           font=font, fill=255, anchor="ls")
    inside = (np.asarray(m) >= 128).astype(np.uint8)
    d_in = cv2.distanceTransform(inside, cv2.DIST_L2, 5)
    d_out = cv2.distanceTransform(1 - inside, cv2.DIST_L2, 5)
    d = (np.where(inside > 0, -(d_in - 0.5), d_out - 0.5)) / ss          # px, + outside
    rgb = np.zeros((h, w, 3), np.float32)
    rgb[:] = 0
    rgb[d <= rw] = (255, 255, 255)
    rgb[d <= gh] = TPL["grey"]
    rgb[d <= 0] = spec["fill"]
    alpha = (d <= rb).astype(np.float32)
    pm = rgb * alpha[..., None]
    pm = cv2.resize(pm, (w // ss, h // ss), interpolation=cv2.INTER_AREA)
    al = cv2.resize(alpha, (w // ss, h // ss), interpolation=cv2.INTER_AREA)
    col = np.where(al[..., None] > 1e-4, pm / np.maximum(al[..., None], 1e-4), 0)
    small = np.dstack([np.clip(col, 0, 255), np.clip(al * 255, 0, 255)]).astype(np.uint8)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    layer.paste(Image.fromarray(small), (gx0, gy0))
    return layer, size


def compose(photo, title, subtitle, grade=True):
    img = apply_grade(photo) if grade else photo
    img = img.convert("RGBA")
    info = {}
    if title:
        lay, info["title_size"] = text_layer(title, TPL["title"], TPL["title"]["size"])
        img = Image.alpha_composite(img, lay)
    if subtitle:
        lay, info["subtitle_size"] = text_layer(subtitle, TPL["subtitle"], TPL["subtitle"]["size"])
        img = Image.alpha_composite(img, lay)
    img = Image.alpha_composite(img, frame_layer())
    return img.convert("RGB"), info


def save_jpeg(img, path, limit=2_000_000):
    prof = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    for q in range(95, 55, -3):
        img.save(path, "JPEG", quality=q, subsampling=0, optimize=True, icc_profile=prof)
        if os.path.getsize(path) < limit:
            return q, os.path.getsize(path)
    return q, os.path.getsize(path)


# --------------------------------------------------------------------------
# candidates
# --------------------------------------------------------------------------
def pct_rank(vals):
    vals = np.asarray(vals, float)
    if len(vals) == 0:
        return vals
    order = vals.argsort().argsort()
    return order / max(1, len(vals) - 1)


def score_frames(frames):
    face_fr = [f for f in frames if f["face"]]
    sp = dict(zip(map(id, face_fr), pct_rank([f["face"]["sharp"] for f in face_fr])))
    gp = dict(zip(map(id, frames), pct_rank([f["sharp_g"] for f in frames])))
    for f in frames:
        if not f["face"]:
            f["score"] = round(0.2 * gp[id(f)], 4)
            continue
        fc = f["face"]
        eyes = fc.get("eyes")
        eyes_s = 0.6 if eyes is None else float(np.clip((eyes - 0.12) / (0.30 - 0.12), 0, 1))
        size_s = float(np.clip(fc["fw"] / 0.18, 0, 1))
        cen_s = float(np.clip(1 - abs(fc["cx"] - 0.5) * 2, 0, 1))
        luma_pen = 0.0 if 50 <= fc["luma"] <= 215 else 0.15
        f["score"] = round(0.3 + 0.40 * sp[id(f)] + 0.25 * eyes_s + 0.20 * size_s
                           + 0.10 * cen_s + 0.05 * gp[id(f)] - luma_pen, 4)
        f["eyes_open"] = None if eyes is None else round(eyes_s, 2)


def select_diverse(frames, spans, count):
    total = sum(e - s for _, s, e in spans)
    quota = [max(1, int(round(count * (e - s) / total))) for _, s, e in spans]
    while sum(quota) > count:
        quota[int(np.argmax(quota))] -= 1
    while sum(quota) < count:
        quota[int(np.argmin([q / (e - s) for q, (_, s, e) in zip(quota, spans)]))] += 1
    chosen = []

    def take(pool, n, gap):
        got = []
        for f in sorted(pool, key=lambda r: -r["score"]):
            if len(got) >= n:
                break
            if all(abs(f["time"] - g["time"]) >= gap for g in got):
                got.append(f)
        return got

    for ci, (name, s, e) in enumerate(spans):
        pool = [f for f in frames if f["clip"] == ci]
        gap = max(4.0, 0.5 * (e - s) / max(1, quota[ci]))
        chosen += take(pool, quota[ci], gap)
    # top up (a clip with too few usable frames) with the best remaining anywhere
    if len(chosen) < count:
        rest = [f for f in frames if f not in chosen]
        for f in sorted(rest, key=lambda r: -r["score"]):
            if len(chosen) >= count:
                break
            if all(not (f["clip"] == g["clip"] and abs(f["time"] - g["time"]) < 4.0) for g in chosen):
                chosen.append(f)
    return sorted(chosen, key=lambda r: (r["clip"], r["time"]))


def label_font(size):
    return load_font(size, LABEL_FONTS)


def draw_outlined(draw, xy, text, font, fill, outline, width):
    x, y = xy
    for dx in range(-width, width + 1):
        for dy in range(-width, width + 1):
            if dx * dx + dy * dy <= width * width:
                draw.text((x + dx, y + dy), text, font=font, fill=outline)
    draw.text(xy, text, font=font, fill=fill)


def contact_sheet(items, path):
    n = len(items)
    cols = 4 if n > 6 else 3
    rows = int(math.ceil(n / cols))
    tw, th, gap = 640, 360, 10
    sheet = Image.new("RGB", (cols * tw + (cols + 1) * gap, rows * th + (rows + 1) * gap), (24, 24, 28))
    big, small = label_font(104), label_font(24)
    for i, it in enumerate(items):
        img = Image.open(it["_path"]).convert("RGB")
        box = tuple(it["crop"])
        tile = img.resize((tw, th), Image.LANCZOS, box=(box[0], box[1], box[0] + box[2], box[1] + box[3]))
        d = ImageDraw.Draw(tile)
        num = "%d" % it["n"]
        draw_outlined(d, (14, 0), num, big, (255, 255, 255), (0, 0, 0), 6)
        lab = "%s  %s" % (it["file"].rsplit(".", 1)[0][-4:], fmt_t(it["time"]))
        draw_outlined(d, (12, th - 34), lab, small, (255, 255, 255), (0, 0, 0), 2)
        x = gap + (i % cols) * (tw + gap)
        y = gap + (i // cols) * (th + gap)
        sheet.paste(tile, (x, y))
    sheet.save(path, "JPEG", quality=90)


def fmt_t(t):
    return "%d:%04.1f" % (int(t // 60), t % 60)


def cmd_candidates(a):
    t_start = time.time()
    folder = os.path.abspath(a.folder)
    if not os.path.isdir(folder):
        die("not a folder: " + folder)
    names = list_clips(folder)
    if not names:
        die("no video files in " + folder)
    spans = clip_spans(folder, names)
    if not spans:
        die("no usable span in any clip")
    jobs = [(os.path.join(folder, n), s, e, a.step, a.scan_width, i) for i, (n, s, e) in enumerate(spans)]
    ctx = mp.get_context("spawn")
    frames = []
    with cf.ProcessPoolExecutor(max_workers=min(len(jobs), os.cpu_count() or 2), mp_context=ctx) as ex:
        for res in ex.map(scan_clip, jobs):
            frames += res
    print("scanned %d frames in %.1fs" % (len(frames), time.time() - t_start))
    if not frames:
        die("no frames decoded")
    score_frames(frames)
    chosen = select_diverse(frames, spans, a.count)

    out = os.path.join(folder, "_fancam", "thumb_candidates")
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        if re.match(r"^\d+\.jpg$", f):
            os.unlink(os.path.join(out, f))

    ff = FaceFinder()
    import cv2
    sizes = {}
    items = []

    def full(c):
        name = spans[c["clip"]][0]
        path = os.path.join(folder, name)
        if name not in sizes:
            sizes[name] = probe(path)[:2]
        return name, path, grab_full(path, c["time"], sizes[name])

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        grabbed = list(ex.map(full, chosen))
    for n, (c, (name, path, img)) in enumerate(zip(chosen, grabbed), 1):
        fw, fh = img.size
        face = None
        # refine the face box on a ~1080 wide copy of the winner
        sc = 1080.0 / fw
        small = img.resize((1080, int(round(fh * sc))), Image.LANCZOS)
        faces = ff.detect(cv2.cvtColor(np.asarray(small), cv2.COLOR_RGB2BGR))
        if faces:
            f = pick_performer(faces, 1080)
            face = {"x": f["x"] / sc, "y": f["y"] / sc, "w": f["w"] / sc, "h": f["h"] / sc}
            eyes = f.get("eyes")
        elif c["face"]:
            f, (sw_, sh_) = c["face"], c["face"]["scan"]
            k = fw / sw_
            face = {"x": f["x"] * k, "y": f["y"] * k, "w": f["w"] * k, "h": f["h"] * k}
            eyes = f.get("eyes")
        else:
            eyes = None
        crop = propose_crop(fw, fh, face)
        p = os.path.join(out, "%02d.jpg" % n)
        img.save(p, "JPEG", quality=95, subsampling=0)
        items.append({
            "n": n, "image": "thumb_candidates/%02d.jpg" % n, "file": name, "time": c["time"],
            "score": c["score"], "sharpness": round(c["face"]["sharp"], 1) if c["face"] else None,
            "eyes_ratio": None if eyes is None else round(eyes, 3),
            "face": None if not face else {k: round(v, 1) for k, v in face.items()},
            "crop": [round(v, 1) for v in crop], "frame_size": [fw, fh], "_path": p,
        })
    contact_sheet(items, os.path.join(folder, "_fancam", "thumb_candidates.jpg"))
    for it in items:
        it.pop("_path")
    json.dump({"version": 1, "detector": ff.kind, "candidates": items},
              open(os.path.join(out, "candidates.json"), "w"), indent=2)
    print("%d candidates -> %s" % (len(items), out))
    print("contact sheet -> " + os.path.join(folder, "_fancam", "thumb_candidates.jpg"))
    print("done in %.1fs" % (time.time() - t_start))


# --------------------------------------------------------------------------
# build
# --------------------------------------------------------------------------
def cmd_build(a):
    folder = os.path.abspath(a.folder)
    fan = os.path.join(folder, "_fancam")
    face = None
    if a.image:
        if not os.path.exists(a.image):
            die("image not found: " + a.image)
        img = Image.open(a.image).convert("RGB")
        try:
            import cv2
            ff = FaceFinder()
            sc = min(1.0, 1080.0 / img.size[0])
            small = img.resize((int(img.size[0] * sc), int(img.size[1] * sc)), Image.LANCZOS)
            faces = ff.detect(cv2.cvtColor(np.asarray(small), cv2.COLOR_RGB2BGR))
            if faces:
                f = pick_performer(faces, small.size[0])
                face = {k: f[k] / sc for k in ("x", "y", "w", "h")}
        except SystemExit:
            pass
    else:
        if a.pick is None:
            die("give --pick N (a candidate number) or --image PATH")
        cj = os.path.join(fan, "thumb_candidates", "candidates.json")
        if not os.path.exists(cj):
            die("run `candidates` first (missing %s)" % cj)
        items = {c["n"]: c for c in json.load(open(cj))["candidates"]}
        if a.pick not in items:
            die("no candidate %d (have %s)" % (a.pick, sorted(items)))
        it = items[a.pick]
        img = Image.open(os.path.join(fan, it["image"])).convert("RGB")
        face = it["face"]
    box = propose_crop(img.size[0], img.size[1], face, a.zoom, (a.shift_x, a.shift_y))
    photo = crop_to_canvas(img, box)
    out, info = compose(photo, a.title, a.subtitle, grade=(a.grade == "on"))
    os.makedirs(fan, exist_ok=True)
    dest = a.output or os.path.join(fan, "thumbnail.jpg")
    q, size = save_jpeg(out, dest)
    print("crop box (x,y,w,h in source px): %s  face: %s" % ([round(v) for v in box], "yes" if face else "none (fallback)"))
    print("title size %s, subtitle size %s" % (info.get("title_size"), info.get("subtitle_size")))
    print("%s  quality %d  %.2f MB" % (dest, q, size / 1e6))


def main():
    ap = argparse.ArgumentParser(description="Fancam YouTube thumbnail generator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("candidates", help="find and crop good thumbnail frames")
    c.add_argument("folder")
    c.add_argument("--count", type=int, default=12)
    c.add_argument("--step", type=int, default=2, help="score every Nth keyframe (~0.5 s each)")
    c.add_argument("--scan-width", type=int, default=540, help="width of the downscaled scoring frames")
    b = sub.add_parser("build", help="compose the thumbnail")
    b.add_argument("folder")
    b.add_argument("--pick", type=int)
    b.add_argument("--title", default="")
    b.add_argument("--subtitle", default="")
    b.add_argument("--shift-x", type=float, default=0.0,
                   help="move the picture right (+) / left (-), in 1920x1080 output pixels")
    b.add_argument("--shift-y", type=float, default=0.0,
                   help="move the picture down (+) / up (-), in 1920x1080 output pixels")
    b.add_argument("--zoom", type=float, default=1.0, help=">1 crops tighter")
    b.add_argument("--grade", choices=["on", "off"], default="on")
    b.add_argument("--image", help="use this still instead of a candidate")
    b.add_argument("--output", help="write here instead of <folder>/_fancam/thumbnail.jpg")
    a = ap.parse_args()
    if a.cmd == "candidates":
        cmd_candidates(a)
    else:
        cmd_build(a)


if __name__ == "__main__":
    main()
