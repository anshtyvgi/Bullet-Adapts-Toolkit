"""Bullet Adapt Engine - FastAPI backend with staged pipeline."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from models import (
    ProjectConfig,
    ProjectCreate,
    UploadVideosRequest,
)
import processor as processor_mod
from processor import FORMATS, HW_ENCODER, VideoProcessor, _detect_and_segment, analyze_and_edit

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_default_base = "D:/BulletAdaptStorage" if os.path.exists("D:/") else str(Path.home() / "BulletAdapt")
BASE_DIR = Path(os.environ.get("BULLET_ADAPT_STORAGE", _default_base))
PROJECTS_DIR = BASE_DIR / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
logging.getLogger("adapt.api").info("Storage: %s", BASE_DIR)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
logger = logging.getLogger("adapt.api")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(title="Bullet Adapt Engine", version="0.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory stage status:  { project_id: { video_stem: { stage: "idle"|"running"|"done"|"error", error? } } }
pipeline_status: dict[str, dict[str, dict]] = {}

processor = VideoProcessor()


def _parse_srt(srt_path: str) -> list[dict]:
    """Parse an SRT file into list of {start, end, text} dicts."""
    import re

    def _ts_to_sec(ts: str) -> float:
        ts = ts.strip().replace(",", ".")
        parts = ts.split(":")
        return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])

    with open(srt_path, "r", encoding="utf-8") as f:
        content = f.read()

    segments = []
    blocks = re.split(r"\n\s*\n", content.strip())
    for block in blocks:
        lines = block.strip().split("\n")
        if len(lines) < 2:
            continue
        # Find the timestamp line
        ts_line = None
        text_lines = []
        for line in lines:
            if "-->" in line:
                ts_line = line
            elif ts_line is not None:
                text_lines.append(line.strip())
        if ts_line and text_lines:
            parts = ts_line.split("-->")
            start = _ts_to_sec(parts[0])
            end = _ts_to_sec(parts[1])
            text = " ".join(text_lines)
            if text:
                segments.append({"start": start, "end": end, "text": text})

    return segments

STAGES = ["adapt", "subtitle", "subtitle_burn", "logo", "burn"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _project_dir(project_id: str) -> Path:
    return PROJECTS_DIR / project_id


def _config_path(project_id: str) -> Path:
    return _project_dir(project_id) / "project_config.json"


def _load_project(project_id: str) -> ProjectConfig:
    path = _config_path(project_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    with open(path) as f:
        return ProjectConfig(**json.load(f))


def _save_project(config: ProjectConfig) -> None:
    d = _project_dir(config.id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "input_videos").mkdir(exist_ok=True)
    (d / "outputs").mkdir(exist_ok=True)
    (d / "assets").mkdir(exist_ok=True)
    with open(_config_path(config.id), "w") as f:
        json.dump(config.model_dump(), f, indent=2)


def _list_projects() -> list[ProjectConfig]:
    projects: list[ProjectConfig] = []
    if not PROJECTS_DIR.exists():
        return projects
    for child in sorted(PROJECTS_DIR.iterdir()):
        cfg = child / "project_config.json"
        if cfg.is_file():
            with open(cfg) as f:
                try:
                    projects.append(ProjectConfig(**json.load(f)))
                except Exception:
                    pass
    return projects


def _stage_dir(project_id: str, video_stem: str, stage: str) -> Path:
    """Each stage outputs to: outputs/<video_stem>/stages/<stage>/"""
    d = _project_dir(project_id) / "outputs" / video_stem / "stages" / stage
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get_video_pipeline_status(project_id: str, video_stem: str) -> dict:
    """Get the pipeline status for a single video."""
    proj_status = pipeline_status.get(project_id, {})
    vs = proj_status.get(video_stem, {})

    result = {}
    for stage in STAGES:
        stage_info = vs.get(stage, {})
        state = stage_info.get("state", "idle")

        # Check if output files exist for completed stages
        if state == "idle":
            stage_out = _project_dir(project_id) / "outputs" / video_stem / "stages" / stage
            if stage == "subtitle":
                # Subtitle stage: check SRT exists and approval status
                srt_file = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "subtitles.srt"
                approval_file = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "_approved"
                if srt_file.exists():
                    state = "approved" if approval_file.exists() else "awaiting_approval"
            elif stage_out.exists() and any(stage_out.glob("*.mp4")):
                state = "done"

        result[stage] = {
            "state": state,
            "error": stage_info.get("error"),
            "progress": stage_info.get("progress", 1.0 if state in ("done", "approved") else 0.0),
            "done_formats": stage_info.get("done_formats", []),
            "formats": {},
        }

        # List available format previews for this stage
        stage_out = _project_dir(project_id) / "outputs" / video_stem / "stages" / stage
        if stage_out.exists():
            for f in stage_out.iterdir():
                if f.suffix == ".mp4":
                    result[stage]["formats"][f.stem] = {
                        "size_mb": round(f.stat().st_size / (1024 * 1024), 1),
                    }

    # Also check final output
    final_dir = _project_dir(project_id) / "outputs" / video_stem / "final"
    result["final"] = {"formats": {}}
    if final_dir.exists():
        for f in final_dir.iterdir():
            if f.suffix == ".mp4":
                result["final"]["formats"][f.stem] = {
                    "size_mb": round(f.stat().st_size / (1024 * 1024), 1),
                }

    return result


# ---------------------------------------------------------------------------
# Routes: Projects CRUD
# ---------------------------------------------------------------------------

@app.post("/projects", status_code=201)
async def create_project(body: ProjectCreate) -> ProjectConfig:
    config = ProjectConfig(project_name=body.name, description=body.description)
    _save_project(config)
    logger.info("Created project %s (%s)", config.id, config.project_name)
    return config


@app.get("/projects")
async def list_projects() -> list[ProjectConfig]:
    return _list_projects()


@app.get("/projects/{project_id}")
async def get_project(project_id: str) -> dict:
    config = _load_project(project_id)
    # Build per-video pipeline status
    videos_status = {}
    for vpath in config.input_videos:
        stem = Path(vpath).stem
        videos_status[stem] = _get_video_pipeline_status(project_id, stem)
    return {"project": config.model_dump(), "pipeline": videos_status}


@app.delete("/projects/{project_id}", status_code=204, response_class=Response)
async def delete_project(project_id: str):
    d = _project_dir(project_id)
    if not d.exists():
        raise HTTPException(status_code=404, detail="Project not found")
    shutil.rmtree(d, ignore_errors=True)
    pipeline_status.pop(project_id, None)
    logger.info("Deleted project %s", project_id)


# ---------------------------------------------------------------------------
# Routes: File uploads
# ---------------------------------------------------------------------------

@app.post("/projects/{project_id}/upload-videos")
async def upload_videos(project_id: str, body: UploadVideosRequest) -> dict:
    config = _load_project(project_id)
    added = 0
    for p in body.paths:
        if p not in config.input_videos:
            config.input_videos.append(p)
            added += 1
    _save_project(config)
    return {"added": added, "total": len(config.input_videos)}


@app.post("/projects/{project_id}/upload-video-files")
async def upload_video_files(project_id: str, files: list[UploadFile]) -> dict:
    config = _load_project(project_id)
    input_dir = _project_dir(project_id) / "input_videos"
    input_dir.mkdir(exist_ok=True)
    added = 0
    for file in files:
        filename = file.filename or f"video_{added}.mp4"
        dest = input_dir / filename
        with open(dest, "wb") as f:
            content = await file.read()
            f.write(content)
        dest_str = str(dest)
        if dest_str not in config.input_videos:
            config.input_videos.append(dest_str)
            added += 1
    _save_project(config)
    return {"added": added, "total": len(config.input_videos)}


@app.post("/projects/{project_id}/upload-asset")
async def upload_asset(project_id: str, type: str, file: UploadFile) -> dict:
    config = _load_project(project_id)
    assets_dir = _project_dir(project_id) / "assets"
    assets_dir.mkdir(exist_ok=True)

    ext = Path(file.filename or "file").suffix or ".bin"
    filename_map = {
        "bullet_logo": f"bullet_logo{ext}",
        "show_logo": f"show_logo{ext}",
        "transition": f"transition{ext}",
        "outro_vertical": f"outro_1080x1920{ext}",
        "outro_square": f"outro_1080x1080{ext}",
        "outro_portrait_alt": f"outro_1200x1500{ext}",
        "outro_landscape": f"outro_1920x1080{ext}",
    }

    if type not in filename_map:
        raise HTTPException(status_code=400, detail=f"Invalid asset type: {type}")

    dest = assets_dir / filename_map[type]
    with open(dest, "wb") as f:
        content = await file.read()
        f.write(content)

    dest_str = str(dest)
    if type == "bullet_logo":
        config.logos.bullet = dest_str
    elif type == "show_logo":
        config.logos.show = dest_str
    elif type == "transition":
        config.transition_audio = dest_str
    elif type.startswith("outro_"):
        fmt = type.replace("outro_", "")
        setattr(config.outros, fmt, dest_str)

    _save_project(config)
    return {"path": dest_str, "type": type}


# ---------------------------------------------------------------------------
# Routes: Staged Pipeline
# ---------------------------------------------------------------------------

# NOTE: /all route MUST be before /{stage} to avoid "all" matching as a stage name
@app.post("/projects/{project_id}/pipeline/{video_index}/all")
async def run_all_stages(project_id: str, video_index: int) -> dict:
    """Run all stages sequentially for a video (skips subtitle edit step)."""
    config = _load_project(project_id)
    if video_index < 0 or video_index >= len(config.input_videos):
        raise HTTPException(status_code=400, detail="Invalid video index")

    video_path = config.input_videos[video_index]
    video_stem = Path(video_path).stem
    pipeline_status.setdefault(project_id, {}).setdefault(video_stem, {})

    for stage in STAGES:
        pipeline_status[project_id][video_stem][stage] = {"state": "running"}

    asyncio.create_task(_run_all_stages_async(project_id, config, video_path, video_stem))
    return {"message": f"Full pipeline started for {video_stem}"}


@app.post("/projects/{project_id}/pipeline/{video_index}/{stage}")
async def run_stage(project_id: str, video_index: int, stage: str) -> dict:
    """Run a single pipeline stage for one video. Runs in background."""
    if stage not in STAGES:
        raise HTTPException(status_code=400, detail=f"Invalid stage: {stage}. Must be one of {STAGES}")

    config = _load_project(project_id)
    if video_index < 0 or video_index >= len(config.input_videos):
        raise HTTPException(status_code=400, detail="Invalid video index")

    video_path = config.input_videos[video_index]
    video_stem = Path(video_path).stem

    # Check prerequisite stages
    stage_idx = STAGES.index(stage)
    if stage_idx > 0:
        prev_stage = STAGES[stage_idx - 1]
        prev_dir = _project_dir(project_id) / "outputs" / video_stem / "stages" / prev_stage

        if prev_stage == "subtitle":
            # Subtitle stage produces SRT, needs approval before burn
            srt_file = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "subtitles.srt"
            approval_file = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "_approved"
            if not srt_file.exists():
                raise HTTPException(status_code=400, detail="Subtitle stage must be completed first")
            if not approval_file.exists():
                raise HTTPException(status_code=400, detail="Subtitles must be approved before burning")
        elif not prev_dir.exists() or not any(prev_dir.glob("*.mp4")):
            raise HTTPException(
                status_code=400,
                detail=f"Previous stage '{prev_stage}' must be completed first"
            )

    # Update status
    pipeline_status.setdefault(project_id, {}).setdefault(video_stem, {})
    pipeline_status[project_id][video_stem][stage] = {"state": "running"}

    asyncio.create_task(_run_stage_async(project_id, config, video_path, video_stem, stage))
    return {"message": f"Stage '{stage}' started for {video_stem}", "stage": stage}


@app.get("/projects/{project_id}/pipeline/{video_stem}")
async def get_video_status(project_id: str, video_stem: str) -> dict:
    """Get pipeline status for a single video."""
    _load_project(project_id)
    return _get_video_pipeline_status(project_id, video_stem)


@app.get("/projects/{project_id}/preview/{video_stem}/{stage}/{format_name}")
async def get_stage_preview(project_id: str, video_stem: str, stage: str, format_name: str):
    """Serve a stage output for preview."""
    _load_project(project_id)
    if stage == "final":
        output_path = _project_dir(project_id) / "outputs" / video_stem / "final" / f"{format_name}.mp4"
    else:
        output_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / stage / f"{format_name}.mp4"
    if not output_path.exists():
        raise HTTPException(status_code=404, detail="Preview not found")
    return FileResponse(str(output_path), media_type="video/mp4", filename=f"{video_stem}_{stage}_{format_name}.mp4")


@app.get("/projects/{project_id}/subtitles/{video_stem}")
async def get_subtitles(project_id: str, video_stem: str) -> dict:
    """Get the generated SRT content for editing."""
    _load_project(project_id)
    srt_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "subtitles.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="Subtitles not generated yet. Run the subtitle stage first.")
    content = srt_path.read_text(encoding="utf-8")
    return {"srt": content, "video": video_stem}


@app.put("/projects/{project_id}/subtitles/{video_stem}")
async def save_subtitles(project_id: str, video_stem: str, body: dict) -> dict:
    """Save edited SRT content."""
    _load_project(project_id)
    srt_content = body.get("srt", "")
    if not srt_content.strip():
        raise HTTPException(status_code=400, detail="SRT content cannot be empty")
    srt_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "subtitles.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(srt_content, encoding="utf-8")
    return {"message": "Subtitles saved", "video": video_stem}


@app.post("/projects/{project_id}/subtitles/{video_stem}/approve")
async def approve_subtitles(project_id: str, video_stem: str) -> dict:
    """Approve subtitles and mark as ready for burning."""
    _load_project(project_id)
    srt_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "subtitles.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=400, detail="No subtitles to approve")

    # Write approval marker
    approval_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "_approved"
    approval_path.write_text("approved")

    # Update in-memory status
    pipeline_status.setdefault(project_id, {}).setdefault(video_stem, {})
    pipeline_status[project_id][video_stem]["subtitle"] = {"state": "approved"}

    return {"message": "Subtitles approved", "video": video_stem}


@app.post("/projects/{project_id}/pipeline/{video_index}/continue")
async def continue_pipeline(project_id: str, video_index: int) -> dict:
    """Continue the pipeline from subtitle_burn after subtitle approval."""
    config = _load_project(project_id)
    if video_index < 0 or video_index >= len(config.input_videos):
        raise HTTPException(status_code=400, detail="Invalid video index")

    video_path = config.input_videos[video_index]
    video_stem = Path(video_path).stem

    # Check subtitles are approved
    approval_path = _project_dir(project_id) / "outputs" / video_stem / "stages" / "_work" / "_approved"
    if not approval_path.exists():
        raise HTTPException(status_code=400, detail="Subtitles must be approved first")

    pipeline_status.setdefault(project_id, {}).setdefault(video_stem, {})
    remaining = ["subtitle_burn", "logo", "burn"]
    for stage in remaining:
        pipeline_status[project_id][video_stem][stage] = {"state": "running"}

    asyncio.create_task(_run_remaining_stages(project_id, config, video_path, video_stem, remaining))
    return {"message": f"Continuing pipeline for {video_stem}"}


# ---------------------------------------------------------------------------
# Stage execution
# ---------------------------------------------------------------------------

async def _run_stage_async(
    project_id: str,
    config: ProjectConfig,
    video_path: str,
    video_stem: str,
    stage: str,
) -> None:
    """Execute a single pipeline stage in a thread."""
    try:
        await asyncio.get_event_loop().run_in_executor(
            None,
            _run_stage_sync,
            project_id, config, video_path, video_stem, stage,
        )
        pipeline_status[project_id][video_stem][stage] = {"state": "done"}
        logger.info("Stage '%s' done for %s", stage, video_stem)
    except Exception as exc:
        logger.exception("Stage '%s' failed for %s", stage, video_stem)
        pipeline_status[project_id][video_stem][stage] = {"state": "error", "error": str(exc)}


def _update_stage_progress(project_id: str, video_stem: str, stage: str, fmt_done: str):
    """Update in-memory status with per-format progress."""
    ps = pipeline_status.get(project_id, {}).get(video_stem, {}).get(stage, {})
    done_fmts = ps.get("done_formats", [])
    if fmt_done not in done_fmts:
        done_fmts.append(fmt_done)
    ps["done_formats"] = done_fmts
    ps["progress"] = len(done_fmts) / len(FORMATS)
    pipeline_status.setdefault(project_id, {}).setdefault(video_stem, {})[stage] = ps


def _run_stage_sync(
    project_id: str,
    config: ProjectConfig,
    video_path: str,
    video_stem: str,
    stage: str,
) -> None:
    """Run one stage for all 4 formats."""
    config_dict = config.model_dump()
    stage_out = str(_stage_dir(project_id, video_stem, stage))

    # Detect faces once for adapt stage
    cached_segments = None
    if stage == "adapt":
        try:
            cached_segments = _detect_and_segment(video_path)
        except Exception:
            pass

    for fmt_name, dims in FORMATS.items():
        w, h = dims["width"], dims["height"]

        if stage == "adapt":
            processor.crop_video(video_path, w, h, stage_out,
                                 output_name=f"{fmt_name}.mp4",
                                 cached_segments=cached_segments)
            _update_stage_progress(project_id, video_stem, stage, fmt_name)

        elif stage == "subtitle":
            # Stage 2: Generate SRT (transcribe only, no burning yet)
            # Only need to do this once, not per format
            work_dir = str(_stage_dir(project_id, video_stem, "_work"))
            os.makedirs(work_dir, exist_ok=True)
            srt_path = os.path.join(work_dir, "subtitles.srt")
            if not os.path.exists(srt_path):
                audio = processor.extract_audio(video_path, work_dir)
                subtitle_data = processor.transcribe_audio(audio)
                processor.generate_srt(subtitle_data, work_dir)
            # Mark done by creating a marker file
            marker = os.path.join(stage_out, "_srt_ready")
            with open(marker, "w") as f:
                f.write(srt_path)
            return  # Done — one SRT for all formats, no per-format output

        elif stage == "subtitle_burn":
            # Stage 3: Burn subtitles from (possibly edited) SRT into all formats
            work_dir = str(_stage_dir(project_id, video_stem, "_work"))
            srt_path = os.path.join(work_dir, "subtitles.srt")
            if not os.path.exists(srt_path):
                raise RuntimeError("SRT file not found. Run subtitle stage first.")

            prev = str(_stage_dir(project_id, video_stem, "adapt") / f"{fmt_name}.mp4")
            if not os.path.exists(prev):
                raise RuntimeError(f"Adapt output missing for {fmt_name}")

            # Parse SRT back to segments for ASS generation
            subtitle_data = _parse_srt(srt_path)
            ass_path = processor.generate_ass_subtitle(subtitle_data, w, h, work_dir)
            processor.burn_subtitles(prev, ass_path, stage_out, output_name=f"{fmt_name}.mp4")
            _update_stage_progress(project_id, video_stem, stage, fmt_name)

        elif stage == "logo":
            prev_stage = "subtitle_burn"
            prev = str(_stage_dir(project_id, video_stem, prev_stage) / f"{fmt_name}.mp4")
            if not os.path.exists(prev):
                raise RuntimeError(f"Subtitle burn output missing for {fmt_name}")

            logos = config_dict.get("logos", {})
            result = processor.overlay_logos(
                prev, logos.get("bullet"), logos.get("show"), w, h, stage_out,
                output_name=f"{fmt_name}.mp4",
            )
            if result == prev:
                shutil.copy2(prev, os.path.join(stage_out, f"{fmt_name}.mp4"))
            _update_stage_progress(project_id, video_stem, stage, fmt_name)

        elif stage == "burn":
            # Stage 4: Chime + outro → final
            prev = str(_stage_dir(project_id, video_stem, "logo") / f"{fmt_name}.mp4")
            if not os.path.exists(prev):
                raise RuntimeError(f"Logo output missing for {fmt_name}")

            final_dir = str(_project_dir(project_id) / "outputs" / video_stem / "final")
            os.makedirs(final_dir, exist_ok=True)
            work_dir = str(_stage_dir(project_id, video_stem, f"_work_burn_{fmt_name}"))
            os.makedirs(work_dir, exist_ok=True)

            current = prev
            # Add chime before outro
            current = processor.add_chime(current, work_dir)
            # Append outro (with audio preserved)
            outros = config_dict.get("outros", {})
            outro_path = outros.get(fmt_name)
            current = processor.append_outro(current, outro_path, work_dir)

            final_path = os.path.join(final_dir, f"{fmt_name}.mp4")
            if current != prev:
                shutil.move(current, final_path)
            else:
                shutil.copy2(current, final_path)

            # Also put in stage dir for consistency
            shutil.copy2(final_path, os.path.join(stage_out, f"{fmt_name}.mp4"))
            _update_stage_progress(project_id, video_stem, stage, fmt_name)


async def _run_all_stages_async(
    project_id: str,
    config: ProjectConfig,
    video_path: str,
    video_stem: str,
) -> None:
    """Run adapt + subtitle, then PAUSE for approval."""
    pre_approval = ["adapt", "subtitle"]
    for stage in pre_approval:
        pipeline_status[project_id][video_stem][stage] = {"state": "running"}
        try:
            await asyncio.get_event_loop().run_in_executor(
                None,
                _run_stage_sync,
                project_id, config, video_path, video_stem, stage,
            )
            if stage == "subtitle":
                pipeline_status[project_id][video_stem][stage] = {"state": "awaiting_approval"}
            else:
                pipeline_status[project_id][video_stem][stage] = {"state": "done"}
            logger.info("Stage '%s' done for %s", stage, video_stem)
        except Exception as exc:
            logger.exception("Stage '%s' failed for %s", stage, video_stem)
            pipeline_status[project_id][video_stem][stage] = {"state": "error", "error": str(exc)}
            return
    # Reset remaining stages to idle (they wait for approval)
    for stage in ["subtitle_burn", "logo", "burn"]:
        pipeline_status[project_id][video_stem][stage] = {"state": "idle"}
    logger.info("Pipeline paused for subtitle approval: %s", video_stem)


async def _run_remaining_stages(
    project_id: str,
    config: ProjectConfig,
    video_path: str,
    video_stem: str,
    stages: list[str],
) -> None:
    """Run remaining stages after subtitle approval."""
    for stage in stages:
        pipeline_status[project_id][video_stem][stage] = {"state": "running"}
        try:
            await asyncio.get_event_loop().run_in_executor(
                None,
                _run_stage_sync,
                project_id, config, video_path, video_stem, stage,
            )
            pipeline_status[project_id][video_stem][stage] = {"state": "done"}
            logger.info("Stage '%s' done for %s", stage, video_stem)
        except Exception as exc:
            logger.exception("Stage '%s' failed for %s", stage, video_stem)
            pipeline_status[project_id][video_stem][stage] = {"state": "error", "error": str(exc)}
            break


# ---------------------------------------------------------------------------
# Quick Subtitle Mode (standalone, no project)
# ---------------------------------------------------------------------------

QUICK_DIR = BASE_DIR / "quick"
QUICK_DIR.mkdir(parents=True, exist_ok=True)

# In-memory status for quick jobs: { job_id: { state, step, error, formats } }
quick_status: dict[str, dict] = {}


@app.post("/quick/upload")
async def quick_upload(file: UploadFile) -> dict:
    """Upload a video for quick subtitle mode. Returns a job_id."""
    import uuid
    job_id = uuid.uuid4().hex[:12]
    job_dir = QUICK_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    filename = file.filename or "video.mp4"
    dest = job_dir / filename
    with open(dest, "wb") as f:
        content = await file.read()
        f.write(content)

    # Save metadata
    meta = {"video_path": str(dest), "filename": filename, "stem": Path(filename).stem}
    with open(job_dir / "meta.json", "w") as f:
        json.dump(meta, f)

    quick_status[job_id] = {"state": "uploaded", "step": None, "error": None, "formats": {}}
    return {"job_id": job_id, "filename": filename}


@app.post("/quick/{job_id}/transcribe")
async def quick_transcribe(job_id: str) -> dict:
    """Transcribe the uploaded video (adapt + generate SRT)."""
    job_dir = QUICK_DIR / job_id
    meta_path = job_dir / "meta.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Job not found")

    with open(meta_path) as f:
        meta = json.load(f)

    quick_status[job_id] = {"state": "processing", "step": "transcribing", "error": None, "formats": {}}

    asyncio.create_task(_quick_transcribe(job_id, meta["video_path"], job_dir))
    return {"message": "Transcription started"}


async def _quick_transcribe(job_id: str, video_path: str, job_dir: Path) -> None:
    try:
        work_dir = str(job_dir / "work")
        os.makedirs(work_dir, exist_ok=True)

        # Extract audio and transcribe
        audio = await asyncio.get_event_loop().run_in_executor(
            None, processor.extract_audio, video_path, work_dir)
        subtitle_data = await asyncio.get_event_loop().run_in_executor(
            None, processor.transcribe_audio, audio)
        await asyncio.get_event_loop().run_in_executor(
            None, processor.generate_srt, subtitle_data, work_dir)

        quick_status[job_id] = {"state": "awaiting_approval", "step": "transcribed", "error": None, "formats": {}}
        logger.info("Quick transcription done for %s", job_id)
    except Exception as exc:
        logger.exception("Quick transcription failed for %s", job_id)
        quick_status[job_id] = {"state": "error", "step": "transcribing", "error": str(exc), "formats": {}}


@app.get("/quick/{job_id}/status")
async def quick_get_status(job_id: str) -> dict:
    job_dir = QUICK_DIR / job_id
    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="Job not found")

    status = quick_status.get(job_id, {"state": "unknown", "step": None, "error": None, "formats": {}})

    # Check for output files
    output_dir = job_dir / "output"
    formats = {}
    if output_dir.exists():
        for f in output_dir.iterdir():
            if f.suffix == ".mp4":
                formats[f.stem] = {"size_mb": round(f.stat().st_size / (1024 * 1024), 1)}
    status["formats"] = formats
    return status


@app.get("/quick/{job_id}/subtitles")
async def quick_get_subtitles(job_id: str) -> dict:
    srt_path = QUICK_DIR / job_id / "work" / "subtitles.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="Subtitles not ready")
    return {"srt": srt_path.read_text(encoding="utf-8")}


@app.put("/quick/{job_id}/subtitles")
async def quick_save_subtitles(job_id: str, body: dict) -> dict:
    srt_content = body.get("srt", "")
    if not srt_content.strip():
        raise HTTPException(status_code=400, detail="Empty SRT")
    srt_path = QUICK_DIR / job_id / "work" / "subtitles.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(srt_content, encoding="utf-8")
    return {"message": "Saved"}


@app.post("/quick/{job_id}/burn")
async def quick_burn(job_id: str) -> dict:
    """Burn subtitles into all 4 formats (center crop, no face tracking)."""
    job_dir = QUICK_DIR / job_id
    meta_path = job_dir / "meta.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Job not found")

    srt_path = job_dir / "work" / "subtitles.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=400, detail="No subtitles to burn")

    with open(meta_path) as f:
        meta = json.load(f)

    quick_status[job_id] = {"state": "processing", "step": "burning", "error": None, "formats": {}}
    asyncio.create_task(_quick_burn(job_id, meta["video_path"], job_dir))
    return {"message": "Burning started"}


async def _quick_burn(job_id: str, video_path: str, job_dir: Path) -> None:
    try:
        work_dir = str(job_dir / "work")
        srt_path = os.path.join(work_dir, "subtitles.srt")
        output_dir = str(job_dir / "output")
        os.makedirs(output_dir, exist_ok=True)

        subtitle_data = _parse_srt(srt_path)

        for fmt_name, dims in FORMATS.items():
            w, h = dims["width"], dims["height"]
            fmt_work = os.path.join(work_dir, fmt_name)
            os.makedirs(fmt_work, exist_ok=True)

            quick_status[job_id]["step"] = f"burning_{fmt_name}"

            # Crop (center, no face tracking for speed)
            cropped = await asyncio.get_event_loop().run_in_executor(
                None, processor.crop_video, video_path, w, h, fmt_work, "cropped.mp4", False)

            # Generate ASS and burn
            ass_path = await asyncio.get_event_loop().run_in_executor(
                None, processor.generate_ass_subtitle, subtitle_data, w, h, fmt_work)
            burned = await asyncio.get_event_loop().run_in_executor(
                None, processor.burn_subtitles, cropped, ass_path, fmt_work, "burned.mp4")

            final = os.path.join(output_dir, f"{fmt_name}.mp4")
            shutil.move(burned, final)

        quick_status[job_id] = {"state": "done", "step": "complete", "error": None, "formats": {}}
        logger.info("Quick burn done for %s", job_id)
    except Exception as exc:
        logger.exception("Quick burn failed for %s", job_id)
        quick_status[job_id] = {"state": "error", "step": "burning", "error": str(exc), "formats": {}}


@app.get("/quick/{job_id}/download/{format_name}")
async def quick_download(job_id: str, format_name: str):
    output_path = QUICK_DIR / job_id / "output" / f"{format_name}.mp4"
    if not output_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(str(output_path), media_type="video/mp4", filename=f"{format_name}.mp4")


# ---------------------------------------------------------------------------
# SRT Studio — Multi-video parallel SRT workspace
# ---------------------------------------------------------------------------

SRT_STUDIO_DIR = BASE_DIR / "srt_studio"
SRT_STUDIO_DIR.mkdir(parents=True, exist_ok=True)

# In-memory: { workspace_id: { videos: { video_id: { state, filename, ... } } } }
srt_workspaces: dict[str, dict] = {}


def _ws_dir(ws_id: str) -> Path:
    return SRT_STUDIO_DIR / ws_id


def _load_workspace(ws_id: str) -> dict:
    meta_path = _ws_dir(ws_id) / "workspace.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="Workspace not found")
    with open(meta_path) as f:
        return json.load(f)


def _save_workspace(ws_id: str, data: dict) -> None:
    d = _ws_dir(ws_id)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "workspace.json", "w") as f:
        json.dump(data, f, indent=2)


@app.post("/srt-studio/create")
async def srt_studio_create(body: dict) -> dict:
    """Create a new SRT workspace."""
    import uuid
    ws_id = uuid.uuid4().hex[:12]
    name = body.get("name", "Untitled Workspace")
    data = {
        "id": ws_id,
        "name": name,
        "created_at": __import__("datetime").datetime.now().isoformat(),
        "videos": {},
    }
    _save_workspace(ws_id, data)
    return data


@app.get("/srt-studio")
async def srt_studio_list() -> list[dict]:
    """List all SRT workspaces."""
    workspaces = []
    if SRT_STUDIO_DIR.exists():
        for child in sorted(SRT_STUDIO_DIR.iterdir()):
            meta = child / "workspace.json"
            if meta.is_file():
                with open(meta) as f:
                    try:
                        workspaces.append(json.load(f))
                    except Exception:
                        pass
    return workspaces


@app.get("/srt-studio/{ws_id}")
async def srt_studio_get(ws_id: str) -> dict:
    """Get workspace with per-video transcription status."""
    data = _load_workspace(ws_id)
    # Merge in-memory status
    mem = srt_workspaces.get(ws_id, {}).get("videos", {})
    for vid, info in data.get("videos", {}).items():
        if vid in mem:
            info["state"] = mem[vid].get("state", info.get("state", "uploaded"))
            info["error"] = mem[vid].get("error")
    return data


@app.delete("/srt-studio/{ws_id}", status_code=204, response_class=Response)
async def srt_studio_delete(ws_id: str):
    d = _ws_dir(ws_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    srt_workspaces.pop(ws_id, None)


@app.post("/srt-studio/{ws_id}/upload")
async def srt_studio_upload(ws_id: str, files: list[UploadFile]) -> dict:
    """Upload one or more videos to the workspace."""
    import uuid
    data = _load_workspace(ws_id)
    ws_dir = _ws_dir(ws_id)
    (ws_dir / "videos").mkdir(exist_ok=True)

    added = []
    for file in files:
        vid = uuid.uuid4().hex[:8]
        filename = file.filename or f"video_{vid}.mp4"
        dest = ws_dir / "videos" / f"{vid}_{filename}"
        with open(dest, "wb") as f:
            content = await file.read()
            f.write(content)

        data["videos"][vid] = {
            "id": vid,
            "filename": filename,
            "path": str(dest),
            "state": "uploaded",
            "error": None,
        }
        added.append(vid)

    _save_workspace(ws_id, data)
    return {"added": len(added), "video_ids": added}


@app.post("/srt-studio/{ws_id}/transcribe/{video_id}")
async def srt_studio_transcribe(ws_id: str, video_id: str) -> dict:
    """Start transcription for a single video."""
    data = _load_workspace(ws_id)
    vid_info = data["videos"].get(video_id)
    if not vid_info:
        raise HTTPException(status_code=404, detail="Video not found")

    srt_workspaces.setdefault(ws_id, {"videos": {}})
    srt_workspaces[ws_id]["videos"][video_id] = {"state": "transcribing"}

    asyncio.create_task(_srt_studio_transcribe(ws_id, video_id, vid_info["path"]))
    return {"message": f"Transcribing {vid_info['filename']}"}


@app.post("/srt-studio/{ws_id}/transcribe-all")
async def srt_studio_transcribe_all(ws_id: str) -> dict:
    """Start transcription for all un-transcribed videos in parallel."""
    data = _load_workspace(ws_id)
    srt_workspaces.setdefault(ws_id, {"videos": {}})

    started = 0
    for vid, info in data["videos"].items():
        srt_path = _ws_dir(ws_id) / "srt" / f"{vid}.srt"
        current_state = srt_workspaces.get(ws_id, {}).get("videos", {}).get(vid, {}).get("state")
        if not srt_path.exists() and current_state != "transcribing":
            srt_workspaces[ws_id]["videos"][vid] = {"state": "transcribing"}
            asyncio.create_task(_srt_studio_transcribe(ws_id, vid, info["path"]))
            started += 1

    return {"started": started}


async def _srt_studio_transcribe(ws_id: str, video_id: str, video_path: str) -> None:
    try:
        ws_dir = _ws_dir(ws_id)
        work_dir = str(ws_dir / "work" / video_id)
        os.makedirs(work_dir, exist_ok=True)
        srt_dir = ws_dir / "srt"
        srt_dir.mkdir(exist_ok=True)

        audio = await asyncio.get_event_loop().run_in_executor(
            None, processor.extract_audio, video_path, work_dir)
        subtitle_data = await asyncio.get_event_loop().run_in_executor(
            None, processor.transcribe_audio, audio)
        await asyncio.get_event_loop().run_in_executor(
            None, processor.generate_srt, subtitle_data, work_dir)

        # Copy SRT to srt dir
        shutil.copy2(os.path.join(work_dir, "subtitles.srt"), str(srt_dir / f"{video_id}.srt"))

        srt_workspaces[ws_id]["videos"][video_id] = {"state": "done"}
        logger.info("SRT Studio: transcribed %s", video_id)
    except Exception as exc:
        logger.exception("SRT Studio transcription failed: %s", video_id)
        srt_workspaces[ws_id]["videos"][video_id] = {"state": "error", "error": str(exc)}


@app.get("/srt-studio/{ws_id}/srt/{video_id}")
async def srt_studio_get_srt(ws_id: str, video_id: str) -> dict:
    srt_path = _ws_dir(ws_id) / "srt" / f"{video_id}.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="SRT not ready")
    return {"srt": srt_path.read_text(encoding="utf-8"), "video_id": video_id}


@app.put("/srt-studio/{ws_id}/srt/{video_id}")
async def srt_studio_save_srt(ws_id: str, video_id: str, body: dict) -> dict:
    srt_content = body.get("srt", "")
    if not srt_content.strip():
        raise HTTPException(status_code=400, detail="Empty SRT")
    srt_dir = _ws_dir(ws_id) / "srt"
    srt_dir.mkdir(exist_ok=True)
    (srt_dir / f"{video_id}.srt").write_text(srt_content, encoding="utf-8")
    return {"message": "Saved"}


@app.get("/srt-studio/{ws_id}/srt/{video_id}/download")
async def srt_studio_download_srt(ws_id: str, video_id: str):
    srt_path = _ws_dir(ws_id) / "srt" / f"{video_id}.srt"
    if not srt_path.exists():
        raise HTTPException(status_code=404, detail="SRT not found")
    data = _load_workspace(ws_id)
    vid_info = data["videos"].get(video_id, {})
    filename = vid_info.get("filename", "video").rsplit(".", 1)[0] + ".srt"
    return FileResponse(str(srt_path), media_type="text/plain", filename=filename)


@app.get("/srt-studio/{ws_id}/video/{video_id}")
async def srt_studio_serve_video(ws_id: str, video_id: str):
    """Serve the original video for preview."""
    data = _load_workspace(ws_id)
    vid_info = data["videos"].get(video_id)
    if not vid_info:
        raise HTTPException(status_code=404, detail="Video not found")
    return FileResponse(vid_info["path"], media_type="video/mp4")


# ---------------------------------------------------------------------------
# Bulk Adapt — multi-video bulk face-track crop + logo + outro (no subs)
# ---------------------------------------------------------------------------

BULK_DIR = BASE_DIR / "bulk"
BULK_DIR.mkdir(parents=True, exist_ok=True)

# In-memory status: { ws_id: { video_id: { state, progress, done_formats, error } } }
bulk_status: dict[str, dict] = {}
# Track running asyncio tasks per (ws_id, video_id) so we can cancel them
bulk_tasks: dict[tuple, "asyncio.Task"] = {}


async def _run_executor_keyed(key: tuple, fn, *args):
    """run_in_executor wrapper that sets processor's thread-local cancel key
    so any ffmpeg subprocess started inside `fn` is registered for cancellation."""
    loop = asyncio.get_event_loop()
    def _wrapped():
        processor_mod.set_cancel_key(key)
        try:
            return fn(*args)
        finally:
            processor_mod.set_cancel_key(None)
    return await loop.run_in_executor(None, _wrapped)


def _bulk_ws_dir(ws_id: str) -> Path:
    return BULK_DIR / ws_id


def _load_bulk_ws(ws_id: str) -> dict:
    meta = _bulk_ws_dir(ws_id) / "workspace.json"
    if not meta.exists():
        raise HTTPException(status_code=404, detail="Workspace not found")
    with open(meta) as f:
        return json.load(f)


def _save_bulk_ws(ws_id: str, data: dict) -> None:
    d = _bulk_ws_dir(ws_id)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "workspace.json", "w") as f:
        json.dump(data, f, indent=2)


@app.post("/bulk/create")
async def bulk_create(body: dict) -> dict:
    import uuid
    ws_id = uuid.uuid4().hex[:12]
    mode = body.get("mode", "media")
    data = {
        "id": ws_id,
        "name": body.get("name", "Bulk Workspace"),
        "created_at": __import__("datetime").datetime.now().isoformat(),
        "mode": mode,
        "videos": {},
        "bullet_logo": None,
        "show_logo": None,
        "face_track": True,
        "intros": {"vertical": None, "square": None, "portrait_alt": None, "landscape": None},
        "posters": {"vertical": None, "square": None, "portrait_alt": None, "landscape": None},
        "outros": {"vertical": None, "square": None, "portrait_alt": None, "landscape": None},
        "outro_youtube": None,
        "outro_insta": None,
    }
    _save_bulk_ws(ws_id, data)
    return data


@app.get("/bulk")
async def bulk_list() -> list[dict]:
    workspaces = []
    if BULK_DIR.exists():
        for child in sorted(BULK_DIR.iterdir()):
            meta = child / "workspace.json"
            if meta.is_file():
                with open(meta) as f:
                    try:
                        workspaces.append(json.load(f))
                    except Exception:
                        pass
    return workspaces


@app.get("/bulk/{ws_id}")
async def bulk_get(ws_id: str) -> dict:
    data = _load_bulk_ws(ws_id)
    mem = bulk_status.get(ws_id, {})
    for vid, info in data.get("videos", {}).items():
        if vid in mem:
            info["state"] = mem[vid].get("state", info.get("state", "uploaded"))
            info["progress"] = mem[vid].get("progress", 0)
            info["done_formats"] = mem[vid].get("done_formats", [])
            info["error"] = mem[vid].get("error")
            info["stage"] = mem[vid].get("stage")

        # Per-stage info: outputs + approval
        info["stages"] = {
            "adapt": {
                "outputs": _stage_outputs(ws_id, vid, "adapt"),
                "approved": _is_approved(ws_id, vid, "adapt"),
            },
            "logos": {
                "outputs": _stage_outputs(ws_id, vid, "logos"),
                "approved": _is_approved(ws_id, vid, "logos"),
            },
            "outro": {
                "outputs": {f.stem: {"size_mb": round(f.stat().st_size / (1024*1024), 1)}
                            for f in (_bulk_ws_dir(ws_id) / "outputs" / vid).glob("*.mp4")
                            if (_bulk_ws_dir(ws_id) / "outputs" / vid).exists()},
                "approved": _is_approved(ws_id, vid, "outro"),
            },
        }
    return data


@app.delete("/bulk/{ws_id}", status_code=204, response_class=Response)
async def bulk_delete(ws_id: str):
    d = _bulk_ws_dir(ws_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    bulk_status.pop(ws_id, None)


@app.delete("/bulk/{ws_id}/video/{video_id}", status_code=204, response_class=Response)
async def bulk_delete_video(ws_id: str, video_id: str):
    """Delete a single video and all its outputs from the workspace."""
    key = (ws_id, video_id)
    processor_mod.cancel_key(key)
    task = bulk_tasks.pop(key, None)
    if task and not task.done():
        task.cancel()
    processor_mod.clear_cancel(key)
    # Remove from in-memory status
    bulk_status.get(ws_id, {}).pop(video_id, None)
    # Remove from workspace JSON
    data = _load_bulk_ws(ws_id)
    vid_info = data["videos"].pop(video_id, None)
    _save_bulk_ws(ws_id, data)
    # Delete files: uploaded video, stage outputs, work dir
    if vid_info:
        src = _bulk_ws_dir(ws_id) / "videos" / vid_info.get("filename", "")
        if src.exists():
            src.unlink(missing_ok=True)
    stages_dir = _bulk_ws_dir(ws_id) / "stages" / video_id
    work_dir = _bulk_ws_dir(ws_id) / "work" / video_id
    shutil.rmtree(stages_dir, ignore_errors=True)
    shutil.rmtree(work_dir, ignore_errors=True)


@app.delete("/bulk/{ws_id}/videos/all", status_code=204, response_class=Response)
async def bulk_delete_all_videos(ws_id: str):
    """Delete all videos from the workspace (keep workspace settings/logos)."""
    # Cancel all running tasks
    for (wid, vid) in list(bulk_tasks.keys()):
        if wid != ws_id:
            continue
        key = (ws_id, vid)
        processor_mod.cancel_key(key)
        task = bulk_tasks.pop(key, None)
        if task and not task.done():
            task.cancel()
        processor_mod.clear_cancel(key)
    bulk_status.pop(ws_id, None)
    data = _load_bulk_ws(ws_id)
    data["videos"] = {}
    _save_bulk_ws(ws_id, data)
    # Wipe stages + work dirs
    stages_dir = _bulk_ws_dir(ws_id) / "stages"
    work_dir = _bulk_ws_dir(ws_id) / "work"
    videos_dir = _bulk_ws_dir(ws_id) / "videos"
    shutil.rmtree(stages_dir, ignore_errors=True)
    shutil.rmtree(work_dir, ignore_errors=True)
    shutil.rmtree(videos_dir, ignore_errors=True)


@app.post("/bulk/{ws_id}/settings")
async def bulk_update_settings(ws_id: str, body: dict) -> dict:
    data = _load_bulk_ws(ws_id)
    if "face_track" in body:
        data["face_track"] = bool(body["face_track"])
    if "mode" in body and body["mode"] in ("media", "social", "platform", "set1_media", "merge"):
        data["mode"] = body["mode"]
    if "trim_start" in body:
        data["trim_start"] = bool(body["trim_start"])
    if "trim_end" in body:
        data["trim_end"] = bool(body["trim_end"])
    if "trim_start_sec" in body:
        try:
            data["trim_start_sec"] = max(0.0, min(10.0, float(body["trim_start_sec"])))
        except (TypeError, ValueError):
            pass
    if "trim_end_sec" in body:
        try:
            data["trim_end_sec"] = max(0.0, min(10.0, float(body["trim_end_sec"])))
        except (TypeError, ValueError):
            pass
    if "per_video_posters" in body:
        data["per_video_posters"] = bool(body["per_video_posters"])
    if "per_batch_posters" in body:
        data["per_batch_posters"] = bool(body["per_batch_posters"])
    if "apply_logos" in body:
        data["apply_logos"] = bool(body["apply_logos"])
    if "auto_approve" in body:
        data["auto_approve"] = bool(body["auto_approve"])
    _save_bulk_ws(ws_id, data)
    return {
        "face_track": data.get("face_track", True),
        "mode": data.get("mode", "media"),
        "trim_start_sec": data.get("trim_start_sec", 2.0 if data.get("trim_start") else 0.0),
        "trim_end_sec": data.get("trim_end_sec", 4.0 if data.get("trim_end") else 0.0),
        "per_video_posters": data.get("per_video_posters", False),
        "per_batch_posters": data.get("per_batch_posters", False),
        "apply_logos": data.get("apply_logos", True),
        "auto_approve": data.get("auto_approve", False),
    }


_VALID_FMTS = {"vertical", "square", "portrait_alt", "landscape"}


def _parse_video_asset_type(type: str) -> tuple[str, str | None]:
    """Return (kind, fmt). kind in {'poster','show_logo','outro_youtube','outro_insta','poster_fmt','outro_fmt'}."""
    if type in ("poster", "show_logo", "outro_youtube", "outro_insta"):
        return (type, None)
    for prefix, kind in (("poster_", "poster_fmt"), ("outro_", "outro_fmt")):
        if type.startswith(prefix):
            fmt = type[len(prefix):]
            if fmt in _VALID_FMTS:
                return (kind, fmt)
    raise HTTPException(status_code=400, detail=f"Invalid type: {type}")


@app.post("/bulk/{ws_id}/video-trim/{video_id}")
async def bulk_set_video_trim(ws_id: str, video_id: str, body: dict) -> dict:
    """Set per-video trim overrides. *_sec: float seconds (0-10), or null = inherit."""
    data = _load_bulk_ws(ws_id)
    if video_id not in data.get("videos", {}):
        raise HTTPException(status_code=404, detail="Video not found")
    v = data["videos"][video_id]
    for key in ("trim_start_sec", "trim_end_sec"):
        if key in body:
            val = body[key]
            if val is None:
                v[key] = None
            else:
                try:
                    v[key] = max(0.0, min(10.0, float(val)))
                except (TypeError, ValueError):
                    pass
    # Legacy bool key still accepted for backward compat
    for key in ("trim_start", "trim_end"):
        if key in body:
            val = body[key]
            v[key] = bool(val) if val is not None else None
    _save_bulk_ws(ws_id, data)
    return {
        "trim_start_sec": v.get("trim_start_sec"),
        "trim_end_sec": v.get("trim_end_sec"),
    }


def _ws_trim_sec(data: dict, key: str) -> float:
    """Get workspace trim seconds with legacy bool fallback. key: trim_start | trim_end."""
    sec = data.get(f"{key}_sec")
    if sec is not None:
        try:
            return max(0.0, min(10.0, float(sec)))
        except (TypeError, ValueError):
            pass
    if data.get(key):
        return 2.0 if key == "trim_start" else 4.0
    return 0.0


def _video_trim_sec(vinfo: dict, ws_data: dict, key: str) -> float:
    """Per-video trim in seconds with workspace + legacy fallback. 0 = no trim."""
    v_sec = vinfo.get(f"{key}_sec")
    if v_sec is not None:
        try:
            return max(0.0, min(10.0, float(v_sec)))
        except (TypeError, ValueError):
            pass
    legacy = vinfo.get(key)
    if legacy is True:
        return 2.0 if key == "trim_start" else 4.0
    if legacy is False:
        return 0.0
    return _ws_trim_sec(ws_data, key)


@app.post("/bulk/{ws_id}/video-asset/{video_id}")
async def bulk_upload_video_asset(ws_id: str, video_id: str, type: str, file: UploadFile) -> dict:
    """Upload a per-video asset. type:
       'poster' (single, platform) | 'show_logo'
       'poster_<fmt>' | 'outro_<fmt>' (per format, set1_media/media)
    """
    kind, fmt = _parse_video_asset_type(type)
    data = _load_bulk_ws(ws_id)
    if video_id not in data.get("videos", {}):
        raise HTTPException(status_code=404, detail="Video not found")
    assets_dir = _bulk_ws_dir(ws_id) / "assets"
    assets_dir.mkdir(exist_ok=True)
    ext = Path(file.filename or "f").suffix or ".png"
    dest = assets_dir / f"video_{type}_{video_id}{ext}"
    with open(dest, "wb") as f:
        content = await file.read()
        f.write(content)
    v = data["videos"][video_id]
    if kind in ("poster", "show_logo", "outro_youtube", "outro_insta"):
        v[kind] = str(dest)
    else:
        dict_key = "posters" if kind == "poster_fmt" else "outros"
        v.setdefault(dict_key, {})[fmt] = str(dest)
    _save_bulk_ws(ws_id, data)
    return {"path": str(dest)}


@app.delete("/bulk/{ws_id}/video-asset/{video_id}", status_code=204, response_class=Response)
async def bulk_clear_video_asset(ws_id: str, video_id: str, type: str) -> Response:
    kind, fmt = _parse_video_asset_type(type)
    data = _load_bulk_ws(ws_id)
    if video_id not in data.get("videos", {}):
        raise HTTPException(status_code=404, detail="Video not found")
    v = data["videos"][video_id]
    if kind in ("poster", "show_logo", "outro_youtube", "outro_insta"):
        path_str = v.get(kind)
        v[kind] = None
    else:
        dict_key = "posters" if kind == "poster_fmt" else "outros"
        path_str = v.get(dict_key, {}).get(fmt)
        v.setdefault(dict_key, {})[fmt] = None
    if path_str:
        try:
            Path(path_str).unlink(missing_ok=True)
        except Exception:
            pass
    _save_bulk_ws(ws_id, data)
    return Response(status_code=204)


BATCH_SIZE = 3


def _get_batch(data: dict, batch_idx: int) -> dict:
    """Get/create the batch entry at `batch_idx`. Stored as sparse list."""
    batches = data.setdefault("batches", [])
    while len(batches) <= batch_idx:
        batches.append({"poster": None, "posters": {}, "outros": {},
                        "outro_youtube": None, "outro_insta": None})
    return batches[batch_idx]


@app.post("/bulk/{ws_id}/batch-asset/{batch_idx}")
async def bulk_upload_batch_asset(ws_id: str, batch_idx: int, type: str, file: UploadFile) -> dict:
    """Upload a per-batch asset. Same `type` vocabulary as video-asset."""
    kind, fmt = _parse_video_asset_type(type)
    data = _load_bulk_ws(ws_id)
    assets_dir = _bulk_ws_dir(ws_id) / "assets"
    assets_dir.mkdir(exist_ok=True)
    ext = Path(file.filename or "f").suffix or ".png"
    dest = assets_dir / f"batch_{batch_idx}_{type}{ext}"
    with open(dest, "wb") as f:
        content = await file.read()
        f.write(content)
    b = _get_batch(data, batch_idx)
    if kind in ("poster", "show_logo", "outro_youtube", "outro_insta"):
        b[kind] = str(dest)
    else:
        dict_key = "posters" if kind == "poster_fmt" else "outros"
        b.setdefault(dict_key, {})[fmt] = str(dest)
    _save_bulk_ws(ws_id, data)
    return {"path": str(dest)}


@app.delete("/bulk/{ws_id}/batch-asset/{batch_idx}", status_code=204, response_class=Response)
async def bulk_clear_batch_asset(ws_id: str, batch_idx: int, type: str) -> Response:
    kind, fmt = _parse_video_asset_type(type)
    data = _load_bulk_ws(ws_id)
    batches = data.get("batches", [])
    if batch_idx >= len(batches):
        return Response(status_code=204)
    b = batches[batch_idx]
    if kind in ("poster", "show_logo", "outro_youtube", "outro_insta"):
        path_str = b.get(kind)
        b[kind] = None
    else:
        dict_key = "posters" if kind == "poster_fmt" else "outros"
        path_str = b.get(dict_key, {}).get(fmt)
        b.setdefault(dict_key, {})[fmt] = None
    if path_str:
        try:
            Path(path_str).unlink(missing_ok=True)
        except Exception:
            pass
    _save_bulk_ws(ws_id, data)
    return Response(status_code=204)


def _get_mode_formats(data: dict) -> dict[str, dict[str, int]]:
    """Return the FORMATS dict filtered by workspace mode."""
    mode = data.get("mode", "media")
    if mode in ("social", "platform"):
        return {"vertical": FORMATS["vertical"]}
    return FORMATS


async def _auto_run_stage(ws_id: str, video_id: str, stage: str, data: dict | None = None) -> None:
    """Queue a stage task for a video — used for auto-start on upload and after approval."""
    if data is None:
        data = _load_bulk_ws(ws_id)
    vid_info = data["videos"].get(video_id)
    if not vid_info:
        return

    key = (ws_id, video_id)
    # Cancel any prior task
    prior = bulk_tasks.get(key)
    if prior and not prior.done():
        processor_mod.cancel_key(key)
        prior.cancel()
    processor_mod.clear_cancel(key)

    bulk_status.setdefault(ws_id, {})[video_id] = {
        "state": "queued", "stage": stage, "progress": 0, "done_formats": [],
    }

    async def _runner(v=video_id, s=stage, d=data):
        k = (ws_id, v)
        async with _get_bulk_sem():
            try:
                if s == "adapt":
                    await _stage_adapt(ws_id, v, d["videos"][v]["path"], d)
                elif s == "logos":
                    fresh = _load_bulk_ws(ws_id)
                    await _stage_logos(ws_id, v, fresh)
                elif s == "outro":
                    fresh = _load_bulk_ws(ws_id)
                    await _stage_outro(ws_id, v, fresh)
            except asyncio.CancelledError:
                processor_mod.cancel_key(k)
                bulk_status[ws_id][v] = {
                    "state": "cancelled", "stage": s, "progress": 0,
                    "done_formats": [], "error": "Cancelled by user",
                }
                raise
            except Exception as exc:
                if processor_mod.is_cancelled(k):
                    bulk_status[ws_id][v] = {
                        "state": "cancelled", "stage": s, "progress": 0,
                        "done_formats": [], "error": "Cancelled by user",
                    }
                else:
                    logger.exception("Auto stage %s failed: %s", s, v)
                    bulk_status[ws_id][v] = {
                        "state": "error", "stage": s, "progress": 0,
                        "done_formats": [], "error": str(exc),
                    }
            finally:
                processor_mod.clear_cancel(k)
                bulk_tasks.pop(k, None)

    task = asyncio.create_task(_runner())
    bulk_tasks[key] = task


@app.post("/bulk/{ws_id}/upload-videos")
async def bulk_upload_videos(ws_id: str, files: list[UploadFile]) -> dict:
    import uuid
    data = _load_bulk_ws(ws_id)
    videos_dir = _bulk_ws_dir(ws_id) / "videos"
    videos_dir.mkdir(exist_ok=True)
    added = []
    for file in files:
        vid = uuid.uuid4().hex[:8]
        filename = file.filename or f"video_{vid}.mp4"
        dest = videos_dir / f"{vid}_{filename}"
        with open(dest, "wb") as f:
            content = await file.read()
            f.write(content)
        data["videos"][vid] = {
            "id": vid, "filename": filename, "path": str(dest),
            "state": "uploaded", "error": None, "progress": 0, "done_formats": [],
        }
        added.append(vid)
    _save_bulk_ws(ws_id, data)

    # Auto-start adapt for every newly uploaded video in parallel
    for vid in added:
        await _auto_run_stage(ws_id, vid, "adapt", data)

    return {"added": len(added)}


@app.post("/bulk/{ws_id}/upload-asset")
async def bulk_upload_asset(ws_id: str, type: str, file: UploadFile) -> dict:
    """type: bullet_logo | show_logo | outro_vertical | outro_square | outro_portrait_alt | outro_landscape"""
    data = _load_bulk_ws(ws_id)
    assets_dir = _bulk_ws_dir(ws_id) / "assets"
    assets_dir.mkdir(exist_ok=True)

    ext = Path(file.filename or "f").suffix or ".bin"
    name_map = {
        "bullet_logo": f"bullet_logo{ext}",
        "show_logo": f"show_logo{ext}",
        "intro_vertical": f"intro_vertical{ext}",
        "intro_square": f"intro_square{ext}",
        "intro_portrait_alt": f"intro_portrait_alt{ext}",
        "intro_landscape": f"intro_landscape{ext}",
        "poster_vertical": f"poster_vertical{ext}",
        "poster_square": f"poster_square{ext}",
        "poster_portrait_alt": f"poster_portrait_alt{ext}",
        "poster_landscape": f"poster_landscape{ext}",
        "outro_vertical": f"outro_vertical{ext}",
        "outro_square": f"outro_square{ext}",
        "outro_portrait_alt": f"outro_portrait_alt{ext}",
        "outro_landscape": f"outro_landscape{ext}",
        "outro_youtube": f"outro_youtube{ext}",
        "outro_insta": f"outro_insta{ext}",
    }
    if type not in name_map:
        raise HTTPException(status_code=400, detail=f"Invalid asset type: {type}")

    dest = assets_dir / name_map[type]
    with open(dest, "wb") as f:
        content = await file.read()
        f.write(content)

    dest_str = str(dest)
    if type == "bullet_logo":
        data["bullet_logo"] = dest_str
    elif type == "show_logo":
        data["show_logo"] = dest_str
    elif type.startswith("intro_"):
        fmt = type.replace("intro_", "")
        data.setdefault("intros", {})[fmt] = dest_str
    elif type.startswith("poster_"):
        fmt = type.replace("poster_", "")
        data.setdefault("posters", {})[fmt] = dest_str
    elif type in ("outro_youtube", "outro_insta"):
        data[type] = dest_str
    elif type.startswith("outro_"):
        fmt = type.replace("outro_", "")
        data["outros"][fmt] = dest_str

    _save_bulk_ws(ws_id, data)
    return {"path": dest_str}


@app.delete("/bulk/{ws_id}/asset", status_code=204, response_class=Response)
async def bulk_clear_asset(ws_id: str, type: str) -> Response:
    """Clear a selected asset so the user can reselect. type: bullet_logo | show_logo | outro_<fmt>"""
    data = _load_bulk_ws(ws_id)
    path_str: Optional[str] = None
    if type == "bullet_logo":
        path_str = data.get("bullet_logo")
        data["bullet_logo"] = None
    elif type == "show_logo":
        path_str = data.get("show_logo")
        data["show_logo"] = None
    elif type.startswith("intro_"):
        fmt = type.replace("intro_", "")
        path_str = data.get("intros", {}).get(fmt)
        data.setdefault("intros", {})[fmt] = None
    elif type.startswith("poster_"):
        fmt = type.replace("poster_", "")
        path_str = data.get("posters", {}).get(fmt)
        data.setdefault("posters", {})[fmt] = None
    elif type in ("outro_youtube", "outro_insta"):
        path_str = data.get(type)
        data[type] = None
    elif type.startswith("outro_"):
        fmt = type.replace("outro_", "")
        path_str = data.get("outros", {}).get(fmt)
        data.setdefault("outros", {})[fmt] = None
    else:
        raise HTTPException(status_code=400, detail=f"Invalid asset type: {type}")

    if path_str:
        try:
            Path(path_str).unlink(missing_ok=True)
        except Exception:
            pass
    _save_bulk_ws(ws_id, data)
    return Response(status_code=204)


@app.post("/bulk/{ws_id}/process-all")
async def bulk_process_all(ws_id: str) -> dict:
    """Queue all un-rendered videos for processing (2 at a time, FIFO)."""
    data = _load_bulk_ws(ws_id)
    bulk_status.setdefault(ws_id, {})

    started = 0
    for vid, info in data["videos"].items():
        out_dir = _bulk_ws_dir(ws_id) / "outputs" / vid
        already_done = out_dir.exists() and len(list(out_dir.glob("*.mp4"))) == 4
        current = bulk_status[ws_id].get(vid, {}).get("state")
        if not already_done and current not in ("processing", "queued"):
            bulk_status[ws_id][vid] = {"state": "queued", "progress": 0, "done_formats": []}
            asyncio.create_task(_bulk_process_video(ws_id, vid, info["path"], data))
            started += 1
    return {"started": started}


@app.post("/bulk/{ws_id}/process/{video_id}")
async def bulk_process_one(ws_id: str, video_id: str) -> dict:
    data = _load_bulk_ws(ws_id)
    vid_info = data["videos"].get(video_id)
    if not vid_info:
        raise HTTPException(status_code=404, detail="Video not found")

    current = bulk_status.setdefault(ws_id, {}).get(video_id, {}).get("state")
    if current in ("processing", "queued"):
        return {"message": "Already queued"}

    bulk_status[ws_id][video_id] = {"state": "queued", "progress": 0, "done_formats": []}
    asyncio.create_task(_bulk_process_video(ws_id, video_id, vid_info["path"], data))
    return {"message": "Queued"}


# Concurrency: process at most 2 videos at a time
_bulk_sem: Optional[asyncio.Semaphore] = None


def _get_bulk_sem() -> asyncio.Semaphore:
    global _bulk_sem
    if _bulk_sem is None:
        _bulk_sem = asyncio.Semaphore(5)  # 5 auto-concurrent
    return _bulk_sem


async def _bulk_process_video(ws_id: str, vid: str, video_path: str, data: dict) -> None:
    """Legacy: full pipeline. Kept for backwards compat. Stages now run separately."""
    async with _get_bulk_sem():
        bulk_status[ws_id][vid] = {"state": "processing", "progress": 0, "done_formats": [], "stage": "all"}
        try:
            await _stage_adapt(ws_id, vid, video_path, data)
            await _stage_logos(ws_id, vid, data)
            await _stage_outro(ws_id, vid, data)
            bulk_status[ws_id][vid] = {"state": "done", "progress": 1.0, "done_formats": list(FORMATS.keys()), "stage": "outro"}
        except Exception as exc:
            logger.exception("Bulk processing failed: %s", vid)
            bulk_status[ws_id][vid] = {
                "state": "error", "progress": 0, "done_formats": [], "error": str(exc),
            }


# ---------------------------------------------------------------------------
# 3-Stage approval-gated pipeline
# ---------------------------------------------------------------------------
# Stage outputs:
#   stages/{vid}/adapt/{format}.mp4    — face-tracked crop only
#   stages/{vid}/logos/{format}.mp4    — adapt + logos
#   outputs/{vid}/{format}.mp4         — final (with chime + outro)

def _stage_dir_bulk(ws_id: str, vid: str, stage: str) -> Path:
    d = _bulk_ws_dir(ws_id) / "stages" / vid / stage
    d.mkdir(parents=True, exist_ok=True)
    return d


def _approval_path(ws_id: str, vid: str, stage: str) -> Path:
    return _bulk_ws_dir(ws_id) / "stages" / vid / f"_approved_{stage}"


def _is_approved(ws_id: str, vid: str, stage: str) -> bool:
    return _approval_path(ws_id, vid, stage).exists()


def _stage_outputs(ws_id: str, vid: str, stage: str) -> dict:
    """Return {format: {size_mb}} for files that exist in this stage."""
    d = _bulk_ws_dir(ws_id) / "stages" / vid / stage
    if not d.exists():
        return {}
    out = {}
    for f in d.iterdir():
        if f.suffix == ".mp4":
            out[f.stem] = {"size_mb": round(f.stat().st_size / (1024 * 1024), 1)}
    return out


async def _stage_adapt(ws_id: str, vid: str, video_path: str, data: dict) -> None:
    """Stage 1: Face-tracked crop only. Logos applied in Branding stage.

    Output: stages/adapt/{format}.mp4 — cropped but no logos.
    """
    out_dir = _stage_dir_bulk(ws_id, vid, "adapt")
    work_base = _bulk_ws_dir(ws_id) / "work" / vid / "adapt"
    work_base.mkdir(parents=True, exist_ok=True)

    key = (ws_id, vid)
    face_track = data.get("face_track", True)
    mode = data.get("mode", "media")
    # Per-video override with workspace fallback (in seconds, 0 = no trim)
    vinfo = data.get("videos", {}).get(vid, {})
    trim_start_sec = _video_trim_sec(vinfo, data, "trim_start")
    trim_end_sec = _video_trim_sec(vinfo, data, "trim_end")

    edit_path = video_path

    # Optional: trim first/last seconds (all modes)
    if trim_start_sec > 0 or trim_end_sec > 0:
        try:
            src_dur = processor_mod._get_duration(video_path)
            start_off = trim_start_sec
            end_time = src_dur - trim_end_sec if trim_end_sec > 0 else src_dur
            if end_time > start_off + 0.1:
                trimmed = str(work_base / "trimmed.mp4")
                _set_status(ws_id, vid, "processing", "adapt", 0.05, [], "trim")
                ffcmd = ["ffmpeg", "-y", "-ss", str(start_off), "-to", str(end_time),
                         "-i", video_path,
                         "-vf", "fps=25",
                         "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "192k",
                         "-movflags", "+faststart", trimmed]
                await _run_executor_keyed(
                    key, processor_mod._run_ffmpeg, ffcmd, "trim_edges",
                )
                edit_path = trimmed
        except Exception as exc:
            logger.warning("Trim edges failed (%s), using original", exc)

    try:
        edit_w, edit_h = processor_mod._get_video_dimensions(edit_path)
        edit_ar = edit_w / edit_h if edit_h else 1.0
    except Exception:
        edit_ar = None

    active_formats = _get_mode_formats(data)
    needs_crop = {
        fmt for fmt, dims in active_formats.items()
        if edit_ar is None or abs((dims["width"] / dims["height"]) - edit_ar) > 0.05
    }

    cached_segments = None
    if face_track and needs_crop:
        _set_status(ws_id, vid, "processing", "adapt", 0.12, [], "face_scan")
        try:
            cached_segments = await _run_executor_keyed(key, _detect_and_segment, edit_path)
        except Exception as exc:
            if processor_mod.is_cancelled(key):
                raise
            logger.warning("Face detection failed (%s), center crop fallback", exc)
            face_track = False

    done: list[str] = []
    n = len(active_formats)
    for fi, (fmt_name, dims) in enumerate(active_formats.items()):
        if processor_mod.is_cancelled(key):
            raise RuntimeError("Cancelled")
        w, h = dims["width"], dims["height"]
        fmt_work = str(work_base / fmt_name)
        os.makedirs(fmt_work, exist_ok=True)

        _set_status(ws_id, vid, "processing", "adapt",
                    0.15 + (fi / n) * 0.85, done, fmt_name)

        # Crop only (no logos — that's Branding stage)
        if fmt_name not in needs_crop and edit_ar is not None:
            crop_path = os.path.join(fmt_work, "crop.mp4")
            await _run_executor_keyed(
                key, processor_mod._run_ffmpeg,
                ["ffmpeg", "-y", "-i", edit_path,
                 "-vf", f"scale={w}:{h},setsar=1,fps=25,format=yuv420p",
                 "-c:v", HW_ENCODER, "-b:v", "4M", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "192k", crop_path],
                f"scale_{fmt_name}",
            )
        else:
            crop_path = await _run_executor_keyed(
                key, processor.crop_video, edit_path, w, h, fmt_work,
                "crop.mp4", face_track, cached_segments,
            )

        final = str(out_dir / f"{fmt_name}.mp4")
        shutil.move(crop_path, final)
        shutil.rmtree(fmt_work, ignore_errors=True)
        done.append(fmt_name)

    shutil.rmtree(str(work_base), ignore_errors=True)

    bulk_status[ws_id][vid] = {
        "state": "awaiting_approval", "stage": "adapt",
        "progress": 1.0, "done_formats": done,
    }
    await _maybe_auto_approve(ws_id, vid, "adapt", data)


async def _maybe_auto_approve(ws_id: str, vid: str, stage: str, data: dict) -> None:
    """If workspace has auto_approve on, mark stage approved and start next stage."""
    if not data.get("auto_approve", False):
        return
    _approval_path(ws_id, vid, stage).write_text("approved")
    bulk_status.setdefault(ws_id, {}).setdefault(vid, {})
    bulk_status[ws_id][vid]["state"] = "approved"
    next_stage = {"adapt": "logos", "logos": "outro"}.get(stage)
    if next_stage:
        await _auto_run_stage(ws_id, vid, next_stage)


def _set_status(ws_id: str, vid: str, state: str, stage: str,
                progress: float, done_formats: list, step: str = "") -> None:
    bulk_status.setdefault(ws_id, {})[vid] = {
        **bulk_status[ws_id].get(vid, {}),
        "state": state, "stage": stage,
        "progress": progress, "done_formats": done_formats, "step": step,
    }


async def _stage_logos(ws_id: str, vid: str, data: dict) -> None:
    """Stage 2: overlay logos on adapt outputs."""
    mode = data.get("mode", "media")
    per_video = data.get("per_video_posters", False)
    per_batch = data.get("per_batch_posters", False)
    apply_logos = data.get("apply_logos", True)
    bullet = None if not apply_logos else data.get("bullet_logo")
    show = None if not apply_logos else data.get("show_logo")
    # Per-batch override (lower priority than per-video)
    if per_batch and mode in ("platform", "set1_media", "media", "social"):
        video_ids = list(data.get("videos", {}).keys())
        if vid in video_ids:
            bi = video_ids.index(vid) // BATCH_SIZE
            bs = data.get("batches", [])
            if bi < len(bs):
                bshow = bs[bi].get("show_logo")
                if bshow:
                    show = bshow
    # Per-video override (highest priority)
    if per_video and mode in ("platform", "set1_media", "media", "social"):
        video_show = data.get("videos", {}).get(vid, {}).get("show_logo")
        if video_show:
            show = video_show
    has_bullet = bullet and os.path.isfile(bullet)
    has_show = show and os.path.isfile(show)

    adapt_dir = _bulk_ws_dir(ws_id) / "stages" / vid / "adapt"
    out_dir = _stage_dir_bulk(ws_id, vid, "logos")
    work_base = _bulk_ws_dir(ws_id) / "work" / vid / "logos"
    work_base.mkdir(parents=True, exist_ok=True)
    key = (ws_id, vid)
    done = []

    active_formats = _get_mode_formats(data)
    for fi, (fmt_name, dims) in enumerate(active_formats.items()):
        if processor_mod.is_cancelled(key):
            raise RuntimeError("Cancelled")
        w, h = dims["width"], dims["height"]
        in_path = str(adapt_dir / f"{fmt_name}.mp4")
        if not os.path.exists(in_path):
            raise RuntimeError(f"Adapt output missing for {fmt_name} — run adapt first")
        fmt_work = str(work_base / fmt_name)
        os.makedirs(fmt_work, exist_ok=True)

        result = await _run_executor_keyed(
            key, processor.overlay_logos,
            in_path, bullet, show, w, h, fmt_work, f"{fmt_name}.mp4",
        )
        dest = str(out_dir / f"{fmt_name}.mp4")
        if result != in_path:
            shutil.move(result, dest)
        else:
            shutil.copy2(in_path, dest)
        shutil.rmtree(fmt_work, ignore_errors=True)
        done.append(fmt_name)
        bulk_status[ws_id][vid] = {
            "state": "processing", "stage": "logos",
            "progress": len(done) / len(active_formats), "done_formats": done,
        }

    shutil.rmtree(str(work_base), ignore_errors=True)
    bulk_status[ws_id][vid] = {
        "state": "awaiting_approval", "stage": "logos",
        "progress": 1.0, "done_formats": done,
    }
    await _maybe_auto_approve(ws_id, vid, "logos", data)


async def _stage_outro(ws_id: str, vid: str, data: dict) -> None:
    """Stage 3: Intro (optional) + Poster (optional) + chime + outro → final."""
    mode = data.get("mode", "media")
    intros = data.get("intros", {})
    posters = data.get("posters", {})
    outros = data.get("outros", {})
    per_video = data.get("per_video_posters", False)
    per_batch = data.get("per_batch_posters", False)
    vinfo = data.get("videos", {}).get(vid, {})

    # Determine batch index (video's position in insertion order // BATCH_SIZE)
    video_ids = list(data.get("videos", {}).keys())
    batch_idx = video_ids.index(vid) // BATCH_SIZE if vid in video_ids else 0
    batches = data.get("batches", [])
    binfo = batches[batch_idx] if batch_idx < len(batches) else {}

    # Apply batch overrides first (lower priority than per-video)
    if per_batch:
        if mode in ("platform", "social") and binfo.get("poster"):
            posters = {**posters, "vertical": binfo["poster"]}
        if mode in ("set1_media", "media"):
            bp = binfo.get("posters", {}) or {}
            bo = binfo.get("outros", {}) or {}
            posters = {**posters, **{k: v for k, v in bp.items() if v}}
            outros = {**outros, **{k: v for k, v in bo.items() if v}}

    # Apply per-video overrides (highest priority)
    if mode == "platform" and per_video and vinfo.get("poster"):
        posters = {**posters, "vertical": vinfo["poster"]}
    if mode in ("set1_media", "media") and per_video:
        vp = vinfo.get("posters", {}) or {}
        vo = vinfo.get("outros", {}) or {}
        posters = {**posters, **{k: v for k, v in vp.items() if v}}
        outros = {**outros, **{k: v for k, v in vo.items() if v}}
    adapt_dir = _bulk_ws_dir(ws_id) / "stages" / vid / "adapt"
    logos_dir = _bulk_ws_dir(ws_id) / "stages" / vid / "logos"
    in_dir = logos_dir if logos_dir.exists() and any(logos_dir.glob("*.mp4")) else adapt_dir
    final_dir = _bulk_ws_dir(ws_id) / "outputs" / vid
    final_dir.mkdir(parents=True, exist_ok=True)
    work_base = _bulk_ws_dir(ws_id) / "work" / vid / "outro"
    work_base.mkdir(parents=True, exist_ok=True)

    key = (ws_id, vid)
    active_formats = _get_mode_formats(data)

    if mode == "social":
        # Priority: per-video > per-batch > workspace
        v_yt = vinfo.get("outro_youtube") if per_video else None
        v_insta = vinfo.get("outro_insta") if per_video else None
        v_poster = vinfo.get("poster") if per_video else None

        b_yt = binfo.get("outro_youtube") if per_batch else None
        b_insta = binfo.get("outro_insta") if per_batch else None
        b_poster = binfo.get("poster") if per_batch else None

        yt_outro = v_yt or b_yt or data.get("outro_youtube")
        insta_outro = v_insta or b_insta or data.get("outro_insta")
        if b_poster and not v_poster:
            v_poster = b_poster

        variants = []
        if yt_outro:
            variants.append(("youtube", yt_outro))
        if insta_outro:
            variants.append(("insta", insta_outro))
        if not variants:
            variants = [("youtube", None)]

        in_path = str(in_dir / "vertical.mp4")
        if not os.path.exists(in_path):
            raise RuntimeError("Vertical adapt output missing — run adapt first")

        poster_social = v_poster or posters.get("vertical")

        done = []
        total = len(variants)
        for vi, (variant_name, outro_path) in enumerate(variants):
            if processor_mod.is_cancelled(key):
                raise RuntimeError("Cancelled")
            fmt_work = str(work_base / variant_name)
            os.makedirs(fmt_work, exist_ok=True)

            intro_path = intros.get("vertical")
            current = await _run_executor_keyed(
                key, processor.prepend_intro, in_path, intro_path, fmt_work,
            )
            current = await _run_executor_keyed(
                key, processor.replace_last_with_poster, current, poster_social, fmt_work,
            )
            current = await _run_executor_keyed(key, processor.add_chime, current, fmt_work)
            current = await _run_executor_keyed(
                key, processor.append_outro, current, outro_path, fmt_work,
            )
            final_path = str(final_dir / f"{variant_name}.mp4")
            if current != in_path:
                shutil.move(current, final_path)
            else:
                shutil.copy2(in_path, final_path)
            shutil.rmtree(fmt_work, ignore_errors=True)
            done.append(variant_name)
            bulk_status[ws_id][vid] = {
                "state": "processing", "stage": "outro",
                "progress": len(done) / total, "done_formats": done,
            }
    else:
        # Media / Platform / Set 1 Media: standard per-format processing
        done = []
        total = len(active_formats)
        for fi, (fmt_name, dims) in enumerate(active_formats.items()):
            if processor_mod.is_cancelled(key):
                raise RuntimeError("Cancelled")
            in_path = str(in_dir / f"{fmt_name}.mp4")
            if not os.path.exists(in_path):
                raise RuntimeError(f"Input missing for {fmt_name} — run adapt first")
            fmt_work = str(work_base / fmt_name)
            os.makedirs(fmt_work, exist_ok=True)

            intro_path = intros.get(fmt_name)
            current = await _run_executor_keyed(
                key, processor.prepend_intro, in_path, intro_path, fmt_work,
            )
            poster_path = posters.get(fmt_name)
            if mode in ("set1_media", "platform"):
                # Mask last 2s of main video with poster (video only; audio continues)
                current = await _run_executor_keyed(
                    key, processor.replace_last_with_poster, current, poster_path, fmt_work,
                )
            else:
                current = await _run_executor_keyed(
                    key, processor.insert_poster, current, poster_path, fmt_work,
                )
            current = await _run_executor_keyed(key, processor.add_chime, current, fmt_work)
            outro_path = outros.get(fmt_name)
            current = await _run_executor_keyed(
                key, processor.append_outro, current, outro_path, fmt_work,
            )
            final_path = str(final_dir / f"{fmt_name}.mp4")
            if current != in_path:
                shutil.move(current, final_path)
            else:
                shutil.copy2(in_path, final_path)
            shutil.rmtree(fmt_work, ignore_errors=True)
            done.append(fmt_name)
            bulk_status[ws_id][vid] = {
                "state": "processing", "stage": "outro",
                "progress": len(done) / total, "done_formats": done,
            }

    # Clean up all stage dirs — only outputs/ remains
    shutil.rmtree(str(work_base), ignore_errors=True)
    shutil.rmtree(str(_bulk_ws_dir(ws_id) / "stages" / vid), ignore_errors=True)

    bulk_status[ws_id][vid] = {
        "state": "done", "stage": "outro",
        "progress": 1.0, "done_formats": done,
    }


@app.post("/bulk/{ws_id}/stage/{video_id}/{stage}")
async def bulk_run_stage(ws_id: str, video_id: str, stage: str) -> dict:
    """Run a single stage for a video. Stages: adapt, logos, outro."""
    if stage not in ("adapt", "logos", "outro"):
        raise HTTPException(status_code=400, detail="Invalid stage")
    data = _load_bulk_ws(ws_id)
    vid_info = data["videos"].get(video_id)
    if not vid_info:
        raise HTTPException(status_code=404, detail="Video not found")

    # Check prerequisite stage is approved
    if stage == "logos" and not _is_approved(ws_id, video_id, "adapt"):
        raise HTTPException(status_code=400, detail="Approve adapt stage first")
    if stage == "outro" and not _is_approved(ws_id, video_id, "logos"):
        raise HTTPException(status_code=400, detail="Approve logos stage first")

    key = (ws_id, video_id)
    # Cancel any prior task for this video before starting a new one
    prior = bulk_tasks.get(key)
    if prior and not prior.done():
        processor_mod.cancel_key(key)
        prior.cancel()
    processor_mod.clear_cancel(key)

    bulk_status.setdefault(ws_id, {})[video_id] = {
        "state": "queued", "stage": stage, "progress": 0, "done_formats": [],
    }

    async def _runner():
        # Manual play: NO semaphore — user explicitly triggered, run immediately
        try:
            if stage == "adapt":
                await _stage_adapt(ws_id, video_id, vid_info["path"], data)
            elif stage == "logos":
                await _stage_logos(ws_id, video_id, data)
            elif stage == "outro":
                await _stage_outro(ws_id, video_id, data)
        except asyncio.CancelledError:
            processor_mod.cancel_key(key)
            bulk_status[ws_id][video_id] = {
                "state": "cancelled", "stage": stage, "progress": 0,
                "done_formats": [], "error": "Paused",
            }
            raise
        except Exception as exc:
            if processor_mod.is_cancelled(key):
                bulk_status[ws_id][video_id] = {
                    "state": "cancelled", "stage": stage, "progress": 0,
                    "done_formats": [], "error": "Paused",
                }
            else:
                logger.exception("Stage %s failed: %s", stage, video_id)
                bulk_status[ws_id][video_id] = {
                    "state": "error", "stage": stage, "progress": 0,
                    "done_formats": [], "error": str(exc),
                }
        finally:
            processor_mod.clear_cancel(key)
            bulk_tasks.pop(key, None)

    task = asyncio.create_task(_runner())
    bulk_tasks[key] = task
    return {"message": f"Stage {stage} started"}


@app.post("/bulk/{ws_id}/cancel/{video_id}")
async def bulk_cancel_stage(ws_id: str, video_id: str) -> dict:
    """Cancel a running stage for a video. Kills ffmpeg + cancels the task."""
    key = (ws_id, video_id)
    n_killed = processor_mod.cancel_key(key)
    task = bulk_tasks.get(key)
    if task and not task.done():
        task.cancel()
    cur = bulk_status.get(ws_id, {}).get(video_id, {})
    bulk_status.setdefault(ws_id, {})[video_id] = {
        **cur,
        "state": "cancelled",
        "progress": 0,
        "error": "Cancelled by user",
    }
    return {"message": "Cancelled", "killed": n_killed}


@app.post("/bulk/{ws_id}/play-all")
async def bulk_play_all(ws_id: str) -> dict:
    """Queue all idle/error/cancelled videos for adapt through the auto semaphore (5 concurrent)."""
    data = _load_bulk_ws(ws_id)
    queued = 0
    for vid, info in data["videos"].items():
        key = (ws_id, vid)
        cur_state = bulk_status.get(ws_id, {}).get(vid, {}).get("state", "uploaded")
        already_running = cur_state in ("processing", "queued")
        adapt_done = _stage_outputs(ws_id, vid, "adapt")
        if already_running or adapt_done:
            continue
        await _auto_run_stage(ws_id, vid, "adapt", data)
        queued += 1
    return {"queued": queued}


@app.post("/bulk/{ws_id}/pause-all")
async def bulk_pause_all(ws_id: str) -> dict:
    """Cancel (pause) all currently running/queued videos."""
    paused = 0
    for (wid, vid), task in list(bulk_tasks.items()):
        if wid != ws_id:
            continue
        key = (ws_id, vid)
        n = processor_mod.cancel_key(key)
        if task and not task.done():
            task.cancel()
        cur = bulk_status.get(ws_id, {}).get(vid, {})
        bulk_status.setdefault(ws_id, {})[vid] = {
            **cur, "state": "cancelled", "progress": 0, "error": "Paused by user",
        }
        paused += 1
    return {"paused": paused}


@app.post("/bulk/{ws_id}/stop/{video_id}")
async def bulk_stop_video(ws_id: str, video_id: str) -> dict:
    """Stop a video and fully reset it to uploaded state (fresh start)."""
    key = (ws_id, video_id)
    processor_mod.cancel_key(key)
    task = bulk_tasks.get(key)
    if task and not task.done():
        task.cancel()
    processor_mod.clear_cancel(key)
    bulk_tasks.pop(key, None)
    # Reset in-memory status to uploaded
    bulk_status.setdefault(ws_id, {})[video_id] = {"state": "uploaded"}
    return {"message": "Stopped and reset"}


@app.post("/bulk/{ws_id}/stop-all")
async def bulk_stop_all(ws_id: str) -> dict:
    """Stop and reset ALL videos in the workspace (cancel + wipe progress)."""
    stopped = 0
    for (wid, vid) in list(bulk_tasks.keys()):
        if wid != ws_id:
            continue
        key = (ws_id, vid)
        processor_mod.cancel_key(key)
        task = bulk_tasks.get(key)
        if task and not task.done():
            task.cancel()
        processor_mod.clear_cancel(key)
        bulk_tasks.pop(key, None)
        bulk_status.setdefault(ws_id, {})[vid] = {"state": "uploaded"}
        stopped += 1
    # Also reset any paused/error videos not in bulk_tasks
    for vid in list((bulk_status.get(ws_id) or {}).keys()):
        st = bulk_status[ws_id][vid].get("state", "")
        if st in ("cancelled", "error", "queued"):
            bulk_status[ws_id][vid] = {"state": "uploaded"}
            stopped += 1
    return {"stopped": stopped}


@app.post("/bulk/{ws_id}/restart/{video_id}")
async def bulk_restart_video(ws_id: str, video_id: str) -> dict:
    """Stop, reset, and immediately re-queue a video for adapt."""
    key = (ws_id, video_id)
    processor_mod.cancel_key(key)
    task = bulk_tasks.get(key)
    if task and not task.done():
        task.cancel()
    processor_mod.clear_cancel(key)
    bulk_tasks.pop(key, None)
    bulk_status.setdefault(ws_id, {})[video_id] = {"state": "uploaded"}
    # Re-queue immediately
    data = _load_bulk_ws(ws_id)
    await _auto_run_stage(ws_id, video_id, "adapt", data)
    return {"message": "Restarted"}


@app.post("/bulk/{ws_id}/restart-all")
async def bulk_restart_all(ws_id: str) -> dict:
    """Stop and reset ALL videos, then re-queue all for adapt."""
    data = _load_bulk_ws(ws_id)
    # Cancel everything first
    for (wid, vid) in list(bulk_tasks.keys()):
        if wid != ws_id:
            continue
        key = (ws_id, vid)
        processor_mod.cancel_key(key)
        task = bulk_tasks.get(key)
        if task and not task.done():
            task.cancel()
        processor_mod.clear_cancel(key)
        bulk_tasks.pop(key, None)
    # Reset all videos
    for vid in list(data["videos"].keys()):
        bulk_status.setdefault(ws_id, {})[vid] = {"state": "uploaded"}
    # Re-queue all
    restarted = 0
    for vid in data["videos"]:
        await _auto_run_stage(ws_id, vid, "adapt", data)
        restarted += 1
    return {"restarted": restarted}


@app.post("/bulk/{ws_id}/redo-stage/{video_id}/{stage}")
async def bulk_redo_stage(ws_id: str, video_id: str, stage: str) -> dict:
    """Wipe a stage's outputs and re-run it (adapt | logos | outro)."""
    if stage not in ("adapt", "logos", "outro"):
        raise HTTPException(status_code=400, detail="Unknown stage")
    data = _load_bulk_ws(ws_id)
    if video_id not in data["videos"]:
        raise HTTPException(status_code=404, detail="Video not found")

    # Cancel any running task
    key = (ws_id, video_id)
    processor_mod.cancel_key(key)
    task = bulk_tasks.get(key)
    if task and not task.done():
        task.cancel()
    processor_mod.clear_cancel(key)
    bulk_tasks.pop(key, None)

    ws_root = _bulk_ws_dir(ws_id)

    # Wipe this stage and all downstream stages/outputs
    for s in ("adapt", "logos", "outro")[("adapt", "logos", "outro").index(stage):]:
        stage_dir = ws_root / "stages" / video_id / s
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        work_dir = ws_root / "work" / video_id / s
        if work_dir.exists():
            shutil.rmtree(work_dir)
    # Always wipe final outputs when redoing anything
    out_dir = ws_root / "outputs" / video_id
    if out_dir.exists():
        shutil.rmtree(out_dir)

    bulk_status.setdefault(ws_id, {})[video_id] = {"state": "processing", "stage": stage, "progress": 0, "done_formats": []}

    async def _run():
        try:
            vid_info = data["videos"][video_id]
            if stage == "adapt":
                await _stage_adapt(ws_id, video_id, vid_info["path"], data)
                await _stage_logos(ws_id, video_id, data)
                await _stage_outro(ws_id, video_id, data)
            elif stage == "logos":
                await _stage_logos(ws_id, video_id, data)
                await _stage_outro(ws_id, video_id, data)
            elif stage == "outro":
                await _stage_outro(ws_id, video_id, data)
            bulk_status[ws_id][video_id] = {"state": "done", "progress": 1.0, "done_formats": list(FORMATS.keys()), "stage": "outro"}
        except Exception as exc:
            logger.exception("Redo stage %s failed: %s", stage, video_id)
            bulk_status[ws_id][video_id] = {"state": "error", "error": str(exc)}

    bulk_tasks[key] = asyncio.create_task(_run())
    return {"message": f"Redo {stage} started"}


