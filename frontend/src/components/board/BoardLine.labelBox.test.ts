import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, nextTick, ref } from 'vue'

import type { BoardObject, ObjectState, PerfometerResult } from '@/types/api'

import BoardLine from './BoardLine.vue'

const perfometer = ref<PerfometerResult | null>({
  label: 'Input bandwidth 93.87 kbit/s / Output bandwidth 38.87 kbit/s',
  rows: [],
  pcts: [5, 2]
})

vi.mock('@/composables/usePerfometer', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/composables/usePerfometer')>()),
  usePerfometer: () => perfometer
}))
vi.mock('@/composables/useMetricUnits', () => ({ useMetricUnits: () => ref({}) }))

const state: ObjectState = {
  object_id: 'line_1',
  type: 'service',
  state: 'OK',
  output: '',
  perf_data: 'in=11733;;;0; out=4858;;;0;',
  acknowledged: false,
  in_downtime: false,
  stale: false
}

const object: BoardObject = {
  id: 'line_1',
  type: 'line',
  x: 0,
  y: 0,
  x2: 400,
  y2: 0,
  line_style: 'arrow_inward',
  host_name: 'web01',
  service_description: 'Interface eth0',
  weathermap_metric: 'in',
  weathermap_metric_out: 'out',
  line_perfdata_label: 'bandwidth',
  url_target: '_blank'
}

// Inside an <svg> like on the board, so the line renders real SVG elements.
const Host = defineComponent({
  render: () => h('svg', [h(BoardLine, { object, state, connectionId: 'c1', editMode: false })])
})

function mountLine() {
  return mount(Host)
}

function boxWidths(wrapper: ReturnType<typeof mountLine>): number[] {
  return wrapper.findAll('g rect').map((r) => Number(r.attributes('width')))
}

// jsdom has no text layout; stand in a fixed 5 px per character.
function fakeTextLength(): void {
  Object.defineProperty(SVGElement.prototype, 'getComputedTextLength', {
    configurable: true,
    value(this: SVGTextElement) {
      return (this.textContent ?? '').length * 5
    }
  })
}

describe('BoardLine – perfdata label box width', () => {
  afterEach(() => {
    Reflect.deleteProperty(SVGElement.prototype, 'getComputedTextLength')
    perfometer.value = {
      label: 'Input bandwidth 93.87 kbit/s / Output bandwidth 38.87 kbit/s',
      rows: [],
      pcts: [5, 2]
    }
  })

  it('fits the box to the measured text plus a small padding', async () => {
    fakeTextLength()
    const wrapper = mountLine()
    await nextTick()
    // "Input bandwidth 93.87 kbit/s" = 28 chars → 140 px + 2 × 6 px padding.
    expect(boxWidths(wrapper)).toEqual([152, 157])
  })

  it('falls back to the character estimate without text layout', async () => {
    const wrapper = mountLine()
    await nextTick()
    // 28 chars × 7 + 14 and 29 chars × 7 + 14.
    expect(boxWidths(wrapper)).toEqual([210, 217])
  })

  it('measures again when the label text changes', async () => {
    fakeTextLength()
    const wrapper = mountLine()
    await nextTick()
    perfometer.value = { label: '5 kbit/s / 2 kbit/s', rows: [], pcts: [5, 2] }
    await nextTick()
    await nextTick()
    // "5 kbit/s" = 8 chars → 40 px + 12 px padding, below the old 40 px floor
    // of the estimate.
    expect(boxWidths(wrapper)).toEqual([52, 52])
  })
})
