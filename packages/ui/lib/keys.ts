function isEditable(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

/** Whether a key press is free to be a shortcut: not typing, not a browser command, no dialog open. */
export function isShortcut(event: KeyboardEvent): boolean {
  return !event.defaultPrevented && !event.repeat && !event.ctrlKey && !event.metaKey && !event.altKey
    && !isEditable(event.target) && !document.querySelector("dialog[open]");
}
