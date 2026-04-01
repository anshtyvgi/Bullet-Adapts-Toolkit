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

def _detect_face_positions(video_path: str, skip_frames: int = 5) -> list[dict]:
    """Detect face bounding box every skip_frames frames."""
    import cv2
    import mediapipe as mp

    face_det = mp.solutions.face_detection.FaceDetection(
        model_selection=1, min_detection_confidence=0.4)

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video: {video_path}")

    positions = []
    frame_idx = 0
    last_good = {"frame": 0, "cx": 0.5, "cy": 0.4}

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        if frame_idx % skip_frames == 0:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            results = face_det.process(rgb)
            if results.detections:
                best = max(results.detections,
                           key=lambda d: d.location_data.relative_bounding_box.width *
                                         d.location_data.relative_bounding_box.height)
                bb = best.location_data.relative_bounding_box
                cx = max(0.0, min(1.0, bb.xmin + bb.width / 2))
                cy = max(0.0, min(1.0, bb.ymin + bb.height / 2))
                entry = {"frame": frame_idx, "cx": cx, "cy": cy}
                positions.append(entry)
                last_good = entry
            else:
                positions.append({**last_good, "frame": frame_idx})
        frame_idx += 1

    cap.release()
    face_det.close()
    if not positions:
        positions.append({"frame": 0, "cx": 0.5, "cy": 0.4})
    logger.info("Face detection: %d keyframes from %d total frames", len(positions), frame_idx)
    return positions


def _smooth_positions(positions: list[dict], window: int = 7) -> list[dict]:
    if len(positions) <= 1:
        return positions
    smoothed = []
    for i in range(len(positions)):
        start = max(0, i - window)
        end = min(len(positions), i + window + 1)
        avg_cx = sum(p["cx"] for p in positions[start:end]) / (end - start)
        avg_cy = sum(p["cy"] for p in positions[start:end]) / (end - start)
        smoothed.append({"frame": positions[i]["frame"], "cx": avg_cx, "cy": avg_cy})
    return smoothed


def _build_sendcmd_script(
    positions: list[dict],
    fps: float,
    src_w: int, src_h: int,
    crop_w: int, crop_h: int,
    target_ar: float,
) -> str:
    """Build an FFmpeg sendcmd script that updates crop x/y over time.

    This lets FFmpeg handle the crop natively — no frame-by-frame Python.
    """
    is_landscape = target_ar > 1.2
    is_square = 0.8 <= target_ar <= 1.2

    lines = []
    for pos in positions:
        t = pos["frame"] / fps
        cx, cy = pos["cx"], pos["cy"]

        crop_x = int(cx * src_w - crop_w / 2)
        crop_x = max(0, min(src_w - crop_w, crop_x))

        if is_landscape:
            face_y_px = int(cy * src_h)
            crop_y = int(face_y_px - crop_h * 0.30)
        elif is_square:
            face_y_px = int(cy * src_h)
            crop_y = int(face_y_px - crop_h * 0.35)
        else:
            crop_y = int(cy * src_h - crop_h / 2)
        crop_y = max(0, min(src_h - crop_h, crop_y))

        lines.append(f"{t:.3f} [in] crop x {crop_x};")
        lines.append(f"{t:.3f} [in] crop y {crop_y};")

    return "\n".join(lines)


