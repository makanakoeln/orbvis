// Snap-grid steps offered in the editor, in board (map) units: the canvas
// coordinate space objects are stored in, so a step lands on the same spot of
// the board on every screen size.
export const SNAP_GRID_SIZES: readonly number[] = [1, 5, 10, 20, 50, 100]

// Drawing a line at every step of a 1-unit grid would paint the canvas solid,
// so the overlay never draws lines closer than this. Every fifth drawn line is
// a stronger major line, as in common diagram editors.
const MIN_DRAWN_SPACING = 10
export const GRID_MAJOR_EVERY = 5

/** Spacing of the drawn minor lines: the snap step, or a multiple of it. */
export function gridDrawStep(snap: number): number {
  if (!(snap > 0)) return 0
  return snap * Math.ceil(MIN_DRAWN_SPACING / snap)
}
