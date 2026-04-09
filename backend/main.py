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
from processor import FORMATS, VideoProcessor, _detect_and_segment

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BASE_DIR = Path.home() / "BulletAdapt"
PROJECTS_DIR = BASE_DIR / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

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
    data = {
        "id": ws_id,
        "name": body.get("name", "Bulk Workspace"),
        "created_at": __import__("datetime").datetime.now().isoformat(),
        "videos": {},
        "bullet_logo": None,
        "show_logo": None,
        "face_track": True,
        "outros": {"vertical": None, "square": None, "portrait_alt": None, "landscape": None},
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
    return data


@app.delete("/bulk/{ws_id}", status_code=204, response_class=Response)
async def bulk_delete(ws_id: str):
    d = _bulk_ws_dir(ws_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    bulk_status.pop(ws_id, None)


@app.post("/bulk/{ws_id}/settings")
async def bulk_update_settings(ws_id: str, body: dict) -> dict:
    data = _load_bulk_ws(ws_id)
    if "face_track" in body:
        data["face_track"] = bool(body["face_track"])
    _save_bulk_ws(ws_id, data)
    return {"face_track": data.get("face_track", True)}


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
        "outro_vertical": f"outro_vertical{ext}",
        "outro_square": f"outro_square{ext}",
        "outro_portrait_alt": f"outro_portrait_alt{ext}",
        "outro_landscape": f"outro_landscape{ext}",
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
    elif type.startswith("outro_"):
        fmt = type.replace("outro_", "")
        data["outros"][fmt] = dest_str

    _save_bulk_ws(ws_id, data)
    return {"path": dest_str}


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
        _bulk_sem = asyncio.Semaphore(2)
    return _bulk_sem


async def _bulk_process_video(ws_id: str, vid: str, video_path: str, data: dict) -> None:
    async with _get_bulk_sem():
        # Transition from queued → processing once we acquire the semaphore
        bulk_status[ws_id][vid] = {"state": "processing", "progress": 0, "done_formats": []}
        try:
            out_dir = _bulk_ws_dir(ws_id) / "outputs" / vid
            out_dir.mkdir(parents=True, exist_ok=True)
            work_base = _bulk_ws_dir(ws_id) / "work" / vid
            work_base.mkdir(parents=True, exist_ok=True)

            bullet = data.get("bullet_logo")
            show = data.get("show_logo")
            outros = data.get("outros", {})
            done_formats = []

            loop = asyncio.get_event_loop()
            face_track = data.get("face_track", True)

            # Detect faces ONCE, reuse for all 4 formats
            cached_segments = None
            if face_track:
                bulk_status[ws_id][vid]["progress"] = 0.02  # show "detecting faces"
                try:
                    cached_segments = await loop.run_in_executor(
                        None, _detect_and_segment, video_path)
                    logger.info("Face detection done for %s: %d segments", vid, len(cached_segments[0]))
                except Exception as exc:
                    logger.warning("Face detection failed (%s), using center crop", exc)
                    face_track = False

            for fi, (fmt_name, dims) in enumerate(FORMATS.items()):
                w, h = dims["width"], dims["height"]
                fmt_work = str(work_base / fmt_name)
                os.makedirs(fmt_work, exist_ok=True)

                def _update_sub(step: int, fmt_i: int = fi):
                    pct = (fmt_i + step / 4) / len(FORMATS)
                    bulk_status[ws_id][vid]["progress"] = max(0.05, pct)

                _update_sub(0)

                # 1. Crop (reuse cached face positions)
                cropped = await loop.run_in_executor(
                    None, processor.crop_video, video_path, w, h, fmt_work, "cropped.mp4",
                    face_track, cached_segments)
                _update_sub(1)

                # 2. Logos
                with_logos = await loop.run_in_executor(
                    None, processor.overlay_logos, cropped, bullet, show, w, h, fmt_work, "logos.mp4")
                current = with_logos if with_logos != cropped else cropped
                _update_sub(2)

                # 3. Chime
                with_chime = await loop.run_in_executor(None, processor.add_chime, current, fmt_work)
                _update_sub(3)

                # 4. Outro
                outro_path = outros.get(fmt_name)
                final_path = str(out_dir / f"{fmt_name}.mp4")
                with_outro = await loop.run_in_executor(
                    None, processor.append_outro, with_chime, outro_path, fmt_work)

                # Move/copy to output
                if with_outro != with_chime:
                    shutil.move(with_outro, final_path)
                else:
                    shutil.copy2(with_chime, final_path)

                done_formats.append(fmt_name)
                bulk_status[ws_id][vid] = {
                    "state": "processing", "progress": len(done_formats) / len(FORMATS),
                    "done_formats": done_formats,
                }

            bulk_status[ws_id][vid] = {
                "state": "done", "progress": 1.0, "done_formats": done_formats,
            }
            logger.info("Bulk: finished %s", vid)
        except Exception as exc:
            logger.exception("Bulk processing failed: %s", vid)
            bulk_status[ws_id][vid] = {
                "state": "error", "progress": 0, "done_formats": [], "error": str(exc),
            }


@app.get("/bulk/{ws_id}/download/{video_id}/{format_name}")
async def bulk_download(ws_id: str, video_id: str, format_name: str):
    path = _bulk_ws_dir(ws_id) / "outputs" / video_id / f"{format_name}.mp4"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Output not found")
    data = _load_bulk_ws(ws_id)
    vname = data["videos"].get(video_id, {}).get("filename", "video").rsplit(".", 1)[0]
    return FileResponse(str(path), media_type="video/mp4", filename=f"{vname}_{format_name}.mp4")


@app.get("/bulk/{ws_id}/download-all")
async def bulk_download_all(ws_id: str):
    """Zip all output videos with structure: filename/filename_WxH/filename_WxH.mp4"""
    import zipfile
    data = _load_bulk_ws(ws_id)
    outputs_dir = _bulk_ws_dir(ws_id) / "outputs"
    if not outputs_dir.exists():
        raise HTTPException(status_code=404, detail="No outputs yet")

    # Format name → resolution label
    res_label = {
        "vertical": "1080x1920",
        "square": "1080x1080",
        "portrait_alt": "1200x1500",
        "landscape": "1920x1080",
    }

    zip_path = _bulk_ws_dir(ws_id) / "all_outputs.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for vid, info in data["videos"].items():
            vid_dir = outputs_dir / vid
            if not vid_dir.exists():
                continue
            stem = info["filename"].rsplit(".", 1)[0]
            for mp4 in vid_dir.glob("*.mp4"):
                fmt_name = mp4.stem
                res = res_label.get(fmt_name, fmt_name)
                # Path: filename/filename_1920x1080/filename_1920x1080.mp4
                arcname = f"{stem}/{stem}_{res}/{stem}_{res}.mp4"
                zf.write(mp4, arcname)

    return FileResponse(str(zip_path), media_type="application/zip", filename=f"{data['name']}.zip")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8420, reload=True)