def _face_track_crop(
    video_path: str,
    target_width: int, target_height: int,
    src_w: int, src_h: int,
    crop_w: int, crop_h: int,
    output_path: str,
) -> str:
    """Face-tracking crop using FFmpeg sendcmd (fast, no Python frame loop)."""
    logger.info("Face tracking crop: %dx%d -> %dx%d", src_w, src_h, target_width, target_height)

    fps = _get_fps(video_path)
    positions = _detect_face_positions(video_path, skip_frames=5)
    positions = _smooth_positions(positions, window=7)

    target_ar = target_width / target_height

    # Build sendcmd script
    script = _build_sendcmd_script(positions, fps, src_w, src_h, crop_w, crop_h, target_ar)
    script_path = output_path + ".sendcmd.txt"
    with open(script_path, "w") as f:
        f.write(script)

    # Initial crop position
    is_landscape = target_ar > 1.2
    is_square = 0.8 <= target_ar <= 1.2
    cx0, cy0 = positions[0]["cx"], positions[0]["cy"]
    x0 = max(0, min(src_w - crop_w, int(cx0 * src_w - crop_w / 2)))
    if is_landscape:
        y0 = max(0, min(src_h - crop_h, int(cy0 * src_h - crop_h * 0.30)))
    elif is_square:
        y0 = max(0, min(src_h - crop_h, int(cy0 * src_h - crop_h * 0.35)))
    else:
        y0 = max(0, min(src_h - crop_h, int(cy0 * src_h - crop_h / 2)))

    escaped_script = _escape_ass_path(script_path)

    _run_ffmpeg([
        "ffmpeg", "-y",
        "-i", video_path,
        "-filter_complex",
        f"sendcmd=f={escaped_script},"
        f"crop=w={crop_w}:h={crop_h}:x={x0}:y={y0}:exact=1,"
        f"scale={target_width}:{target_height}",
        "-c:v", "h264_videotoolbox", "-b:v", "8M",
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
                   face_track: bool = True) -> str:
        src_w, src_h = _get_video_dimensions(video_path)
        target_ar = target_width / target_height
        src_ar = src_w / src_h

        if src_ar > target_ar:
            crop_h = src_h
            crop_w = int(src_h * target_ar)
        else:
            crop_w = src_w
            crop_h = int(src_w / target_ar)

        out = os.path.join(work_dir, output_name)

        if face_track:
            try:
                return _face_track_crop(video_path, target_width, target_height,
                                        src_w, src_h, crop_w, crop_h, out)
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

    # --- Logo overlay (Bullet LEFT, Title RIGHT, 12% height) ---
    @staticmethod
    def overlay_logos(video_path: str, bullet_logo: Optional[str], show_logo: Optional[str],
                      width: int, height: int, work_dir: str,
                      output_name: str = "logos.mp4") -> str:
        has_bullet = bullet_logo and os.path.isfile(bullet_logo)
        has_show = show_logo and os.path.isfile(show_logo)
        if not has_bullet and not has_show:
            return video_path

        logo_h = max(4, int(height * 0.12))
        if logo_h % 2 != 0: logo_h += 1
        margin = int(width * 0.03)

        inputs = ["-i", video_path]
        filter_parts: list[str] = []
        stream = "[0:v]"
        idx = 1

        if has_bullet:
            inputs += ["-i", bullet_logo]
            filter_parts.append(
                f"[{idx}:v]scale=-1:{logo_h}:force_original_aspect_ratio=decrease,"
                f"format=rgba[bl];{stream}[bl]overlay={margin}:{margin}[v{idx}]")
            stream = f"[v{idx}]"
            idx += 1

        if has_show:
            inputs += ["-i", show_logo]
            filter_parts.append(
                f"[{idx}:v]scale=-1:{logo_h}:force_original_aspect_ratio=decrease,"
                f"format=rgba[sl];{stream}[sl]overlay=W-w-{margin}:{margin}[v{idx}]")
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
    def append_outro(video_path: str, outro_path: Optional[str], work_dir: str) -> str:
        if not outro_path or not os.path.isfile(outro_path):
            return video_path
        w, h = _get_video_dimensions(video_path)
        main_f = os.path.join(work_dir, "main_f.mp4")
        _run_ffmpeg(["ffmpeg", "-y", "-i", video_path,
                     "-c:v", "h264_videotoolbox", "-b:v", "8M",
                     "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                     "-movflags", "+faststart", main_f], desc="prep_main")
        outro_f = os.path.join(work_dir, "outro_f.mp4")
        _run_ffmpeg(["ffmpeg", "-y", "-i", outro_path,
                     "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
                     "-c:v", "h264_videotoolbox", "-b:v", "8M",
                     "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                     "-movflags", "+faststart", outro_f], desc="prep_outro")
        out = os.path.join(work_dir, "with_outro.mp4")
        _run_ffmpeg(["ffmpeg", "-y", "-i", main_f, "-i", outro_f,
                     "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[ov][oa]",
                     "-map", "[ov]", "-map", "[oa]",
                     "-c:v", "h264_videotoolbox", "-b:v", "8M",
                     "-c:a", "aac", "-b:a", "192k",
                     "-movflags", "+faststart", out], desc="concat_outro")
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
