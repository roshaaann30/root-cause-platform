import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import "@xyflow/react/dist/style.css";
import "./index.css";
import { Layout } from "./components/Layout";
import { OverviewPage } from "./pages/Overview";
import { IncidentsPage } from "./pages/Incidents";
import { GraphPage } from "./pages/Graph";
import { InvestigationsPage } from "./pages/Investigations";
import { FixesPage } from "./pages/Fixes";
import { EvaluationPage } from "./pages/Evaluation";
import { LoginPage } from "./pages/Login";
import { AuthProvider, useAuth } from "./lib/auth";

function Gate() {
  const { user, checking } = useAuth();
  if (checking) return <p className="p-8 text-ink-2">Checking session…</p>;
  if (!user) return <LoginPage />;
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<OverviewPage />} />
        <Route path="incidents" element={<IncidentsPage />} />
        <Route path="incidents/:id" element={<IncidentsPage />} />
        <Route path="graph" element={<GraphPage />} />
        <Route path="investigations" element={<InvestigationsPage />} />
        <Route path="investigations/:id" element={<InvestigationsPage />} />
        <Route path="fixes" element={<FixesPage />} />
        <Route path="fixes/:id" element={<FixesPage />} />
        <Route path="evaluation" element={<EvaluationPage />} />
      </Route>
    </Routes>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <AuthProvider>
        <Gate />
      </AuthProvider>
    </BrowserRouter>
  </StrictMode>,
);
