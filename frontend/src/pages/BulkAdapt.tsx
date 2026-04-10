import { useEffect, useState, useRef, useCallback } from "react";
import { useNavigate, useParams, useLocation } from "react-router-dom";
import {
  ArrowLeft, Upload, Loader2, CheckCircle2, Plus, Trash2,
  Download, Film, Play, Pause, Square, RefreshCw, PlayCircle,
  FolderOpen, Image, Settings, Package,
  Eye, X, ThumbsUp, Save, Crop, Flame,
} from "lucide-react";

const API = "http://localhost:8420";

const FORMAT_LABELS: Record<string, string> = {
  vertical: "9:16", square: "1:1", portrait_alt: "4:5", landscape: "16:9",
};

const STAGES = [
  { key: "adapt", label: "Adapt", desc: "Face-tracked crop to 4 sizes", icon: Crop },
  { key: "logos", label: "Branding", desc: "Watermark + show logo", icon: Image },
  { key: "outro", label: "Outro", desc: "Merge outro + finalize", icon: Flame },
];

interface StageInfo {
  outputs: Record<string, { size_mb: number }>;
  approved: boolean;
}

interface Video {
  id: string;
  filename: string;
  state: string;
  progress?: number;
  done_formats?: string[];
  error?: string | null;
  stage?: string;
  stages?: {
    adapt: StageInfo;
    logos: StageInfo;
    outro: StageInfo;
  };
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
  const location = useLocation();
  const basePath = location.pathname.startsWith("/automate") ? "/automate" : "/bulk";
  const isAutomate = basePath === "/automate";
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
    navigate(`${basePath}/${ws.id}`);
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
          <h1>{isAutomate ? "Automate" : "Bulk Adapt"}</h1>
          <p className="text-muted">
            {isAutomate
              ? "3-step pipeline: Adapt → Brand → Outro, with approval gates and save state"
              : "Bulk face-tracked crop + logos + outros → download all"}
          </p>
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
          <div key={ws.id} className="project-card" onClick={() => navigate(`${basePath}/${ws.id}`)}>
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
  const location = useLocation();
  const basePath = location.pathname.startsWith("/automate") ? "/automate" : "/bulk";
  const [ws, setWs] = useState<BulkWs | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadLabel, setUploadLabel] = useState("");
  const videoInputRef = useRef<HTMLInputElement>(null);
  const uploadXhrRef = useRef<XMLHttpRequest | null>(null);
  const assetInputRef = useRef<HTMLInputElement>(null);
  const pendingAssetRef = useRef<string | null>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const [showSettings, setShowSettings] = useState(false);

  const loadWs = useCallback(async () => {
    if (!wsId) return;
    try {
      const res = await fetch(`${API}/bulk/${wsId}`);
      if (!res.ok) {
        // 404 — workspace was deleted. Bounce back to list.
        setWs(null);
        setLoading(false);
        return;
      }
      const data = await res.json();
      // Defensive: ensure videos and outros always exist
      if (!data.videos) data.videos = {};
      if (!data.outros) data.outros = { vertical: null, square: null, portrait_alt: null, landscape: null };
      setWs(data);
    } catch (err) {
      console.error("Failed to load workspace", err);
    }
    setLoading(false);
  }, [wsId]);

  useEffect(() => { loadWs(); }, [loadWs]);

  useEffect(() => {
    if (!ws || !ws.videos) return;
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

  const handleCancelUpload = () => {
    if (uploadXhrRef.current) {
      uploadXhrRef.current.abort();
      uploadXhrRef.current = null;
    }
    setUploading(false);
    setUploadProgress(0);
  };

  const handleVideoUpload = (files: File[]) => {
    if (!wsId) {
      console.error("No workspace ID");
      return;
    }
    if (!files || files.length === 0) {
      console.error("No files selected");
      return;
    }
    console.log("Uploading", files.length, "files to", wsId);
    const formData = new FormData();
    for (const f of files) {
      console.log("File:", f.name, f.size, f.type);
      formData.append("files", f);
    }
    setUploading(true);
    setUploadProgress(0);
    setUploadLabel(files.length === 1 ? files[0].name : `${files.length} videos`);

    const xhr = new XMLHttpRequest();
    uploadXhrRef.current = xhr;
    xhr.open("POST", `${API}/bulk/${wsId}/upload-videos`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setUploadProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => {
      console.log("Upload response:", xhr.status, xhr.responseText);
      uploadXhrRef.current = null;
      setUploading(false);
      if (xhr.status >= 200 && xhr.status < 300) {
        loadWs();
      } else {
        alert(`Upload failed: ${xhr.status} ${xhr.responseText}`);
      }
    };
    xhr.onerror = (e) => {
      console.error("Upload error", e);
      uploadXhrRef.current = null;
      setUploading(false);
      alert("Upload failed (network error)");
    };
    xhr.onabort = () => {
      console.log("Upload cancelled");
      uploadXhrRef.current = null;
    };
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

  const handleRunStage = async (vid: string, stage: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/stage/${vid}/${stage}`, { method: "POST" });
    loadWs();
  };

  const handlePause = async (vid: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/cancel/${vid}`, { method: "POST" });
    loadWs();
  };

  const handleStop = async (vid: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/stop/${vid}`, { method: "POST" });
    loadWs();
  };

  const handleRestart = async (vid: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/restart/${vid}`, { method: "POST" });
    loadWs();
  };

  const handlePlayAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/play-all`, { method: "POST" });
    loadWs();
  };

  const handlePauseAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/pause-all`, { method: "POST" });
    loadWs();
  };

  const handleStopAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/stop-all`, { method: "POST" });
    loadWs();
  };

  const handleRestartAll = async () => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/restart-all`, { method: "POST" });
    loadWs();
  };

  const handleDeleteVideo = async (vid: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/video/${vid}`, { method: "DELETE" });
    loadWs();
  };

  const handleDeleteAll = async () => {
    if (!wsId) return;
    if (!confirm("Delete all videos from this workspace?")) return;
    await fetch(`${API}/bulk/${wsId}/videos/all`, { method: "DELETE" });
    loadWs();
  };

  const handleApprove = async (vid: string, stage: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/approve/${vid}/${stage}`, { method: "POST" });
    loadWs();
  };

  const handleSaveState = async (vid: string) => {
    if (!wsId) return;
    const res = await fetch(`${API}/bulk/${wsId}/save-state/${vid}`, { method: "POST" });
    const data = await res.json();
    alert(`Saved as ${data.saved_at}`);
    loadWs();
  };

  const handleRedoStage = async (vid: string, stage: string) => {
    if (!wsId) return;
    await fetch(`${API}/bulk/${wsId}/redo-stage/${vid}/${stage}`, { method: "POST" });
    loadWs();
  };

  const [previewSrc, setPreviewSrc] = useState<string | null>(null);
  const [previewTitle, setPreviewTitle] = useState("");
  const openPreview = (vid: string, stage: string, fmt: string, fname: string) => {
    setPreviewSrc(`${API}/bulk/${wsId}/stage-preview/${vid}/${stage}/${fmt}`);
    setPreviewTitle(`${fname} — ${STAGES.find(s => s.key === stage)?.label} (${FORMAT_LABELS[fmt]})`);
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
  if (!ws) return (
    <div className="srt-studio">
      <div className="empty-state">
        <p>Workspace not found (deleted?)</p>
        <button className="btn btn-secondary" onClick={() => navigate(basePath)}>Back to workspaces</button>
      </div>
    </div>
  );

  const videos = Object.values(ws.videos || {});
  const anyDone = videos.some((v) => v.stages?.outro?.approved || (v.stages?.outro?.outputs && Object.keys(v.stages.outro.outputs).length === 4));
  const outroCount = Object.values(ws.outros || {}).filter(Boolean).length;

  const fileName = (p: string | null) => p ? (p.split("/").pop() || p) : null;

  return (
    <div className="srt-studio">
      <input ref={videoInputRef} type="file" accept="video/*" multiple style={{ display: "none" }}
        onChange={(e) => { if (e.target.files) handleVideoUpload(Array.from(e.target.files)); e.target.value = ""; }} />
      <input ref={assetInputRef} type="file" style={{ display: "none" }}
        onChange={(e) => { if (e.target.files?.[0]) handleAssetUpload(e.target.files[0]); e.target.value = ""; }} />

      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate(basePath)}><ArrowLeft size={18} /> Workspaces</button>
        <div className="page-header-title">
          <h1>{ws.name}</h1>
          <p className="text-muted">{videos.length} video{videos.length !== 1 ? "s" : ""}  •  {outroCount}/4 outros  •  {[ws.bullet_logo, ws.show_logo].filter(Boolean).length}/2 logos</p>
        </div>
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <button className="btn btn-secondary btn-sm" onClick={() => setShowSettings(!showSettings)}>
            <Settings size={14} /> Assets
          </button>
          <button className="btn btn-primary btn-sm" onClick={handlePlayAll} title="Start all idle videos">
            <PlayCircle size={14} /> Play All
          </button>
          <button className="btn btn-secondary btn-sm" onClick={handlePauseAll} title="Pause all running">
            <Pause size={14} /> Pause All
          </button>
          <button className="btn btn-secondary btn-sm" onClick={handleRestartAll} title="Restart all from scratch">
            <RefreshCw size={14} /> Restart All
          </button>
          <button className="btn btn-ghost btn-sm" onClick={handleStopAll} title="Stop all and reset state">
            <Square size={14} /> Stop All
          </button>
          {videos.length > 0 && (
            <button className="btn btn-ghost btn-sm" onClick={handleDeleteAll} title="Delete all videos" style={{ color: "var(--color-error, #ef4444)" }}>
              <Trash2 size={14} /> Delete All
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
              <Loader2 size={20} className="spin" />
              <span>Uploading {uploadLabel}...</span>
              <strong>{uploadProgress}%</strong>
              <button
                className="btn btn-ghost btn-sm"
                onClick={(e) => { e.stopPropagation(); handleCancelUpload(); }}
                style={{ marginLeft: "auto" }}
              >
                <X size={14} /> Cancel
              </button>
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

      {/* Video list with 3-stage pipeline */}
      {videos.length > 0 && (
        <div className="bulk-video-list">
          {videos.map((vid) => {
            const isProc = vid.state === "processing" || vid.state === "queued";
            const isErr = vid.state === "error";
            const isCancelled = vid.state === "cancelled";
            const progress = vid.progress || 0;
            const currentStage = vid.stage;
            const stages = vid.stages || {
              adapt: { outputs: {}, approved: false },
              logos: { outputs: {}, approved: false },
              outro: { outputs: {}, approved: false },
            };

            const step = (vid as any).step as string | undefined;
            const stepLabel = step === "editing" ? "Editing…"
              : step === "face_scan" ? "Face scan…"
              : step ? `Rendering ${FORMAT_LABELS[step] || step}…`
              : vid.state === "queued" ? "Queued"
              : currentStage ? `${currentStage} ${Math.round(progress * 100)}%`
              : "";
            const adaptDone = Object.keys(stages.adapt.outputs).length > 0 || stages.adapt.approved;
            const isIdle = !isProc && !adaptDone;

            const outroApproved = stages.outro.approved;

            return (
              <div key={vid.id} className={`bulk-video-card${outroApproved ? " outro-approved" : ""}`}>
                <div className="bulk-video-card-header">
                  <div className="srt-video-info">
                    <Film size={16} />
                    <span className="video-name">{vid.filename}</span>
                  </div>
                  <div style={{ display: "flex", gap: 5, alignItems: "center", flexWrap: "wrap" }}>
                    {isProc && (
                      <span className="stage-running-badge">
                        <Loader2 size={13} className="spin" />
                        {stepLabel}
                      </span>
                    )}
                    {isErr && <span className="error-text text-sm">{vid.error?.slice(0, 40)}</span>}
                    {isCancelled && <span className="text-muted text-sm">Paused</span>}
                    {isIdle && !isErr && !isCancelled && (
                      <span className="text-muted text-sm">Waiting</span>
                    )}

                    {/* Play — idle only */}
                    {isIdle && (
                      <button className="btn btn-primary btn-sm" onClick={() => handleRunStage(vid.id, "adapt")} title="Start">
                        <Play size={13} /> Play
                      </button>
                    )}
                    {/* Resume — paused or error */}
                    {(isErr || isCancelled) && (
                      <button className="btn btn-secondary btn-sm" onClick={() => handleRunStage(vid.id, currentStage || "adapt")} title="Resume">
                        <Play size={13} /> Resume
                      </button>
                    )}
                    {/* Pause — running only */}
                    {isProc && (
                      <button className="btn btn-secondary btn-sm" onClick={() => handlePause(vid.id)} title="Pause">
                        <Pause size={13} /> Pause
                      </button>
                    )}
                    {/* Restart — always */}
                    <button className="btn btn-ghost btn-sm" onClick={() => handleRestart(vid.id)} title="Restart from scratch">
                      <RefreshCw size={13} />
                    </button>
                    {/* Stop — cancel + reset state */}
                    <button className="btn btn-ghost btn-sm" onClick={() => handleStop(vid.id)} title="Stop and reset">
                      <Square size={13} />
                    </button>
                    <button className="btn btn-ghost btn-sm" onClick={() => handleSaveState(vid.id)} title="Save state">
                      <Save size={13} />
                    </button>
                    <button className="btn btn-ghost btn-sm" onClick={() => handleDeleteVideo(vid.id)} title="Delete video" style={{ color: "var(--color-error, #ef4444)" }}>
                      <Trash2 size={13} />
                    </button>
                  </div>
                </div>

                {/* 3 Stage rows */}
                <div className="bulk-stages">
                  {STAGES.map((stage, si) => {
                    const sInfo = stages[stage.key as keyof typeof stages];
                    const outputs = sInfo.outputs;
                    const approved = sInfo.approved;
                    const hasOutputs = Object.keys(outputs).length > 0;
                    const isCurrent = currentStage === stage.key && isProc;

                    // Can run only if previous stage approved (stage 0 always runnable)
                    const prevApproved = si === 0 || (stages as any)[STAGES[si - 1].key].approved;
                    const canRun = prevApproved && !isProc;

                    const Icon = stage.icon;

                    return (
                      <div key={stage.key} className={`bulk-stage-row ${approved ? "approved" : ""}`}>
                        <div className="bulk-stage-icon">
                          {approved ? <CheckCircle2 size={16} className="text-green" />
                            : isCurrent ? <Loader2 size={16} className="spin" style={{ color: "#f59e0b" }} />
                            : <Icon size={16} />}
                          <span className="bulk-stage-num">Step {si + 1}</span>
                        </div>
                        <div className="bulk-stage-body">
                          <div className="bulk-stage-title">
                            <strong>{stage.label}</strong>
                            <span className="text-muted text-sm">{stage.desc}</span>
                          </div>

                          {isCurrent && (
                            <div className="stage-progress-track" style={{ marginTop: 8 }}>
                              <div className="stage-progress-fill" style={{ width: `${progress * 100}%` }} />
                            </div>
                          )}

                          {hasOutputs && (
                            <div className="stage-formats" style={{ marginTop: 8 }}>
                              {Object.entries(outputs).map(([fmt, info]) => (
                                <button key={fmt} className="format-preview-card"
                                        onClick={() => openPreview(vid.id, stage.key, fmt, vid.filename)}>
                                  <Eye size={13} />
                                  <span className="format-preview-label">{FORMAT_LABELS[fmt] || fmt}</span>
                                  <span className="format-preview-size">{info.size_mb} MB</span>
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                        <div className="bulk-stage-actions">
                          {isCurrent && (
                            <button className="btn btn-ghost btn-sm" onClick={() => handlePause(vid.id)}>
                              <Pause size={13} /> Pause
                            </button>
                          )}
                          {(isErr || isCancelled) && currentStage === stage.key && !isProc && prevApproved && (
                            <button className="btn btn-secondary btn-sm" onClick={() => handleRunStage(vid.id, stage.key)}>
                              <Play size={13} /> Retry
                            </button>
                          )}
                          {hasOutputs && !approved && !isCurrent && (
                            <>
                              <button className="btn btn-secondary btn-sm" onClick={() => handleRunStage(vid.id, stage.key)}>
                                <Play size={13} /> Re-run
                              </button>
                              <button className="btn btn-primary btn-sm" onClick={() => handleApprove(vid.id, stage.key)}>
                                <ThumbsUp size={13} /> Approve
                              </button>
                            </>
                          )}
                          {!isCurrent && (
                            <button className="btn btn-secondary btn-sm" onClick={() => handleRedoStage(vid.id, stage.key)} title={`Redo ${stage.label}`}>
                              <RefreshCw size={13} /> Redo
                            </button>
                          )}
                          {approved && stage.key === "outro" && (
                            <>
                              {Object.keys(FORMAT_LABELS).map((fmt) => (
                                <a key={fmt} className="btn btn-ghost btn-sm"
                                   href={`${API}/bulk/${wsId}/download/${vid.id}/${fmt}`} download
                                   title={`Download ${FORMAT_LABELS[fmt]}`}>
                                  <Download size={12} /> {FORMAT_LABELS[fmt]}
                                </a>
                              ))}
                            </>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Preview Modal */}
      {previewSrc && (
        <div className="preview-modal-overlay" onClick={() => setPreviewSrc(null)}>
          <div className="preview-modal" onClick={(e) => e.stopPropagation()}>
            <div className="preview-modal-header">
              <h2>{previewTitle}</h2>
              <button className="btn btn-ghost" onClick={() => setPreviewSrc(null)}><X size={20} /></button>
            </div>
            <div className="preview-player-container">
              <video key={previewSrc} controls autoPlay className="preview-player">
                <source src={previewSrc} type="video/mp4" />
              </video>
              <div className="preview-actions">
                <a className="btn btn-primary" href={previewSrc} download><Download size={16} /> Download</a>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default function BulkAdapt() {
  const { wsId } = useParams<{ wsId: string }>();
  return wsId ? <WorkspaceDetail /> : <WorkspaceList />;
}
