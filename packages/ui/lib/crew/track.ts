import type { ReplayEvent } from "../replay";
import { cursorAt, recentClick, type CursorSample } from "../cursor.ts";

const FULL_SNAPSHOT = 2;
const INCREMENTAL = 3;
const META = 4;
const MOUSE_MOVE = 1;
const MOUSE_INTERACTION = 2;
const SCROLL = 3;
const TOUCH_MOVE = 6;
const CLICK = 2;
const DOUBLE_CLICK = 4;

interface PageMoment {
  t: number;
  href: string;
  scrollX: number;
  scrollY: number;
}

export interface TrackState {
  point: { x: number; y: number } | null;
  click: CursorSample | null;
  page: PageMoment | null;
}

interface EventData {
  source?: number;
  type?: number;
  id?: number;
  x?: number;
  y?: number;
  href?: string;
  positions?: { x: number; y: number; timeOffset?: number }[];
  node?: { id?: number };
  initialOffset?: { left?: number; top?: number };
}

/** The last item at or before a time, in a list sorted by time. */
function latest<T extends { t: number }>(items: T[], time: number): T | null {
  for (let index = items.length - 1; index >= 0; index -= 1) if (items[index].t <= time) return items[index];
  return null;
}

/**
 * One case's pointer, page and scroll position over time, read from its recording. Events are
 * read once each as the list grows, so a long live case stays cheap to follow.
 */
export class CaseTrack {
  private read = 0;
  private documentId: number | null = null;
  private readonly samples: CursorSample[] = [];
  private readonly clicks: CursorSample[] = [];
  private readonly pages: PageMoment[] = [];

  update(events: ReplayEvent[]): this {
    for (; this.read < events.length; this.read += 1) this.add(events[this.read]);
    return this;
  }

  at(time: number, clickWindowMs: number): TrackState {
    return {
      point: cursorAt(this.samples, time),
      click: recentClick(this.clicks, time, clickWindowMs),
      page: latest(this.pages, time),
    };
  }

  private add(event: ReplayEvent): void {
    const data = (event.data ?? {}) as EventData;
    const t = event.timestamp;
    if (event.type === META && data.href) {
      this.pages.push({ t, href: data.href, scrollX: 0, scrollY: 0 });
    } else if (event.type === FULL_SNAPSHOT) {
      this.documentId = data.node?.id ?? null;
      this.scrollTo(t, data.initialOffset?.left ?? 0, data.initialOffset?.top ?? 0);
    } else if (event.type === INCREMENTAL) {
      if ((data.source === MOUSE_MOVE || data.source === TOUCH_MOVE) && data.positions) {
        for (const position of data.positions) this.insert({ t: t + (position.timeOffset ?? 0), x: position.x, y: position.y });
      } else if (data.source === MOUSE_INTERACTION && typeof data.x === "number" && typeof data.y === "number") {
        const point = { t, x: data.x, y: data.y };
        this.insert(point);
        if (data.type === CLICK || data.type === DOUBLE_CLICK) this.clicks.push(point);
      } else if (data.source === SCROLL && data.id === this.documentId) {
        this.scrollTo(t, data.x ?? 0, data.y ?? 0);
      }
    }
  }

  /** Moves arrive in batches stamped with their own times, so a late batch can precede a click. */
  private insert(sample: CursorSample): void {
    let index = this.samples.length;
    while (index > 0 && this.samples[index - 1].t > sample.t) index -= 1;
    this.samples.splice(index, 0, sample);
  }

  private scrollTo(t: number, scrollX: number, scrollY: number): void {
    const page = this.pages[this.pages.length - 1];
    if (page) this.pages.push({ t, href: page.href, scrollX, scrollY });
  }
}

/**
 * Where another worker's pointer falls on the page being watched, or null when it is on a
 * different page. Both see the same document, so only their scroll positions differ.
 */
export function pointOnWatchedPage(other: TrackState, watched: TrackState): { x: number; y: number } | null {
  if (!other.point || !other.page || !watched.page || other.page.href !== watched.page.href) return null;
  return {
    x: other.point.x + other.page.scrollX - watched.page.scrollX,
    y: other.point.y + other.page.scrollY - watched.page.scrollY,
  };
}
