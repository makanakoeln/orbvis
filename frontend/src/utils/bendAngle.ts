// Snap a dragged line bend to a right angle or a straight run, so the editor
// can hint (and keep) exact 90° corners and 180° pass-throughs.

export interface Point {
  x: number
  y: number
}

export type BendAngle = 90 | 180

/** How close (degrees) a bend must come to 90° / 180° to snap. */
export const BEND_SNAP_TOLERANCE = 3

/** How close (degrees) a bend that is not dragged must be to count as exact. */
export const BEND_EXACT_TOLERANCE = 0.5

function angleAt(p: Point, a: Point, b: Point): number | null {
  const ax = a.x - p.x
  const ay = a.y - p.y
  const bx = b.x - p.x
  const by = b.y - p.y
  const la = Math.hypot(ax, ay)
  const lb = Math.hypot(bx, by)
  if (la < 1 || lb < 1) return null
  const cos = Math.max(-1, Math.min(1, (ax * bx + ay * by) / (la * lb)))
  return (Math.acos(cos) * 180) / Math.PI
}

/**
 * Snap bend `p` between its neighbours `a` and `b` when the angle at `p` is
 * within the tolerance of 180° (moved onto the straight line a–b) or 90°
 * (moved onto the circle over a–b, where every point sees a–b at a right
 * angle). Returns null when neither angle is close.
 */
export function snapBendAngle(
  p: Point,
  a: Point,
  b: Point,
  tolerance = BEND_SNAP_TOLERANCE
): (Point & { angle: BendAngle }) | null {
  const angle = angleAt(p, a, b)
  if (angle == null) return null
  if (180 - angle <= tolerance) {
    const abx = b.x - a.x
    const aby = b.y - a.y
    const t = ((p.x - a.x) * abx + (p.y - a.y) * aby) / (abx * abx + aby * aby)
    return { x: a.x + t * abx, y: a.y + t * aby, angle: 180 }
  }
  if (Math.abs(angle - 90) <= tolerance) {
    const cx = (a.x + b.x) / 2
    const cy = (a.y + b.y) / 2
    const r = Math.hypot(b.x - a.x, b.y - a.y) / 2
    const d = Math.hypot(p.x - cx, p.y - cy)
    if (d < 1) return null
    return { x: cx + ((p.x - cx) / d) * r, y: cy + ((p.y - cy) / d) * r, angle: 90 }
  }
  return null
}
