import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { BoardObject, ObjectState } from '@/types/api'

import BoardLine from './BoardLine.vue'

function makeLineObject(overrides: Partial<BoardObject> = {}): BoardObject {
  return {
    id: 'line_1',
    type: 'line',
    x: 100,
    y: 100,
    x2: 250,
    y2: 100,
    line_style: 'plain',
    label: { show: false, x: 0, y: 0, size: 10, color: '#fff', background: 'transparent' },
    url_target: '_blank',
    z: 1,
    ...overrides
  }
}

const noState: ObjectState = {
  object_id: 'line_1',
  type: 'host',
  state: 'UP',
  output: '',
  perf_data: '',
  acknowledged: false,
  in_downtime: false,
  stale: false
}

// A weather-coloured line is the orthogonal `line_weather_color: true` flag,
// independent of the chosen shape. The directional in→out gradient only
// renders when a *second* outbound metric is configured — with only one
// metric, the line uses a solid color (previously a hardcoded 0%→60% opacity
// fade made the right half look broken).
const weatherProps = {
  line_style: 'arrow_inward' as const,
  line_weather_color: true,
  host_name: 'h',
  service_description: 's',
  weathermap_metric: 'in',
  weathermap_metric_out: 'out'
}

describe('BoardLine – weather-color gradient', () => {
  it('renders a <defs> linearGradient when both in/out metrics are configured', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject(weatherProps),
        state: noState,
        editMode: false
      }
    })
    expect(wrapper.find('defs').exists()).toBe(true)
    expect(wrapper.find('linearGradient').exists()).toBe(true)
  })

  it('uses gradientUnits="userSpaceOnUse" (not objectBoundingBox)', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject(weatherProps),
        state: noState,
        editMode: false
      }
    })
    const grad = wrapper.find('linearGradient')
    expect(grad.attributes('gradientunits')).toBe('userSpaceOnUse')
  })

  it('binds gradient x1/y1/x2/y2 to line start/end coordinates', () => {
    const obj = makeLineObject({ ...weatherProps, x: 50, y: 80, x2: 300, y2: 200 })
    const wrapper = mount(BoardLine, {
      props: { object: obj, state: noState, editMode: false }
    })
    const grad = wrapper.find('linearGradient')
    expect(grad.attributes('x1')).toBe('50')
    expect(grad.attributes('y1')).toBe('80')
    expect(grad.attributes('x2')).toBe('300')
    expect(grad.attributes('y2')).toBe('200')
  })

  it('gradient id matches the stroke url() reference', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject(weatherProps),
        state: noState,
        editMode: false
      }
    })
    const gradId = wrapper.find('linearGradient').attributes('id')
    const lineStroke = wrapper
      .findAll('polyline')
      .find((l) => l.attributes('stroke')?.startsWith('url('))
    expect(lineStroke).toBeDefined()
    expect(lineStroke!.attributes('stroke')).toBe(`url(#${gradId})`)
  })

  it('does not render a <defs> for non-weather-coloured lines', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'plain' }),
        state: noState,
        editMode: false
      }
    })
    expect(wrapper.find('defs').exists()).toBe(false)
  })

  it('falls back to a solid stroke when only the inbound metric is set', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({
          line_style: 'arrow_inward',
          line_weather_color: true,
          host_name: 'h',
          service_description: 's',
          weathermap_metric: 'in'
        }),
        state: noState,
        editMode: false
      }
    })
    expect(wrapper.find('linearGradient').exists()).toBe(false)
    const stroked = wrapper.findAll('line').find((l) => l.attributes('stroke')?.startsWith('url('))
    expect(stroked).toBeUndefined()
  })
})

