import { useState, useRef } from "react";
import { useNavigate } from "react-router-dom";
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Image,
  Film,
  Upload,
  X,
} from "lucide-react";
import { createProject, uploadAsset } from "../api";

type AssetType = "bullet_logo" | "show_logo" | "outro";

interface AssetFiles {
  bullet_logo: File | null;
  show_logo: File | null;
  outros: (File | null)[];
}

export default function NewProject() {
  const navigate = useNavigate();
  const [step, setStep] = useState(1);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [assets, setAssets] = useState<AssetFiles>({
    bullet_logo: null,
    show_logo: null,
    outros: [null, null, null, null],
  });
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [pendingAsset, setPendingAsset] = useState<{
    type: AssetType;
    index?: number;
  } | null>(null);

  const selectFile = (type: AssetType, index?: number) => {
    setPendingAsset({ type, index });
    if (fileInputRef.current) {
      fileInputRef.current.accept = type === "outro" ? "video/*" : "image/*";
      fileInputRef.current.click();
    }
  };

  const handleFileInput = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file && pendingAsset) {
      if (pendingAsset.type === "outro" && pendingAsset.index !== undefined) {
        setAssets((prev) => {
          const outros = [...prev.outros];
          outros[pendingAsset.index!] = file;
          return { ...prev, outros };
        });
      } else if (pendingAsset.type === "bullet_logo") {
        setAssets((prev) => ({ ...prev, bullet_logo: file }));
      } else if (pendingAsset.type === "show_logo") {
        setAssets((prev) => ({ ...prev, show_logo: file }));
      }
    }
    setPendingAsset(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const removeFile = (type: AssetType, index?: number) => {
    if (type === "outro" && index !== undefined) {
      setAssets((prev) => {
        const outros = [...prev.outros];
        outros[index] = null;
        return { ...prev, outros };
      });
    } else if (type === "bullet_logo") {
      setAssets((prev) => ({ ...prev, bullet_logo: null }));
    } else if (type === "show_logo") {
      setAssets((prev) => ({ ...prev, show_logo: null }));
    }
  };

  const canProceed = () => {
    if (step === 1) return name.trim().length > 0;
    return true;
  };

  const handleCreate = async () => {
    setCreating(true);
    setError(null);
    try {
      const outroTypes = [
        "outro_vertical",
        "outro_square",
        "outro_portrait_alt",
        "outro_landscape",
      ];

      const project = await createProject({
        name: name.trim(),
        description: description.trim() || undefined,
      });

      if (assets.bullet_logo) {
        await uploadAsset(project.id, "bullet_logo", assets.bullet_logo);
      }
      if (assets.show_logo) {
        await uploadAsset(project.id, "show_logo", assets.show_logo);
      }
      for (let i = 0; i < assets.outros.length; i++) {
        if (assets.outros[i]) {
          await uploadAsset(project.id, outroTypes[i], assets.outros[i]!);
        }
      }

      navigate(`/project/${project.id}`);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to create project");
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="new-project">
      <input
        ref={fileInputRef}
        type="file"
        style={{ display: "none" }}
        onChange={handleFileInput}
      />

      <header className="page-header">
        <button className="btn btn-ghost" onClick={() => navigate("/")}>
          <ArrowLeft size={18} /> Back
        </button>
        <h1>New Project</h1>
      </header>

      {/* Step indicator */}
      <div className="step-indicator">
        {[1, 2, 3].map((s) => (
          <div key={s} className="step-item">
            <div className={`step-circle ${s === step ? "active" : ""} ${s < step ? "done" : ""}`}>
              {s < step ? <Check size={14} /> : s}
            </div>
            <span className={`step-label ${s === step ? "active" : ""}`}>
              {s === 1 ? "Details" : s === 2 ? "Assets" : "Review"}
            </span>
            {s < 3 && <div className={`step-line ${s < step ? "done" : ""}`} />}
          </div>
        ))}
      </div>

      <div className="wizard-content">
        {step === 1 && (
          <div className="wizard-step">
            <h2>Project Details</h2>
            <p className="step-description">Give your project a name and optional description.</p>
            <div className="form-group">
              <label htmlFor="project-name">Project Name</label>
              <input
                id="project-name" type="text" className="input"
                placeholder="e.g. Q1 Social Campaign"
                value={name} onChange={(e) => setName(e.target.value)} autoFocus
              />
            </div>
            <div className="form-group">
              <label htmlFor="project-desc">Description (optional)</label>
              <textarea
                id="project-desc" className="input textarea"
                placeholder="Brief description of the project..."
                value={description} onChange={(e) => setDescription(e.target.value)} rows={3}
              />
            </div>
          </div>
        )}

        {step === 2 && (
          <div className="wizard-step">
            <h2>Upload Assets</h2>
            <p className="step-description">Add your branding assets. All optional, can be changed later.</p>

            {/* Bullet Logo (app logo) — goes TOP LEFT */}
            <div className="asset-section">
              <h3><Image size={16} /> Bullet Logo (top-left)</h3>
              <div className="asset-picker">
                {assets.bullet_logo ? (
                  <div className="asset-file">
                    <span>{assets.bullet_logo.name}</span>
                    <button className="btn-icon" onClick={() => removeFile("bullet_logo")}>
                      <X size={14} />
                    </button>
                  </div>
                ) : (
                  <button className="btn btn-secondary" onClick={() => selectFile("bullet_logo")}>
                    <Upload size={16} /> Select Logo
                  </button>
                )}
              </div>
            </div>

            {/* Show/Title Logo — goes TOP RIGHT */}
            <div className="asset-section">
              <h3><Image size={16} /> Title Logo (top-right)</h3>
              <div className="asset-picker">
                {assets.show_logo ? (
                  <div className="asset-file">
                    <span>{assets.show_logo.name}</span>
                    <button className="btn-icon" onClick={() => removeFile("show_logo")}>
                      <X size={14} />
                    </button>
                  </div>
                ) : (
                  <button className="btn btn-secondary" onClick={() => selectFile("show_logo")}>
                    <Upload size={16} /> Select Logo
                  </button>
                )}
              </div>
            </div>

            <div className="asset-section">
              <h3><Film size={16} /> Outro Videos (4 formats)</h3>
              <div className="outro-grid">
                {["9:16", "1:1", "4:5", "16:9"].map((format, i) => (
                  <div key={format} className="asset-picker">
                    <span className="asset-label">{format}</span>
                    {assets.outros[i] ? (
                      <div className="asset-file">
                        <span>{assets.outros[i]!.name}</span>
                        <button className="btn-icon" onClick={() => removeFile("outro", i)}>
                          <X size={14} />
                        </button>
                      </div>
                    ) : (
                      <button className="btn btn-secondary btn-sm" onClick={() => selectFile("outro", i)}>
                        <Upload size={14} /> Select
                      </button>
                    )}
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}

        {step === 3 && (
          <div className="wizard-step">
            <h2>Review & Create</h2>
            <p className="step-description">Review your project details before creating.</p>
            <div className="review-card">
              <div className="review-row">
                <span className="review-label">Name</span>
                <span className="review-value">{name}</span>
              </div>
              {description && (
                <div className="review-row">
                  <span className="review-label">Description</span>
                  <span className="review-value">{description}</span>
                </div>
              )}
              <div className="review-row">
                <span className="review-label">Bullet Logo (left)</span>
                <span className="review-value">{assets.bullet_logo?.name || "None"}</span>
              </div>
              <div className="review-row">
                <span className="review-label">Title Logo (right)</span>
                <span className="review-value">{assets.show_logo?.name || "None"}</span>
              </div>
              <div className="review-row">
                <span className="review-label">Outros</span>
                <span className="review-value">{assets.outros.filter(Boolean).length} of 4</span>
              </div>
              <div className="review-row">
                <span className="review-label">Transition</span>
                <span className="review-value">Built-in chime</span>
              </div>
            </div>
            {error && <p className="error-text">{error}</p>}
          </div>
        )}
      </div>

      {/* Navigation */}
      <div className="wizard-nav">
        {step > 1 && (
          <button className="btn btn-secondary" onClick={() => setStep(step - 1)}>
            <ArrowLeft size={16} /> Back
          </button>
        )}
        <div className="spacer" />
        {step < 3 ? (
          <button className="btn btn-primary" disabled={!canProceed()} onClick={() => setStep(step + 1)}>
            Continue <ArrowRight size={16} />
          </button>
        ) : (
          <button className="btn btn-primary" disabled={creating} onClick={handleCreate}>
            {creating ? "Creating..." : "Create Project"} {!creating && <Check size={16} />}
          </button>
        )}
      </div>
    </div>
  );
}
