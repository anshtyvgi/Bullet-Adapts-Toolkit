"""Video processing pipeline using FFmpeg for the Bullet Adapt Engine.

Performance-optimized:
- faster-whisper (CTranslate2) for 4-8x faster transcription
- FFmpeg sendcmd for face-tracking crop (no frame-by-frame Python)
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import os
import platform
import shutil
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger("adapt.processor")


def _detect_hw_encoder() -> str:
    """Pick the best available H.264 encoder for this platform."""
    if platform.system() == "Darwin":
        return HW_ENCODER
    for enc in ("h264_nvenc", "h264_amf", "h264_qsv"):
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "nullsrc",
                 "-c:v", enc, "-frames:v", "1", "-f", "null", "-"],
                capture_output=True, timeout=10,
            )
            if r.returncode == 0:
                return enc
        except Exception:
            continue
    return "libx264"


HW_ENCODER = _detect_hw_encoder()
logger.info("Selected H.264 encoder: %s", HW_ENCODER)

# --- Cancellation support ---
# Threads can register a "cancel key" (e.g. (ws_id, vid)). Any ffmpeg subprocess
# launched while a key is set is registered under that key. cancel_key() then
# terminates all live subprocesses for the given key, which makes the wrapping
# stage function raise and unwind cleanly.
_proc_local = threading.local()
_active_procs: dict[tuple, set] = {}
_active_lock = threading.Lock()
_cancelled_keys: set[tuple] = set()


def set_cancel_key(key: Optional[tuple]) -> None:
    _proc_local.key = key


def is_cancelled(key: tuple) -> bool:
    with _active_lock:
        return key in _cancelled_keys


def cancel_key(key: tuple) -> int:
    """Mark key cancelled and terminate any running ffmpeg subprocesses for it.
    Returns number of processes signaled."""
    with _active_lock:
        _cancelled_keys.add(key)
        procs = list(_active_procs.get(key, set()))
    n = 0
    for p in procs:
        try:
            p.terminate()
            n += 1
        except Exception:
            pass
    return n


def clear_cancel(key: tuple) -> None:
    with _active_lock:
        _cancelled_keys.discard(key)
        _active_procs.pop(key, None)

FORMATS: dict[str, dict[str, int]] = {
    "vertical": {"width": 1080, "height": 1920},
    "square": {"width": 1080, "height": 1080},
    "portrait_alt": {"width": 1200, "height": 1500},
    "landscape": {"width": 1920, "height": 1080},
}

CHIME_PATH = os.path.join(os.path.dirname(__file__), "assets", "chime.wav")
_MODELS_DIR = Path(__file__).parent / "models"
_DNN_NET = None  # module-level cache — loaded once


def _get_dnn_face_net():
    """Load OpenCV SSD ResNet10 face detector, downloading model files on first use."""
    global _DNN_NET
    if _DNN_NET is not None:
        return _DNN_NET
    import cv2
    import urllib.request

    _MODELS_DIR.mkdir(exist_ok=True)
    prototxt = _MODELS_DIR / "face_deploy.prototxt"
    caffemodel = _MODELS_DIR / "face_res10.caffemodel"

    if not prototxt.exists():
        logger.info("Downloading face detector prototxt (~3 KB)...")
        urllib.request.urlretrieve(
            "https://raw.githubusercontent.com/opencv/opencv/master/"
            "samples/dnn/face_detector/deploy.prototxt",
            prototxt,
        )
    if not caffemodel.exists():
        logger.info("Downloading face detector model (~10 MB)...")
        urllib.request.urlretrieve(
            "https://github.com/opencv/opencv_3rdparty/raw/"
            "dnn_samples_face_detector_20170830/"
            "res10_300x300_ssd_iter_140000.caffemodel",
            caffemodel,
        )
    _DNN_NET = cv2.dnn.readNetFromCaffe(str(prototxt), str(caffemodel))
    logger.info("OpenCV DNN face detector loaded")
    return _DNN_NET


def _dnn_detect(net, frame_bgr) -> list[tuple]:
    """Run SSD face detector on a BGR frame.
    Returns list of (confidence, x1_norm, y1_norm, x2_norm, y2_norm).
    Coordinates are normalised [0,1] relative to the ORIGINAL frame dimensions.
    """
    import cv2
    h, w = frame_bgr.shape[:2]
    blob = cv2.dnn.blobFromImage(
        cv2.resize(frame_bgr, (300, 300)), 1.0, (300, 300),
        (104.0, 177.0, 123.0), swapRB=False,
    )
    net.setInput(blob)
    out = net.forward()  # shape [1,1,N,7]
    results = []
    for i in range(out.shape[2]):
        conf = float(out[0, 0, i, 2])
        if conf < 0.45:
            continue
        x1 = max(0.0, float(out[0, 0, i, 3]))
        y1 = max(0.0, float(out[0, 0, i, 4]))
        x2 = min(1.0, float(out[0, 0, i, 5]))
        y2 = min(1.0, float(out[0, 0, i, 6]))
        results.append((conf, x1, y1, x2, y2))
    return results


def _run_ffmpeg(cmd: list[str], desc: str = "") -> subprocess.CompletedProcess:
    logger.info("FFmpeg [%s]: %s", desc, " ".join(cmd))
    key = getattr(_proc_local, "key", None)
    # Refuse to start if this key has already been cancelled
    if key is not None and is_cancelled(key):
        raise RuntimeError(f"Cancelled before {desc}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if key is not None:
        with _active_lock:
            _active_procs.setdefault(key, set()).add(proc)
    try:
        stdout, stderr = proc.communicate()
    finally:
        if key is not None:
            with _active_lock:
                _active_procs.get(key, set()).discard(proc)
    if proc.returncode != 0:
        if key is not None and is_cancelled(key):
            raise RuntimeError(f"Cancelled during {desc}")
        logger.error("FFmpeg error [%s]: %s", desc, stderr[-2000:] if stderr else "")
        raise RuntimeError(f"FFmpeg failed ({desc}): {(stderr or '')[-500:]}")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _probe_video(video_path: str) -> dict:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", video_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr[:500]}")
    return json.loads(result.stdout)


def _get_video_dimensions(video_path: str) -> tuple[int, int]:
    info = _probe_video(video_path)
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            return int(s["width"]), int(s["height"])
    raise RuntimeError("No video stream found")


def _get_duration(video_path: str) -> float:
    info = _probe_video(video_path)
    d = info.get("format", {}).get("duration")
    if d: return float(d)
    for s in info.get("streams", []):
        if s.get("duration"): return float(s["duration"])
    return 0.0


OUTPUT_FPS = 25.0


def _get_source_fps(video_path: str) -> float:
    info = _probe_video(video_path)
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            r = s.get("r_frame_rate", "30/1")
            if "/" in r:
                n, d = r.split("/")
                return float(n) / float(d) if float(d) != 0 else 30.0
            return float(r)
    return 30.0


def _get_fps(video_path: str) -> float:
    """All output is rendered at OUTPUT_FPS (25). Use _get_source_fps for source timing."""
    return OUTPUT_FPS


def _escape_ass_path(path: str) -> str:
    path = path.replace("\\", "\\\\\\\\")
    path = path.replace(":", "\\:")
    path = path.replace("'", "'\\''")
    return path


def _escape_filter_path(path: str) -> str:
    """Wrap a file path in single quotes for safe use in FFmpeg filter args.
    Single quotes preserve colons, commas, and other special chars literally.
    Forward slashes work on Windows.
    """
    fwd = path.replace("\\", "/").replace("'", r"'\''")
    return f"'{fwd}'"


# ---------------------------------------------------------------------------
# Face detection — sample every N frames with MediaPipe
# ---------------------------------------------------------------------------

def _detect_face_positions(video_path: str, skip_frames: int = 30) -> list[dict]:
    """Detect face + precise eye/nose landmarks for smart crop framing.

    Primary: MediaPipe FaceMesh with iris refinement
      → exact left/right iris centers + nose tip
      → eye_x/y = real iris midpoint, not a bbox estimate
    Fallback: OpenCV DNN SSD ResNet10 (bbox only)
    Last resort: Haar multi-cascade

    Extraction: 3fps CPU pipe at 480p (no hwaccel — videotoolbox corrupts pipe).

    Returns list of {frame, cx, cy, eye_x, eye_y, face_top, face_bottom, nose_x, nose_y}.
    """
    import cv2
    import numpy as np
    from concurrent.futures import ThreadPoolExecutor

    src_w, src_h = _get_video_dimensions(video_path)
    fps = _get_source_fps(video_path)  # source fps for frame→time math

    import mediapipe as mp_lib

    DET_H = 480
    det_scale = DET_H / src_h
    det_w = int(src_w * det_scale)
    if det_w % 2: det_w += 1
    scale_f = 1.0 / det_scale

    EXTRACT_FPS = 3   # 3fps gives good tracking without too much CPU

    # ── FaceMesh (iris-refined) ───────────────────────────────────────────────
    face_mesh = None
    try:
        face_mesh = mp_lib.solutions.face_mesh.FaceMesh(
            static_image_mode=False,
            max_num_faces=1,
            refine_landmarks=True,
            min_detection_confidence=0.45,
            min_tracking_confidence=0.45,
        )
        logger.info("Using MediaPipe FaceMesh with iris tracking")
    except Exception as e:
        logger.warning("FaceMesh unavailable (%s), using DNN/Haar only", e)

    # ── DNN fallback (no iris, but handles more angles) ───────────────────────
    dnn_net = None
    try:
        dnn_net = _get_dnn_face_net()
    except Exception as e:
        logger.warning("DNN face detector unavailable: %s", e)

    # ── Haar last resort ──────────────────────────────────────────────────────
    cascade_dir = cv2.data.haarcascades
    haar_cascades = []
    for fname in ("haarcascade_frontalface_alt2.xml",
                  "haarcascade_frontalface_default.xml",
                  "haarcascade_profileface.xml"):
        c = cv2.CascadeClassifier(cascade_dir + fname)
        if not c.empty():
            haar_cascades.append(c)

    # ── Extract frames via CPU pipe (no hwaccel — corrupts bgr24 on macOS) ───
    cmd = [
        "ffmpeg", "-i", video_path,
        "-vf", f"fps={EXTRACT_FPS},scale={det_w}:{DET_H}:flags=lanczos",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-v", "error", "pipe:1",
    ]
    logger.info("Extracting %dfps at %dx%d for eye/face tracking...", EXTRACT_FPS, det_w, DET_H)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    frame_size = det_w * DET_H * 3
    raw_frames = []
    while True:
        chunk = proc.stdout.read(frame_size)
        if len(chunk) < frame_size:
            break
        raw_frames.append(chunk)
    proc.stdout.close()
    proc.wait()
    logger.info("Read %d frames", len(raw_frames))

    def _best_score(cx, cy, w, h, conf=1.0):
        """Prefer larger faces higher in frame. Kills shirt false-positives."""
        return w * h * conf * max(0.0, 1.0 - cy) ** 1.5

    def _make_pos(frame_idx, eye_x, eye_y, cx, cy, nose_x, nose_y, ft, fb):
        return {
            "frame": frame_idx,
            "cx": cx, "cy": cy,
            "eye_x": eye_x, "eye_y": eye_y,
            "nose_x": nose_x, "nose_y": nose_y,
            "face_top": ft, "face_bottom": fb,
        }

    def _detect_one_frame(idx, frame):
        frame_idx = int(idx * fps / EXTRACT_FPS)
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

        # ── PRIMARY: FaceMesh iris tracking ───────────────────────────────────
        res = face_mesh.process(rgb) if face_mesh is not None else None
        if res is not None and res.multi_face_landmarks:
            lm = res.multi_face_landmarks[0].landmark

            # Iris centres (landmarks 468=left, 473=right — only with refine_landmarks)
            # Normalised [0,1] relative to the detection frame (maps to source directly)
            left_iris  = lm[468]   # left iris centre
            right_iris = lm[473]   # right iris centre
            eye_x = (left_iris.x + right_iris.x) / 2
            eye_y = (left_iris.y + right_iris.y) / 2

            # Nose tip landmark 1
            nose = lm[1]
            nose_x, nose_y = nose.x, nose.y

            # Face bounding box from a representative set of landmarks
            xs = [l.x for l in lm]
            ys = [l.y for l in lm]
            ft = max(0.0, min(ys))
            fb = min(1.0, max(ys))
            fl = max(0.0, min(xs))
            fr = min(1.0, max(xs))
            cx = (fl + fr) / 2
            cy = (ft + fb) / 2

            # Skip if face centre is too low in frame (likely false detection)
            if cy > 0.85:
                pass
            else:
                logger.debug("FaceMesh frame %d: eye=(%.2f,%.2f) nose=(%.2f,%.2f)",
                             frame_idx, eye_x, eye_y, nose_x, nose_y)
                return _make_pos(frame_idx, eye_x, eye_y, cx, cy, nose_x, nose_y, ft, fb)

        # ── FALLBACK: DNN bbox → estimate eye/nose from proportions ──────────
        if dnn_net is not None:
            hits = _dnn_detect(dnn_net, frame)
            best, best_s = None, 0.0
            for (conf, x1, y1, x2, y2) in hits:
                cy = (y1 + y2) / 2
                if cy > 0.85:
                    continue
                s = _best_score((x1+x2)/2, cy, x2-x1, y2-y1, conf)
                if s > best_s:
                    best_s, best = s, (x1, y1, x2, y2)
            if best:
                x1, y1, x2, y2 = best
                ft, fb = y1, y2
                h = fb - ft
                cx = (x1 + x2) / 2
                # Estimate: eyes at 30% down bbox, nose at 55%
                eye_y = ft + h * 0.30
                nose_y = ft + h * 0.55
                return _make_pos(frame_idx, cx, eye_y, cx, (ft+fb)/2, cx, nose_y, ft, fb)

        # ── LAST RESORT: Haar ─────────────────────────────────────────────────
        gray = cv2.equalizeHist(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        best, best_s = None, 0.0
        for cascade in haar_cascades:
            for (fx, fy, fw, fh) in cascade.detectMultiScale(
                    gray, 1.1, 3, minSize=(int(DET_H*0.06), int(DET_H*0.06))):
                cy_n = (fy + fh/2) / DET_H
                if cy_n > 0.85:
                    continue
                s = _best_score((fx+fw/2)/det_w, cy_n, fw/det_w, fh/DET_H)
                if s > best_s:
                    best_s, best = s, (fx, fy, fw, fh)
        if best:
            fx, fy, fw, fh = best
            ft = (fy * scale_f) / src_h
            fb = ((fy + fh) * scale_f) / src_h
            h = fb - ft
            cx = ((fx + fw/2) * scale_f) / src_w
            eye_y = ft + h * 0.30
            nose_y = ft + h * 0.55
            return _make_pos(frame_idx, cx, eye_y, cx, (ft+fb)/2, cx, nose_y, ft, fb)

        return None

    # FaceMesh is NOT thread-safe — process sequentially
    results_list = [_detect_one_frame(i, np.frombuffer(r, dtype=np.uint8)
                                       .copy().reshape(DET_H, det_w, 3))
                    for i, r in enumerate(raw_frames)]
    if face_mesh is not None:
        face_mesh.close()

    # Carry-forward last good detection
    positions, last_good, hit = [], None, 0
    for i, result in enumerate(results_list):
        if result:
            positions.append(result)
            last_good = result
            hit += 1
        elif last_good:
            positions.append({**last_good, "frame": int(i * fps / EXTRACT_FPS)})

    logger.info("Eye/face tracking: %d/%d frames detected", hit, len(raw_frames))

    if not positions:
        logger.warning("No faces detected — using talking-head safe default")
        positions.append({
            "frame": 0, "cx": 0.5, "cy": 0.20,
            "eye_x": 0.5, "eye_y": 0.15,
            "nose_x": 0.5, "nose_y": 0.25,
            "face_top": 0.07, "face_bottom": 0.33,
        })

    return positions




def _segment_positions(positions: list[dict], threshold_y: float = 0.12,
                       threshold_x: float = 0.15, min_segment_frames: int = 30) -> list[dict]:
    """Group positions into SHOTS (editor cuts) where face stays in same area.

    Returns a list of {start_frame, end_frame, eye_x, eye_y, face_top, face_bottom, cx, cy}
    representing HARD CUTS — no continuous movement within a shot.
    """
    if not positions:
        return []

    segments = []
    seg_start = 0
    seg_points = [positions[0]]

    for i in range(1, len(positions)):
        cur = positions[i]
        # Compare to segment's current median
        med_ex = sorted(p["eye_x"] for p in seg_points)[len(seg_points) // 2]
        med_ey = sorted(p["eye_y"] for p in seg_points)[len(seg_points) // 2]
        dx = abs(cur["eye_x"] - med_ex)
        dy = abs(cur["eye_y"] - med_ey)
        frames_in_seg = cur["frame"] - positions[seg_start]["frame"]

        # New shot if: movement exceeds threshold AND current segment is long enough
        if (dx > threshold_x or dy > threshold_y) and frames_in_seg >= min_segment_frames:
            # Close current segment
            segments.append(_build_segment(seg_points))
            seg_start = i
            seg_points = [cur]
        else:
            seg_points.append(cur)

    # Close final segment
    if seg_points:
        segments.append(_build_segment(seg_points))

    # Set start/end frames and make contiguous
    for i, seg in enumerate(segments):
        seg["start_frame"] = seg["_points"][0]["frame"]
        seg["end_frame"] = segments[i + 1]["_points"][0]["frame"] if i + 1 < len(segments) else 10**9

    logger.info("Segmented into %d shots (hard cuts)", len(segments))
    return segments


def _build_segment(points: list[dict]) -> dict:
    """Collapse a list of keyframe points into one shot position (median)."""
    n = len(points)
    def med(key, default=None):
        vals = [p[key] for p in points if key in p]
        if not vals:
            return default
        return sorted(vals)[len(vals) // 2]
    return {
        "eye_x": med("eye_x", 0.5), "eye_y": med("eye_y", 0.2),
        "nose_x": med("nose_x", 0.5), "nose_y": med("nose_y", 0.3),
        "cx": med("cx", 0.5), "cy": med("cy", 0.3),
        "face_top": med("face_top", 0.05), "face_bottom": med("face_bottom", 0.22),
        "_points": points,
    }


def _smooth_positions(positions: list[dict], window: int = 7) -> list[dict]:
    if len(positions) <= 1:
        return positions
    smoothed = []
    for i in range(len(positions)):
        start = max(0, i - window)
        end = min(len(positions), i + window + 1)
        n = end - start
        avg_cx = sum(p["cx"] for p in positions[start:end]) / n
        avg_cy = sum(p["cy"] for p in positions[start:end]) / n
        avg_ex = sum(p.get("eye_x", p["cx"]) for p in positions[start:end]) / n
        avg_ey = sum(p.get("eye_y", p["cy"] - 0.1) for p in positions[start:end]) / n
        avg_nx = sum(p.get("nose_x", p["cx"]) for p in positions[start:end]) / n
        avg_ny = sum(p.get("nose_y", p["cy"] + 0.04) for p in positions[start:end]) / n
        avg_top = sum(p.get("face_top", p["cy"] - 0.08) for p in positions[start:end]) / n
        avg_bot = sum(p.get("face_bottom", p["cy"] + 0.08) for p in positions[start:end]) / n
        smoothed.append({
            "frame": positions[i]["frame"],
            "cx": avg_cx, "cy": avg_cy,
            "eye_x": avg_ex, "eye_y": avg_ey,
            "nose_x": avg_nx, "nose_y": avg_ny,
            "face_top": avg_top, "face_bottom": avg_bot,
        })
    return smoothed


def _compute_crop_xy(
    pos: dict,
    src_w: int, src_h: int,
    crop_w: int, crop_h: int,
    target_ar: float,
) -> tuple[int, int]:
    """Compute crop (x, y) anchored on EYES using rule-of-thirds composition.

    Eye position is the primary anchor (rule of thirds — eyes at upper 1/3 line).
    Falls back to face center if eyes unavailable, and always validates that
    the full face bounding box stays inside the crop window.
    """
    is_landscape = target_ar > 1.2
    is_square = 0.8 <= target_ar <= 1.2
    is_portrait_alt = 0.6 < target_ar < 0.9  # 4:5

    # ── Attention point: iris midpoint + nose tip weighted blend ─────────────
    # When FaceMesh provides actual iris coords, eye_x/y are exact iris centres.
    # Blend with nose_x/y: gives natural "face centre" that follows head rotation
    # (profile shots shift nose laterally → crop pans toward where they're looking).
    eye_x  = pos.get("eye_x",  pos["cx"])
    eye_y  = pos.get("eye_y",  pos["cy"] - 0.1)
    nose_x = pos.get("nose_x", eye_x)
    nose_y = pos.get("nose_y", eye_y + 0.08)

    # 70% iris, 30% nose — keeps eyes as primary anchor while adding nose awareness
    attn_x = 0.70 * eye_x + 0.30 * nose_x
    attn_y = 0.70 * eye_y + 0.30 * nose_y

    eye_x_px = int(attn_x * src_w)
    eye_y_px = int(attn_y * src_h)

    face_top_px = int(pos.get("face_top", pos["cy"] - 0.08) * src_h)
    face_bottom_px = int(pos.get("face_bottom", pos["cy"] + 0.08) * src_h)
    face_h_px = max(1, face_bottom_px - face_top_px)

    # --- X: center on eyes ---
    crop_x = eye_x_px - crop_w // 2
    crop_x = max(0, min(src_w - crop_w, crop_x))

    # --- Y: place eyes at rule-of-thirds (upper 1/3 line) ---
    # Landscape: eyes at 33% from top (classic framing)
    # Square:    eyes at 38% from top
    # 4:5:       eyes at 35% from top
    # 9:16:      eyes at 35% from top
    if is_landscape:
        eye_target_ratio = 0.33
    elif is_square:
        eye_target_ratio = 0.38
    elif is_portrait_alt:
        eye_target_ratio = 0.35
    else:
        eye_target_ratio = 0.35

    crop_y = eye_y_px - int(crop_h * eye_target_ratio)

    # --- Safety: guarantee full face is inside crop window ---
    # Top: ensure forehead has at least face_h * 0.1 margin above
    min_crop_y = 0
    max_crop_y = src_h - crop_h
    # If crop would chop off top of head, pull crop up
    if crop_y > face_top_px - int(face_h_px * 0.1):
        crop_y = face_top_px - int(face_h_px * 0.1)
    # If crop would chop off chin, push crop down
    if crop_y + crop_h < face_bottom_px + int(face_h_px * 0.15):
        crop_y = face_bottom_px + int(face_h_px * 0.15) - crop_h

    crop_y = max(min_crop_y, min(max_crop_y, crop_y))
    return crop_x, crop_y


def _build_sendcmd_script(
    segments: list[dict],
    fps: float,
    src_w: int, src_h: int,
    crop_w: int, crop_h: int,
    target_ar: float,
    transition_sec: float = 0.8,
    smooth_alpha: float = 0.15,
    max_y: int = None,
) -> str:
    """Build FFmpeg sendcmd with EMA-smoothed transitions.

    Within a shot: crop stays locked (no jitter).
    At shot boundary: EMA smooth pan over transition_sec.
    smooth_alpha: lower = smoother (0.1 very smooth, 0.3 snappy).
    """
    lines = []
    prev_x, prev_y = None, None

    for i, seg in enumerate(segments):
        t = seg["start_frame"] / fps
        crop_x, crop_y = _compute_crop_xy(seg, src_w, src_h, crop_w, crop_h, target_ar)

        # Apply upper-portion cap before writing any Y position
        if max_y is not None:
            crop_y = min(crop_y, max_y)

        if i == 0:
            lines.append(f"{t:.3f} crop x {crop_x};")
            lines.append(f"{t:.3f} crop y {crop_y};")
        else:
            # EMA smooth: cur = cur*(1-a) + target*a, at ~15fps during transition
            t_start = max(0.001, t - transition_sec / 2)
            t_end = t + transition_sec / 2
            cur_x, cur_y = float(prev_x), float(prev_y)
            step = 1.0 / 15.0
            ti = t_start
            while ti <= t_end:
                cur_x = cur_x * (1 - smooth_alpha) + crop_x * smooth_alpha
                cur_y = cur_y * (1 - smooth_alpha) + crop_y * smooth_alpha
                xi = max(0, min(src_w - crop_w, int(cur_x)))
                yi = max(0, min(src_h - crop_h, int(cur_y)))
                if max_y is not None:
                    yi = min(yi, max_y)
                lines.append(f"{ti:.3f} crop x {xi};")
                lines.append(f"{ti:.3f} crop y {yi};")
                ti += step

        prev_x, prev_y = crop_x, crop_y

    return "\n".join(lines)


def _detect_and_segment(video_path: str) -> tuple[list[dict], float]:
    """Detect face positions ONCE per video and segment into shots.

    Returns (segments, fps) — cached result to reuse across all 4 formats.
    """
    fps = _get_source_fps(video_path)  # source fps for sendcmd timing
    positions = _detect_face_positions(video_path, skip_frames=30)
    positions = _smooth_positions(positions, window=5)
    segments = _segment_positions(positions,
                                  threshold_y=0.15, threshold_x=0.20,
                                  min_segment_frames=int(fps * 3.0))
    return segments, fps


def _face_track_crop(
    video_path: str,
    target_width: int, target_height: int,
    src_w: int, src_h: int,
    crop_w: int, crop_h: int,
    output_path: str,
    segments: Optional[list[dict]] = None,
    fps: Optional[float] = None,
) -> str:
    """Face-tracking crop. For landscape (16:9 from 9:16): ZOOM first, then crop."""
    logger.info("Face tracking crop: %dx%d -> %dx%d", src_w, src_h, target_width, target_height)

    if segments is None or fps is None:
        segments, fps = _detect_and_segment(video_path)

    target_ar = target_width / target_height

    # Zoom is needed whenever the output is wider than the source
    # (e.g. portrait 9:16 → landscape 16:9, or square → landscape).
    # Without zoom we'd crop a thin horizontal strip and scale it up,
    # giving poor quality and no useful horizontal framing freedom.
    needs_zoom = target_width > src_w

    if needs_zoom:
        # ── EDITOR-STYLE APPROACH ────────────────────────────────────────────
        # Think like a human editor:
        #   1. Zoom source so width fills target (portrait→landscape)
        #   2. For each detected segment (shot), compute ONE locked crop position
        #      with face_top at exactly 20% from the top of the frame
        #   3. Hard-cut to new framing at segment boundaries — no pan/drift
        #   4. If no face in a segment, hold previous framing or default to top
        # Result: clean, professional reframing with no jitter.
        # ─────────────────────────────────────────────────────────────────────
        zoom_w = target_width
        zoom_h = int(src_h * (target_width / src_w))
        if zoom_h % 2: zoom_h += 1
        z_crop_w = target_width
        z_crop_h = target_height

        # Cap: forehead can never be pushed below 50% of zoomed height
        HARD_CAP_Y = max(0, int(zoom_h * 0.50) - z_crop_h)
        # Headroom above forehead: 28% of crop height
        HEAD_MARGIN = int(z_crop_h * 0.28)

        def _seg_crop_y(seg, fallback_y):
            """Compute locked crop_y for one segment: face_top at 20% from top."""
            tops = [p["face_top"] for p in seg.get("_points", [])
                    if p.get("face_top") is not None and p["face_top"] < 0.55]
            if not tops:
                return fallback_y
            # Median face_top across the segment
            tops.sort()
            face_top_norm = tops[len(tops) // 2]
            face_top_px = int(face_top_norm * zoom_h)
            y = max(0, face_top_px - HEAD_MARGIN)
            y = min(y, HARD_CAP_Y)
            return y

        segs = segments or []
        if not segs:
            # No segments at all — lock to top portion
            crop_y0 = int(zoom_h * 0.04)
            logger.info("Landscape: no segments, fallback crop_y=%d", crop_y0)
            _run_ffmpeg([
                "ffmpeg", "-y", "-i", video_path,
                "-vf", f"scale={zoom_w}:{zoom_h},crop={z_crop_w}:{z_crop_h}:0:{crop_y0},setsar=1,fps={OUTPUT_FPS}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                "-c:a", "aac", "-b:a", "192k",
                output_path,
            ], desc="face_track_zoom_crop")
            return output_path

        # Build per-segment crop positions
        prev_y = int(zoom_h * 0.04)  # initial fallback
        seg_ys = []
        for seg in segs:
            y = _seg_crop_y(seg, prev_y)
            seg_ys.append(y)
            prev_y = y
            logger.info("Segment start=%d  crop_y=%d  (%.1f%% of zoom_h)",
                        seg["start_frame"], y, 100 * y / zoom_h)

        # Build sendcmd: instant cut at each segment boundary, locked inside
        lines = [f"0.000 crop x 0;", f"0.000 crop y {seg_ys[0]};"]
        for seg, y in zip(segs, seg_ys):
            t = max(0.001, seg["start_frame"] / fps)
            lines.append(f"{t:.3f} crop x 0;")
            lines.append(f"{t:.3f} crop y {y};")

        script_path = output_path + ".sendcmd.txt"
        with open(script_path, "w") as f:
            f.write("\n".join(lines))

        escaped = _escape_filter_path(script_path)
        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path,
            "-filter_complex",
            f"scale={zoom_w}:{zoom_h},"
            f"sendcmd=f={escaped},"
            f"crop=w={z_crop_w}:h={z_crop_h}:x=0:y={seg_ys[0]}:exact=1,setsar=1,fps={OUTPUT_FPS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            output_path,
        ], desc="face_track_zoom_crop")
        os.remove(script_path)
        return output_path

    else:
        # Normal case: source is wide enough — just crop horizontally + scale
        script = _build_sendcmd_script(segments, fps, src_w, src_h, crop_w, crop_h, target_ar)
        script_path = output_path + ".sendcmd.txt"
        with open(script_path, "w") as f:
            f.write(script)

        x0, y0 = _compute_crop_xy(segments[0], src_w, src_h, crop_w, crop_h, target_ar)
        escaped_script = _escape_filter_path(script_path)

        _run_ffmpeg([
            "ffmpeg", "-y",
            "-i", video_path,
            "-filter_complex",
            f"sendcmd=f={escaped_script},"
            f"crop=w={crop_w}:h={crop_h}:x={x0}:y={y0}:exact=1,"
            f"scale={target_width}:{target_height},setsar=1,fps={OUTPUT_FPS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            output_path,
        ], desc="face_track_crop")

        os.remove(script_path)
        return output_path


# ---------------------------------------------------------------------------
# Hinglish transliteration fallback
# ---------------------------------------------------------------------------

_DEVANAGARI_MAP = {
    '\u0905': 'a', '\u0906': 'aa', '\u0907': 'i', '\u0908': 'ee',
    '\u0909': 'u', '\u090A': 'oo', '\u090F': 'e', '\u0910': 'ai',
    '\u0913': 'o', '\u0914': 'au',
    '\u093E': 'aa', '\u093F': 'i', '\u0940': 'ee', '\u0941': 'u',
    '\u0942': 'oo', '\u0947': 'e', '\u0948': 'ai', '\u094B': 'o', '\u094C': 'au',
    '\u0915': 'ka', '\u0916': 'kha', '\u0917': 'ga', '\u0918': 'gha',
    '\u091A': 'cha', '\u091B': 'chha', '\u091C': 'ja', '\u091D': 'jha',
    '\u091F': 'ta', '\u0920': 'tha', '\u0921': 'da', '\u0922': 'dha', '\u0923': 'na',
    '\u0924': 'ta', '\u0925': 'tha', '\u0926': 'da', '\u0927': 'dha', '\u0928': 'na',
    '\u092A': 'pa', '\u092B': 'pha', '\u092C': 'ba', '\u092D': 'bha', '\u092E': 'ma',
    '\u092F': 'ya', '\u0930': 'ra', '\u0932': 'la', '\u0935': 'va',
    '\u0936': 'sha', '\u0937': 'sha', '\u0938': 'sa', '\u0939': 'ha',
    '\u094D': '', '\u0902': 'n', '\u0903': 'h', '\u0901': 'n', '\u093C': '',
}


def _transliterate_to_roman(text: str) -> str:
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    total = sum(1 for c in text if c.isalpha())
    if total > 0 and latin / total > 0.5:
        return text
    result = []
    for ch in text:
        if ch in _DEVANAGARI_MAP:
            val = _DEVANAGARI_MAP[ch]
            if ch == '\u094D' and result and result[-1].endswith('a') and len(result[-1]) > 1:
                result[-1] = result[-1][:-1]
            elif '\u093E' <= ch <= '\u094C' and result and result[-1].endswith('a') and len(result[-1]) > 1:
                result[-1] = result[-1][:-1]
                result.append(val)
            else:
                result.append(val)
        else:
            result.append(ch)
    return ''.join(result)


# ---------------------------------------------------------------------------
# Processor class
# ---------------------------------------------------------------------------

class VideoProcessor:

    # --- Audio extraction ---
    @staticmethod
    def extract_audio(video_path: str, work_dir: str) -> str:
        out = os.path.join(work_dir, "audio.wav")
        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path,
            "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
            out,
        ], desc="extract_audio")
        return out

    # --- Transcription (faster-whisper) ---
    @staticmethod
    def transcribe_audio(audio_path: str) -> list[dict]:
        """Transcribe using faster-whisper (CTranslate2). 4-8x faster than openai-whisper."""
        try:
            from faster_whisper import WhisperModel

            logger.info("Loading faster-whisper model (medium, cpu, int8)...")
            model = WhisperModel("medium", device="cpu", compute_type="int8")

            hinglish_prompt = (
                "Yeh ek Hinglish subtitle hai. "
                "Hum Hindi ko Roman script mein likhte hain. "
                "Jaise ki: Tum kya kar rahe ho? Main theek hoon. "
                "Acha, chalo dekhte hain. Koi baat nahi. "
                "Bahut accha. Kaise ho? Sab theek hai."
            )

            segments_iter, info = model.transcribe(
                audio_path,
                language="hi",
                task="transcribe",
                initial_prompt=hinglish_prompt,
                beam_size=5,
                vad_filter=True,         # Skip silence — huge speedup
                vad_parameters=dict(
                    min_silence_duration_ms=500,
                ),
            )

            segments = []
            for seg in segments_iter:
                text = seg.text.strip()
                if text:
                    roman = _transliterate_to_roman(text)
                    segments.append({"start": seg.start, "end": seg.end, "text": roman})

            if segments:
                logger.info("Transcribed %d segments (faster-whisper)", len(segments))
                return segments

        except Exception as exc:
            logger.warning("faster-whisper failed (%s), trying openai-whisper fallback", exc)

        # Fallback to openai-whisper
        try:
            import whisper
            model = whisper.load_model("base")
            result = model.transcribe(audio_path, language="hi", task="transcribe")
            segments = []
            for seg in result.get("segments", []):
                text = seg["text"].strip()
                if text:
                    segments.append({"start": seg["start"], "end": seg["end"],
                                     "text": _transliterate_to_roman(text)})
            if segments:
                return segments
        except Exception as exc2:
            logger.warning("openai-whisper also failed (%s)", exc2)

        return [{"start": 0.0, "end": 5.0, "text": "Subtitle placeholder"}]

    # --- SRT generation ---
    @staticmethod
    def generate_srt(subtitle_data: list[dict], work_dir: str) -> str:
        def _ts(sec: float) -> str:
            h = int(sec // 3600)
            m = int((sec % 3600) // 60)
            s = int(sec % 60)
            ms = int((sec - int(sec)) * 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        lines = []
        for i, seg in enumerate(subtitle_data, 1):
            lines.append(str(i))
            lines.append(f"{_ts(seg['start'])} --> {_ts(seg['end'])}")
            lines.append(seg["text"])
            lines.append("")

        srt_path = os.path.join(work_dir, "subtitles.srt")
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return srt_path

    # --- ASS subtitle generation ---
    @staticmethod
    def generate_ass_subtitle(subtitle_data: list[dict], width: int, height: int, work_dir: str) -> str:
        margin_lr = int(width * 0.05)
        margin_v = int(height * 0.06)
        font_size = max(36, int(height * 0.042))

        def _ts(sec: float) -> str:
            h = int(sec // 3600)
            m = int((sec % 3600) // 60)
            s = int(sec % 60)
            cs = int((sec - int(sec)) * 100)
            return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

        header = (
            "[Script Info]\nScriptType: v4.00+\n"
            f"PlayResX: {width}\nPlayResY: {height}\n"
            "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Default,Arial,{font_size},"
            f"&H00FFFFFF,&H000000FF,&H00000000,&HAA000000,"
            f"-1,0,0,0,100,100,1,0,1,4,2,2,"
            f"{margin_lr},{margin_lr},{margin_v},1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )

        events = ""
        for seg in subtitle_data:
            text = seg["text"].replace("\n", "\\N")
            events += f"Dialogue: 0,{_ts(seg['start'])},{_ts(seg['end'])},Default,,0,0,0,,{text}\n"

        ass_path = os.path.join(work_dir, "subs.ass")
        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(header + events)
        return ass_path

    # --- Face-tracking crop (FFmpeg-native, fast) ---
    @staticmethod
    def crop_video(video_path: str, target_width: int, target_height: int,
                   work_dir: str, output_name: str = "cropped.mp4",
                   face_track: bool = True,
                   cached_segments: Optional[tuple] = None) -> str:
        """Crop video. Pass cached_segments=(segments, fps) to skip re-detection."""
        src_w, src_h = _get_video_dimensions(video_path)
        target_ar = target_width / target_height
        src_ar = src_w / src_h

        # Skip face tracking for same aspect ratio (just scale)
        if face_track and abs(src_ar - target_ar) < 0.05:
            face_track = False
            logger.info("Same aspect ratio — skipping face tracking, just scale")

        # Compute crop window dimensions for face tracking (may exceed source)
        if src_ar > target_ar:
            crop_h = src_h
            crop_w = int(src_h * target_ar)
        else:
            crop_w = src_w
            crop_h = int(src_w / target_ar)

        out = os.path.join(work_dir, output_name)

        if face_track:
            try:
                segs = cached_segments[0] if cached_segments else None
                fps = cached_segments[1] if cached_segments else None
                return _face_track_crop(video_path, target_width, target_height,
                                        src_w, src_h, crop_w, crop_h, out,
                                        segments=segs, fps=fps)
            except Exception as exc:
                logger.warning("Face tracking failed (%s), center crop fallback", exc)

        # CENTER CROP — handle 3 cases:
        # 1. Source wider than target → crop sides
        # 2. Source taller than target → crop top/bottom
        # 3. Source narrower (e.g. 9:16 → 16:9) → ZOOM first, then crop top/bottom
        if src_ar > target_ar:
            # Source is wider — crop horizontally
            cw = int(src_h * target_ar)
            ch = src_h
            if cw % 2: cw -= 1
            if ch % 2: ch -= 1
            cx = (src_w - cw) // 2
            cy = 0
            vf = f"crop={cw}:{ch}:{cx}:{cy},scale={target_width}:{target_height},setsar=1"
        elif abs(src_ar - target_ar) < 0.05:
            # Same aspect — just scale
            vf = f"scale={target_width}:{target_height},setsar=1"
        else:
            # Source is narrower (e.g. portrait → landscape) → ZOOM first
            # Crop from top portion — faces are in top half, not center
            zoom_w = target_width
            zoom_h = int(src_h * (target_width / src_w))
            if zoom_h % 2: zoom_h += 1
            # 15% from top: natural head+shoulders framing
            cy = int(zoom_h * 0.15)
            cy = max(0, min(zoom_h - target_height, cy))
            vf = (f"scale={zoom_w}:{zoom_h},"
                  f"crop={target_width}:{target_height}:0:{cy},setsar=1")

        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path,
            "-vf", f"{vf},fps={OUTPUT_FPS},format=yuv420p",
            "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            out,
        ], desc="center_crop")
        return out

    # --- Burn subtitles ---
    @staticmethod
    def burn_subtitles(video_path: str, ass_path: str, work_dir: str,
                       output_name: str = "subtitled.mp4") -> str:
        out = os.path.join(work_dir, output_name)
        escaped = _escape_ass_path(ass_path)
        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path,
            "-vf", f"ass={escaped}",
            "-c:v", HW_ENCODER, "-b:v", "4M",
            "-c:a", "copy", out,
        ], desc="burn_subtitles")
        return out

    # --- Combined subtitle + logo in ONE encode pass ---
    @staticmethod
    def burn_subtitles_and_logos(
        video_path: str, ass_path: Optional[str],
        bullet_logo: Optional[str], show_logo: Optional[str],
        width: int, height: int,
        work_dir: str, output_name: str = "sub_logo.mp4",
    ) -> str:
        """Burn subtitles + overlay logos in a single FFmpeg command (1 encode instead of 2)."""
        has_bullet = bullet_logo and os.path.isfile(bullet_logo)
        has_show = show_logo and os.path.isfile(show_logo)
        has_subs = ass_path and os.path.isfile(ass_path)

        # If nothing to do, return input
        if not has_subs and not has_bullet and not has_show:
            return video_path

        max_w = int(width * 0.35)
        max_h = int(height * 0.10)
        if max_w % 2: max_w -= 1
        if max_h % 2: max_h -= 1
        margin = int(width * 0.025)
        fade_start = 3.0
        fade_dur = 0.8

        inputs = ["-i", video_path]
        vf_parts = []
        idx = 1

        # Start with subtitle filter on the main video stream
        if has_subs:
            escaped = _escape_ass_path(ass_path)
            vf_parts.append(f"[0:v]ass={escaped}[subbed]")
            stream = "[subbed]"
        else:
            stream = "[0:v]"

        if has_bullet:
            inputs += ["-i", bullet_logo]
            vf_parts.append(
                f"[{idx}:v]loop=loop=-1:size=1:start=0,setpts=N/FRAME_RATE/TB,"
                f"scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,fade=in:st={fade_start}:d={fade_dur}:alpha=1[bl];"
                f"{stream}[bl]overlay={margin}:{margin}:enable='gte(t,{fade_start})'[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        if has_show:
            inputs += ["-i", show_logo]
            vf_parts.append(
                f"[{idx}:v]loop=loop=-1:size=1:start=0,setpts=N/FRAME_RATE/TB,"
                f"scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,fade=in:st={fade_start}:d={fade_dur}:alpha=1[sl];"
                f"{stream}[sl]overlay=W-w-{margin}:{margin}:enable='gte(t,{fade_start})'[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        # If only subtitles (no logos), use simpler -vf instead of filter_complex
        if has_subs and not has_bullet and not has_show:
            out = os.path.join(work_dir, output_name)
            escaped = _escape_ass_path(ass_path)
            _run_ffmpeg([
                "ffmpeg", "-y", "-i", video_path,
                "-vf", f"ass={escaped}",
                "-c:v", HW_ENCODER, "-b:v", "4M",
                "-c:a", "copy", out,
            ], desc="burn_subs_only")
            return out

        out = os.path.join(work_dir, output_name)
        _run_ffmpeg([
            "ffmpeg", "-y", *inputs,
            "-filter_complex", ";".join(vf_parts),
            "-map", stream, "-map", "0:a?",
            "-c:v", HW_ENCODER, "-b:v", "4M",
            "-c:a", "copy", out,
        ], desc="burn_subs_and_logos")
        return out

    # --- Logo overlay (Bullet LEFT, Title RIGHT; bounded box, no overlap) ---
    @staticmethod
    def overlay_logos(video_path: str, bullet_logo: Optional[str], show_logo: Optional[str],
                      width: int, height: int, work_dir: str,
                      output_name: str = "logos.mp4") -> str:
        """Overlay logos within a bounding box: max 40% width × 12% height each.

        Aspect ratio preserved. Logos sit in top-left and top-right corners
        with safe margins and never overlap.
        """
        has_bullet = bullet_logo and os.path.isfile(bullet_logo)
        has_show = show_logo and os.path.isfile(show_logo)
        if not has_bullet and not has_show:
            return video_path

        # Bounding box for each logo: max 35% width, max 10% height
        max_w = int(width * 0.35)
        max_h = int(height * 0.10)
        # Round to even numbers (required by h264)
        if max_w % 2: max_w -= 1
        if max_h % 2: max_h -= 1
        margin = int(width * 0.025)

        inputs = ["-i", video_path]
        filter_parts: list[str] = []
        stream = "[0:v]"
        idx = 1

        # Fade in after 3 seconds with 0.8s smooth fade
        fade_start = 3.0
        fade_dur = 0.8

        # Pad each logo to exactly max_h tall (content vertically centered within)
        # but keep natural width. This forces both logos onto the same horizontal line.
        pad_h = f"pad=iw:{max_h}:0:(oh-ih)/2:color=black@0"

        if has_bullet:
            inputs += ["-loop", "1", "-i", bullet_logo]
            filter_parts.append(
                f"[{idx}:v]scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,{pad_h},"
                f"fade=in:st={fade_start}:d={fade_dur}:alpha=1[bl];"
                f"{stream}[bl]overlay={margin}:{margin}:enable='gte(t,{fade_start})':shortest=1[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        if has_show:
            inputs += ["-loop", "1", "-i", show_logo]
            filter_parts.append(
                f"[{idx}:v]scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,{pad_h},"
                f"fade=in:st={fade_start}:d={fade_dur}:alpha=1[sl];"
                f"{stream}[sl]overlay=W-w-{margin}:{margin}:enable='gte(t,{fade_start})':shortest=1[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        out = os.path.join(work_dir, output_name)
        _run_ffmpeg([
            "ffmpeg", "-y", *inputs,
            "-filter_complex", ";".join(filter_parts),
            "-map", stream, "-map", "0:a?",
            "-c:v", HW_ENCODER, "-b:v", "4M",
            "-c:a", "copy", out,
        ], desc="overlay_logos")
        return out

    # --- Chime before outro ---
    @staticmethod
    def add_chime(video_path: str, work_dir: str) -> str:
        if not os.path.isfile(CHIME_PATH):
            return video_path
        duration = _get_duration(video_path)
        if duration < 1.0:
            return video_path
        chime_dur = _get_duration(CHIME_PATH)
        insert_at = max(0, duration - chime_dur)
        out = os.path.join(work_dir, "chimed.mp4")
        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path, "-i", CHIME_PATH,
            "-filter_complex",
            f"[0:a]volume=enable='gte(t,{insert_at})':volume=0.3[ma];"
            f"[1:a]adelay={int(insert_at*1000)}|{int(insert_at*1000)},volume=1.5[sfx];"
            f"[ma][sfx]amix=inputs=2:duration=first:dropout_transition=0[oa]",
            "-map", "0:v", "-map", "[oa]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", out,
        ], desc="add_chime")
        return out

    # --- Append outro (seamless, with audio) ---
    @staticmethod
    def _has_audio_stream(video_path: str) -> bool:
        try:
            info = _probe_video(video_path)
            for s in info.get("streams", []):
                if s.get("codec_type") == "audio":
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def pre_normalize_outro(outro_path: str, target_w: int, target_h: int,
                            fps: float, output_path: str) -> str:
        """Pre-normalize outro ONCE per project. Call at upload time, not per video."""
        outro_vf = (f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,"
                    f"fps={fps},setpts=PTS-STARTPTS")
        if VideoProcessor._has_audio_stream(outro_path):
            _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                         "-vf", outro_vf, "-af", "aresample=48000,asetpts=PTS-STARTPTS",
                         "-r", str(fps),
                         "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-movflags", "+faststart", output_path], desc="pre_norm_outro")
        else:
            _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                         "-map", "0:v", "-map", "1:a",
                         "-vf", outro_vf, "-r", str(fps),
                         "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-shortest", "-movflags", "+faststart", output_path], desc="pre_norm_outro_silent")
        return output_path

    @staticmethod
    def append_outro(video_path: str, outro_path: Optional[str], work_dir: str,
                     pre_normalized: bool = False) -> str:
        """Seamlessly append outro using filter_complex concat — no gaps."""
        if not outro_path or not os.path.isfile(outro_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        fps = _get_fps(video_path)

        scale_vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},setsar=1")
        has_main_audio = VideoProcessor._has_audio_stream(video_path)
        has_outro_audio = VideoProcessor._has_audio_stream(outro_path)

        inputs = ["ffmpeg", "-y", "-i", video_path, "-i", outro_path]
        if not has_main_audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        if not has_outro_audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

        ma = "0:a" if has_main_audio else "2:a"
        oa = "1:a" if has_outro_audio else ("3:a" if not has_main_audio else "2:a")
        # Main: just setsar+fps. Outro: fit into target.
        main_filter = f"setsar=1,fps={fps}"
        outro_filter = (f"setsar=1,scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps}")
        fc = (f"[0:v]{main_filter}[mv];"
              f"[1:v]{outro_filter}[ov];"
              f"[{ma}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ma];"
              f"[{oa}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[oa];"
              f"[mv][ma][ov][oa]concat=n=2:v=1:a=1[v][a]")

        out = os.path.join(work_dir, "with_outro.mp4")
        _run_ffmpeg(inputs + [
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", out,
        ], desc="append_outro")
        return out

    @staticmethod
    def prepend_intro(video_path: str, intro_path: Optional[str], work_dir: str,
                      intro_duration: float = 3.0, fade_dur: float = 0.5) -> str:
        """Trim intro to N sec, fade out into main video over fade_dur seconds (xfade)."""
        if not intro_path or not os.path.isfile(intro_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        fps = _get_fps(video_path)

        offset = max(0.0, intro_duration - fade_dur)
        has_intro_audio = VideoProcessor._has_audio_stream(intro_path)
        has_main_audio = VideoProcessor._has_audio_stream(video_path)

        inputs = [
            "ffmpeg", "-y",
            "-t", str(intro_duration), "-i", intro_path,
            "-i", video_path,
        ]
        if not has_intro_audio:
            inputs += ["-f", "lavfi", "-t", str(intro_duration), "-i", "anullsrc=r=48000:cl=stereo"]
        if not has_main_audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

        ia = "0:a" if has_intro_audio else "2:a"
        ma = "1:a" if has_main_audio else ("3:a" if not has_intro_audio else "2:a")

        intro_filter = (f"setsar=1,scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps}")
        main_filter = f"setsar=1,fps={fps}"
        fc = (
            f"[0:v]{intro_filter}[iv];"
            f"[1:v]{main_filter}[mv];"
            f"[iv][mv]xfade=transition=fade:duration={fade_dur}:offset={offset}[v];"
            f"[{ia}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ia];"
            f"[{ma}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ma];"
            f"[ia][ma]acrossfade=d={fade_dur}[a]"
        )

        out = os.path.join(work_dir, "with_intro.mp4")
        _run_ffmpeg(inputs + [
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", out,
        ], desc="prepend_intro")
        return out

    @staticmethod
    def insert_poster(video_path: str, poster_path: Optional[str], work_dir: str,
                      duration: float = 2.0, fade_dur: float = 0.5) -> str:
        """Main fades out into poster (xfade), poster stays for {duration}s total."""
        if not poster_path or not os.path.isfile(poster_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        fps = _get_fps(video_path)
        has_audio = VideoProcessor._has_audio_stream(video_path)
        main_dur = _get_duration(video_path)
        offset = max(0.0, main_dur - fade_dur)

        inputs = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-loop", "1", "-t", str(duration), "-i", poster_path,
            "-f", "lavfi", "-t", str(duration), "-i", "anullsrc=r=48000:cl=stereo",
        ]
        if not has_audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

        main_audio = "0:a" if has_audio else "3:a"
        main_filter = f"setsar=1,fps={fps}"
        poster_filter = (f"setsar=1,scale={w}:{h}:force_original_aspect_ratio=decrease,"
                         f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps}")
        fc = (
            f"[0:v]{main_filter}[mv];"
            f"[1:v]{poster_filter}[pv];"
            f"[mv][pv]xfade=transition=fade:duration={fade_dur}:offset={offset}[v];"
            f"[{main_audio}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ma];"
            f"[2:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[pa];"
            f"[ma][pa]acrossfade=d={fade_dur}[a]"
        )

        out = os.path.join(work_dir, "with_poster.mp4")
        _run_ffmpeg(inputs + [
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", out,
        ], desc="insert_poster")
        return out

    @staticmethod
    def replace_last_with_poster(video_path: str, poster_path: Optional[str], work_dir: str,
                                 duration: float = 2.0, fade_dur: float = 0.5) -> str:
        """Mask the last {duration}s of main video with a poster (video-only).
        Main video AUDIO plays unchanged for the full duration. Only the video layer
        is replaced by the poster during the last {duration} seconds.
        """
        if not poster_path or not os.path.isfile(poster_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        fps = _get_fps(video_path)
        has_audio = VideoProcessor._has_audio_stream(video_path)
        main_dur = _get_duration(video_path)
        offset = max(0.0, main_dur - duration)  # xfade starts here

        inputs = [
            "ffmpeg", "-y",
            "-i", video_path,  # full main (video + audio)
            "-loop", "1", "-t", str(duration), "-i", poster_path,
        ]
        if not has_audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]

        main_filter = f"setsar=1,fps={fps}"
        poster_filter = (f"setsar=1,scale={w}:{h}:force_original_aspect_ratio=decrease,"
                         f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps}")

        # Video: main plays until (main_dur - duration + fade_dur), crossfade into poster
        # Audio: pass main's audio through UNCHANGED for the full main_dur
        fc_v = (
            f"[0:v]{main_filter}[mv];"
            f"[1:v]{poster_filter}[pv];"
            f"[mv][pv]xfade=transition=fade:duration={fade_dur}:offset={offset}[v]"
        )
        if has_audio:
            fc = fc_v + f";[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a]"
        else:
            fc = fc_v + f";[2:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a]"

        out = os.path.join(work_dir, "with_poster.mp4")
        _run_ffmpeg(inputs + [
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart", out,
        ], desc="replace_last_with_poster")
        return out

    # --- Full render (legacy) ---
    def render_format(self, video_path, format_name, width, height, project_config, output_dir):
        work_dir = tempfile.mkdtemp(prefix=f"adapt_{format_name}_")
        try:
            current = self.crop_video(video_path, width, height, work_dir)
            subs = project_config.get("subtitles", {})
            if subs.get("enabled", True):
                audio = self.extract_audio(video_path, work_dir)
                data = self.transcribe_audio(audio)
                ass = self.generate_ass_subtitle(data, width, height, work_dir)
                current = self.burn_subtitles(current, ass, work_dir)
            logos = project_config.get("logos", {})
            current = self.overlay_logos(current, logos.get("bullet"), logos.get("show"), width, height, work_dir)
            current = self.add_chime(current, work_dir)
            current = self.append_outro(current, project_config.get("outros", {}).get(format_name), work_dir)
            os.makedirs(output_dir, exist_ok=True)
            final = os.path.join(output_dir, f"{format_name}.mp4")
            shutil.move(current, final)
            return final
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Editor pass — motion-aware highlight selection (trailer editor logic)
# ---------------------------------------------------------------------------

def _compute_motion_profile(video_path: str) -> dict[int, float]:
    """Extract 1fps grayscale frames via pipe, compute per-second motion scores."""
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vf", "fps=1,scale=160:90,format=gray",
        "-f", "rawvideo", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=300)
        raw = result.stdout
    except Exception as exc:
        logger.warning("Motion profile failed: %s", exc)
        return {}

    frame_size = 160 * 90
    n_frames = len(raw) // frame_size
    profile: dict[int, float] = {}
    prev = None
    for i in range(n_frames):
        frame = raw[i * frame_size:(i + 1) * frame_size]
        if prev is not None:
            diff = sum(abs(a - b) for a, b in zip(frame, prev)) / frame_size
            profile[i] = diff
        else:
            profile[i] = 0.0
        prev = frame
    return profile


def _clip_motion_score(clip: dict, profile: dict[int, float]) -> float:
    start = int(clip["start"])
    end = int(clip["start"] + clip["duration"])
    vals = [profile.get(s, 0.0) for s in range(start, max(end, start + 1))]
    return sum(vals) / len(vals) if vals else 0.0


def _detect_speech_clips(video_path: str, min_dur: float = 0.5,
                          max_dur: float = 7.0, merge_gap: float = 0.5) -> list[dict]:
    """One silencedetect pass → speech bursts → merge close gaps → split long clips."""
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-af", "silencedetect=noise=-30dB:duration=0.4",
        "-f", "null", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        stderr = result.stderr
    except Exception as exc:
        logger.warning("silencedetect failed: %s", exc)
        total = _get_duration(video_path)
        return [{"start": 0.0, "duration": min(total, max_dur)}]

    silences: list[dict] = []
    silence_start: float | None = None
    for line in stderr.splitlines():
        if "silence_start" in line:
            try:
                silence_start = float(line.split("silence_start:")[1].strip().split()[0])
            except Exception:
                pass
        elif "silence_end" in line and silence_start is not None:
            try:
                parts = line.split("silence_end:")[1].strip().split()
                silence_end = float(parts[0])
                silences.append({"start": silence_start, "end": silence_end})
                silence_start = None
            except Exception:
                pass

    total = _get_duration(video_path)

    # Build speech segments from gaps between silences
    speech: list[dict] = []
    cur = 0.0
    for s in silences:
        if s["start"] > cur + 0.05:
            speech.append({"start": cur, "end": s["start"]})
        cur = s["end"]
    if cur < total - 0.1:
        speech.append({"start": cur, "end": total})

    if not speech:
        return [{"start": 0.0, "duration": min(total, max_dur)}]

    # Merge close speech bursts
    merged: list[dict] = []
    acc = speech[0].copy()
    for seg in speech[1:]:
        if seg["start"] - acc["end"] <= merge_gap:
            acc["end"] = seg["end"]
        else:
            merged.append(acc)
            acc = seg.copy()
    merged.append(acc)

    # Split long clips and filter short ones
    clips: list[dict] = []
    for seg in merged:
        dur = seg["end"] - seg["start"]
        if dur < min_dur:
            continue
        if dur <= max_dur:
            clips.append({"start": seg["start"], "duration": dur})
        else:
            # Split into max_dur chunks
            pos = seg["start"]
            while pos < seg["end"] - min_dur:
                chunk = min(max_dur, seg["end"] - pos)
                clips.append({"start": pos, "duration": chunk})
                pos += chunk

    return clips if clips else [{"start": 0.0, "duration": min(total, max_dur)}]


def _get_frame_hash(video_path: str, timestamp: float) -> int:
    """56-bit dHash of the frame at `timestamp`."""
    cmd = [
        "ffmpeg", "-y", "-ss", str(timestamp), "-i", video_path,
        "-frames:v", "1", "-vf", "scale=9:8,format=gray",
        "-f", "rawvideo", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=10)
        raw = result.stdout[:72]
        if len(raw) < 72:
            return 0
    except Exception:
        return 0

    bits = 0
    for row in range(8):
        for col in range(8):
            px = raw[row * 9 + col]
            nx = raw[row * 9 + col + 1]
            bits = (bits << 1) | (1 if px < nx else 0)
    return bits


def _hash_similarity(h1: int, h2: int) -> float:
    xor = h1 ^ h2
    bits_set = bin(xor).count("1")
    return 1.0 - bits_set / 56.0


def _score_clip(clip: dict, total_dur: float, motion_profile: dict[int, float],
                motion_max: float) -> float:
    motion = _clip_motion_score(clip, motion_profile)
    motion_norm = (motion / motion_max) if motion_max > 0 else 0.0
    position_score = clip["start"] / total_dur if total_dur > 0 else 0.5
    dur = clip["duration"]
    ideal_len_score = 1.0 - abs(dur - 4.0) / 7.0  # peak at 4s
    ideal_len_score = max(0.0, ideal_len_score)
    return 0.40 * motion_norm + 0.30 * position_score + 0.30 * ideal_len_score


def _filter_concat(video_path: str, clips: list[dict], work_dir: str) -> str:
    """Concat clips using filter_complex trim+setpts — perfect A/V sync, no drift."""
    if not clips:
        return video_path

    out_path = os.path.join(work_dir, "edited_master.mp4")
    n = len(clips)
    parts: list[str] = []
    for i, clip in enumerate(clips):
        s = clip["start"]
        e = s + clip["duration"]
        parts.append(f"[0:v]trim=start={s}:end={e},setpts=PTS-STARTPTS[v{i}]")
        parts.append(f"[0:a]atrim=start={s}:end={e},asetpts=PTS-STARTPTS[a{i}]")

    v_inputs = "".join(f"[v{i}]" for i in range(n))
    a_inputs = "".join(f"[a{i}]" for i in range(n))
    concat_chain = f"{v_inputs}{a_inputs}concat=n={n}:v=1:a=1[outv][outa]"
    full_filter = ";".join(parts) + ";" + concat_chain

    _run_ffmpeg([
        "ffmpeg", "-y", "-i", video_path,
        "-filter_complex", full_filter,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", HW_ENCODER, "-b:v", "10M",
        "-c:a", "aac", "-b:a", "192k",
        out_path,
    ], desc="filter_concat")
    return out_path


def analyze_and_edit(video_path: str, work_dir: str,
                     max_clips: int = 15, max_total_sec: float = 75.0,
                     min_clip_gap: float = 25.0) -> str:
    """Trailer-editor pass: pick the most exciting speech clips, deduplicate, hook first."""
    os.makedirs(work_dir, exist_ok=True)
    total = _get_duration(video_path)

    # 1. Motion profile (visual excitement)
    motion_profile = _compute_motion_profile(video_path)
    motion_max = max(motion_profile.values(), default=1.0) or 1.0

    # 2. Speech-driven clips (silence detection)
    clips = _detect_speech_clips(video_path)
    logger.info("Editor pass: %d speech clips detected", len(clips))

    if not clips:
        return video_path

    # 3. Score each clip
    for clip in clips:
        clip["score"] = _score_clip(clip, total, motion_profile, motion_max)

    # 4. Visual deduplication (dHash) — parallel, capped at 4 workers
    hashes: dict[int, int] = {}
    def _hash_clip(i_clip):
        i, clip = i_clip
        mid = clip["start"] + clip["duration"] / 2
        return i, _get_frame_hash(video_path, mid)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for i, h in ex.map(_hash_clip, enumerate(clips)):
            hashes[i] = h

    # 5. Greedy select by score — skip duplicates and temporal-variety violations
    sorted_clips = sorted(enumerate(clips), key=lambda x: -x[1]["score"])
    selected_indices: list[int] = []
    selected_clips: list[dict] = []
    total_sec = 0.0

    for idx, clip in sorted_clips:
        if len(selected_clips) >= max_clips:
            break
        if total_sec + clip["duration"] > max_total_sec:
            continue
        # Temporal variety: no clip too close to an already-selected one
        start = clip["start"]
        too_close = any(abs(start - sc["start"]) < min_clip_gap for sc in selected_clips)
        if too_close:
            continue
        # Visual dedup
        h = hashes.get(idx, 0)
        too_similar = any(
            _hash_similarity(h, hashes.get(si, 0)) > 0.85
            for si in selected_indices
        )
        if too_similar:
            continue
        selected_indices.append(idx)
        selected_clips.append(clip)
        total_sec += clip["duration"]

    if not selected_clips:
        return video_path

    # 6. Hook first (highest score), rest chronological
    hook = max(selected_clips, key=lambda c: c["score"])
    rest = sorted([c for c in selected_clips if c is not hook], key=lambda c: c["start"])
    final_order = [hook] + rest

    logger.info("Editor pass: %d clips selected, %.1fs total", len(final_order), total_sec)

    # 7. Concat via filter_complex
    return _filter_concat(video_path, final_order, work_dir)
