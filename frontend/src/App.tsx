import { Routes, Route } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import NewProject from "./pages/NewProject";
import ProjectView from "./pages/ProjectView";
import SubtitleEditor from "./pages/SubtitleEditor";
import QuickSubs from "./pages/QuickSubs";
import "./App.css";

export default function App() {
  return (
    <div className="app-shell">
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/project/new" element={<NewProject />} />
        <Route path="/project/:id" element={<ProjectView />} />
        <Route path="/project/:projectId/subtitles/:videoStem" element={<SubtitleEditor />} />
        <Route path="/quick-subs" element={<QuickSubs />} />
      </Routes>
    </div>
  );
}
