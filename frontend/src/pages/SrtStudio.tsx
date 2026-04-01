import { useEffect, useState, useRef, useCallback } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft, Upload, Loader2, CheckCircle2, XCircle, Plus, Trash2,
  Download, Film, Play, Pen, Zap, FolderOpen, Save, Pause, Eye,
} from "lucide-react";

const API = "http://localhost:8420";

interface Video {
  id: string;
  filename: string;
  path: string;
  state: string;
  error?: string | null;
}

interface Workspace {
  id: string;
  name: string;
  created_at: string;
  videos: Record<string, Video>;
}

interface SubEntry {
  start: string;
  end: string;
  text: string;
}

function parseSrt(srt: string): SubEntry[] {
  return srt.trim().split(/\n\s*\n/).map((block) => {
    const lines = block.trim().split("\n");
    const tsLine = lines.find((l) => l.includes("-->"));
    if (!tsLine) return null;
    const idx = lines.indexOf(tsLine);
    const [start, end] = tsLine.split("-->").map((s) => s.trim());
    return { start, end, text: lines.slice(idx + 1).join("\n") };
  }).filter(Boolean) as SubEntry[];
}

function entriesToSrt(entries: SubEntry[]): string {
  return entries.map((e, i) => `${i + 1}\n${e.start} --> ${e.end}\n${e.text}\n`).join("\n");
}

function tsToSec(ts: string): number {
  const c = ts.replace(",", ".");
  const [h, m, s] = c.split(":");
  return parseFloat(h) * 3600 + parseFloat(m) * 60 + parseFloat(s);
}

function secToTs(sec: number): string {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  const ms = Math.floor((sec % 1) * 1000);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
}