@app.post("/bulk/{ws_id}/redo-outro/{video_id}")
async def bulk_redo_outro(ws_id: str, video_id: str) -> dict:
    """Wipe outro outputs and re-run outro stage without re-adapting."""
    data = _load_bulk_ws(ws_id)
    if video_id not in data["videos"]:
        raise HTTPException(status_code=404, detail="Video not found")
    # Cancel any running task
    key = (ws_id, video_id)
    processor_mod.cancel_key(key)
    task = bulk_tasks.get(key)
    if task and not task.done():
        task.cancel()
    processor_mod.clear_cancel(key)
    bulk_tasks.pop(key, None)
    # Wipe final outputs so they get regenerated
    out_dir = _bulk_ws_dir(ws_id) / "outputs" / video_id
    if out_dir.exists():
        shutil.rmtree(out_dir)
    # Wipe outro work dir
    work_outro = _bulk_ws_dir(ws_id) / "work" / video_id / "outro"
    if work_outro.exists():
        shutil.rmtree(work_outro)
    bulk_status.setdefault(ws_id, {})[video_id] = {"state": "processing", "stage": "outro", "progress": 0, "done_formats": []}
    async def _run():
        try:
            await _stage_outro(ws_id, video_id, data)
        except Exception as exc:
            logger.exception("Redo outro failed: %s", video_id)
            bulk_status[ws_id][video_id] = {"state": "error", "error": str(exc)}
    bulk_tasks[key] = asyncio.create_task(_run())
    return {"message": "Redo outro started"}


