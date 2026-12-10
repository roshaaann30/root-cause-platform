import { NavLink, Outlet } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth } from "../lib/auth";
import { useAsync } from "../lib/hooks";

const NAV = [
  { to: "/", label: "Overview", end: true },
  { to: "/incidents", label: "Incidents" },
  { to: "/graph", label: "Service graph" },
  { to: "/investigations", label: "Investigations" },
  { to: "/fixes", label: "Fix verification" },
  { to: "/evaluation", label: "Model evaluation" },
];

export function Layout() {
  const health = useAsync(() => api.health(), [], 30000);
  const { user, signOut } = useAuth();
  return (
    <div className="flex min-h-full flex-col md:flex-row">
      <aside className="flex shrink-0 flex-col bg-ink text-[#c9d2dc] md:sticky md:top-0 md:h-screen md:w-[228px]">
        <div className="flex items-center gap-2.5 px-5 pb-4 pt-5">
          <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden>
            <path d="M6 4h14l6 6v18H6z" fill="#2a394b" />
            <path d="M20 4v6h6" fill="none" stroke="#3d5068" strokeWidth="1.5" />
            <path d="M11 17h10M11 22h6" stroke="#e2523a" strokeWidth="3" strokeLinecap="round" />
          </svg>
          <div className="leading-tight">
            <div className="text-[15px] font-semibold text-white">Failure Intelligence</div>
            <div className="text-[12px] text-[#8795a5]">Root cause and verified fixes</div>
          </div>
        </div>
        <nav className="flex gap-1 overflow-x-auto px-3 pb-3 md:flex-col md:overflow-visible" aria-label="Main">
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.end}
              className={({ isActive }) =>
                `whitespace-nowrap rounded-md px-3 py-2 text-[14px] font-medium transition-colors ${
                  isActive ? "bg-[#26354a] text-white shadow-[inset_3px_0_0_#e2523a]" : "hover:bg-[#202d3e] hover:text-white"}`}>
              {n.label}
            </NavLink>
          ))}
        </nav>
        {user && (
          <div className="mt-auto border-t border-[#26354a] px-5 py-3 text-[12px] text-[#8795a5]">
            <div>Signed in as <span className="font-medium text-white">{user.username}</span> ({user.role})</div>
            <button onClick={() => void signOut()} className="mt-1 text-[#c9d2dc] underline hover:text-white">Sign out</button>
          </div>
        )}
        <div className="hidden border-t border-[#26354a] px-5 py-4 text-[12px] text-[#8795a5] md:block">
          {health.data ? (
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
              <dt>Agent</dt><dd className="text-[#c9d2dc]">{health.data.llm_provider === "offline" ? "offline investigator" : health.data.llm_provider}</dd>
              <dt>Sandbox</dt><dd className={health.data.sandbox === "unavailable" ? "text-[#f08a78]" : "text-[#c9d2dc]"}>{health.data.sandbox}</dd>
            </dl>
          ) : health.error ? <span className="text-[#f08a78]">API unreachable</span> : "Connecting…"}
        </div>
      </aside>
      <main className="min-w-0 flex-1">
        <Outlet />
      </main>
    </div>
  );
}
