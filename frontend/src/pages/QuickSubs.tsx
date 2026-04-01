import { useState, useRef, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import {
  ArrowLeft,
  Upload,
  Loader2,
  Play,
  Pen,
  ThumbsUp,
  Flame,
  Download,
  CheckCircle2,
  Trash2,
  Plus,
  Save,
  Eye,
} from "lucide-react";

const API = "http://localhost:8420";

const FORMAT_LABELS: Record<string, string> = {
  vertical: "9:16 (1080x1920)",
  square: "1:1 (1080x1080)",
  portrait_alt: "4:5 (1200x1500)",
  landscape: "16:9 (1920x1080)",
};

interface SubEntry {
  id: number;
  start: string;
  end: string;
  text: string;
}

function parseSrt(srt: string): SubEntry[] {
  const blocks = srt.trim().split(/\n\s*\n/);
  return blocks
    .map((block, i) => {
      const lines = block.trim().split("\n");
      const tsLine = lines.find((l) => l.includes("-->"));
      if (!tsLine) return null;
      const tsIdx = lines.indexOf(tsLine);
      const [start, end] = tsLine.split("-->").map((s) => s.trim());
      const text = lines.slice(tsIdx + 1).join("\n");
      return { id: i + 1, start, end, text };
    })
    .filter(Boolean) as SubEntry[];
}

function entriesToSrt(entries: SubEntry[]): string {
  return entries.map((e, i) => `${i + 1}\n${e.start} --> ${e.end}\n${e.text}\n`).join("\n");
}

function tsToSec(ts: string): number {
  const c = ts.replace(",", ".");
  const p = c.split(":");
  return parseFloat(p[0]) * 3600 + parseFloat(p[1]) * 60 + parseFloat(p[2]);
}

function secToTs(sec: number): string {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  const ms = Math.floor((sec % 1) * 1000);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
}

type Step = "upload" | "transcribing" | "editing" | "burning" | "done";

export default function QuickSubs() {
  const navigate = useNavigate();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);

  const [step, setStep] = useState<Step>("upload");
  const [jobId, setJobId] = useState<string | null>(null);
  const [videoUrl, setVideoUrl] = useState<string | null>(null);
  const [filename, setFilename] = useState("");
  const [error, setError] = useState<string | null>(null);

  // Subtitle editor
  const [entries, setEntries] = useState<SubEntry[]>([]);
  const [activeIdx, setActiveIdx] = useState<number | null>(null);
  const [currentTime, setCurrentTime] = useState(0);
  const [saving, setSaving] = useState(false);

  // Burn progress
  const [burnStep, setBurnStep] = useState("");
  const [formats, setFormats] = useState<Record<string, { size_mb: number }>>({});

  // Polling
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const pollStatus = useCallback(async () => {
    if (!jobId) return;
    try {
      const res = await fetch(`${API}/quick/${jobId}/status`);
      const data = await res.json();

      if (data.state === "awaiting_approval") {
        // Load SRT
        const srtRes = await fetch(`${API}/quick/${jobId}/subtitles`);
        const srtData = await srtRes.json();
        setEntries(parseSrt(srtData.srt));
        setStep("editing");
        if (pollRef.current) clearInterval(pollRef.current);
      } else if (data.state === "done") {
        setFormats(data.formats);
        setStep("done");
        if (pollRef.current) clearInterval(pollRef.current);
      } else if (data.state === "error") {
        setError(data.error);
        if (pollRef.current) clearInterval(pollRef.current);
      } else if (data.state === "processing") {
        setBurnStep(data.step || "");
        if (Object.keys(data.formats).length > 0) setFormats(data.formats);
      }
    } catch {}
  }, [jobId]);

  useEffect(() => {
    return () => { if (pollRef.current) clearInterval(pollRef.current); };
  }, []);

  const handleUpload = async (file: File) => {
    setError(null);
    setFilename(file.name);
    setVideoUrl(URL.createObjectURL(file));

    const formData = new FormData();
    formData.append("file", file);

    try {
      setStep("transcribing");
      const uploadRes = await fetch(`${API}/quick/upload`, { method: "POST", body: formData });
      const { job_id } = await uploadRes.json();
      setJobId(job_id);

      // Start transcription
      await fetch(`${API}/quick/${job_id}/transcribe`, { method: "POST" });

      // Poll for completion
      pollRef.current = setInterval(() => {
        fetch(`${API}/quick/${job_id}/status`)
          .then((r) => r.json())
          .then(async (data) => {
            if (data.state === "awaiting_approval") {
              const srtRes = await fetch(`${API}/quick/${job_id}/subtitles`);
              const srtData = await srtRes.json();
              setEntries(parseSrt(srtData.srt));
              setStep("editing");
              if (pollRef.current) clearInterval(pollRef.current);
            } else if (data.state === "error") {
              setError(data.error);
              setStep("upload");
              if (pollRef.current) clearInterval(pollRef.current);
            }
          });
      }, 2000);
    } catch (err: any) {
      setError(err.message);
      setStep("upload");
    }
  };

  const handleBurn = async () => {
    if (!jobId) return;
    setSaving(true);
    try {
      // Save edited SRT
      await fetch(`${API}/quick/${jobId}/subtitles`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ srt: entriesToSrt(entries) }),
      });

      // Start burn
      await fetch(`${API}/quick/${jobId}/burn`, { method: "POST" });
      setStep("burning");

      // Poll
      pollRef.current = setInterval(async () => {
        const res = await fetch(`${API}/quick/${jobId}/status`);
        const data = await res.json();
        setBurnStep(data.step || "");
        if (data.formats) setFormats(data.formats);
        if (data.state === "done") {
          setFormats(data.formats);
          setStep("done");
          if (pollRef.current) clearInterval(pollRef.current);
        } else if (data.state === "error") {
          setError(data.error);
          if (pollRef.current) clearInterval(pollRef.current);
        }
      }, 2000);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const handleTimeUpdate = () => {
    if (!videoRef.current) return;
    const t = videoRef.current.currentTime;
    setCurrentTime(t);
    const idx = entries.findIndex((e) => tsToSec(e.start) <= t && t <= tsToSec(e.end));
    if (idx !== -1) setActiveIdx(idx);
  };

  const seekTo = (ts: string) => {
    if (videoRef.current) videoRef.current.currentTime = tsToSec(ts);
  };

  const updateEntry = (idx: number, field: keyof SubEntry, value: string) => {
    setEntries((prev) => {
      const next = [...prev];
      next[idx] = { ...next[idx], [field]: value };
      return next;
    });
  };

  const deleteEntry = (idx: number) => setEntries((prev) => prev.filter((_, i) => i !== idx));

  const addEntry = () => {
    const lastEnd = entries.length > 0 ? entries[entries.length - 1].end : "00:00:00,000";
    setEntries((prev) => [...prev, { id: prev.length + 1, start: lastEnd, end: secToTs(tsToSec(lastEnd) + 2), text: "" }]);
  };

  return (
    <div className="quick-subs">
      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/")}>
          <ArrowLeft size={18} /> Back
        </button>
        <div className="page-header-title">
          <h1>Quick Subtitles</h1>
          <p className="text-muted">Upload → Edit Subtitles → Download 4 Formats</p>
        </div>
      </header>

      {error && (
        <div className="quick-error">
          <p className="error-text">{error}</p>
          <button className="btn btn-sm btn-secondary" onClick={() => { setError(null); setStep("upload"); }}>Try Again</button>
        </div>
      )}

      {/* Step 1: Upload */}
      {step === "upload" && (
        <div className="quick-upload-area">
          <input ref={fileInputRef} type="file" accept="video/*" style={{ display: "none" }}
            onChange={(e) => { if (e.target.files?.[0]) handleUpload(e.target.files[0]); }} />
          <div className="drop-zone quick-drop" onClick={() => fileInputRef.current?.click()}
            onDragOver={(e) => e.preventDefault()}
            onDrop={(e) => {
              e.preventDefault();
              const f = e.dataTransfer.files[0];
              if (f?.type.startsWith("video/")) handleUpload(f);
            }}>
            <Upload size={40} strokeWidth={1.2} />
            <h2>Drop a video or click to upload</h2>
            <p className="text-muted">We'll transcribe it, you fix the subtitles, then download in all 4 formats</p>
          </div>
        </div>
      )}

      {/* Step 2: Transcribing */}
      {step === "transcribing" && (
        <div className="quick-processing">
          <Loader2 size={40} className="spin" />
          <h2>Transcribing "{filename}"...</h2>
          <p className="text-muted">Using Whisper AI to generate Hinglish subtitles. This may take a minute.</p>
        </div>
      )}

      {/* Step 3: Editing */}
      {step === "editing" && (
        <div className="quick-editor">
          <div className="quick-editor-header">
            <h2>Edit Subtitles</h2>
            <button className="btn btn-primary" onClick={handleBurn} disabled={saving}>
              <ThumbsUp size={15} /> Approve & Burn to All Formats
            </button>
          </div>

          <div className="sub-editor-layout">
            {/* Video */}
            <div className="sub-video-panel">
              {videoUrl && (
                <video ref={videoRef} src={videoUrl} className="sub-video-player"
                  controls onTimeUpdate={handleTimeUpdate} />
              )}
              {activeIdx !== null && entries[activeIdx] && (
                <div className="sub-overlay">{entries[activeIdx].text}</div>
              )}
            </div>

            {/* Subtitle list */}
            <div className="sub-list-panel">
              <div className="sub-list-header">
                <span className="text-muted text-sm">{entries.length} subtitles</span>
                <button className="btn btn-sm btn-secondary" onClick={addEntry}><Plus size={13} /> Add</button>
              </div>
              <div className="sub-entries">
                {entries.map((entry, idx) => (
                  <div key={idx} id={`sub-${idx}`} className={`sub-entry ${idx === activeIdx ? "active" : ""}`}>
                    <div className="sub-entry-header">
                      <span className="sub-entry-num">#{idx + 1}</span>
                      <div className="sub-entry-times">
                        <button className="sub-time-btn" onClick={() => seekTo(entry.start)}>{entry.start}</button>
                        <span className="sub-time-arrow">→</span>
                        <button className="sub-time-btn" onClick={() => seekTo(entry.end)}>{entry.end}</button>
                      </div>
                      <button className="btn-icon sub-delete" onClick={() => deleteEntry(idx)}><Trash2 size={13} /></button>
                    </div>
                    <textarea className="sub-entry-text" value={entry.text}
                      onChange={(e) => updateEntry(idx, "text", e.target.value)}
                      rows={1} onFocus={() => seekTo(entry.start)} />
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Step 4: Burning */}
      {step === "burning" && (
        <div className="quick-processing">
          <Loader2 size={40} className="spin" />
          <h2>Burning subtitles into all 4 formats...</h2>
          <p className="text-muted">{burnStep.replace("burning_", "Rendering: ").replace("_", " ")}</p>
          <div className="quick-format-grid">
            {Object.entries(FORMAT_LABELS).map(([key, label]) => {
              const done = formats[key];
              return (
                <div key={key} className={`quick-format-card ${done ? "done" : ""}`}>
                  {done ? <CheckCircle2 size={16} /> : <Loader2 size={16} className="spin" />}
                  <span>{label.split(" ")[0]}</span>
                  {done && <span className="text-muted text-sm">{done.size_mb} MB</span>}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Step 5: Done */}
      {step === "done" && (
        <div className="quick-done">
          <CheckCircle2 size={48} className="text-green" />
          <h2>All 4 formats ready!</h2>
          <p className="text-muted">Download your subtitled videos below.</p>
          <div className="quick-download-grid">
            {Object.entries(FORMAT_LABELS).map(([key, label]) => {
              const info = formats[key];
              return (
                <a key={key} className="quick-download-card"
                  href={`${API}/quick/${jobId}/download/${key}`} download={`${filename.replace(/\.[^.]+$/, "")}_${key}.mp4`}>
                  <Download size={20} />
                  <strong>{label.split(" ")[0]}</strong>
                  <span className="text-muted text-sm">{label.split(" ")[1]}</span>
                  {info && <span className="text-muted text-sm">{info.size_mb} MB</span>}
                </a>
              );
            })}
          </div>
          <button className="btn btn-secondary" style={{ marginTop: 24 }}
            onClick={() => { setStep("upload"); setJobId(null); setVideoUrl(null); setEntries([]); setFormats({}); }}>
            <Plus size={16} /> Do Another
          </button>
        </div>
      )}
    </div>
  );
}
