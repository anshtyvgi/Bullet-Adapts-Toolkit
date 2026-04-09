import { useEffect, useState, useRef, useCallback } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  ArrowLeft, Upload, Loader2, CheckCircle2, Plus, Trash2,
  Download, Film, Play, Zap, FolderOpen, Image, Settings, Package, Clock,
} from "lucide-react";

const API = "http://localhost:8420";

const FORMAT_LABELS: Record<string, string> = {
  vertical: "9:16", square: "1:1", portrait_alt: "4:5", landscape: "16:9",
};

interface Video {
  id: string;
  filename: string;
  state: string;
  progress?: number;
  done_formats?: string[];
  error?: string | null;
}

interface BulkWs {
  id: string;
  name: string;
  created_at: string;
  videos: Record<string, Video>;
  bullet_logo: string | null;
  show_logo: string | null;
  outros: Record<string, string | null>;
  face_track?: boolean;
}

// ---- List View ----
function WorkspaceList() {
  const navigate = useNavigate();
  const [workspaces, setWorkspaces] = useState<BulkWs[]>([]);
  const [loading, setLoading] = useState(true);
  const [newName, setNewName] = useState("");

  useEffect(() => {
    fetch(`${API}/bulk`).then((r) => r.json()).then(setWorkspaces).finally(() => setLoading(false));
  }, []);

  const handleCreate = async () => {
    if (!newName.trim()) return;
    const res = await fetch(`${API}/bulk/create`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: newName.trim() }),
    });
    const ws = await res.json();
    navigate(`/bulk/${ws.id}`);
  };

  const handleDelete = async (id: string) => {
    if (!confirm("Delete this workspace?")) return;
    await fetch(`${API}/bulk/${id}`, { method: "DELETE" });
    setWorkspaces((prev) => prev.filter((w) => w.id !== id));
  };

  return (
    <div className="srt-studio">
      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/")}><ArrowLeft size={18} /> Back</button>
        <div className="page-header-title">
          <h1>Bulk Adapt</h1>
          <p className="text-muted">Bulk face-tracked crop + logos + outros → download all</p>
        </div>
      </header>

      <div className="srt-create-bar">
        <input className="input" placeholder="Workspace name..." value={newName}
          onChange={(e) => setNewName(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && handleCreate()} />
        <button className="btn btn-primary" onClick={handleCreate} disabled={!newName.trim()}>
          <Plus size={16} /> New Workspace
        </button>
      </div>

      {loading && <div className="empty-state"><Loader2 size={32} className="spin" /></div>}

      {!loading && workspaces.length === 0 && (
        <div className="empty-state">
          <FolderOpen size={48} strokeWidth={1.2} />
          <h2>No workspaces yet</h2>
          <p className="text-muted">Create a workspace, set your logos and outros, drop videos in, hit process.</p>
        </div>
      )}

      <div className="project-grid">
        {workspaces.map((ws) => (
          <div key={ws.id} className="project-card" onClick={() => navigate(`/bulk/${ws.id}`)}>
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

// ---- Detail View ----
function WorkspaceDetail() {
  const { wsId } = useParams<{ wsId: string }>();
  const navigate = useNavigate();
  const [ws, setWs] = useState<BulkWs | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadLabel, setUploadLabel] = useState("");
  const videoInputRef = useRef<HTMLInputElement>(null);
  const assetInputRef = useRef<HTMLInputElement>(null);
  const pendingAssetRef = useRef<string | null>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const [showSettings, setShowSettings] = useState(false);

  const loadWs = useCallback(async () => {
    if (!wsId) return;
    try {
      const res = await fetch(`${API}/bulk/${wsId}`);
      const data = await res.json();
      setWs(data);
    } catch {}
    setLoading(false);
  }, [wsId]);

  useEffect(() => { loadWs(); }, [loadWs]);

  useEffect(() => {
    if (!ws) return;
    const active = Object.values(ws.videos).some(
      (v) => v.state === "processing" || v.state === "queued"
    );
    if (active) {
      pollRef.current = setInterval(loadWs, 1500);
    } else {
      if (pollRef.current) clearInterval(pollRef.current);
    }
    return () => { if (pollRef.current) clearInterval(pollRef.current); };
  }, [ws, loadWs]);

  const handleVideoUpload = (files: File[]) => {
    if (!wsId) return;
    const formData = new FormData();
    for (const f of files) formData.append("files", f);
    setUploading(true);
    setUploadProgress(0);
    setUploadLabel(files.length === 1 ? files[0].name : `${files.length} videos`);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API}/bulk/${wsId}/upload-videos`);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) setUploadProgress(Math.round((e.loaded / e.total) * 100)); };
    xhr.onload = () => { setUploading(false); loadWs(); };
    xhr.onerror = () => setUploading(false);
    xhr.send(formData);
  };

  const handleAssetSelect = (type: string) => {
    pendingAssetRef.current = type;
    if (assetInputRef.current) {
      assetInputRef.current.accept = type.startsWith("outro_") ? "video/*" : "image/*";
      assetInputRef.current.click();
    }
  };

  const handleAssetUpload = async (file: File) => {
    if (!wsId || !pendingAssetRef.current) return;
    const formData = new FormData();
    formData.append("file", file);
    await fetch(`${API}/bulk/${wsId}/upload-asset?type=${pendingAssetRef.current}`, {
      method: "POST", body: formData,
    });
    pendingAssetRef.current = null;
    loadWs();
  };

  const handleProcessAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/process-all`, { method: "POST" });
    loadWs();
  };

  const handleProcessOne = async (vid: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/process/${vid}`, { method: "POST" });
    loadWs();
  };

  const handleToggleFaceTrack = async () => {
    if (!wsId || !ws) return;
    const newVal = !(ws.face_track ?? true);
    await fetch(`${API}/bulk/${wsId}/settings`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ face_track: newVal }),
    });
    loadWs();
  };

  if (loading) return <div className="srt-studio"><div className="empty-state"><Loader2 size={32} className="spin" /></div></div>;
  if (!ws) return <div className="srt-studio"><div className="empty-state"><p>Not found</p></div></div>;

  const videos = Object.values(ws.videos);
  const anyPending = videos.some((v) => v.state !== "done" && v.state !== "processing" && v.state !== "queued");
  const anyDone = videos.some((v) => v.state === "done");
  const outroCount = Object.values(ws.outros).filter(Boolean).length;

  const fileName = (p: string | null) => p ? (p.split("/").pop() || p) : null;

  return (
    <div className="srt-studio">
      <input ref={videoInputRef} type="file" accept="video/*" multiple style={{ display: "none" }}
        onChange={(e) => { if (e.target.files) handleVideoUpload(Array.from(e.target.files)); e.target.value = ""; }} />
      <input ref={assetInputRef} type="file" style={{ display: "none" }}
        onChange={(e) => { if (e.target.files?.[0]) handleAssetUpload(e.target.files[0]); e.target.value = ""; }} />

      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/bulk")}><ArrowLeft size={18} /> Workspaces</button>
        <div className="page-header-title">
          <h1>{ws.name}</h1>
          <p className="text-muted">{videos.length} video{videos.length !== 1 ? "s" : ""}  •  {outroCount}/4 outros  •  {[ws.bullet_logo, ws.show_logo].filter(Boolean).length}/2 logos</p>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button className="btn btn-secondary btn-sm" onClick={() => setShowSettings(!showSettings)}>
            <Settings size={14} /> Assets
          </button>
          {anyPending && (
            <button className="btn btn-primary btn-sm" onClick={handleProcessAll}>
              <Zap size={14} /> Process All
            </button>
          )}
          {anyDone && (
            <a className="btn btn-primary btn-sm" href={`${API}/bulk/${wsId}/download-all`} download>
              <Package size={14} /> Download ZIP
            </a>
          )}
        </div>
      </header>

      {/* Assets Panel */}
      {showSettings && (
        <div className="bulk-assets-panel">
          <div className="bulk-asset-group">
            <h4>Logos</h4>
            <div className="bulk-asset-row">
              <span className="asset-label">Bullet (left)</span>
              {ws.bullet_logo ? (
                <span className="asset-file"><Image size={12} /> {fileName(ws.bullet_logo)}</span>
              ) : (
                <button className="btn btn-sm btn-secondary" onClick={() => handleAssetSelect("bullet_logo")}>
                  <Upload size={12} /> Select
                </button>
              )}
            </div>
            <div className="bulk-asset-row">
              <span className="asset-label">Title (right)</span>
              {ws.show_logo ? (
                <span className="asset-file"><Image size={12} /> {fileName(ws.show_logo)}</span>
              ) : (
                <button className="btn btn-sm btn-secondary" onClick={() => handleAssetSelect("show_logo")}>
                  <Upload size={12} /> Select
                </button>
              )}
            </div>
          </div>

          <div className="bulk-asset-group">
            <h4>Outros</h4>
            {Object.entries(FORMAT_LABELS).map(([key, label]) => (
              <div key={key} className="bulk-asset-row">
                <span className="asset-label">{label}</span>
                {ws.outros[key] ? (
                  <span className="asset-file"><Film size={12} /> {fileName(ws.outros[key])}</span>
                ) : (
                  <button className="btn btn-sm btn-secondary" onClick={() => handleAssetSelect(`outro_${key}`)}>
                    <Upload size={12} /> Select
                  </button>
                )}
              </div>
            ))}
          </div>

          <div className="bulk-asset-group">
            <h4>Processing</h4>
            <div className="bulk-asset-row">
              <span className="asset-label">Face tracking</span>
              <div onClick={handleToggleFaceTrack}
                   className={`toggle ${(ws.face_track ?? true) ? "on" : ""}`} style={{ cursor: "pointer" }}>
                <div className="toggle-knob" />
              </div>
            </div>
            <p className="text-muted text-sm" style={{ margin: "4px 0 0", fontSize: 11 }}>
              {(ws.face_track ?? true) ? "Smart crop follows face (~30s slower per video)" : "Fast mode: center crop only"}
            </p>
          </div>
        </div>
      )}

      {/* Video upload */}
      <div className={`drop-zone ${uploading ? "uploading" : ""}`}
        onClick={!uploading ? () => videoInputRef.current?.click() : undefined}
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => { e.preventDefault(); const f = Array.from(e.dataTransfer.files).filter((x) => x.type.startsWith("video/")); if (f.length) handleVideoUpload(f); }}
      >
        {uploading ? (
          <>
            <div className="upload-progress-info">
              <Loader2 size={20} className="spin" /><span>Uploading {uploadLabel}...</span><strong>{uploadProgress}%</strong>
            </div>
            <div className="upload-progress-bar-track">
              <div className="upload-progress-bar-fill" style={{ width: `${uploadProgress}%` }} />
            </div>
          </>
        ) : (
          <>
            <Upload size={28} strokeWidth={1.5} />
            <p><strong>Drop videos here</strong> or click to browse</p>
          </>
        )}
      </div>

      {/* Video list */}
      {videos.length > 0 && (
        <div className="srt-video-list">
          {videos.map((vid) => {
            const isDone = vid.state === "done";
            const isProc = vid.state === "processing";
            const isQueued = vid.state === "queued";
            const isErr = vid.state === "error";
            const doneFmts = vid.done_formats || [];
            const progress = vid.progress || 0;

            return (
              <div key={vid.id} className="srt-video-row" style={{ flexDirection: "column", alignItems: "stretch", gap: 10 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 16 }}>
                  <div className="srt-video-info">
                    <Film size={16} />
                    <span className="video-name">{vid.filename}</span>
                  </div>
                  <div className="srt-video-status">
                    {isQueued && <span className="text-muted text-sm" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}><Clock size={13} /> Queued</span>}
                    {isProc && <span className="stage-running-badge"><Loader2 size={13} className="spin" /> Rendering {Math.round(progress * 100)}%</span>}
                    {isErr && <span className="error-text text-sm">{vid.error?.slice(0, 40)}</span>}
                    {isDone && <span className="approved-badge"><CheckCircle2 size={13} /> Done</span>}
                    {vid.state === "uploaded" && <span className="text-muted text-sm">Pending</span>}
                  </div>
                  <div className="srt-video-actions">
                    {(vid.state === "uploaded" || isErr) && (
                      <button className="btn btn-primary btn-sm" onClick={() => handleProcessOne(vid.id)}>
                        <Play size={13} /> {isErr ? "Retry" : "Process"}
                      </button>
                    )}
                    {isDone && (
                      <>
                        {Object.keys(FORMAT_LABELS).map((fmt) => (
                          <a key={fmt} className="btn btn-secondary btn-sm"
                             href={`${API}/bulk/${wsId}/download/${vid.id}/${fmt}`} download>
                            <Download size={12} /> {FORMAT_LABELS[fmt]}
                          </a>
                        ))}
                      </>
                    )}
                  </div>
                </div>

                {isProc && (
                  <>
                    <div className="stage-progress-track">
                      <div className="stage-progress-fill" style={{ width: `${progress * 100}%` }} />
                    </div>
                    <div className="stage-progress-formats">
                      {Object.keys(FORMAT_LABELS).map((fmt) => (
                        <span key={fmt} className={`stage-fmt-chip ${doneFmts.includes(fmt) ? "done" : ""}`}>
                          {doneFmts.includes(fmt) ? <CheckCircle2 size={10} /> : <Loader2 size={10} className="spin" />}
                          {FORMAT_LABELS[fmt]}
                        </span>
                      ))}
                    </div>
                  </>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default function BulkAdapt() {
  const { wsId } = useParams<{ wsId: string }>();
  return wsId ? <WorkspaceDetail /> : <WorkspaceList />;
}
