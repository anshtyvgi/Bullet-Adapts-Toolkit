import { useEffect, useState, useRef, useCallback } from "react";
import { useParams, useNavigate } from "react-router-dom";
import {
  ArrowLeft, Film, Upload, Play, Loader2, CheckCircle2, XCircle,
  Trash2, Eye, X, Download, Crop, Type, Image, Flame,
  ChevronDown, ChevronUp, Zap, Pen, Sparkles, ThumbsUp, FastForward,
} from "lucide-react";
import {
  getProject, uploadVideos, runStage, runAllStages,
  getPreviewUrl, approveSubtitles, continuePipeline, deleteProject,
} from "../api";
import type { Project, PipelineMap } from "../types";

const API_BASE = "http://localhost:8420";

const FORMAT_LABELS: Record<string, string> = {
  vertical: "9:16", square: "1:1", portrait_alt: "4:5", landscape: "16:9",
};

const STAGES = [
  { key: "adapt", label: "Adapt", desc: "Face-track crop to all formats", icon: Crop },
  { key: "subtitle", label: "Subtitle", desc: "Transcribe → edit → approve", icon: Sparkles },
  { key: "subtitle_burn", label: "Burn Subs", desc: "Burn approved subtitles", icon: Type },
  { key: "logo", label: "Logo", desc: "Overlay brand logos", icon: Image },
  { key: "burn", label: "Finalize", desc: "Chime + outro → final", icon: Flame },
];