@app.post("/bulk/{ws_id}/approve/{video_id}/{stage}")
async def bulk_approve_stage(ws_id: str, video_id: str, stage: str) -> dict:
    """Mark a stage as approved, save state snapshot, auto-start next stage."""
    if stage not in ("adapt", "logos", "outro"):
        raise HTTPException(status_code=400, detail="Invalid stage")

    # Outro outputs live in outputs/{vid}/, other stages in stages/{vid}/{stage}/
    if stage == "outro":
        out_dir = _bulk_ws_dir(ws_id) / "outputs" / video_id
    else:
        out_dir = _bulk_ws_dir(ws_id) / "stages" / video_id / stage

    if not out_dir.exists() or not any(out_dir.glob("*.mp4")):
        raise HTTPException(status_code=400, detail="Stage outputs not found — run the stage first")

    _approval_path(ws_id, video_id, stage).write_text("approved")
    bulk_status.setdefault(ws_id, {}).setdefault(video_id, {})
    bulk_status[ws_id][video_id]["state"] = "approved"

    # Auto-save snapshot on approve
    import shutil as _shutil
    from datetime import datetime
    src = _bulk_ws_dir(ws_id) / "stages" / video_id
    if src.exists():
        saves_dir = _bulk_ws_dir(ws_id) / "saves" / video_id
        saves_dir.mkdir(parents=True, exist_ok=True)
        save_dir = saves_dir / f"{stage}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        _shutil.copytree(src, save_dir)

    # Auto-start next stage
    next_stage = {"adapt": "logos", "logos": "outro"}.get(stage)
    if next_stage:
        await _auto_run_stage(ws_id, video_id, next_stage)

    return {"message": "Approved"}


