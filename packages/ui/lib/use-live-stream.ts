import { useCallback, useEffect, useRef, useState } from "react";
import { argusApiUrl } from "@/lib/api";
import { caseByWorker, receiveReplay, type LiveCase, type ReplayMessage } from "@/lib/live-cases";
import { stepMarker, type ReplayEvent } from "@/lib/replay";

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

/** One finished Evidence Gate replay, recorded to be played slower than it ran. */
export interface GateClip {
  sequence: number;
  case_id: string;
  finding_id: string;
  attempt: number;
  events: ReplayEvent[];
}

interface FrameMessage { kind: "frame"; sequence?: number; data: string }
interface ActionMessage extends Omit<LiveAction, "key"> { kind: "action"; sequence?: number }
type StreamMessage = FrameMessage | ActionMessage | (ReplayMessage & { kind: "replay" }) | (GateClip & { kind: "clip" }) | { kind: "ready" } | { kind: "closed" };

export interface LiveStream {
  connection: string;
  /** True when the view stopped reconnecting; ``retry`` starts again. */
  gaveUp: boolean;
  retry: () => void;
  action: LiveAction | null;
  /** The Evidence Gate's newest recorded replay, once it is checking findings. */
  clip: GateClip | null;
  /** What each test worker is showing, in worker order. Empty outside the test phase. */
  workers: LiveCase[];
  /** The worker in the large pane: the one chosen, otherwise the first. */
  mainWorker: number | null;
  /** Put a worker in the large pane. The API slows its tests down from the next one on. */
  follow: (workerId: number) => void;
  /** Receives each newest screencast frame. */
  canvasRef: (canvas: HTMLCanvasElement | null) => void;
  frameSize: { width: number; height: number };
}

function sendFollow(socket: WebSocket, workerId: number): void {
  socket.send(JSON.stringify({ type: "follow", worker_id: workerId }));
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
  const [clip, setClip] = useState<GateClip | null>(null);
  const [frameSize, setFrameSize] = useState({ width: 1280, height: 720 });
  const [attempt, setAttempt] = useState(0);
  const [gaveUp, setGaveUp] = useState(false);
  const failures = useRef(0);
  // A mutable store and a version counter, so a long case does not copy its events each batch.
  const cases = useRef(new Map<string, LiveCase>());
  const [, setVersion] = useState(0);
  const socketRef = useRef<WebSocket | null>(null);
  const chosenRef = useRef<number | null>(null);
  const [chosen, setChosen] = useState<number | null>(null);

  useEffect(() => {
    failures.current = 0;
    chosenRef.current = null;
    setChosen(null);
  }, [runId]);

  useEffect(() => {
    setGaveUp(false);
    if (!runId) return;
    let disposed = false;
    let completed = false;
    let reconnect: number | undefined;
    let drawnSequence = 0;
    const clearCases = () => {
      cases.current = new Map();
      setVersion((value) => value + 1);
    };
    clearCases();
    setAction(null);
    setClip(null);
    setConnection("Connecting to the browser…");
    const socket = new WebSocket(`${argusApiUrl.replace(/^http/, "ws")}/runs/${encodeURIComponent(runId)}/screencast`);
    socketRef.current = socket;

    socket.addEventListener("open", () => {
      socket.send(JSON.stringify({ type: "auth", token: import.meta.env.VITE_ARGUS_API_TOKEN ?? "" }));
    });
    socket.addEventListener("message", (event) => {
      let message: StreamMessage;
      try { message = JSON.parse(String(event.data)) as StreamMessage; } catch { return; }
      if (message.kind === "ready") {
        failures.current = 0;
        if (chosenRef.current !== null) sendFollow(socket, chosenRef.current);
        setConnection("Connected, waiting for the browser");
      } else if (message.kind === "frame") {
        drawFrame(message);
        setConnection("Live browser");
      } else if (message.kind === "action") {
        setAction({ ...message, key: message.sequence ?? Date.now() });
      } else if (message.kind === "replay") {
        receiveReplay(cases.current, message);
        setVersion((value) => value + 1);
      } else if (message.kind === "clip") {
        // The tests are over, so their panes make way for the Evidence Gate's.
        if (cases.current.size) clearCases();
        setClip(message);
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

    function drawFrame(frame: FrameMessage): void {
      if (!canvas.current) return;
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

  const workers = caseByWorker(cases.current.values());
  return {
    connection, gaveUp, action, clip, frameSize,
    retry: useCallback(() => { failures.current = 0; setAttempt((value) => value + 1); }, []),
    workers,
    mainWorker: workers.find((item) => item.workerId === chosen)?.workerId ?? workers[0]?.workerId ?? null,
    follow: useCallback((workerId: number) => {
      chosenRef.current = workerId;
      setChosen(workerId);
      if (socketRef.current?.readyState === WebSocket.OPEN) sendFollow(socketRef.current, workerId);
    }, []),
    canvasRef: useCallback((node: HTMLCanvasElement | null) => { canvas.current = node; }, []),
  };
}
