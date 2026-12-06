// Smart alignment guides for dragging objects in the editor: while an object
// is dragged near the same x or y as another object, it snaps onto that axis
// and a guide line is drawn through every object on it.
//
// All coordinates are board (native canvas) units. Positions are object
// anchors as stored in x/y: the centre on default boards, the top-left corner
// on nagvis_classic boards.

export interface Point {
  x: number
  y: number
}

/** A guide line: `at` is the shared coordinate, `from`/`to` its extent. */
export interface Guide {
  at: number
  from: number
  to: number
}

export interface AlignResult {
  x: number | null
  y: number | null
  /** Guide at a shared x, running vertically. */
  vertical: Guide | null
  /** Guide at a shared y, running horizontally. */
  horizontal: Guide | null
}

export const NO_ALIGNMENT: AlignResult = { x: null, y: null, vertical: null, horizontal: null }

function nearest(value: number, candidates: number[], tolerance: number): number | null {
  let best: number | null = null
  let bestDist = tolerance
  for (const c of candidates) {
    const dist = Math.abs(c - value)
    if (dist <= bestDist) {
      best = c
      bestDist = dist
    }
  }
  return best
}

function span(values: number[]): { from: number; to: number } {
  return { from: Math.min(...values), to: Math.max(...values) }
}

/**
 * Align `pos` to the nearest other object per axis within `tolerance`.
 * Returns the snapped coordinates (null where nothing is in reach) and the
 * guides to draw through all objects sharing the snapped coordinate.
 */
export function alignToObjects(pos: Point, others: Point[], tolerance: Point): AlignResult {
  if (!others.length) return NO_ALIGNMENT
  const x = nearest(
    pos.x,
    others.map((o) => o.x),
    tolerance.x
  )
  const y = nearest(
    pos.y,
    others.map((o) => o.y),
    tolerance.y
  )
  const finalY = y ?? pos.y
  const finalX = x ?? pos.x
  const vertical =
    x === null
      ? null
      : { at: x, ...span([finalY, ...others.filter((o) => o.x === x).map((o) => o.y)]) }
  const horizontal =
    y === null
      ? null
      : { at: y, ...span([finalX, ...others.filter((o) => o.y === y).map((o) => o.x)]) }
  return { x, y, vertical, horizontal }
}