@app.post("/bulk/{ws_id}/approve-all")
async def bulk_approve_all(ws_id: str) -> dict:
    """Approve every stage that has ALL expected outputs ready across all videos."""
    data = _load_bulk_ws(ws_id)
    mode = data.get("mode", "media")
    active_formats = list(_get_mode_formats(data).keys())
    # Social produces 2 outputs (youtube/insta), not the standard format list
    if mode == "social":
        expected_outro = {"youtube", "insta"}
    else:
        expected_outro = set(active_formats)
    expected_adapt_logos = set(active_formats)

    approved_count = 0
    for vid in data.get("videos", {}):
        for stage in ("adapt", "logos", "outro"):
            if _is_approved(ws_id, vid, stage):
                continue
            if stage == "outro":
                out_dir = _bulk_ws_dir(ws_id) / "outputs" / vid
                expected = expected_outro
            else:
                out_dir = _bulk_ws_dir(ws_id) / "stages" / vid / stage
                expected = expected_adapt_logos
            if not out_dir.exists():
                continue
            # All expected formats must be present before approving
            present = {f.stem for f in out_dir.glob("*.mp4")}
            if not expected.issubset(present):
                continue
            _approval_path(ws_id, vid, stage).write_text("approved")
            bulk_status.setdefault(ws_id, {}).setdefault(vid, {})
            bulk_status[ws_id][vid]["state"] = "approved"
            approved_count += 1
            next_stage = {"adapt": "logos", "logos": "outro"}.get(stage)
            if next_stage:
                await _auto_run_stage(ws_id, vid, next_stage)
    return {"approved": approved_count}


