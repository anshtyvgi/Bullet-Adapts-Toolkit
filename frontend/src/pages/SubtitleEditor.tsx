import { useState, useRef, useEffect, useCallback } from "react";
import { useParams, useNavigate } from "react-router-dom";
import {
  ArrowLeft,
  Save,
  Loader2,
  Plus,
  Trash2,
  Play,
  Pause,
} from "lucide-react";
import { getSubtitles, saveSubtitles, getPreviewUrl } from "../api";

interface SubEntry {
  id: number;
  start: string; // "00:00:01,000"
  end: string;
  text: string;
}

function parseSrt(srt: string): SubEntry[] {
  const blocks = srt.trim().split(/\n\s*\n/);
  const entries: SubEntry[] = [];
  for (const block of blocks) {
    const lines = block.trim().split("\n");
    if (lines.length < 2) continue;
    const tsLine = lines.find((l) => l.includes("-->"));
    if (!tsLine) continue;
    const tsIdx = lines.indexOf(tsLine);
    const [start, end] = tsLine.split("-->").map((s) => s.trim());
    const text = lines.slice(tsIdx + 1).join("\n");
    entries.push({
      id: entries.length + 1,
      start,
      end,
      text,
    });
  }
  return entries;
}

function entriesToSrt(entries: SubEntry[]): string {
  return entries
    .map(
      (e, i) =>
        `${i + 1}\n${e.start} --> ${e.end}\n${e.text}\n`
    )
    .join("\n");
}

function tsToSeconds(ts: string): number {
  const clean = ts.replace(",", ".");
  const parts = clean.split(":");
  return (
    parseFloat(parts[0]) * 3600 +
    parseFloat(parts[1]) * 60 +
    parseFloat(parts[2])
  );
}

function secondsToTs(sec: number): string {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  const ms = Math.floor((sec % 1) * 1000);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
}

