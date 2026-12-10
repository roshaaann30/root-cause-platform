import { Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { AuthProvider, useAuth } from "./lib/auth";
import { EvaluationPage } from "./pages/Evaluation";
import { FixesPage } from "./pages/Fixes";
import { GraphPage } from "./pages/Graph";
import { IncidentsPage } from "./pages/Incidents";
import { InvestigationsPage } from "./pages/Investigations";
import { LoginPage } from "./pages/Login";
import { OverviewPage } from "./pages/Overview";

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

/** The application inside a router (BrowserRouter in main.tsx, MemoryRouter in tests). */
export function App() {
  return (
    <AuthProvider>
      <Gate />
    </AuthProvider>
  );
}