@app.post("/bulk/{ws_id}/save-state/{video_id}")
async def bulk_save_state(ws_id: str, video_id: str) -> dict:
    """Save snapshot of current stage state to a named save slot."""
    import shutil as _shutil
    from datetime import datetime
    src = _bulk_ws_dir(ws_id) / "stages" / video_id
    if not src.exists():
        raise HTTPException(status_code=404, detail="Nothing to save")

    saves_dir = _bulk_ws_dir(ws_id) / "saves" / video_id
    saves_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    save_dir = saves_dir / timestamp
    _shutil.copytree(src, save_dir)
    return {"saved_at": timestamp, "message": f"State saved as {timestamp}"}


@app.get("/bulk/{ws_id}/saves/{video_id}")
async def bulk_list_saves(ws_id: str, video_id: str) -> dict:
    saves_dir = _bulk_ws_dir(ws_id) / "saves" / video_id
    if not saves_dir.exists():
        return {"saves": []}
    saves = []
    for d in sorted(saves_dir.iterdir(), reverse=True):
        if d.is_dir():
            stages_present = [s.name for s in d.iterdir() if s.is_dir()]
            saves.append({"timestamp": d.name, "stages": stages_present})
    return {"saves": saves}


@app.post("/bulk/{ws_id}/restore/{video_id}/{timestamp}")
async def bulk_restore_save(ws_id: str, video_id: str, timestamp: str) -> dict:
    import shutil as _shutil
    src = _bulk_ws_dir(ws_id) / "saves" / video_id / timestamp
    if not src.exists():
        raise HTTPException(status_code=404, detail="Save not found")

    dst = _bulk_ws_dir(ws_id) / "stages" / video_id
    if dst.exists():
        _shutil.rmtree(dst)
    _shutil.copytree(src, dst)
    return {"message": f"Restored {timestamp}"}