export default function SubtitleEditor() {
  const { projectId, videoStem } = useParams<{
    projectId: string;
    videoStem: string;
  }>();
  const navigate = useNavigate();

  const [entries, setEntries] = useState<SubEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeIdx, setActiveIdx] = useState<number | null>(null);
  const [currentTime, setCurrentTime] = useState(0);
  const [isPlaying, setIsPlaying] = useState(false);

  const videoRef = useRef<HTMLVideoElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  // Load SRT
  useEffect(() => {
    if (!projectId || !videoStem) return;
    setLoading(true);
    getSubtitles(projectId, videoStem)
      .then((res) => {
        setEntries(parseSrt(res.srt));
      })
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false));
  }, [projectId, videoStem]);

  // Sync video time → active subtitle
  const handleTimeUpdate = useCallback(() => {
    if (!videoRef.current) return;
    const t = videoRef.current.currentTime;
    setCurrentTime(t);

    const idx = entries.findIndex(
      (e) => tsToSeconds(e.start) <= t && t <= tsToSeconds(e.end)
    );
    if (idx !== -1 && idx !== activeIdx) {
      setActiveIdx(idx);
      // Scroll to active subtitle
      const el = document.getElementById(`sub-${idx}`);
      if (el && listRef.current) {
        el.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
  }, [entries, activeIdx]);

  const seekTo = (ts: string) => {
    if (videoRef.current) {
      videoRef.current.currentTime = tsToSeconds(ts);
    }
  };

  const togglePlay = () => {
    if (!videoRef.current) return;
    if (videoRef.current.paused) {
      videoRef.current.play();
      setIsPlaying(true);
    } else {
      videoRef.current.pause();
      setIsPlaying(false);
    }
  };

  const updateEntry = (idx: number, field: keyof SubEntry, value: string) => {
    setEntries((prev) => {
      const next = [...prev];
      next[idx] = { ...next[idx], [field]: value };
      return next;
    });
  };

  const deleteEntry = (idx: number) => {
    setEntries((prev) => prev.filter((_, i) => i !== idx));
  };

  const addEntry = () => {
    const lastEnd = entries.length > 0 ? entries[entries.length - 1].end : "00:00:00,000";
    const newStart = lastEnd;
    const newEndSec = tsToSeconds(lastEnd) + 2;
    setEntries((prev) => [
      ...prev,
      {
        id: prev.length + 1,
        start: newStart,
        end: secondsToTs(newEndSec),
        text: "",
      },
    ]);
  };

  const setStartToCurrent = (idx: number) => {
    updateEntry(idx, "start", secondsToTs(currentTime));
  };

  const setEndToCurrent = (idx: number) => {
    updateEntry(idx, "end", secondsToTs(currentTime));
  };

  const handleSave = async () => {
    if (!projectId || !videoStem) return;
    setSaving(true);
    try {
      await saveSubtitles(projectId, videoStem, entriesToSrt(entries));
      navigate(`/project/${projectId}`);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Save failed");
    } finally {
      setSaving(false);
    }
  };

  // Video preview URL (use adapt stage vertical format)
  const videoUrl =
    projectId && videoStem
      ? getPreviewUrl(projectId, videoStem, "adapt", "vertical")
      : "";

  if (loading) {
    return (
      <div className="subtitle-editor">
        <div className="empty-state">
          <Loader2 size={32} className="spin" />
          <p>Loading subtitles...</p>
        </div>
      </div>
    );
  }

  return (
    <div className="subtitle-editor">
      <header className="page-header">
        <button
          className="btn btn-ghost"
          onClick={() => navigate(`/project/${projectId}`)}
        >
          <ArrowLeft size={18} /> Back
        </button>
        <div className="page-header-title">
          <h1>Edit Subtitles</h1>
          <p className="text-muted">{videoStem}</p>
        </div>
        <button
          className="btn btn-primary"
          onClick={handleSave}
          disabled={saving}
        >
          <Save size={16} /> {saving ? "Saving..." : "Save & Close"}
        </button>
      </header>

      {error && <p className="error-text">{error}</p>}

      <div className="sub-editor-layout">
        {/* Video player */}
        <div className="sub-video-panel">
          <video
            ref={videoRef}
            src={videoUrl}
            className="sub-video-player"
            onTimeUpdate={handleTimeUpdate}
            onPlay={() => setIsPlaying(true)}
            onPause={() => setIsPlaying(false)}
          />
          <div className="sub-video-controls">
            <button className="btn btn-sm btn-secondary" onClick={togglePlay}>
              {isPlaying ? <Pause size={14} /> : <Play size={14} />}
              {isPlaying ? "Pause" : "Play"}
            </button>
            <span className="sub-timecode">{secondsToTs(currentTime)}</span>
          </div>
          {/* Current subtitle overlay */}
          {activeIdx !== null && entries[activeIdx] && (
            <div className="sub-overlay">
              {entries[activeIdx].text}
            </div>
          )}
        </div>

        {/* Subtitle list */}
        <div className="sub-list-panel" ref={listRef}>
          <div className="sub-list-header">
            <span className="text-muted text-sm">
              {entries.length} subtitle{entries.length !== 1 ? "s" : ""}
            </span>
            <button className="btn btn-sm btn-secondary" onClick={addEntry}>
              <Plus size={13} /> Add
            </button>
          </div>

          <div className="sub-entries">
            {entries.map((entry, idx) => {
              const isActive = idx === activeIdx;
              return (
                <div
                  key={idx}
                  id={`sub-${idx}`}
                  className={`sub-entry ${isActive ? "active" : ""}`}
                >
                  <div className="sub-entry-header">
                    <span className="sub-entry-num">#{idx + 1}</span>
                    <div className="sub-entry-times">
                      <button
                        className="sub-time-btn"
                        onClick={() => seekTo(entry.start)}
                        title="Click to seek, Shift+click to set to current time"
                        onContextMenu={(e) => {
                          e.preventDefault();
                          setStartToCurrent(idx);
                        }}
                      >
                        {entry.start}
                      </button>
                      <span className="sub-time-arrow">→</span>
                      <button
                        className="sub-time-btn"
                        onClick={() => seekTo(entry.end)}
                        onContextMenu={(e) => {
                          e.preventDefault();
                          setEndToCurrent(idx);
                        }}
                      >
                        {entry.end}
                      </button>
                    </div>
                    <button
                      className="btn-icon sub-delete"
                      onClick={() => deleteEntry(idx)}
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                  <textarea
                    className="sub-entry-text"
                    value={entry.text}
                    onChange={(e) => updateEntry(idx, "text", e.target.value)}
                    rows={1}
                    onFocus={() => seekTo(entry.start)}
                  />
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
