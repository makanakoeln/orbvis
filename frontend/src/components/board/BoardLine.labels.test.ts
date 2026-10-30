import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import type { BoardObject, ObjectState, PerfometerResult } from '@/types/api'

import BoardLine from './BoardLine.vue'

// The perfometer the backend computes for a Linux interface check.
const { perfometer } = vi.hoisted(() => ({
  perfometer: {
    value: {
      label: 'Input bandwidth 93.87 kbit/s / Output bandwidth 38.87 kbit/s',
      rows: [],
      pcts: [5, 2],
      values: ['93.87 kbit/s', '38.87 kbit/s']
    } as PerfometerResult | null
  }
}))

vi.mock('@/composables/usePerfometer', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/composables/usePerfometer')>()),
  usePerfometer: () => ref(perfometer.value)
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

function labels(overrides: Partial<BoardObject>): string[] {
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
    url_target: '_blank',
    ...overrides
  }
  const wrapper = mount(BoardLine, {
    props: { object, state, connectionId: 'c1', editMode: false }
  })
  return wrapper.findAll('text').map((t) => t.text())
}

describe('BoardLine – perfdata labels', () => {
  it('keeps the Checkmk metric titles by default', () => {
    expect(labels({})).toEqual(['Input bandwidth 93.87 kbit/s', 'Output bandwidth 38.87 kbit/s'])
  })

  it('shows only the values when metric names are hidden', () => {
    expect(labels({ line_label_hide_metric: true })).toEqual(['93.87 kbit/s', '38.87 kbit/s'])
  })

  it('keeps the percentage when metric names are hidden', () => {
    expect(labels({ line_label_hide_metric: true, line_perfdata_label: 'both' })).toEqual([
      '93.87 kbit/s (5%)',
      '38.87 kbit/s (2%)'
    ])
  })

  it('leaves the percent-only label unchanged', () => {
    expect(labels({ line_label_hide_metric: true, line_perfdata_label: 'percent' })).toEqual([
      '5%',
      '2%'
    ])
  })

  it('hides the title of metrics other than interface traffic', () => {
    perfometer.value = {
      label: 'RAM usage 53.88 %',
      rows: [],
      pcts: [53.88],
      values: ['53.88 %']
    }
    expect(labels({ line_label_hide_metric: true, weathermap_metric_out: null })).toContain(
      '53.88 %'
    )
  })
})