describe('BoardLine – styling regressions', () => {
  it('plain lines do not render a dot at the endpoint', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'plain' }),
        state: noState,
        editMode: false
      }
    })
    // Only the invisible hit-area + the visible stroke are expected; no
    // decorative <circle> at the endpoint.
    expect(wrapper.findAll('circle').length).toBe(0)
  })

  it('dashed line scales stroke-dasharray with line_width', () => {
    const thin = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'dashed', line_width: 2 }),
        state: noState,
        editMode: false
      }
    })
    const thick = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'dashed', line_width: 15 }),
        state: noState,
        editMode: false
      }
    })
    const thinDash = thin.findAll('polyline').at(-1)!.attributes('stroke-dasharray')
    const thickDash = thick.findAll('polyline').at(-1)!.attributes('stroke-dasharray')
    expect(thinDash).toBeDefined()
    expect(thickDash).toBeDefined()
    // First number of "<gap> <dash>"
    const thinFirst = parseFloat(thinDash!.split(' ')[0] ?? '')
    const thickFirst = parseFloat(thickDash!.split(' ')[0] ?? '')
    expect(thickFirst).toBeGreaterThan(thinFirst)
  })

  it('arrow_end shortens the stroke so the cap sits behind the arrow tip', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({
          line_style: 'arrow_end',
          line_width: 15,
          x: 0,
          y: 0,
          x2: 200,
          y2: 0
        }),
        state: noState,
        editMode: false
      }
    })
    // The visible stroke is now a <polyline>; its last point is the end.
    const visibleLine = wrapper.findAll('polyline').at(-1)!
    const pts = visibleLine.attributes('points')!.trim().split(/\s+/)
    const x2 = parseFloat(pts.at(-1)?.split(',')[0] ?? '')
    // Stroke must end before the arrow tip (x=200).
    expect(x2).toBeLessThan(200)
    // Arrow polygon's first vertex is the tip — should still anchor at x=200.
    const polygon = wrapper.find('polygon')
    expect(polygon.exists()).toBe(true)
    const tip = polygon.attributes('points')!.split(' ')[0] ?? ''
    expect(parseFloat(tip.split(',')[0] ?? '')).toBe(200)
  })

  it('arrow_inward (middle) arrows scale with line_width', () => {
    const thin = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'arrow_inward', line_width: 2 }),
        state: noState,
        editMode: false
      }
    })
    const thick = mount(BoardLine, {
      props: {
        object: makeLineObject({ line_style: 'arrow_inward', line_width: 15 }),
        state: noState,
        editMode: false
      }
    })
    // Both render the two midpoint triangles.
    expect(thin.findAll('polygon').length).toBeGreaterThanOrEqual(2)
    expect(thick.findAll('polygon').length).toBeGreaterThanOrEqual(2)
    // The right triangle's points string encodes a base offset perpendicular
    // to the line — at width=15 the triangle is geometrically larger.
    // length ≥ 2 asserted above
    const thinPoly = thin.findAll('polygon')[0]!.attributes('points')!
    const thickPoly = thick.findAll('polygon')[0]!.attributes('points')!
    // Compare the spread between the three vertices' x coordinates.
    const xs = (s: string) => s.split(' ').map((p) => parseFloat(p.split(',')[0] ?? ''))
    const span = (s: string) => Math.max(...xs(s)) - Math.min(...xs(s))
    expect(span(thickPoly)).toBeGreaterThan(span(thinPoly))
  })
})

describe('BoardLine – bend (explicit midpoint)', () => {
  it('routes the stroke through the bend point when mid_x/mid_y are set', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ x: 0, y: 0, x2: 200, y2: 0, mid_x: 100, mid_y: 80 }),
        state: noState,
        editMode: false
      }
    })
    const fill = wrapper.findAll('polyline').at(-1)!
    const pts = fill.attributes('points')!.trim().split(/\s+/)
    // start, bend, end — the bend is the middle vertex.
    expect(pts.length).toBe(3)
    expect(pts[1]).toBe('100,80')
  })

  it('keeps a straight two-point stroke when no bend is set', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ x: 0, y: 0, x2: 200, y2: 0 }),
        state: noState,
        editMode: false
      }
    })
    const fill = wrapper.findAll('polyline').at(-1)!
    expect(fill.attributes('points')!.trim().split(/\s+/).length).toBe(2)
  })

  it('shows three drag handles in edit mode (start, end, bend)', () => {
    const wrapper = mount(BoardLine, {
      props: { object: makeLineObject(), state: noState, editMode: true }
    })
    expect(wrapper.findAll('circle').length).toBe(3)
  })
})