@app.get("/bulk/{ws_id}/stage-preview/{video_id}/{stage}/{format_name}")
async def bulk_stage_preview(ws_id: str, video_id: str, stage: str, format_name: str):
    """Serve preview MP4 for a specific stage + format."""
    if stage not in ("adapt", "logos", "outro"):
        raise HTTPException(status_code=400, detail="Invalid stage")
    if stage == "outro":
        # outro stage outputs go to outputs/, not stages/
        path = _bulk_ws_dir(ws_id) / "outputs" / video_id / f"{format_name}.mp4"
    else:
        path = _bulk_ws_dir(ws_id) / "stages" / video_id / stage / f"{format_name}.mp4"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Preview not found")
    return FileResponse(str(path), media_type="video/mp4")


@app.get("/bulk/{ws_id}/download/{video_id}/{format_name}")
async def bulk_download(ws_id: str, video_id: str, format_name: str):
    path = _bulk_ws_dir(ws_id) / "outputs" / video_id / f"{format_name}.mp4"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Output not found")
    data = _load_bulk_ws(ws_id)
    vname = data["videos"].get(video_id, {}).get("filename", "video").rsplit(".", 1)[0]
    return FileResponse(str(path), media_type="video/mp4", filename=f"{vname}_{format_name}.mp4")


