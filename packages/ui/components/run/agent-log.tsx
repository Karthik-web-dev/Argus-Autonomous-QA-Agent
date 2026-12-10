import { useEffect, useMemo, useRef } from "react";
import type { RunEvent } from "@/lib/generated/contracts";
import { logLine, type LogLine } from "@/lib/run-model";

const MAX_LINES = 250;

/** The run as a readable log. It follows new lines unless the reader has scrolled up. */
export function AgentLog({ events, connectionError }: { events: RunEvent[]; connectionError?: string | null }) {
  const listRef = useRef<HTMLOListElement>(null);
  const following = useRef(true);
  const lines = useMemo(() => events.map(logLine).filter((line): line is LogLine => line !== null).slice(-MAX_LINES), [events]);
  const passed = useMemo(() => events.filter((event) => event.type === "test_result" && event.payload?.verdict === "PASS").length, [events]);
  const tests = useMemo(() => events.filter((event) => event.type === "test_result").length, [events]);

  useEffect(() => {
    const list = listRef.current;
    if (list && following.current) list.scrollTop = list.scrollHeight;
  }, [lines]);

  return (
    <section className="panel agent-log" data-crew-unit aria-label="Agent log">
      <header className="panel-head"><h2>Agent log</h2>{connectionError && <small role="status">Reconnecting…</small>}</header>
      <ol ref={listRef} data-crew-skip tabIndex={0} onScroll={(event) => {
        const list = event.currentTarget;
        following.current = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
      }}>
        {lines.map((line) => (
          <li key={line.id} data-tone={line.tone}><time>{line.time}</time><b>{line.tag}</b><span>{line.text}</span></li>
        ))}
        {!lines.length && <li className="panel-empty">The run's events appear here.</li>}
      </ol>
      <footer>{tests ? `${passed} of ${tests} tests passed so far` : "No tests run yet"}</footer>
    </section>
  );
}
