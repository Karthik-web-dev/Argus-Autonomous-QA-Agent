import { useCallback, useEffect, useRef, useState } from "react";
import { argusApiUrl } from "@/lib/api";
import { CaseTrack } from "@/lib/crew/track";
import { hasFullSnapshot, stepMarker, type ReplayEvent } from "@/lib/replay";

/** An action cue: what an agent is doing and where, in page pixels. */
export interface LiveAction {
  key: number;
  /** The agent that sent the cue: "explorer", "tester" or "gate". */
  agent?: string;
  action?: string;
  locator?: string;
  rationale?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  viewport_width?: number;
  viewport_height?: number;
}

/** A test case being mirrored: its rrweb recording so far. */
export interface LiveCase {
  caseId: string;
  workerId: number | null;
  events: ReplayEvent[];
  track: CaseTrack;
  done: boolean;
  /** The paced case (demo step delay); background workers run at full speed. */
  foreground: boolean;
}

interface FrameMessage { kind: "frame"; sequence?: number; data: string }
interface ActionMessage extends Omit<LiveAction, "key"> { kind: "action"; sequence?: number }
interface ReplayMessage { kind: "replay"; case_id: string; worker_id?: number | null; events: ReplayEvent[]; end?: boolean; catch_up?: boolean; foreground?: boolean }
type StreamMessage = FrameMessage | ActionMessage | ReplayMessage | { kind: "ready" } | { kind: "closed" };

export interface LiveStream {
  connection: string;
  /** True when the view stopped reconnecting; ``retry`` starts again. */
  gaveUp: boolean;
  retry: () => void;
  action: LiveAction | null;
  cases: LiveCase[];
  watched: LiveCase | null;
  follow: (caseId: string) => void;
  /** Receives each newest screencast frame. */
  canvasRef: (canvas: HTMLCanvasElement | null) => void;
  frameSize: { width: number; height: number };
}

/** Failed connections in a row before the view stops retrying by itself. */
const MAX_CONNECT_ATTEMPTS = 6;

export function liveCaseStatus(liveCase: LiveCase): string {
  for (let index = liveCase.events.length - 1; index >= 0; index -= 1) {
    const marker = stepMarker(liveCase.events[index]);
    if (marker) return `Step ${marker.step_index + 1}: ${marker.action.replaceAll("_", " ")}`;
  }
  return liveCase.done ? "Finished" : "Loading the page";
}

/**
 * A run's live browser: screencast frames, action cues and a DOM mirror of every running test
 * case, over one websocket. Pass null to stay disconnected.
 */
