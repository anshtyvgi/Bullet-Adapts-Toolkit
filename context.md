Here’s your **complete `context.md`** — structured so a dev (or you) can directly start building without confusion.

---

# 📄 context.md

**Project Name:** Bullet Adapt Engine (working name)
**Platform:** macOS (Desktop App)
**Goal:** Bulk convert vertical videos into multi-format branded outputs with subtitles, logos, and outros.

---

# 🧠 Product Overview

A macOS tool that allows users to:

* Upload **bulk vertical videos (9:16)**
* Process them per project
* Automatically generate **4 formatted outputs per video**
* Apply:

  * Hinglish burned subtitles
  * Logo overlays (Bullet + Show)
  * Smart cropping (face tracking – later stage)
  * Transition sound (before outro)
  * Format-specific outros

---

# 🎯 Core Output Formats

Each input video generates:

| Format       | Resolution | Use Case       |
| ------------ | ---------- | -------------- |
| Vertical     | 1080x1920  | Reels, Shorts  |
| Square       | 1080x1080  | Instagram feed |
| Portrait Alt | 1200x1500  | Ads / custom   |
| Landscape    | 1920x1080  | YouTube / OTT  |

---

# 📦 Input Constraints

* Input format: **9:16 only**
* Duration: **variable (up to ~30 mins)**
* Subtitles: **not present (raw input)**
* Batch size: **up to 200 videos**

---

# ⚙️ Processing Pipeline

```plaintext
Input Video
↓
Audio Extraction
↓
Speech-to-Text (Whisper)
↓
Hinglish Formatting
↓
Subtitle Generation (timed + styled)
↓
Cropping Engine (center → face tracking later)
↓
Multi-format rendering
↓
Logo overlays
↓
Transition sound insertion
↓
Outro append (per format)
↓
Export (4 outputs)
```

---

# 🔤 Subtitles System

## Requirements

* Always **burned (hardcoded)**
* Hinglish (Roman Hindi)

## Pipeline

### 1. Transcription

* Model: Whisper (local preferred)

### 2. Conversion

* Hindi → Hinglish (Romanized Hindi)

Example:

```plaintext
"तुम क्या कर रहे हो"
→ "Tum kya kar rahe ho"
```

### 3. Styling

* High contrast
* Bold readable font
* Mobile-first safe margins

### 4. Rendering

* Use FFmpeg subtitle filter (ASS preferred for styling)

---

# 🧩 Branding System

## Logos

### Bullet Logo

* Position: **Top Left**
* Fixed size + opacity
* Same across all projects

### Show Logo

* Position: **Top Right**
* Changes per project
* Same size rules as Bullet logo

## Animation (optional V1.5)

* Subtle fade-in (~0.3s)

---

# 🎬 Outro System

## Input

User provides:

* 4 outro videos (one per format)

## Behavior

* Match outro to output resolution
* Append to processed video

---

# 🔊 Transition Sound

* Insert **before outro**
* Duration: ~0.5–1 sec
* Slight volume dip in main audio before playback

---

# ✂️ Cropping Engine

## V1 (MVP)

* Static center crop

## V2

* Face detection + tracking

### Goal

* Keep subject centered across formats

### Suggested Stack

* MediaPipe Face Detection
* OpenCV tracking

---

# 🧱 Architecture

## Recommended Stack

### Frontend (Mac App)

* Tauri (Rust + JS)

### Backend

* Python

### Video Processing

* FFmpeg

---

# 🗂️ Project Structure

```plaintext
/project_name/
  ├── input_videos/
  ├── outputs/
  │     ├── video_01/
  │     ├── video_02/
  ├── assets/
  │     ├── bullet_logo.png
  │     ├── show_logo.png
  │     ├── transition.wav
  │     ├── outro_1080x1920.mp4
  │     ├── outro_1080x1080.mp4
  │     ├── outro_1200x1500.mp4
  │     ├── outro_1920x1080.mp4
  ├── project_config.json
```

---

# 🧾 Project Config Schema

```json
{
  "project_name": "Show Name",
  "logos": {
    "bullet": "path/to/logo.png",
    "show": "path/to/show_logo.png"
  },
  "outros": {
    "1080x1920": "path",
    "1080x1080": "path",
    "1200x1500": "path",
    "1920x1080": "path"
  },
  "transition_audio": "path/to/sound.wav",
  "subtitles": {
    "enabled": true,
    "style": "default"
  }
}
```

---

# ⚡ Batch Processing Logic

## Requirements

* Handle up to **200 videos**
* Avoid system overload

## Strategy

* Queue-based processing
* Parallel limit: **2–4 videos at a time**

---

# 🖥️ UX Flow

## 1. Dashboard

* Create Project
* View Projects

---

## 2. Project Setup

Upload:

* Show logo
* 4 outros
* Transition sound

---

## 3. Upload Videos

* Drag & drop multiple videos
* Show total count

---

## 4. Settings Panel

* Subtitle toggle
* Logo preview
* Crop mode (Auto default)
* Export formats (fixed 4)

---

## 5. Preview Mode

* Select 1 video
* Preview all 4 formats

---

## 6. Export

* Start batch processing
* Show progress per video
* Output folder organized per video

---

# 📤 Output Structure

```plaintext
/video_name/
   ├── 1080x1920.mp4
   ├── 1080x1080.mp4
   ├── 1200x1500.mp4
   └── 1920x1080.mp4
```

---

# 🚀 MVP Scope

## Include

* Upload videos
* 4 format export
* Static crop
* Whisper subtitles (basic Hinglish)
* Logo overlay
* Outro append
* Transition sound

## Exclude (for now)

* Face tracking
* Advanced subtitle styling
* AI highlight detection
* A/B testing

---

# ⚠️ Performance Considerations

* Long videos (30 min) × 200 = heavy workload
* Must use:

  * Hardware acceleration (VideoToolbox)
  * Limited parallel jobs
* Disk I/O optimization needed

---

# 🧠 Future Enhancements

* Face tracking (smart crop)
* Subtitle animation styles (Reels-style)
* AI hook optimization
* Highlight extraction
* Cloud rendering
* API access (for SaaS)

---

# 💡 Product Positioning

This is not just a converter.

It is:

> **A bulk content adaptation engine for multi-platform distribution**

Target users:

* Content studios
* Agencies
* OTT repurposing teams
* Internal tools (Bullet ecosystem)

---

# ✅ Status

Ready for:

* UX design
* FFmpeg pipeline implementation
* MVP build
