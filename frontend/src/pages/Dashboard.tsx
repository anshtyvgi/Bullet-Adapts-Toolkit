import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Plus, FolderOpen, Film, Clock, Loader2, Type, Captions, Package } from "lucide-react";
import { fetchProjects } from "../api";
import type { Project } from "../types";

export default function Dashboard() {
  const navigate = useNavigate();
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchProjects()
      .then(setProjects)
      .catch((err) => setError(err.message))
      .finally(() => setLoading(false));
  }, []);

  return (
    <div className="dashboard">
      <header className="dashboard-header">
        <div>
          <h1 className="app-title">Bullet Adapt</h1>
          <p className="app-subtitle">Content Repurposing Engine</p>
        </div>
        <div style={{ display: "flex", gap: 8 }}>
          <button
            className="btn btn-secondary"
            onClick={() => navigate("/bulk")}
          >
            <Package size={18} />
            Bulk Adapt
          </button>
          <button
            className="btn btn-secondary"
            onClick={() => navigate("/srt-studio")}
          >
            <Captions size={18} />
            SRT Studio
          </button>
          <button
            className="btn btn-secondary"
            onClick={() => navigate("/quick-subs")}
          >
            <Type size={18} />
            Quick Subtitles
          </button>
          <button
            className="btn btn-primary"
            onClick={() => navigate("/project/new")}
          >
            <Plus size={18} />
            New Project
          </button>
        </div>
      </header>

      {loading && (
        <div className="empty-state">
          <Loader2 size={32} className="spin" />
          <p>Loading projects...</p>
        </div>
      )}

      {error && (
        <div className="empty-state">
          <p className="error-text">Failed to load projects: {error}</p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>
            Retry
          </button>
        </div>
      )}

      {!loading && !error && projects.length === 0 && (
        <div className="empty-state">
          <div className="empty-icon">
            <FolderOpen size={48} strokeWidth={1.2} />
          </div>
          <h2>No projects yet</h2>
          <p>Create your first project to start repurposing content into multiple formats.</p>
          <button
            className="btn btn-primary"
            onClick={() => navigate("/project/new")}
          >
            <Plus size={18} />
            Create Project
          </button>
        </div>
      )}

      {!loading && !error && projects.length > 0 && (
        <div className="project-grid">
          {projects.map((project) => (
            <div
              key={project.id}
              className="project-card"
              onClick={() => navigate(`/project/${project.id}`)}
            >
              <div className="project-card-header">
                <h3>{project.project_name}</h3>
              </div>
              {project.description && (
                <p className="project-desc">{project.description}</p>
              )}
              <div className="project-card-footer">
                <span className="meta">
                  <Film size={14} />
                  {project.input_videos.length} video
                  {project.input_videos.length !== 1 ? "s" : ""}
                </span>
                <span className="meta">
                  <Clock size={14} />
                  {new Date(project.created_at).toLocaleDateString()}
                </span>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