export default function ProjectView() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [project, setProject] = useState<Project | null>(null);
  const [pipeline, setPipeline] = useState<PipelineMap>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [expandedVideo, setExpandedVideo] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [previewSrc, setPreviewSrc] = useState<string | null>(null);
  const [previewTitle, setPreviewTitle] = useState("");
  const pollingRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const [anyRunning, setAnyRunning] = useState(false);

  // Upload state
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadFileName, setUploadFileName] = useState("");

  const loadProject = useCallback(async () => {
    if (!id) return;
    try {
      const resp = await getProject(id);
      setProject(resp.project);
      setPipeline(resp.pipeline);
      const running = Object.values(resp.pipeline).some((vp) =>
        STAGES.some((s) => (vp as any)[s.key]?.state === "running")
      );
      setAnyRunning(running);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to load");
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => { loadProject(); }, [loadProject]);

  useEffect(() => {
    if (!anyRunning) { if (pollingRef.current) clearInterval(pollingRef.current); return; }
    pollingRef.current = setInterval(loadProject, 1500);
    return () => { if (pollingRef.current) clearInterval(pollingRef.current); };
  }, [anyRunning, loadProject]);

  // Upload with XHR for progress
  const uploadFilesWithProgress = (projectId: string, files: File[]) => {
    return new Promise<void>((resolve, reject) => {
      const formData = new FormData();
      for (const file of files) formData.append("files", file);

      const totalSize = files.reduce((sum, f) => sum + f.size, 0);
      setUploadFileName(files.length === 1 ? files[0].name : `${files.length} files`);
      setUploadProgress(0);
      setUploading(true);

      const xhr = new XMLHttpRequest();
      xhr.open("POST", `${API_BASE}/projects/${projectId}/upload-video-files`);

      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) setUploadProgress(Math.round((e.loaded / e.total) * 100));
      };

      xhr.onload = () => {
        setUploading(false);
        if (xhr.status >= 200 && xhr.status < 300) {
          loadProject();
          resolve();
        } else {
          reject(new Error(`Upload failed: ${xhr.status}`));
        }
      };

      xhr.onerror = () => { setUploading(false); reject(new Error("Upload failed")); };
      xhr.send(formData);
    });
  };

  const handleAddVideos = async () => {
    if (!id) return;
    if (window.electronAPI?.selectFiles) {
      const paths = await window.electronAPI.selectFiles({ filters: [{ name: "Videos", extensions: ["mp4", "mov", "avi", "mkv"] }] });
      if (paths?.length) { await uploadVideos(id, paths); loadProject(); }
    } else {
      fileInputRef.current?.click();
    }
  };

  const handleFileInput = async (e: React.ChangeEvent<HTMLInputElement>) => {
    if (!id || !e.target.files) return;
    try { await uploadFilesWithProgress(id, Array.from(e.target.files)); } catch {}
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const handleDrop = async (e: React.DragEvent) => {
    e.preventDefault(); setDragOver(false);
    if (!id) return;
    const files = Array.from(e.dataTransfer.files).filter((f) => f.type.startsWith("video/"));
    if (files.length) {
      try {
        if (window.electronAPI) { await uploadVideos(id, files.map((f) => (f as any).path || f.name)); loadProject(); }
        else await uploadFilesWithProgress(id, files);
      } catch {}
    }
  };

  const handleRunStage = async (idx: number, stage: string) => {
    if (!id) return;
    try { await runStage(id, idx, stage); setAnyRunning(true); loadProject(); }
    catch (err: unknown) { setError(err instanceof Error ? err.message : "Stage failed"); }
  };

  const handleRunAll = async (idx: number) => {
    if (!id) return;
    try { await runAllStages(id, idx); setAnyRunning(true); loadProject(); }
    catch (err: unknown) { setError(err instanceof Error ? err.message : "Failed"); }
  };

  const handleApprove = async (idx: number, stem: string) => {
    if (!id) return;
    try { await approveSubtitles(id, stem); loadProject(); }
    catch (err: unknown) { setError(err instanceof Error ? err.message : "Approve failed"); }
  };

  const handleContinue = async (idx: number) => {
    if (!id) return;
    try { await continuePipeline(id, idx); setAnyRunning(true); loadProject(); }
    catch (err: unknown) { setError(err instanceof Error ? err.message : "Continue failed"); }
  };

  const openPreview = (stem: string, stage: string, format: string, label: string) => {
    if (!id) return;
    setPreviewSrc(getPreviewUrl(id, stem, stage, format));
    setPreviewTitle(`${stem} — ${label} (${FORMAT_LABELS[format] || format})`);
  };

  const handleDelete = async () => {
    if (!id || !confirm("Delete this project?")) return;
    await deleteProject(id); navigate("/");
  };

  if (loading) return <div className="project-view"><div className="empty-state"><Loader2 size={32} className="spin" /></div></div>;
  if (!project) return (
    <div className="project-view"><div className="empty-state">
      <p className="error-text">{error || "Project not found"}</p>
      <button className="btn btn-secondary" onClick={() => navigate("/")}>Back</button>
    </div></div>
  );

  return (
    <div className="project-view">
      <input ref={fileInputRef} type="file" accept="video/*" multiple style={{ display: "none" }} onChange={handleFileInput} />

      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/")}><ArrowLeft size={18} /> Back</button>
        <div className="page-header-title">
          <h1>{project.project_name}</h1>
          {project.description && <p className="text-muted">{project.description}</p>}
        </div>
        <button className="btn btn-ghost btn-danger" onClick={handleDelete}><Trash2 size={16} /></button>
      </header>

      {error && (
        <div className="quick-error" style={{ marginBottom: 16 }}>
          <p className="error-text">{error}</p>
          <button className="btn btn-sm btn-secondary" onClick={() => setError(null)}>Dismiss</button>
        </div>
      )}

      {/* Upload zone */}
      <div className={`drop-zone ${dragOver ? "drag-over" : ""} ${uploading ? "uploading" : ""}`}
        onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
        onDragLeave={() => setDragOver(false)}
        onDrop={handleDrop} onClick={!uploading ? handleAddVideos : undefined}
      >
        {uploading ? (
          <>
            <div className="upload-progress-info">
              <Loader2 size={20} className="spin" />
              <span>Uploading {uploadFileName}...</span>
              <strong>{uploadProgress}%</strong>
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

      {/* Video pipeline list */}
      {project.input_videos.length > 0 && (
        <div className="pipeline-list">
          {project.input_videos.map((videoPath, idx) => {
            const filename = videoPath.split("/").pop() || videoPath;
            const stem = filename.replace(/\.[^.]+$/, "");
            const vp = pipeline[stem];
            const isExpanded = expandedVideo === stem;
            const subState = (vp as any)?.subtitle?.state || "idle";
            const isAwaitingApproval = subState === "awaiting_approval";
            const isApproved = subState === "approved";

            return (
              <div key={idx} className={`pipeline-card ${isExpanded ? "expanded" : ""}`}>
                <div className="pipeline-card-header" onClick={() => setExpandedVideo(isExpanded ? null : stem)}>
                  <div className="pipeline-card-title">
                    <Film size={18} /><span className="video-name">{filename}</span>
                    {isAwaitingApproval && <span className="approval-badge">Needs approval</span>}
                  </div>
                  <div className="pipeline-card-status">
                    {STAGES.map((s) => {
                      const st = (vp as any)?.[s.key]?.state || "idle";
                      return <div key={s.key} className={`stage-dot ${st}`} title={`${s.label}: ${st}`} />;
                    })}
                    {isExpanded ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                  </div>
                </div>

                {isExpanded && (
                  <div className="pipeline-timeline">
                    <div className="pipeline-run-all">
                      {isApproved && (
                        <button className="btn btn-primary btn-sm" onClick={() => handleContinue(idx)} disabled={anyRunning}>
                          <FastForward size={14} /> Continue Pipeline
                        </button>
                      )}
                      {!isAwaitingApproval && !isApproved && (
                        <button className="btn btn-primary btn-sm" onClick={() => handleRunAll(idx)} disabled={anyRunning}>
                          <Zap size={14} /> Run Pipeline
                        </button>
                      )}
                    </div>

                    {STAGES.map((stage, si) => {
                      const stageData = (vp as any)?.[stage.key];
                      const state = stageData?.state || "idle";
                      const formats = stageData?.formats || {};
                      const hasFormats = Object.keys(formats).length > 0;
                      const progress: number = stageData?.progress ?? (state === "done" || state === "approved" ? 1 : 0);
                      const doneFmts: string[] = stageData?.done_formats || [];
                      const Icon = stage.icon;
                      const isSubStage = stage.key === "subtitle";
                      const isAwait = state === "awaiting_approval";
                      const isSubApproved = state === "approved";

                      let prevDone = si === 0;
                      if (si > 0) {
                        const ps = (vp as any)?.[STAGES[si - 1].key]?.state || "idle";
                        prevDone = STAGES[si - 1].key === "subtitle" ? ps === "approved" : ps === "done";
                      }
                      const canRun = prevDone && state !== "running" && !isAwait && !isSubApproved;

                      let circleState = state;
                      if (isAwait) circleState = "awaiting";
                      if (isSubApproved) circleState = "done";

                      return (
                        <div key={stage.key} className="stage-row">
                          <div className="stage-timeline-col">
                            <div className={`stage-circle ${circleState}`}>
                              {state === "running" ? <Loader2 size={14} className="spin" />
                                : (state === "done" || isSubApproved) ? <CheckCircle2 size={14} />
                                : state === "error" ? <XCircle size={14} />
                                : isAwait ? <ThumbsUp size={14} />
                                : <span className="stage-num">{si + 1}</span>}
                            </div>
                            {si < STAGES.length - 1 && (
                              <div className={`stage-line ${(state === "done" || isSubApproved) ? "done" : ""}`} />
                            )}
                          </div>

                          <div className="stage-content">
                            <div className="stage-header">
                              <div className="stage-label">
                                <Icon size={16} /><strong>{stage.label}</strong>
                                <span className="text-muted text-sm">{stage.desc}</span>
                              </div>
                              <div className="stage-actions">
                                {state === "error" && <span className="error-text text-sm">{stageData?.error?.slice(0, 50)}</span>}
                                {isSubStage && isAwait && (
                                  <>
                                    <button className="btn btn-secondary btn-sm"
                                      onClick={() => navigate(`/project/${id}/subtitles/${encodeURIComponent(stem)}`)}>
                                      <Pen size={13} /> Edit
                                    </button>
                                    <button className="btn btn-primary btn-sm" onClick={() => handleApprove(idx, stem)}>
                                      <ThumbsUp size={13} /> Approve
                                    </button>
                                  </>
                                )}
                                {isSubStage && isSubApproved && (
                                  <span className="approved-badge"><CheckCircle2 size={13} /> Approved</span>
                                )}
                                {!isSubStage && canRun && state !== "done" && (
                                  <button className="btn btn-primary btn-sm" onClick={() => handleRunStage(idx, stage.key)} disabled={anyRunning}>
                                    <Play size={13} /> {state === "error" ? "Retry" : "Run"}
                                  </button>
                                )}
                                {isSubStage && !isAwait && !isSubApproved && state !== "running" && (
                                  (() => {
                                    const adaptDone = (vp as any)?.adapt?.state === "done";
                                    return adaptDone ? (
                                      <button className="btn btn-primary btn-sm" onClick={() => handleRunStage(idx, "subtitle")} disabled={anyRunning}>
                                        <Play size={13} /> {state === "error" ? "Retry" : "Generate"}
                                      </button>
                                    ) : null;
                                  })()
                                )}
                                {state === "running" && <span className="stage-running-badge"><Loader2 size={13} className="spin" /> Processing...</span>}
                              </div>
                            </div>

                            {/* Progress bar for running stages */}
                            {state === "running" && (
                              <div className="stage-progress-container">
                                <div className="stage-progress-track">
                                  <div className="stage-progress-fill" style={{ width: `${Math.round(progress * 100)}%` }} />
                                </div>
                                <div className="stage-progress-formats">
                                  {Object.keys(FORMAT_LABELS).map((fmt) => (
                                    <span key={fmt} className={`stage-fmt-chip ${doneFmts.includes(fmt) ? "done" : ""}`}>
                                      {doneFmts.includes(fmt) ? <CheckCircle2 size={10} /> : <Loader2 size={10} className="spin" />}
                                      {FORMAT_LABELS[fmt]}
                                    </span>
                                  ))}
                                </div>
                              </div>
                            )}

                            {isSubStage && isAwait && (
                              <div className="approval-callout">
                                Review and edit the subtitles, then approve to continue the pipeline.
                              </div>
                            )}

                            {hasFormats && (state === "done" || isSubApproved) && (
                              <div className="stage-formats">
                                {Object.entries(formats).map(([fmt, info]: [string, any]) => (
                                  <button key={fmt} className="format-preview-card" onClick={() => openPreview(stem, stage.key, fmt, stage.label)}>
                                    <Eye size={14} />
                                    <span className="format-preview-label">{FORMAT_LABELS[fmt] || fmt}</span>
                                    <span className="format-preview-size">{info.size_mb} MB</span>
                                  </button>
                                ))}
                              </div>
                            )}
                          </div>
                        </div>
                      );
                    })}

                    {vp?.final && Object.keys(vp.final.formats).length > 0 && (
                      <div className="final-output">
                        <h4>Final Outputs</h4>
                        <div className="stage-formats">
                          {Object.entries(vp.final.formats).map(([fmt, info]: [string, any]) => (
                            <div key={fmt} className="format-preview-card final">
                              <button className="format-preview-play" onClick={() => openPreview(stem, "final", fmt, "Final")}>
                                <Eye size={14} />
                                <span className="format-preview-label">{FORMAT_LABELS[fmt] || fmt}</span>
                                <span className="format-preview-size">{info.size_mb} MB</span>
                              </button>
                              {id && <a className="btn btn-sm btn-secondary" href={getPreviewUrl(id, stem, "final", fmt)} download><Download size={13} /></a>}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {project.input_videos.length === 0 && !uploading && <p className="text-muted text-center" style={{ marginTop: 24 }}>No videos yet.</p>}

      {/* Preview Modal */}
      {previewSrc && (
        <div className="preview-modal-overlay" onClick={() => setPreviewSrc(null)}>
          <div className="preview-modal" onClick={(e) => e.stopPropagation()}>
            <div className="preview-modal-header">
              <h2>{previewTitle}</h2>
              <button className="btn btn-ghost" onClick={() => setPreviewSrc(null)}><X size={20} /></button>
            </div>
            <div className="preview-player-container">
              <video key={previewSrc} controls autoPlay className="preview-player"><source src={previewSrc} type="video/mp4" /></video>
              <div className="preview-actions"><a className="btn btn-primary" href={previewSrc} download><Download size={16} /> Download</a></div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
