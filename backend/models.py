"""Pydantic models for the Bullet Adapt Engine."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Project models
# ---------------------------------------------------------------------------

class ProjectCreate(BaseModel):
    name: str
    description: Optional[str] = None


class LogoConfig(BaseModel):
    bullet: Optional[str] = None  # path to bullet logo
    show: Optional[str] = None    # path to show logo


class OutroConfig(BaseModel):
    vertical: Optional[str] = None       # 1080x1920
    square: Optional[str] = None         # 1080x1080
    portrait_alt: Optional[str] = None   # 1200x1500
    landscape: Optional[str] = None      # 1920x1080

    def get_for_format(self, format_name: str) -> Optional[str]:
        return getattr(self, format_name, None)


class SubtitleConfig(BaseModel):
    enabled: bool = True
    style: str = "default"


class ProjectConfig(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    project_name: str
    description: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat())
    logos: LogoConfig = Field(default_factory=LogoConfig)
    outros: OutroConfig = Field(default_factory=OutroConfig)
    transition_audio: Optional[str] = None
    subtitles: SubtitleConfig = Field(default_factory=SubtitleConfig)
    input_videos: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Processing status models
# ---------------------------------------------------------------------------

class VideoFormatStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    ERROR = "error"


class VideoStatus(BaseModel):
    video_path: str
    current_format: Optional[str] = None
    formats: dict[str, VideoFormatStatus] = Field(default_factory=dict)
    error: Optional[str] = None

    @property
    def is_done(self) -> bool:
        return all(s == VideoFormatStatus.DONE for s in self.formats.values())


class ProcessingStatus(BaseModel):
    project_id: str
    state: str = "idle"  # idle | processing | done | error
    total_videos: int = 0
    completed_videos: int = 0
    videos: dict[str, VideoStatus] = Field(default_factory=dict)  # keyed by video filename
    error: Optional[str] = None

    @property
    def progress_pct(self) -> float:
        if self.total_videos == 0:
            return 0.0
        return (self.completed_videos / self.total_videos) * 100


# ---------------------------------------------------------------------------
# Request / response helpers
# ---------------------------------------------------------------------------

class UploadVideosRequest(BaseModel):
    paths: list[str]


class UploadAssetRequest(BaseModel):
    """When uploading via multipart form, type is a query/form param."""
    pass


class ProjectResponse(BaseModel):
    project: ProjectConfig
    status: Optional[ProcessingStatus] = None