export function useLiveStream(runId: string | null): LiveStream {
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const [connection, setConnection] = useState("Waiting for a run to start…");
  const [action, setAction] = useState<LiveAction | null>(null);
  const [frameSize, setFrameSize] = useState({ width: 1280, height: 720 });
  const [attempt, setAttempt] = useState(0);
  const [gaveUp, setGaveUp] = useState(false);
  const failures = useRef(0);
  // A mutable store and a version counter, so a long case does not copy its events each batch.
  const cases = useRef(new Map<string, LiveCase>());
  const [, setVersion] = useState(0);
  const [watchedId, setWatchedId] = useState<string | null>(null);
  const pinned = useRef(false);

  useEffect(() => { failures.current = 0; }, [runId]);

  useEffect(() => {
    setGaveUp(false);
    if (!runId) return;
    let disposed = false;
    let completed = false;
    let reconnect: number | undefined;
    let drawnSequence = 0;
    const clearCases = () => {
      cases.current = new Map();
      pinned.current = false;
      setWatchedId(null);
    };
    clearCases();
    setAction(null);
    setConnection("Connecting to the browser…");
    const socket = new WebSocket(`${argusApiUrl.replace(/^http/, "ws")}/runs/${encodeURIComponent(runId)}/screencast`);

    socket.addEventListener("open", () => {
      socket.send(JSON.stringify({ type: "auth", token: import.meta.env.VITE_ARGUS_API_TOKEN ?? "" }));
    });
    socket.addEventListener("message", (event) => {
      let message: StreamMessage;
      try { message = JSON.parse(String(event.data)) as StreamMessage; } catch { return; }
      if (message.kind === "ready") {
        failures.current = 0;
        setConnection("Connected, waiting for the browser");
      } else if (message.kind === "frame") {
        drawFrame(message);
        setConnection("Live browser");
      } else if (message.kind === "action") {
        // The Evidence Gate replays findings on the screencast only, after the tests: drop the
        // last test's frozen mirror so its frames are visible.
        if (message.agent && message.agent !== "tester" && cases.current.size) clearCases();
        setAction({ ...message, key: message.sequence ?? Date.now() });
      } else if (message.kind === "replay") {
        receiveReplay(message);
      } else if (message.kind === "closed") {
        completed = true;
        setConnection("The browser has closed");
        socket.close();
      }
    });
    socket.addEventListener("close", () => {
      if (disposed || completed) return;
      failures.current += 1;
      if (failures.current >= MAX_CONNECT_ATTEMPTS) {
        setConnection("No live browser for this run");
        setGaveUp(true);
        return;
      }
      setConnection("Connection lost, reconnecting…");
      reconnect = window.setTimeout(() => setAttempt((value) => value + 1), Math.min(8000, 1000 * 2 ** (failures.current - 1)));
    });

    function receiveReplay(message: ReplayMessage): void {
      const all = cases.current;
      let item = all.get(message.case_id);
      if (!item || message.catch_up) {
        item = { caseId: message.case_id, workerId: message.worker_id ?? null, events: [], track: new CaseTrack(), done: false, foreground: false };
      }
      item.foreground ||= Boolean(message.foreground);
      item.done ||= Boolean(message.end);
      for (const event of message.events) item.events.push(event);
      item.track.update(item.events);
      all.set(message.case_id, item);
      // A finished case goes once another is running. A finished paced case stays, frozen, until
      // the next paced case starts, so the view never drops to a fast background worker between.
      const running = [...all.values()].filter((other) => !other.done);
      const pacedRunning = running.some((other) => other.foreground);
      for (const [caseId, other] of all) {
        if (other.done && caseId !== message.case_id && running.length && (!other.foreground || pacedRunning)) all.delete(caseId);
      }
      setWatchedId((current) => {
        const watched = current ? all.get(current) : undefined;
        if (watched && pinned.current) return current;
        pinned.current = false;
        const ready = running.filter((other) => hasFullSnapshot(other.events));
        const paced = ready.find((other) => other.foreground);
        if (paced) return paced.caseId;
        if (watched && (watched.foreground || !watched.done)) return current;
        return ready[0]?.caseId ?? current ?? message.case_id;
      });
      setVersion((value) => value + 1);
    }

    function drawFrame(frame: FrameMessage): void {
      const image = new Image();
      image.onload = () => {
        const sequence = frame.sequence ?? 0;
        const target = canvas.current;
        if (disposed || sequence < drawnSequence || !target) return;
        drawnSequence = sequence;
        target.width = image.naturalWidth;
        target.height = image.naturalHeight;
        target.getContext("2d")?.drawImage(image, 0, 0);
        setFrameSize((size) => size.width === image.naturalWidth && size.height === image.naturalHeight
          ? size : { width: image.naturalWidth, height: image.naturalHeight });
      };
      image.src = `data:image/jpeg;base64,${frame.data}`;
    }

    return () => {
      disposed = true;
      window.clearTimeout(reconnect);
      socket.close();
    };
  }, [runId, attempt]);

  return {
    connection, gaveUp, action, frameSize,
    retry: useCallback(() => { failures.current = 0; setAttempt((value) => value + 1); }, []),
    cases: [...cases.current.values()],
    watched: (watchedId && cases.current.get(watchedId)) || null,
    follow: useCallback((caseId: string) => { pinned.current = true; setWatchedId(caseId); }, []),
    canvasRef: useCallback((node: HTMLCanvasElement | null) => { canvas.current = node; }, []),
  };
}
