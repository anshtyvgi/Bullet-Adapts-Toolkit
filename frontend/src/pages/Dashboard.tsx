import { useNavigate } from "react-router-dom";
import { Wand2, Type } from "lucide-react";

export default function Dashboard() {
  const navigate = useNavigate();

  return (
    <div className="dashboard">
      <header className="dashboard-header">
        <div>
          <h1 className="app-title">Bullet Adapt</h1>
          <p className="app-subtitle">Content Repurposing Engine</p>
        </div>
      </header>

      <div className="dashboard-actions">
        <button
          className="dashboard-action-card"
          onClick={() => navigate("/automate")}
        >
          <Wand2 size={32} strokeWidth={1.4} />
          <h2>Automate</h2>
          <p className="text-muted">Batch process videos into all formats automatically</p>
        </button>
        <button
          className="dashboard-action-card"
          onClick={() => navigate("/quick-subs")}
        >
          <Type size={32} strokeWidth={1.4} />
          <h2>Quick Subtitles</h2>
          <p className="text-muted">Upload → Edit Subtitles → Download 4 Formats</p>
        </button>
      </div>
    </div>
  );
}