describe('BoardLine – extra bends', () => {
  // Start (0,0), mid bend (200,200), end (400,0).
  const bent = { x: 0, y: 0, x2: 400, y2: 0, mid_x: 200, mid_y: 200 }

  function points(wrapper: ReturnType<typeof mount>): string[] {
    return wrapper.findAll('polyline').at(-1)!.attributes('points')!.trim().split(/\s+/)
  }

  it('routes the stroke start → start bend → mid → end bend → end', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({
          ...bent,
          start_bend_x: 0,
          start_bend_y: 200,
          end_bend_x: 400,
          end_bend_y: 200
        }),
        state: noState,
        editMode: false
      }
    })
    expect(points(wrapper)).toEqual(['0,0', '0,200', '200,200', '400,200', '400,0'])
  })

  it('draws a single extra bend on its own half only', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ ...bent, end_bend_x: 400, end_bend_y: 200 }),
        state: noState,
        editMode: false
      }
    })
    expect(points(wrapper)).toEqual(['0,0', '200,200', '400,200', '400,0'])
  })

  it('ignores extra bends while the line has no mid bend', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ x: 0, y: 0, x2: 400, y2: 0, start_bend_x: 0, start_bend_y: 200 }),
        state: noState,
        editMode: false
      }
    })
    expect(points(wrapper)).toEqual(['0,0', '400,0'])
  })

  it('aims the end arrow along the segment from the end bend', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({
          ...bent,
          end_bend_x: 400,
          end_bend_y: 200,
          line_style: 'arrow_end'
        }),
        state: noState,
        editMode: false
      }
    })
    // The segment from (400,200) to (400,0) points straight up: both base
    // corners of the arrowhead sit below its tip, left and right of x = 400.
    const [tip, b1, b2] = wrapper
      .find('polygon')
      .attributes('points')!
      .trim()
      .split(/\s+/)
      .map((p) => p.split(',').map(Number))
    expect(tip).toEqual([400, 0])
    expect(b1![1]).toBeGreaterThan(0)
    expect(b2![1]).toBeGreaterThan(0)
    expect(b1![0]! + b2![0]!).toBeCloseTo(800)
  })

  it('runs the inward half-lines through the extra bends', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({
          ...bent,
          start_bend_x: 0,
          start_bend_y: 200,
          line_style: 'arrow_inward'
        }),
        state: noState,
        editMode: false
      }
    })
    const halves = wrapper
      .findAll('polyline')
      .slice(1)
      .map((p) => p.attributes('points')!.trim().split(/\s+/))
    expect(halves[0]!.slice(0, 2)).toEqual(['0,0', '0,200'])
    expect(halves[1]![0]).toBe('400,0')
  })

  function angleMark(angle: 90 | 180) {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject(bent),
        state: noState,
        editMode: true,
        dragCoords: { ...bent, angle_marks: [{ at: 'mid', angle }] }
      }
    })
    return wrapper.find('path.orb-line__angle-mark')
  }

  it('draws a small square at a bend snapped to a right angle', () => {
    // Mid (200,200) between start (0,0) and end (400,0): 28 px toward each.
    const d = angleMark(90).attributes('d')!
    expect(d.startsWith('M200,200 L')).toBe(true)
    expect(d.endsWith('Z')).toBe(true)
    expect(d).not.toContain('A')
  })

  it('draws a half circle at a bend snapped to a straight run', () => {
    expect(angleMark(180).attributes('d')).toContain(' A28,28 0 0 1 ')
  })

  it('draws one hint per bend on an exact angle', () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ ...bent, start_bend_x: 0, start_bend_y: 200 }),
        state: noState,
        editMode: true,
        dragCoords: {
          ...bent,
          start_bend_x: 0,
          start_bend_y: 200,
          angle_marks: [
            { at: 'start_bend', angle: 90 },
            { at: 'mid', angle: 180 }
          ]
        }
      }
    })
    const marks = wrapper.findAll('path.orb-line__angle-mark').map((m) => m.attributes('d')!)
    expect(marks).toHaveLength(2)
    expect(marks[0]!.startsWith('M0,200 L')).toBe(true)
  })

  it('draws no angle hint while the bend is not snapped', () => {
    const wrapper = mount(BoardLine, {
      props: { object: makeLineObject(bent), state: noState, editMode: true, dragCoords: bent }
    })
    expect(wrapper.find('path.orb-line__angle-mark').exists()).toBe(false)
  })

  it('offers no extra bend handles on a straight line', () => {
    const wrapper = mount(BoardLine, {
      props: { object: makeLineObject(), state: noState, editMode: true }
    })
    expect(wrapper.findAll('circle[data-bend]').length).toBe(0)
  })

  it('offers a hollow handle per half once the line has a mid bend', async () => {
    const wrapper = mount(BoardLine, {
      props: {
        object: makeLineObject({ ...bent, end_bend_x: 350, end_bend_y: 150 }),
        state: noState,
        editMode: true
      }
    })
    const handles = wrapper.findAll('circle[data-bend]')
    expect(handles.map((h) => h.attributes('data-bend'))).toEqual(['start_bend', 'end_bend'])
    // Unset: hollow, halfway between start and mid bend. Set: filled, on the bend.
    expect([handles[0]!.attributes('cx'), handles[0]!.attributes('cy')]).toEqual(['100', '100'])
    expect(handles[0]!.attributes('fill')).toBe('white')
    expect([handles[1]!.attributes('cx'), handles[1]!.attributes('cy')]).toEqual(['350', '150'])
    expect(handles[1]!.attributes('fill')).toBe('#3b82f6')

    await handles[0]!.trigger('mousedown')
    expect(wrapper.emitted('line-drag-start')![0]![1]).toBe('start_bend')
  })
})

