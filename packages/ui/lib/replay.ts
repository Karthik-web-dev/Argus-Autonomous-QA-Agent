import { argusApiUrl } from "@/lib/api";

/** One rrweb event as Argus saves and streams it (C-08). */
export interface ReplayEvent {
  type: number;
  timestamp: number;
  data?: unknown;
  [key: string]: unknown;
}

/** A saved case replay: runs/<run>/replays/<case>.json.gz. */
export interface ReplayDocument {
  version: number;
  run_id: string;
  case_id: string;
  worker_id: number | null;
  truncated: boolean;
  fallback: string | null;
  step_offsets_ms: Record<string, number>;
  events: ReplayEvent[];
}

export const META_EVENT = 4;
export const FULL_SNAPSHOT_EVENT = 2;
export const CUSTOM_EVENT = 5;
export const STEP_TAG = "argus-step";

export interface StepMarkerPayload {
  step_index: number;
  action: string;
  target: string | null;
}

export function stepMarker(event: ReplayEvent): StepMarkerPayload | null {
  if (event.type !== CUSTOM_EVENT) return null;
  const data = event.data as { tag?: string; payload?: StepMarkerPayload } | undefined;
  return data?.tag === STEP_TAG && data.payload ? data.payload : null;
}

export function hasFullSnapshot(events: ReplayEvent[]): boolean {
  return events.some((event) => event.type === FULL_SNAPSHOT_EVENT);
}

/** The recorded page's viewport, from the latest meta event. */
export function viewportOf(events: ReplayEvent[]): { width: number; height: number } {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (event.type === META_EVENT) {
      const data = event.data as { width?: number; height?: number } | undefined;
      if (data?.width && data?.height) return { width: data.width, height: data.height };
    }
  }
  return { width: 1280, height: 720 };
}

/** Colours for parallel workers' cursors and tiles (D-06 worker ids). */
export const WORKER_HUES = [168, 32, 280, 210, 350, 90];
export function workerHue(workerId: number | null | undefined): number {
  return WORKER_HUES[Math.abs(workerId ?? 0) % WORKER_HUES.length];
}

function apiHeaders(): Headers {
  const headers = new Headers();
  const token = import.meta.env.VITE_ARGUS_API_TOKEN;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  return headers;
}

/** Fetch a saved replay; ``path`` is the run-relative path from ReplayInfo / ReplayRef. */
export async function fetchReplay(runId: string, path: string, signal?: AbortSignal): Promise<ReplayDocument> {
  const name = path.split("/").pop() ?? "";
  const response = await fetch(
    `${argusApiUrl}/runs/${encodeURIComponent(runId)}/replays/${encodeURIComponent(name)}`,
    { headers: apiHeaders(), signal },
  );
  if (response.status === 404) throw new Error("No replay was recorded for this case.");
  if (!response.ok) throw new Error(`Could not load the replay (HTTP ${response.status}).`);
  return (await response.json()) as ReplayDocument;
}

export function formatClock(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
