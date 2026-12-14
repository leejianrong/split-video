/**
 * Snapping (ux-spec #timeline): an edge being dragged is pulled onto a nearby clip edge, the playhead or a marker.
 * Pure: the timeline collects the points, the drag asks for the pull.
 */

/** How close, in screen pixels, an edge must come to a point to be pulled onto it. */
export const SNAP_PX = 8;

export interface Snap {
  /** Seconds to add to the dragged edges to land on `point`. */
  delta: number;
  /** The timeline second snapped to (where the guide is drawn). */
  point: number;
}

/** The pull that brings the nearest of `edges` onto the nearest of `points`, or null when none is within `tolerance`. */
export function snapEdges(
  edges: readonly number[],
  points: readonly number[],
  tolerance: number,
): Snap | null {
  let best: Snap | null = null;
  for (const edge of edges) {
    for (const point of points) {
      const delta = point - edge;
      if (
        Math.abs(delta) <= tolerance &&
        (best === null || Math.abs(delta) < Math.abs(best.delta))
      ) {
        best = { delta, point };
      }
    }
  }
  return best;
}