// ---- Workspace List ----
function WorkspaceList() {
  const navigate = useNavigate();
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");

  useEffect(() => {
    fetch(`${API}/srt-studio`).then((r) => r.json()).then(setWorkspaces).finally(() => setLoading(false));
  }, []);

  const handleCreate = async () => {
    if (!newName.trim()) return;
    setCreating(true);
    const res = await fetch(`${API}/srt-studio/create`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: newName.trim() }),
    });
    const ws = await res.json();
    navigate(`/srt-studio/${ws.id}`);
  };

  const handleDelete = async (id: string) => {
    if (!confirm("Delete this workspace?")) return;
    await fetch(`${API}/srt-studio/${id}`, { method: "DELETE" });
    setWorkspaces((prev) => prev.filter((w) => w.id !== id));
  };

  return (
    <div className="srt-studio">
      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/")}><ArrowLeft size={18} /> Back</button>
        <div className="page-header-title">
          <h1>SRT Studio</h1>
          <p className="text-muted">Batch transcribe, edit, and export SRT files</p>
        </div>
      </header>

      <div className="srt-create-bar">
        <input className="input" placeholder="Workspace name..." value={newName}
          onChange={(e) => setNewName(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && handleCreate()} />
        <button className="btn btn-primary" onClick={handleCreate} disabled={creating || !newName.trim()}>
          <Plus size={16} /> Create Workspace
        </button>
      </div>

      {loading && <div className="empty-state"><Loader2 size={32} className="spin" /></div>}

      {!loading && workspaces.length === 0 && (
        <div className="empty-state">
          <FolderOpen size={48} strokeWidth={1.2} />
          <h2>No workspaces yet</h2>
          <p className="text-muted">Create a workspace, upload videos, transcribe them in parallel, edit the SRTs, and download.</p>
        </div>
      )}

      <div className="project-grid">
        {workspaces.map((ws) => (
          <div key={ws.id} className="project-card" onClick={() => navigate(`/srt-studio/${ws.id}`)}>
            <div className="project-card-header">
              <h3>{ws.name}</h3>
              <button className="btn-icon" onClick={(e) => { e.stopPropagation(); handleDelete(ws.id); }}>
                <Trash2 size={14} />
              </button>
            </div>
            <div className="project-card-footer">
              <span className="meta"><Film size={14} /> {Object.keys(ws.videos).length} videos</span>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

// ---- Workspace Detail ----
function WorkspaceDetail() {
  const { wsId } = useParams<{ wsId: string }>();
  const navigate = useNavigate();
  const [ws, setWs] = useState<Workspace | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Editor state
  const [editingVideo, setEditingVideo] = useState<string | null>(null);
  const [entries, setEntries] = useState<SubEntry[]>([]);
  const [srtLoading, setSrtLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [activeIdx, setActiveIdx] = useState<number | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);

  const loadWs = useCallback(async () => {
    if (!wsId) return;
    try {
      const res = await fetch(`${API}/srt-studio/${wsId}`);
      const data = await res.json();
      setWs(data);
    } catch {}
    setLoading(false);
  }, [wsId]);

  useEffect(() => { loadWs(); }, [loadWs]);

  // Poll while anything is transcribing
  useEffect(() => {
    if (!ws) return;
    const anyTranscribing = Object.values(ws.videos).some((v) => v.state === "transcribing");
    if (anyTranscribing) {
      pollRef.current = setInterval(loadWs, 2000);
    } else {
      if (pollRef.current) clearInterval(pollRef.current);
    }
    return () => { if (pollRef.current) clearInterval(pollRef.current); };
  }, [ws, loadWs]);

  const handleUpload = (files: File[]) => {
    if (!wsId) return;
    const formData = new FormData();
    for (const f of files) formData.append("files", f);

    setUploading(true);
    setUploadProgress(0);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API}/srt-studio/${wsId}/upload`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setUploadProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => { setUploading(false); loadWs(); };
    xhr.onerror = () => setUploading(false);
    xhr.send(formData);
  };

  const handleTranscribeAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/srt-studio/${wsId}/transcribe-all`, { method: "POST" });
    loadWs();
  };

  const handleTranscribeOne = async (videoId: string) => {
    if (!wsId) return;
    await fetch(`${API}/srt-studio/${wsId}/transcribe/${videoId}`, { method: "POST" });
    loadWs();
  };

  const openEditor = async (videoId: string) => {
    if (!wsId) return;
    setSrtLoading(true);
    setEditingVideo(videoId);
    try {
      const res = await fetch(`${API}/srt-studio/${wsId}/srt/${videoId}`);
      const data = await res.json();
      setEntries(parseSrt(data.srt));
    } catch {
      setEntries([]);
    }
    setSrtLoading(false);
  };

  const handleSave = async () => {
    if (!wsId || !editingVideo) return;
    setSaving(true);
    await fetch(`${API}/srt-studio/${wsId}/srt/${editingVideo}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ srt: entriesToSrt(entries) }),
    });
    setSaving(false);
  };

  const handleTimeUpdate = () => {
    if (!videoRef.current) return;
    const t = videoRef.current.currentTime;
    const idx = entries.findIndex((e) => tsToSec(e.start) <= t && t <= tsToSec(e.end));
    if (idx !== -1) setActiveIdx(idx);
  };

  const seekTo = (ts: string) => { if (videoRef.current) videoRef.current.currentTime = tsToSec(ts); };

  const updateEntry = (idx: number, field: keyof SubEntry, val: string) => {
    setEntries((prev) => { const n = [...prev]; n[idx] = { ...n[idx], [field]: val }; return n; });
  };

  const deleteEntry = (idx: number) => setEntries((prev) => prev.filter((_, i) => i !== idx));

  const addEntry = () => {
    const last = entries.length > 0 ? entries[entries.length - 1].end : "00:00:00,000";
    setEntries((prev) => [...prev, { start: last, end: secToTs(tsToSec(last) + 2), text: "" }]);
  };

  if (loading) return <div className="srt-studio"><div className="empty-state"><Loader2 size={32} className="spin" /></div></div>;
  if (!ws) return <div className="srt-studio"><div className="empty-state"><p>Workspace not found</p></div></div>;

  const videos = Object.values(ws.videos);
  const anyTranscribing = videos.some((v) => v.state === "transcribing");

  // If editing, show split view
  if (editingVideo) {
    const vid = ws.videos[editingVideo];
    return (
      <div className="srt-studio">
        <header className="page-header">
          <button className="btn btn-ghost" onClick={() => setEditingVideo(null)}><ArrowLeft size={18} /> Back to list</button>
          <div className="page-header-title">
            <h1>{vid?.filename || editingVideo}</h1>
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="btn btn-secondary btn-sm" onClick={handleSave} disabled={saving}>
              <Save size={14} /> {saving ? "Saving..." : "Save"}
            </button>
            <a className="btn btn-primary btn-sm" href={`${API}/srt-studio/${wsId}/srt/${editingVideo}/download`} download>
              <Download size={14} /> Download SRT
            </a>
          </div>
        </header>

        {srtLoading ? (
          <div className="empty-state"><Loader2 size={32} className="spin" /></div>
        ) : (
          <div className="sub-editor-layout">
            <div className="sub-video-panel">
              <video ref={videoRef} className="sub-video-player" controls onTimeUpdate={handleTimeUpdate}
                src={`${API}/srt-studio/${wsId}/video/${editingVideo}`} />
              {activeIdx !== null && entries[activeIdx] && (
                <div className="sub-overlay">{entries[activeIdx].text}</div>
              )}
            </div>

            <div className="sub-list-panel">
              <div className="sub-list-header">
                <span className="text-muted text-sm">{entries.length} subtitles</span>
                <button className="btn btn-sm btn-secondary" onClick={addEntry}><Plus size={13} /> Add</button>
              </div>
              <div className="sub-entries">
                {entries.map((entry, idx) => (
                  <div key={idx} className={`sub-entry ${idx === activeIdx ? "active" : ""}`}>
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
        )}
      </div>
    );
  }

  // Workspace overview
  return (
    <div className="srt-studio">
      <input ref={fileInputRef} type="file" accept="video/*" multiple style={{ display: "none" }}
        onChange={(e) => { if (e.target.files) handleUpload(Array.from(e.target.files)); e.target.value = ""; }} />

      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/srt-studio")}><ArrowLeft size={18} /> Workspaces</button>
        <div className="page-header-title">
          <h1>{ws.name}</h1>
          <p className="text-muted">{videos.length} video{videos.length !== 1 ? "s" : ""}</p>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          {videos.some((v) => v.state === "uploaded") && (
            <button className="btn btn-primary btn-sm" onClick={handleTranscribeAll} disabled={anyTranscribing}>
              <Zap size={14} /> Transcribe All
            </button>
          )}
        </div>
      </header>

      {/* Upload zone */}
      <div className={`drop-zone ${uploading ? "uploading" : ""}`}
        onClick={!uploading ? () => fileInputRef.current?.click() : undefined}
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => { e.preventDefault(); const files = Array.from(e.dataTransfer.files).filter((f) => f.type.startsWith("video/")); if (files.length) handleUpload(files); }}
      >
        {uploading ? (
          <>
            <div className="upload-progress-info">
              <Loader2 size={20} className="spin" /><span>Uploading...</span><strong>{uploadProgress}%</strong>
            </div>
            <div className="upload-progress-bar-track">
              <div className="upload-progress-bar-fill" style={{ width: `${uploadProgress}%` }} />
            </div>
          </>
        ) : (
          <>
            <Upload size={28} strokeWidth={1.5} />
            <p><strong>Drop videos here</strong> or click to upload</p>
            <span className="text-muted text-sm">Upload multiple videos — they'll transcribe in parallel</span>
          </>
        )}
      </div>

      {/* Video list */}
      {videos.length > 0 && (
        <div className="srt-video-list">
          {videos.map((vid) => {
            const isDone = vid.state === "done";
            const isTranscribing = vid.state === "transcribing";
            const isError = vid.state === "error";

            return (
              <div key={vid.id} className="srt-video-row">
                <div className="srt-video-info">
                  <Film size={16} />
                  <span className="video-name">{vid.filename}</span>
                </div>

                <div className="srt-video-status">
                  {isTranscribing && (
                    <span className="stage-running-badge"><Loader2 size={13} className="spin" /> Transcribing...</span>
                  )}
                  {isError && <span className="error-text text-sm">{vid.error?.slice(0, 40)}</span>}
                  {isDone && <span className="approved-badge"><CheckCircle2 size={13} /> Ready</span>}
                  {vid.state === "uploaded" && <span className="text-muted text-sm">Pending</span>}
                </div>

                <div className="srt-video-actions">
                  {vid.state === "uploaded" && (
                    <button className="btn btn-primary btn-sm" onClick={() => handleTranscribeOne(vid.id)} disabled={anyTranscribing}>
                      <Play size={13} /> Transcribe
                    </button>
                  )}
                  {isError && (
                    <button className="btn btn-primary btn-sm" onClick={() => handleTranscribeOne(vid.id)}>
                      <Play size={13} /> Retry
                    </button>
                  )}
                  {isDone && (
                    <>
                      <button className="btn btn-secondary btn-sm" onClick={() => openEditor(vid.id)}>
                        <Pen size={13} /> Edit SRT
                      </button>
                      <a className="btn btn-primary btn-sm" href={`${API}/srt-studio/${wsId}/srt/${vid.id}/download`} download>
                        <Download size={13} /> SRT
                      </a>
                    </>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ---- Router ----
export default function SrtStudio() {
  const { wsId } = useParams<{ wsId: string }>();
  return wsId ? <WorkspaceDetail /> : <WorkspaceList />;
}
