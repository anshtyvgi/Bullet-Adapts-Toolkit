import { Routes, Route } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import NewProject from "./pages/NewProject";
import ProjectView from "./pages/ProjectView";
import SubtitleEditor from "./pages/SubtitleEditor";
import QuickSubs from "./pages/QuickSubs";
import SrtStudio from "./pages/SrtStudio";
import BulkAdapt from "./pages/BulkAdapt";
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
        <Route path="/srt-studio" element={<SrtStudio />} />
        <Route path="/srt-studio/:wsId" element={<SrtStudio />} />
        <Route path="/bulk" element={<BulkAdapt />} />
        <Route path="/bulk/:wsId" element={<BulkAdapt />} />
      </Routes>
    </div>
  );
}
