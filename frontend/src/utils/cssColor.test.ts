import { describe, expect, it } from 'vitest'

import { cssColor } from './cssColor'

describe('cssColor', () => {
  it('keeps hex, named, transparent and rgb() colors', () => {
    for (const c of ['#fff', '#11223344', 'red', 'transparent', 'rgba(0, 0, 0, 0.5)']) {
      expect(cssColor(c, 'x')).toBe(c)
    }
  })

  it('falls back for anything that could leave the style attribute or load a resource', () => {
    for (const c of ['red" onmouseover="x', 'red;background:url(y)', 'rgb(0,0,0);x:y', '', null]) {
      expect(cssColor(c, '#000')).toBe('#000')
    }
  })
})
