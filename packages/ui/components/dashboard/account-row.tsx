import { useEffect, useRef, useState } from "react";
import { useBuildAnimation } from "@/lib/crew/preference";
import { THEMES, useTheme } from "@/lib/theme";
import { transitionName } from "@/lib/theme-transitions";

/** Stands in until there are accounts: replace with the signed-in user's details. */
const PLACEHOLDER = { name: "Guest", detail: "Not signed in" };

/** Who is signed in, with a menu for their settings. */
export function AccountRow() {
  const { on, toggle } = useBuildAnimation();
  const [open, setOpen] = useState(false);
  const [themesOpen, setThemesOpen] = useState(false);
  const { theme, setTheme } = useTheme();
  const rowRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => { if (!rowRef.current?.contains(event.target as Node)) setOpen(false); };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div ref={rowRef} className="account">
      <span className="account-avatar" aria-hidden="true">{PLACEHOLDER.name[0]}</span>
      <span className="account-who"><strong>{PLACEHOLDER.name}</strong><small>{PLACEHOLDER.detail}</small></span>
      <button ref={buttonRef} type="button" className="account-more" aria-label="Account options" aria-expanded={open} aria-controls="account-menu" onClick={() => setOpen((value) => !value)}>
        <svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><circle cx="3" cy="8" r="1.5" /><circle cx="8" cy="8" r="1.5" /><circle cx="13" cy="8" r="1.5" /></svg>
      </button>
      {open && (
        <div id="account-menu" className="account-menu">
          <button type="button" className="account-switch" role="switch" aria-checked={on} onClick={toggle}><span>Animation</span><i /></button>
          <button type="button" className="account-theme-toggle" aria-expanded={themesOpen} onClick={() => setThemesOpen((v) => !v)}>
            <span>Theme</span><em><b style={{ background: theme.accent }} />{theme.name}</em>
          </button>
          {themesOpen && (
            <div className="theme-grid" role="radiogroup" aria-label="Theme">
              {THEMES.map((t, i) => (
                <button key={t.id} type="button" role="radio" aria-checked={t.id === theme.id} title={`${t.name} · ${transitionName(i)}`} aria-label={t.name}
                  className="theme-swatch" style={{ background: `linear-gradient(135deg, ${t.bg} 0 45%, ${t.accent} 45% 70%, ${t.bug} 70% 85%, ${t.info} 85%)` }}
                  onClick={(e) => setTheme(t.id, { x: e.clientX, y: e.clientY })} />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
