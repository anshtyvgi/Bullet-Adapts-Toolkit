"""Video processing pipeline using FFmpeg for the Bullet Adapt Engine.

Performance-optimized:
- faster-whisper (CTranslate2) for 4-8x faster transcription
- FFmpeg sendcmd for face-tracking crop (no frame-by-frame Python)
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger("adapt.processor")

FORMATS: dict[str, dict[str, int]] = {
    "vertical": {"width": 1080, "height": 1920},
    "square": {"width": 1080, "height": 1080},
    "portrait_alt": {"width": 1200, "height": 1500},
    "landscape": {"width": 1920, "height": 1080},
}

CHIME_PATH = os.path.join(os.path.dirname(__file__), "assets", "chime.wav")


def _run_ffmpeg(cmd: list[str], desc: str = "") -> subprocess.CompletedProcess:
    logger.info("FFmpeg [%s]: %s", desc, " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.error("FFmpeg error [%s]: %s", desc, result.stderr[-2000:] if result.stderr else "")
        raise RuntimeError(f"FFmpeg failed ({desc}): {result.stderr[-500:]}")
    return result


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


def _get_fps(video_path: str) -> float:
    info = _probe_video(video_path)
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            r = s.get("r_frame_rate", "30/1")
            if "/" in r:
                n, d = r.split("/")
                return float(n) / float(d) if float(d) != 0 else 30.0
            return float(r)
    return 30.0


def _escape_ass_path(path: str) -> str:
    path = path.replace("\\", "\\\\\\\\")
    path = path.replace(":", "\\:")
    path = path.replace("'", "'\\''")
    return path


# ---------------------------------------------------------------------------
# Face detection — sample every N frames with MediaPipe
# ---------------------------------------------------------------------------

def _detect_face_positions(video_path: str, skip_frames: int = 30) -> list[dict]:
    """Detect face + eyes using OpenCV + optional MediaPipe GPU.

    FAST pipeline:
    1. Extract keyframes only (I-frames) via ffmpeg -skip_frame nokey
    2. Scale to 240p in-pipe via ffmpeg (no disk I/O — pipe raw frames)
    3. Detect with MediaPipe if available (GPU), else Haar cascades
    4. Eye detection via Haar on face ROI

    Returns list of {frame, cx, cy, eye_x, eye_y, face_top, face_bottom}.
    """
    import cv2
    import numpy as np

    src_w, src_h = _get_video_dimensions(video_path)
    fps = _get_fps(video_path)

    # --- Decide detection resolution ---
    DET_H = 240
    det_scale = DET_H / src_h
    det_w = int(src_w * det_scale)
    # Ensure even dims
    if det_w % 2: det_w += 1
    scale_inv = src_w / det_w

    # --- Try MediaPipe first (much faster, optional GPU) ---
    mp_detector = None
    try:
        import mediapipe as mp
        mp_detector = mp.solutions.face_detection.FaceDetection(
            model_selection=0,  # 0 = short range (faster)
            min_detection_confidence=0.5,
        )
        logger.info("Using MediaPipe face detection (fast)")
    except Exception:
        logger.info("MediaPipe unavailable, using Haar cascades")

    # Haar as fallback
    cascade_dir = cv2.data.haarcascades
    face_cascade = cv2.CascadeClassifier(cascade_dir + "haarcascade_frontalface_alt2.xml")
    eye_cascade = cv2.CascadeClassifier(cascade_dir + "haarcascade_eye.xml")

    # --- Extract 1fps at 240p via ffmpeg pipe + parallel detection ---
    # ffmpeg streams 240p frames, we detect faces in parallel using ThreadPool
    from concurrent.futures import ThreadPoolExecutor

    cmd = [
        "ffmpeg", "-hwaccel", "videotoolbox",
        "-i", video_path,
        "-vf", f"fps=1,scale={det_w}:{DET_H}",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-v", "quiet",
        "pipe:1",
    ]
    logger.info("Extracting 1fps at %dx%d + parallel detection...", det_w, DET_H)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    frame_size = det_w * DET_H * 3

    # Read all frames first (fast — just buffering raw bytes)
    raw_frames = []
    while True:
        raw = proc.stdout.read(frame_size)
        if len(raw) < frame_size:
            break
        raw_frames.append(raw)
    proc.stdout.close()
    proc.wait()

    logger.info("Read %d frames, detecting faces in parallel...", len(raw_frames))

    # Detection function for each frame
    def _detect_one(args):
        idx, raw = args
        det_frame = np.frombuffer(raw, dtype=np.uint8).copy().reshape(DET_H, det_w, 3)
        frame_idx = int(idx * fps)

        # MediaPipe
        if mp_detector is not None:
            rgb = cv2.cvtColor(det_frame, cv2.COLOR_BGR2RGB)
            results = mp_detector.process(rgb)
            if results.detections:
                candidates = [(d.location_data.relative_bounding_box.height, d)
                              for d in results.detections
                              if d.location_data.relative_bounding_box.height >= 0.04
                              and (d.location_data.relative_bounding_box.ymin +
                                   d.location_data.relative_bounding_box.height / 2) <= 0.9]
                if candidates:
                    _, det = max(candidates, key=lambda x: x[0])
                    bb = det.location_data.relative_bounding_box
                    cx = max(0.0, min(1.0, bb.xmin + bb.width / 2))
                    ft = max(0.0, bb.ymin)
                    fb = min(1.0, bb.ymin + bb.height)
                    kps = det.location_data.relative_keypoints
                    if len(kps) >= 2:
                        ex = max(0.0, min(1.0, (kps[0].x + kps[1].x) / 2))
                        ey = max(0.0, min(1.0, (kps[0].y + kps[1].y) / 2))
                    else:
                        ex, ey = cx, ft + (fb - ft) * 0.40
                    return {"frame": frame_idx, "cx": cx, "cy": (ft + fb) / 2,
                            "eye_x": ex, "eye_y": ey, "face_top": ft, "face_bottom": fb}

        # Haar fallback
        gray = cv2.cvtColor(det_frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        faces = face_cascade.detectMultiScale(gray, scaleFactor=1.2, minNeighbors=3,
                                               minSize=(int(DET_H * 0.05), int(DET_H * 0.05)))
        if len(faces) > 0:
            cands = [(fw * fh, (fx, fy, fw, fh)) for (fx, fy, fw, fh) in faces
                     if (fy + fh / 2) / DET_H <= 0.9]
            if cands:
                _, (dfx, dfy, dfw, dfh) = max(cands, key=lambda c: c[0])
                ft = (dfy * scale_inv) / src_h
                fb = ((dfy + dfh) * scale_inv) / src_h
                cx = ((dfx + dfw / 2) * scale_inv) / src_w
                ex, ey = cx, ft + (fb - ft) * 0.40
                return {"frame": frame_idx, "cx": cx, "cy": (ft + fb) / 2,
                        "eye_x": ex, "eye_y": ey, "face_top": ft, "face_bottom": fb}

        return None  # no face

    # Note: MediaPipe is not thread-safe, so use sequential for MP, parallel for Haar
    if mp_detector is not None:
        results_list = [_detect_one((i, raw)) for i, raw in enumerate(raw_frames)]
    else:
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            results_list = list(pool.map(_detect_one, enumerate(raw_frames)))

    # Build positions with carry-forward
    positions = []
    last_good = None
    for i, result in enumerate(results_list):
        if result:
            positions.append(result)
            last_good = result
        elif last_good:
            positions.append({**last_good, "frame": int(i * fps)})
    frame_count = len(raw_frames)

    if mp_detector:
        mp_detector.close()

    if not positions:
        positions.append({"frame": 0, "cx": 0.5, "cy": 0.3,
                          "eye_x": 0.5, "eye_y": 0.28,
                          "face_top": 0.15, "face_bottom": 0.45})
    logger.info("Face detection: %d frames read, %d detections",
                frame_count, len(positions))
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
    med = lambda key: sorted(p[key] for p in points)[n // 2]
    return {
        "eye_x": med("eye_x"), "eye_y": med("eye_y"),
        "cx": med("cx"), "cy": med("cy"),
        "face_top": med("face_top"), "face_bottom": med("face_bottom"),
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
        avg_top = sum(p.get("face_top", p["cy"] - 0.08) for p in positions[start:end]) / n
        avg_bot = sum(p.get("face_bottom", p["cy"] + 0.08) for p in positions[start:end]) / n
        smoothed.append({
            "frame": positions[i]["frame"],
            "cx": avg_cx, "cy": avg_cy,
            "eye_x": avg_ex, "eye_y": avg_ey,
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

    # Eye anchor (primary) + face bounds (safety)
    eye_x = pos.get("eye_x", pos["cx"])
    eye_y = pos.get("eye_y", pos["cy"] - 0.1)
    eye_x_px = int(eye_x * src_w)
    eye_y_px = int(eye_y * src_h)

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
                lines.append(f"{ti:.3f} crop x {xi};")
                lines.append(f"{ti:.3f} crop y {yi};")
                ti += step

        prev_x, prev_y = crop_x, crop_y

    return "\n".join(lines)


def _detect_and_segment(video_path: str) -> tuple[list[dict], float]:
    """Detect face positions ONCE per video and segment into shots.

    Returns (segments, fps) — cached result to reuse across all 4 formats.
    """
    fps = _get_fps(video_path)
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

    # Check if crop window is wider than source → need zoom
    needs_zoom = crop_w > src_w

    if needs_zoom:
        # ZOOM approach: scale up so width = target_width, then crop height
        # e.g., 1080x1920 → scale to 1920x3413 → crop 1920x1080 window following face
        zoom_w = target_width
        zoom_h = int(src_h * (target_width / src_w))
        # Ensure even
        if zoom_h % 2: zoom_h += 1

        # After zoom, crop window is target_width x target_height on the zoomed frame
        z_crop_w = target_width
        z_crop_h = target_height

        # Build sendcmd for the ZOOMED dimensions
        script = _build_sendcmd_script(
            segments, fps,
            zoom_w, zoom_h,  # sendcmd operates on zoomed frame
            z_crop_w, z_crop_h,
            target_ar,
        )
        script_path = output_path + ".sendcmd.txt"
        with open(script_path, "w") as f:
            f.write(script)

        x0, y0 = _compute_crop_xy(segments[0], zoom_w, zoom_h, z_crop_w, z_crop_h, target_ar)
        escaped_script = _escape_ass_path(script_path)

        # Pipeline: scale up → sendcmd → crop → output
        # Use libx264 ultrafast — videotoolbox has sendcmd compatibility issues
        _run_ffmpeg([
            "ffmpeg", "-y",
            "-i", video_path,
            "-filter_complex",
            f"scale={zoom_w}:{zoom_h},"
            f"sendcmd=f={escaped_script},"
            f"crop=w={z_crop_w}:h={z_crop_h}:x={x0}:y={y0}:exact=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            output_path,
        ], desc="face_track_zoom_crop")

    else:
        # Normal case: source is wide enough, just crop + scale
        script = _build_sendcmd_script(segments, fps, src_w, src_h, crop_w, crop_h, target_ar)
        script_path = output_path + ".sendcmd.txt"
        with open(script_path, "w") as f:
            f.write(script)

        x0, y0 = _compute_crop_xy(segments[0], src_w, src_h, crop_w, crop_h, target_ar)
        escaped_script = _escape_ass_path(script_path)

        _run_ffmpeg([
            "ffmpeg", "-y",
            "-i", video_path,
            "-filter_complex",
            f"sendcmd=f={escaped_script},"
            f"crop=w={crop_w}:h={crop_h}:x={x0}:y={y0}:exact=1,"
            f"scale={target_width}:{target_height}",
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

        # Skip face tracking for vertical→vertical (same aspect, no crop needed)
        if face_track and abs(src_ar - target_ar) < 0.05:
            face_track = False
            logger.info("Same aspect ratio — skipping face tracking, just scale")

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

        crop_x = (src_w - crop_w) // 2
        crop_y = (src_h - crop_h) // 2
        _run_ffmpeg([
            "ffmpeg", "-y", "-i", video_path,
            "-vf", f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y},scale={target_width}:{target_height}",
            "-c:v", "h264_videotoolbox", "-b:v", "8M",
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
            "-c:v", "h264_videotoolbox", "-b:v", "8M",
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
                "-c:v", "h264_videotoolbox", "-b:v", "8M",
                "-c:a", "copy", out,
            ], desc="burn_subs_only")
            return out

        out = os.path.join(work_dir, output_name)
        _run_ffmpeg([
            "ffmpeg", "-y", *inputs,
            "-filter_complex", ";".join(vf_parts),
            "-map", stream, "-map", "0:a?",
            "-c:v", "h264_videotoolbox", "-b:v", "8M",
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

        if has_bullet:
            inputs += ["-i", bullet_logo]
            # loop=-1 → infinite looping frames; setpts resets timeline so fade timing is correct
            filter_parts.append(
                f"[{idx}:v]loop=loop=-1:size=1:start=0,setpts=N/FRAME_RATE/TB,"
                f"scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,fade=in:st={fade_start}:d={fade_dur}:alpha=1[bl];"
                f"{stream}[bl]overlay={margin}:{margin}:enable='gte(t,{fade_start})'[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        if has_show:
            inputs += ["-i", show_logo]
            filter_parts.append(
                f"[{idx}:v]loop=loop=-1:size=1:start=0,setpts=N/FRAME_RATE/TB,"
                f"scale=w={max_w}:h={max_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,fade=in:st={fade_start}:d={fade_dur}:alpha=1[sl];"
                f"{stream}[sl]overlay=W-w-{margin}:{margin}:enable='gte(t,{fade_start})'[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        out = os.path.join(work_dir, output_name)
        _run_ffmpeg([
            "ffmpeg", "-y", *inputs,
            "-filter_complex", ";".join(filter_parts),
            "-map", stream, "-map", "0:a?",
            "-c:v", "h264_videotoolbox", "-b:v", "8M",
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
                         "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-movflags", "+faststart", output_path], desc="pre_norm_outro")
        else:
            _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                         "-map", "0:v", "-map", "1:a",
                         "-vf", outro_vf, "-r", str(fps),
                         "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-shortest", "-movflags", "+faststart", output_path], desc="pre_norm_outro_silent")
        return output_path

    @staticmethod
    def append_outro(video_path: str, outro_path: Optional[str], work_dir: str,
                     pre_normalized: bool = False) -> str:
        """Concat outro. If pre_normalized=True, skip outro re-encode."""
        if not outro_path or not os.path.isfile(outro_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        fps = _get_fps(video_path)
        main_vf = f"fps={fps},setpts=PTS-STARTPTS"
        audio_filters = "aresample=48000,asetpts=PTS-STARTPTS"

        # Prep main — normalize + guarantee audio
        main_f = os.path.join(work_dir, "main_f.mp4")
        if VideoProcessor._has_audio_stream(video_path):
            _run_ffmpeg(["ffmpeg", "-y", "-i", video_path,
                         "-vf", main_vf, "-af", audio_filters,
                         "-r", str(fps),
                         "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-movflags", "+faststart", main_f], desc="prep_main")
        else:
            _run_ffmpeg(["ffmpeg", "-y", "-i", video_path,
                         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                         "-map", "0:v", "-map", "1:a",
                         "-vf", main_vf, "-r", str(fps),
                         "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                         "-shortest", "-movflags", "+faststart", main_f], desc="prep_main_silent")

        # Outro: use as-is if pre-normalized, otherwise re-encode
        if pre_normalized:
            outro_f = outro_path
        else:
            outro_vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
                        f"fps={fps},setpts=PTS-STARTPTS")
            outro_f = os.path.join(work_dir, "outro_f.mp4")
            if VideoProcessor._has_audio_stream(outro_path):
                _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                             "-vf", outro_vf, "-af", audio_filters,
                             "-r", str(fps),
                             "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                             "-movflags", "+faststart", outro_f], desc="prep_outro")
            else:
                _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                             "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                             "-map", "0:v", "-map", "1:a",
                             "-vf", outro_vf, "-r", str(fps),
                             "-c:v", "h264_videotoolbox", "-b:v", "8M", "-pix_fmt", "yuv420p",
                             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                             "-shortest", "-movflags", "+faststart", outro_f], desc="prep_outro_silent")

        # Use concat demuxer — more robust than filter_complex for joining normalized files
        concat_list = os.path.join(work_dir, "concat.txt")
        with open(concat_list, "w") as f:
            f.write(f"file '{main_f}'\n")
            f.write(f"file '{outro_f}'\n")

        out = os.path.join(work_dir, "with_outro.mp4")
        _run_ffmpeg(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
                     "-c", "copy", "-movflags", "+faststart", out], desc="concat_outro")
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
