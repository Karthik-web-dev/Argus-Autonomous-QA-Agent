import { useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";

export interface PillTab<Id extends string> {
  id: Id;
  label: string;
}

/**
 * A tab bar whose marker glides to the selected tab. The caller renders the panel with
 * ``id={`${idBase}-panel`}``, ``role="tabpanel"`` and ``aria-labelledby={`${idBase}-${active}`}``.
 */
export function PillTabs<Id extends string>({ tabs, active, onChange, label, idBase }: {
  tabs: readonly PillTab<Id>[];
  active: Id;
  onChange: (id: Id) => void;
  label: string;
  idBase: string;
}) {
  const barRef = useRef<HTMLDivElement>(null);
  const [marker, setMarker] = useState<{ left: number; width: number } | null>(null);

  useLayoutEffect(() => {
    const bar = barRef.current;
    if (!bar) return;
    const measure = () => {
      const selected = bar.querySelector<HTMLElement>('[aria-selected="true"]');
      if (selected) setMarker({ left: selected.offsetLeft, width: selected.offsetWidth });
    };
    measure();
    // Covers resizes and the web font arriving after the first paint.
    const observer = new ResizeObserver(measure);
    bar.querySelectorAll("button").forEach((button) => observer.observe(button));
    return () => observer.disconnect();
  }, [active, tabs]);

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const index = tabs.findIndex((tab) => tab.id === active);
    const next = event.key === "ArrowRight" ? (index + 1) % tabs.length
      : event.key === "ArrowLeft" ? (index - 1 + tabs.length) % tabs.length
        : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
    if (next < 0) return;
    event.preventDefault();
    onChange(tabs[next].id);
    barRef.current?.querySelectorAll("button")[next]?.focus();
  }

  return (
    <div ref={barRef} className="pill-tabs" role="tablist" aria-label={label} onKeyDown={onKeyDown}>
      {marker && <span className="pill-tabs-marker" aria-hidden="true" style={{ width: marker.width, transform: `translateX(${marker.left}px)` }} />}
      {tabs.map((tab) => (
        <button key={tab.id} type="button" role="tab" id={`${idBase}-${tab.id}`} aria-controls={`${idBase}-panel`}
          aria-selected={tab.id === active} tabIndex={tab.id === active ? 0 : -1} onClick={() => onChange(tab.id)}>
          {tab.label}
        </button>
      ))}
    </div>
  );
}
