import { describe, expect, it } from 'vitest'

import { NO_ALIGNMENT, alignToObjects } from './alignmentGuides'

const tol = { x: 5, y: 5 }

describe('alignToObjects', () => {
  it('returns nothing without other objects', () => {
    expect(alignToObjects({ x: 10, y: 10 }, [], tol)).toEqual(NO_ALIGNMENT)
  })

  it('returns nothing when no object is within reach', () => {
    const r = alignToObjects({ x: 100, y: 100 }, [{ x: 200, y: 300 }], tol)
    expect(r).toEqual(NO_ALIGNMENT)
  })

  it('snaps x onto an object in the same column and draws a vertical guide', () => {
    const r = alignToObjects({ x: 103, y: 400 }, [{ x: 100, y: 50 }], tol)
    expect(r.x).toBe(100)
    expect(r.y).toBeNull()
    expect(r.vertical).toEqual({ at: 100, from: 50, to: 400 })
    expect(r.horizontal).toBeNull()
  })

  it('snaps y onto an object in the same row and draws a horizontal guide', () => {
    const r = alignToObjects({ x: 20, y: 196 }, [{ x: 300, y: 200 }], tol)
    expect(r.y).toBe(200)
    expect(r.horizontal).toEqual({ at: 200, from: 20, to: 300 })
  })

  it('snaps both axes to different objects', () => {
    const r = alignToObjects(
      { x: 98, y: 302 },
      [
        { x: 100, y: 0 },
        { x: 500, y: 300 }
      ],
      tol
    )
    expect(r.x).toBe(100)
    expect(r.y).toBe(300)
    expect(r.vertical).toEqual({ at: 100, from: 0, to: 300 })
    expect(r.horizontal).toEqual({ at: 300, from: 100, to: 500 })
  })

  it('picks the nearest candidate', () => {
    const r = alignToObjects(
      { x: 102, y: 0 },
      [
        { x: 98, y: 500 },
        { x: 103, y: 600 }
      ],
      tol
    )
    expect(r.x).toBe(103)
  })

  it('runs the guide through every object on the shared axis', () => {
    const r = alignToObjects(
      { x: 201, y: 250 },
      [
        { x: 200, y: 100 },
        { x: 200, y: 700 },
        { x: 400, y: 900 }
      ],
      tol
    )
    expect(r.vertical).toEqual({ at: 200, from: 100, to: 700 })
  })

  it('uses separate tolerances per axis', () => {
    const r = alignToObjects({ x: 108, y: 108 }, [{ x: 100, y: 100 }], { x: 10, y: 5 })
    expect(r.x).toBe(100)
    expect(r.y).toBeNull()
  })
})
