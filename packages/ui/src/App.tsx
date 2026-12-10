import { DashboardPage } from "./DashboardPage";
import LandingPage from "./LandingPage";
import ReplayPage from "./ReplayPage";
import "./styles/globals.css";

/** The early /app pages were replaced by the dashboard; keep their links working. */
function dashboardUrlFor(path: string): string | null {
  if (path === "/app") return "/dashboard";
  const run = path.match(/^\/app\/(?:dashboard|chat)\/([^/]+)$/);
  return run ? `/dashboard?run=${run[1]}` : null;
}

export default function App() {
  let path = window.location.pathname.replace(/\/+$/, "") || "/";
  const moved = dashboardUrlFor(path);
  if (moved) {
    window.history.replaceState(null, "", moved);
    path = "/dashboard";
  }

  if (path === "/") return <LandingPage />;
  if (path === "/dashboard") return <DashboardPage />;
  if (path === "/replay") return <ReplayPage />;

  return <main className="not-found"><p>404</p><h1>Page not found</h1><a className="button button-cream" href="/">Return to Argus</a></main>;
}
