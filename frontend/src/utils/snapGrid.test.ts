import { describe, expect, it } from 'vitest'

import { GRID_MAJOR_EVERY, SNAP_GRID_SIZES, gridDrawStep } from './snapGrid'

describe('snapGrid', () => {
  it('offers six steps from 1 to 100', () => {
    expect(SNAP_GRID_SIZES).toEqual([1, 5, 10, 20, 50, 100])
  })

  it('draws fine grids at a readable multiple of the step', () => {
    expect(gridDrawStep(1)).toBe(10)
    expect(gridDrawStep(5)).toBe(10)
  })

  it('draws coarse grids at every step', () => {
    for (const step of [10, 20, 50, 100]) expect(gridDrawStep(step)).toBe(step)
  })

  it('keeps every drawn line on a snap position', () => {
    for (const step of SNAP_GRID_SIZES) {
      expect(gridDrawStep(step) % step).toBe(0)
      expect((gridDrawStep(step) * GRID_MAJOR_EVERY) % step).toBe(0)
    }
  })

  it('draws nothing when the grid is off', () => {
    expect(gridDrawStep(0)).toBe(0)
  })
})
