import { Routes, Route } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import QuickSubs from "./pages/QuickSubs";
import BulkAdapt from "./pages/BulkAdapt";
import "./App.css";

export default function App() {
  return (
    <div className="app-shell">
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/quick-subs" element={<QuickSubs />} />
        <Route path="/automate" element={<BulkAdapt />} />
        <Route path="/automate/:wsId" element={<BulkAdapt />} />
      </Routes>
    </div>
  );
}
