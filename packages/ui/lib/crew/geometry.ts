export interface Size {
  width: number;
  height: number;
}

/** Page pixels to stage pixels: ``stage = offset + page * scale``. */
export interface Projection {
  scale: number;
  x: number;
  y: number;
}

function contain(outer: Size, inner: Size): Projection {
  const scale = Math.min(outer.width / inner.width, outer.height / inner.height);
  return { scale, x: (outer.width - inner.width * scale) / 2, y: (outer.height - inner.height * scale) / 2 };
}

/**
 * Where the page's viewport sits on the stage. The captured frame is letterboxed in the stage,
 * and a frame wider than the page (Chromium can capture one) letterboxes the page again.
 */
export function projectPage(stage: Size, frame: Size, viewport: Size): Projection | null {
  if ([stage, frame, viewport].some((size) => size.width <= 0 || size.height <= 0)) return null;
  const outer = contain(stage, frame);
  const inner = contain(frame, viewport);
  return { scale: outer.scale * inner.scale, x: outer.x + inner.x * outer.scale, y: outer.y + inner.y * outer.scale };
}