@app.post("/bulk/{ws_id}/merge")
async def bulk_merge(ws_id: str) -> dict:
    """Concatenate all per-video outputs into a single merged file per format.
    Only valid for Merge mode workspaces.
    """
    data = _load_bulk_ws(ws_id)
    if data.get("mode") != "merge":
        raise HTTPException(status_code=400, detail="Workspace must be in Merge mode")

    outputs_dir = _bulk_ws_dir(ws_id) / "outputs"
    if not outputs_dir.exists():
        raise HTTPException(status_code=404, detail="No outputs yet — finish processing first")

    merged_dir = outputs_dir / "_merged"
    merged_dir.mkdir(parents=True, exist_ok=True)

    active_formats = list(_get_mode_formats(data).keys())
    video_order = list(data.get("videos", {}).keys())

    merged_count = 0
    for fmt in active_formats:
        files: list[Path] = []
        for vid in video_order:
            f = outputs_dir / vid / f"{fmt}.mp4"
            if f.exists():
                files.append(f)
        if not files:
            continue

        # Build concat demuxer file list. All outputs share codec/dims/fps so -c copy works.
        concat_list = merged_dir / f"_concat_{fmt}.txt"
        with open(concat_list, "w") as cf:
            for fp in files:
                p = str(fp).replace("\\", "/").replace("'", "'\\''")
                cf.write(f"file '{p}'\n")

        out_path = merged_dir / f"merged_{fmt}.mp4"
        # Run in executor — non-blocking
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, processor_mod._run_ffmpeg,
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
             "-c", "copy", "-movflags", "+faststart", str(out_path)],
            f"merge_{fmt}",
        )
        try:
            concat_list.unlink()
        except Exception:
            pass
        merged_count += 1

    return {"merged_formats": merged_count, "videos_merged": len(video_order)}


