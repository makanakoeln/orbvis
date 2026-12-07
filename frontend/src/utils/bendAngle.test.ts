import { describe, expect, it } from 'vitest'

import { snapBendAngle } from './bendAngle'

function angleAt(
  p: { x: number; y: number },
  a: { x: number; y: number },
  b: { x: number; y: number }
) {
  const v1 = { x: a.x - p.x, y: a.y - p.y }
  const v2 = { x: b.x - p.x, y: b.y - p.y }
  const cos = (v1.x * v2.x + v1.y * v2.y) / (Math.hypot(v1.x, v1.y) * Math.hypot(v2.x, v2.y))
  return (Math.acos(cos) * 180) / Math.PI
}

describe('snapBendAngle', () => {
  const a = { x: 0, y: 0 }
  const b = { x: 200, y: 0 }

  it('moves a nearly straight bend onto the line between its neighbours', () => {
    const snapped = snapBendAngle({ x: 100, y: 2 }, a, b)
    expect(snapped).toEqual({ x: 100, y: 0, angle: 180 })
  })

  it('moves a nearly right-angled bend onto an exact right angle', () => {
    const a2 = { x: 0, y: 0 }
    const b2 = { x: 200, y: 200 }
    const snapped = snapBendAngle({ x: 4, y: 200 }, a2, b2)
    expect(snapped?.angle).toBe(90)
    expect(angleAt(snapped!, a2, b2)).toBeCloseTo(90, 6)
    // The bend stays close to where it was dropped.
    expect(Math.hypot(snapped!.x - 4, snapped!.y - 200)).toBeLessThan(10)
  })

  it('also snaps a slanted right angle', () => {
    const snapped = snapBendAngle({ x: 101, y: 98 }, a, b)
    expect(snapped?.angle).toBe(90)
    expect(angleAt(snapped!, a, b)).toBeCloseTo(90, 6)
  })

  it('leaves other angles alone', () => {
    expect(snapBendAngle({ x: 100, y: 40 }, a, b)).toBeNull()
    expect(snapBendAngle({ x: 100, y: 80 }, a, b)).toBeNull()
  })

  it('ignores a bend sitting on one of its neighbours', () => {
    expect(snapBendAngle({ x: 0, y: 0 }, a, b)).toBeNull()
  })
})
