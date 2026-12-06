import { AgentCursor, EXPLORER_CURSOR } from "@/components/agent-cursor";
import { useEffect, useRef, useState } from "react";
import { LiveCaseTiles, LiveReplayStage, type LiveCase } from "@/components/live-replay";
import { hasFullSnapshot, viewportOf, type ReplayEvent } from "@/lib/replay";
import { argusApiUrl } from "@/lib/api";
import "./live-view.css";

interface LiveFrameMessage {
  kind: "frame";
  sequence?: number;
  data: string;
  metadata?: { deviceWidth?: number; deviceHeight?: number };
}

interface LiveActionMessage {
  kind: "action";
  action?: string;
  locator?: string;
  rationale?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  viewport_width?: number;
  viewport_height?: number;
  sequence?: number;
}

interface LiveReplayMessage {
  kind: "replay";
  case_id: string;
  worker_id?: number | null;
  events: ReplayEvent[];
  end?: boolean;
  catch_up?: boolean;
  foreground?: boolean;
}

interface CursorAction extends LiveActionMessage {
  key: number;
}

interface LiveViewProps {
  runId: string;
  fixtureSrc?: string;
  fixtureAlt?: string;
  demoCursorRun?: number;
}

export function LiveView({
  runId,
  fixtureSrc,
  fixtureAlt = "Recorded browser fixture frame",
  demoCursorRun = 0,
}: LiveViewProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);
  const [stageSize, setStageSize] = useState({ width: 0, height: 0 });
  const demoCursorRef = useRef<HTMLSpanElement>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const renderedSequenceRef = useRef(0);
  const [connection, setConnection] = useState("Connecting to browser stream…");
  const [cursorAction, setCursorAction] = useState<CursorAction | null>(null);
  const [frameSize, setFrameSize] = useState({ width: 1280, height: 720 });
  const [retry, setRetry] = useState(0);
  // C-08 live DOM mirror: every running case's rrweb events, by case id. Mutable store +
  // version counter, so a long case does not copy its whole event list on every batch.
  const casesRef = useRef<Map<string, LiveCase>>(new Map());
  const [, setCasesVersion] = useState(0);
  const [focusedId, setFocusedId] = useState<string | null>(null);
  const pinnedRef = useRef(false);

  useEffect(() => {
    if (fixtureSrc) {
      setConnection("Fixture frame · no browser session");
      return;
    }

    if (!runId) {
      setConnection("Waiting for a run to start…");
      return;
    }

    let disposed = false;
    let reconnectTimer: number | undefined;
    let completed = false;
    renderedSequenceRef.current = 0;
    casesRef.current = new Map();
    pinnedRef.current = false;
    setFocusedId(null);
    setCursorAction(null);
    setConnection("Connecting to browser stream…");
    const socketUrl = `${argusApiUrl.replace(/^http/, "ws")}/runs/${encodeURIComponent(runId)}/screencast`;
    const socket = new WebSocket(socketUrl);
    socketRef.current = socket;

    socket.addEventListener("open", () => {
      socket.send(JSON.stringify({
        type: "auth",
        token: import.meta.env.VITE_ARGUS_API_TOKEN ?? "",
      }));
      setConnection("Connected · waiting for browser frames");
    });

    socket.addEventListener("message", (message) => {
      let payload: unknown;
      try {
        payload = JSON.parse(String(message.data));
      } catch {
        return;
      }
      if (typeof payload !== "object" || payload === null || !("kind" in payload)) return;
      if (payload.kind === "ready") {
        setConnection("Connected · waiting for browser frames");
      } else if (payload.kind === "frame" && "data" in payload && typeof payload.data === "string") {
        drawFrame(payload as LiveFrameMessage);
        setConnection("Live browser stream · Chromium · up to 720p");
      } else if (payload.kind === "action") {
        const action = payload as LiveActionMessage;
        setCursorAction({ ...action, key: Number(action.sequence ?? Date.now()) });
      } else if (payload.kind === "replay") {
        receiveReplay(payload as LiveReplayMessage);
      } else if (payload.kind === "closed") {
        completed = true;
        setConnection("Browser stream ended");
        socket.close();
      }
    });

    socket.addEventListener("error", () => {
      if (!disposed) setConnection("Browser stream unavailable · reconnecting…");
    });

    socket.addEventListener("close", () => {
      if (disposed || completed) return;
      setConnection("Browser stream interrupted · reconnecting…");
      reconnectTimer = window.setTimeout(() => setRetry((value) => value + 1), 1000);
    });

    function receiveReplay(message: LiveReplayMessage): void {
      const cases = casesRef.current;
      const existing = cases.get(message.case_id);
      const liveCase: LiveCase = existing ?? {
        caseId: message.case_id, workerId: message.worker_id ?? null, events: [], done: false,
        foreground: Boolean(message.foreground),
      };
      if (message.foreground) liveCase.foreground = true;
      if (message.catch_up) liveCase.events = [...message.events];
      else liveCase.events.push(...message.events);
      if (message.end) liveCase.done = true;
      cases.set(message.case_id, liveCase);
      // Finished cases leave the tiles once a newer case is running.
      // A finished paced case stays (shown frozen) until the next paced case starts, so
      // the view never falls through to a fast background worker in between.
      const pacedRunning = [...cases.values()].some((item) => !item.done && item.foreground);
      for (const [caseId, other] of cases) {
        if (!other.done || caseId === message.case_id) continue;
        if (other.foreground && !pacedRunning) continue;
        if ([...cases.values()].some((item) => !item.done)) cases.delete(caseId);
      }
      setFocusedId((current) => {
        const focused = current ? cases.get(current) : undefined;
        if (focused && pinnedRef.current) return current;
        pinnedRef.current = false;
        // Follow the paced (foreground) case: background workers run at full speed and
        // look like a fast-forwarded stream. Fall back to any running case.
        const running = [...cases.values()].filter((item) => !item.done && hasFullSnapshot(item.events));
        const paced = running.find((item) => item.foreground);
        if (paced) return paced.caseId;
        if (focused && focused.foreground) return current;
        return focused && !focused.done ? current : running[0]?.caseId ?? current ?? message.case_id;
      });
      setCasesVersion((value) => value + 1);
    }

    function drawFrame(frame: LiveFrameMessage): void {
      const image = new Image();
      image.onload = () => {
        if (disposed) return;
        const sequence = frame.sequence ?? 0;
        if (sequence < renderedSequenceRef.current) return;
        renderedSequenceRef.current = sequence;
        const canvas = canvasRef.current;
        const context = canvas?.getContext("2d");
        if (!canvas || !context) return;
        canvas.width = image.naturalWidth;
        canvas.height = image.naturalHeight;
        context.imageSmoothingEnabled = true;
        context.imageSmoothingQuality = "high";
        context.drawImage(image, 0, 0);
        setFrameSize({ width: image.naturalWidth, height: image.naturalHeight });
      };
      image.src = `data:image/jpeg;base64,${frame.data}`;
    }

    return () => {
      disposed = true;
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      socketRef.current = null;
      socket.close();
    };
  }, [fixtureSrc, retry, runId]);

  // The stage can be clamped (e.g. max-height in fullscreen) so the frame is
  // letterboxed inside it; track its box to map cursor points onto the image.
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const observer = new ResizeObserver(([entry]) => {
      setStageSize({ width: entry.contentRect.width, height: entry.contentRect.height });
    });
    observer.observe(stage);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const cursor = demoCursorRef.current;
    if (!cursor || demoCursorRun === 0) return;
    const animation = cursor.animate(
      [{ left: "2%", top: "2%" }, { left: "96%", top: "94%" }],
      { duration: 5000, easing: "linear", fill: "forwards" },
    );
    return () => animation.cancel();
  }, [demoCursorRun]);

  const viewportWidth = cursorAction?.viewport_width ?? frameSize.width;
  const viewportHeight = cursorAction?.viewport_height ?? frameSize.height;
  const hasPoint = typeof cursorAction?.x === "number" && typeof cursorAction.y === "number";
  // CDP can capture a browser surface wider than the page viewport. In that
  // case the page is centered in the frame, so include the letterbox offset
  // when mapping Playwright viewport coordinates onto the overlay.
  const pageScale = Math.min(frameSize.width / viewportWidth, frameSize.height / viewportHeight);
  const pageOffsetX = (frameSize.width - viewportWidth * pageScale) / 2;
  const pageOffsetY = (frameSize.height - viewportHeight * pageScale) / 2;
  // object-fit: contain inside the stage box.
  const fitScale = stageSize.width && stageSize.height
    ? Math.min(stageSize.width / frameSize.width, stageSize.height / frameSize.height)
    : 0;
  const fitOffsetX = (stageSize.width - frameSize.width * fitScale) / 2;
  const fitOffsetY = (stageSize.height - frameSize.height * fitScale) / 2;
  const stageX = (value: number) => `${fitOffsetX + (pageOffsetX + value * pageScale) * fitScale}px`;
  const stageY = (value: number) => `${fitOffsetY + (pageOffsetY + value * pageScale) * fitScale}px`;

  const liveCases = [...casesRef.current.values()];
  const focusedCase = focusedId ? casesRef.current.get(focusedId) ?? null : null;
  const showMirror = !fixtureSrc && focusedCase !== null && hasFullSnapshot(focusedCase.events);
  const mirrorUnavailable = !fixtureSrc && focusedCase !== null && focusedCase.done && !hasFullSnapshot(focusedCase.events);

  return (
    <section className="argus-live-view" aria-label="Live browser view">
      <header className="argus-live-header">
        <div><p className="eyebrow">BROWSER VIEW</p><strong>{fixtureSrc ? "Fixture replay" : "Live target"}</strong></div>
        <span className={`argus-live-indicator ${fixtureSrc ? "fixture" : "live"}`}><i />{showMirror ? "Live page mirror · about 1 s behind" : connection}</span>
      </header>
      <div
        ref={stageRef}
        className="argus-live-stage"
        style={{ aspectRatio: showMirror && focusedCase
          ? `${viewportOf(focusedCase.events).width} / ${viewportOf(focusedCase.events).height}`
          : `${frameSize.width} / ${frameSize.height}` }}
        aria-label={fixtureSrc ? fixtureAlt : "Chromium screencast canvas"}
      >
        {fixtureSrc ? (
          <img className="argus-live-fixture" src={fixtureSrc} alt={fixtureAlt} />
        ) : (
          <canvas ref={canvasRef} className="argus-live-canvas" aria-hidden="true" hidden={showMirror} />
        )}
        {showMirror && focusedCase && <div className="argus-live-mirror"><LiveReplayStage liveCase={focusedCase} /></div>}
        {fixtureSrc && demoCursorRun > 0 && (
          <span ref={demoCursorRef} className="argus-live-cursor argus-live-demo-cursor" aria-hidden="true">
            <CursorMark />
          </span>
        )}
        {!fixtureSrc && !showMirror && cursorAction && hasPoint && fitScale > 0 && (
          <>
            <span
              key={cursorAction.key}
              className={`argus-live-cursor ${cursorAction.action === "click" ? "clicked" : ""}`}
              style={{ left: stageX(cursorAction.x!), top: stageY(cursorAction.y!) }}
              aria-hidden="true"
            ><CursorMark />{cursorAction.action === "click" && <i className="argus-click-ripple" />}</span>
          </>
        )}
        {!fixtureSrc && !showMirror && <span className="argus-live-resolution">{frameSize.width} × {frameSize.height}</span>}
      </div>
      {!fixtureSrc && (
        <LiveCaseTiles
          cases={liveCases}
          focusedId={focusedId}
          onFocus={(caseId) => { pinnedRef.current = true; setFocusedId(caseId); }}
        />
      )}
      {mirrorUnavailable && (
        <p className="replay-note">The page mirror could not record this case; showing the screencast instead.</p>
      )}
      <footer className="argus-live-caption" aria-live="polite">
        <span className="argus-live-action">{demoCursorRun > 0 ? "Demo" : cursorAction?.action ?? "Waiting"}</span>
        <span>{demoCursorRun > 0 ? "Illustrative overlay path: top-left to bottom-right in 5 seconds; it does not control the target page." : cursorAction?.rationale ?? (fixtureSrc ? "Recorded fixture frame; no target site is being controlled." : "Action rationale will appear here when the agent interacts with the page.")}</span>
      </footer>
    </section>
  );
}

function CursorMark() {
  return <AgentCursor {...EXPLORER_CURSOR} />;
}