describe('BoardLine – caption', () => {
  const labelCfg = { x: 0, y: 0, size: 10, color: '#fff', background: 'transparent' }

  function caption(
    object: BoardObject,
    labelOptions?: { show: boolean | null; template: string | null }
  ) {
    const state = { ...noState, labels: { SSB: '12-4' } }
    const wrapper = mount(BoardLine, {
      props: { object, state, editMode: false, ...(labelOptions ? { labelOptions } : {}) }
    })
    return wrapper.findAll('text').map((t) => t.text())
  }

  it('renders the label template for a line without its own text', () => {
    const obj = makeLineObject({ label: { ...labelCfg, show: true } })
    expect(caption(obj, { show: null, template: 'SSB {{label:SSB}}' })).toContain('SSB 12-4')
  })

  it('keeps the line text over the template', () => {
    const obj = makeLineObject({ label: { ...labelCfg, show: true, text: 'Uplink' } })
    expect(caption(obj, { show: null, template: 'SSB {{label:SSB}}' })).toEqual(['Uplink'])
  })

  it('shows the line text without board options', () => {
    const obj = makeLineObject({ label: { ...labelCfg, show: true, text: 'Uplink' } })
    expect(caption(obj)).toEqual(['Uplink'])
  })

  it('hides the caption when the board override says never', () => {
    const obj = makeLineObject({ label: { ...labelCfg, show: true, text: 'Uplink' } })
    expect(caption(obj, { show: false, template: null })).toEqual([])
  })
})
