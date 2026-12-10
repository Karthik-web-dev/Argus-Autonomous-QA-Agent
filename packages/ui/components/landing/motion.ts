import { useEffect, type PointerEvent } from "react";

/**
 * Fade sections in as they are reached. The hidden state applies only once this has run
 * (``data-motion``), so the page is complete without it or with reduced motion.
 */
export function useScrollReveal(enabled: boolean): void {
  useEffect(() => {
    if (!enabled || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const root = document.documentElement;
    root.dataset.motion = "on";
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        entry.target.setAttribute("data-seen", "");
        observer.unobserve(entry.target);
      }
    }, { threshold: 0.1 });
    document.querySelectorAll("[data-reveal]").forEach((section) => observer.observe(section));
    return () => {
      observer.disconnect();
      delete root.dataset.motion;
    };
  }, [enabled]);
}

/** Light a card from the pointer's position (see .spot in landing.css). */
export function trackSpotlight(event: PointerEvent<HTMLElement>): void {
  const box = event.currentTarget.getBoundingClientRect();
  event.currentTarget.style.setProperty("--spot-x", `${event.clientX - box.left}px`);
  event.currentTarget.style.setProperty("--spot-y", `${event.clientY - box.top}px`);
}