@app.get("/bulk/{ws_id}/download-all")
async def bulk_download_all(ws_id: str):
    """Stream a zip of all output videos. Starts sending immediately — no pre-build."""
    import zipfile
    from starlette.responses import StreamingResponse

    data = _load_bulk_ws(ws_id)
    outputs_dir = _bulk_ws_dir(ws_id) / "outputs"
    if not outputs_dir.exists():
        raise HTTPException(status_code=404, detail="No outputs yet")

    res_label = {
        "vertical": "1080x1920",
        "square": "1080x1080",
        "portrait_alt": "1200x1500",
        "landscape": "1920x1080",
    }

    mode = data.get("mode", "media")
    per_batch = data.get("per_batch_posters", False)
    ws_name = (data.get("name") or "workspace").strip() or "workspace"

    video_ids_in_order = list(data.get("videos", {}).keys())

    entries: list[tuple[Path, str]] = []
    for vid, info in data["videos"].items():
        vid_dir = outputs_dir / vid
        if not vid_dir.exists():
            continue
        stem = info["filename"].rsplit(".", 1)[0]
        # Per-batch grouping applies to Set 1 Media, Social, and Platform
        batch_prefix = ""
        if mode in ("set1_media", "social", "platform") and per_batch and vid in video_ids_in_order:
            bi = video_ids_in_order.index(vid) // BATCH_SIZE
            batch_prefix = f"Batch {bi + 1}/"
        for mp4 in sorted(vid_dir.glob("*.mp4")):
            fmt_name = mp4.stem
            if mode == "social":
                suffix = "Youtube" if fmt_name == "youtube" else "Insta" if fmt_name == "insta" else fmt_name
                arcname = f"{ws_name}/{batch_prefix}{stem}_{suffix}.mp4"
            elif mode == "platform":
                arcname = f"{ws_name}/{batch_prefix}{stem}_Platform Trailer.mp4"
            elif mode == "set1_media":
                res = res_label.get(fmt_name, fmt_name)
                arcname = f"{ws_name}/{batch_prefix}{stem}/{res}.mp4"
            else:
                res = res_label.get(fmt_name, fmt_name)
                arcname = f"{ws_name}/{res}/{stem}_{res}.mp4"
            entries.append((mp4, arcname))

    # Merge mode: include merged files (if any) in a top-level "Merged/" folder
    if mode == "merge":
        merged_dir = outputs_dir / "_merged"
        if merged_dir.exists():
            for mp4 in sorted(merged_dir.glob("merged_*.mp4")):
                fmt_name = mp4.stem.replace("merged_", "")
                res = res_label.get(fmt_name, fmt_name)
                arcname = f"{ws_name}/Merged/{ws_name}_{res}.mp4"
                entries.append((mp4, arcname))

    if not entries:
        raise HTTPException(status_code=404, detail="No outputs yet")

    class _StreamBuf:
        """File-like that zipfile writes into; we drain bytes after each write."""
        def __init__(self) -> None:
            self.buf = bytearray()
            self.pos = 0
        def write(self, b: bytes) -> int:
            self.buf.extend(b)
            self.pos += len(b)
            return len(b)
        def tell(self) -> int:
            return self.pos
        def flush(self) -> None:
            pass
        def drain(self) -> bytes:
            out = bytes(self.buf)
            self.buf.clear()
            return out

    def _stream():
        sb = _StreamBuf()
        zf = zipfile.ZipFile(sb, "w", zipfile.ZIP_STORED, allowZip64=True)
        try:
            for fpath, arcname in entries:
                zinfo = zipfile.ZipInfo(arcname)
                zinfo.compress_type = zipfile.ZIP_STORED
                zinfo.file_size = fpath.stat().st_size
                with zf.open(zinfo, "w", force_zip64=True) as zw, open(fpath, "rb") as fin:
                    while True:
                        chunk = fin.read(1024 * 1024)
                        if not chunk:
                            break
                        zw.write(chunk)
                        out = sb.drain()
                        if out:
                            yield out
                out = sb.drain()
                if out:
                    yield out
        finally:
            zf.close()
        tail = sb.drain()
        if tail:
            yield tail

    safe_name = ws_name.replace('"', "")
    headers = {"Content-Disposition": f'attachment; filename="{safe_name}.zip"'}
    return StreamingResponse(_stream(), media_type="application/zip", headers=headers)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8420, reload=True)
