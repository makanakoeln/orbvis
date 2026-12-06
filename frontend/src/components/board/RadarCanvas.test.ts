import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { ObjectState } from '@/types/api'

import RadarCanvas from './RadarCanvas.vue'

function makeState(overrides: Partial<ObjectState> & { object_id: string }): ObjectState {
  return {
    type: 'host',
    state: 'UP',
    output: '',
    perf_data: '',
    acknowledged: false,
    in_downtime: false,
    stale: false,
    ...overrides
  }
}

const sampleStates: Record<string, ObjectState> = {
  'web-01': makeState({ object_id: 'web-01', state: 'UP', output: 'PING OK' }),
  'db-01;Disk usage': makeState({
    object_id: 'db-01;Disk usage',
    type: 'service',
    state: 'CRITICAL',
    output: 'Disk full'
  }),
  'app-01': makeState({ object_id: 'app-01', state: 'WARNING', output: 'Load high' })
}

describe('RadarCanvas', () => {
  it('renders one card per state, worst state first', () => {
    const wrapper = mount(RadarCanvas, { props: { states: sampleStates } })

    const cards = wrapper.findAll('.orb-radar__card')
    expect(cards).toHaveLength(3)
    // Severity sort: CRITICAL before WARNING before UP.
    expect(cards[0]!.classes()).toContain('orb-radar__card--crit')
    expect(cards[0]!.text()).toContain('db-01 · Disk usage')
    expect(cards[1]!.classes()).toContain('orb-radar__card--warn')
    expect(cards[2]!.classes()).toContain('orb-radar__card--ok')
    expect(wrapper.find('.orb-radar__count').text()).toContain('3 objects')
  })

  it('shows the summary legend with per-state counts', () => {
    const wrapper = mount(RadarCanvas, { props: { states: sampleStates } })

    const legend = wrapper.findAll('.orb-radar__sum').map((s) => s.text())
    expect(legend).toEqual(['1 CRITICAL', '1 WARNING', '1 UP'])
  })

  it('renders the empty state when no objects match', () => {
    const wrapper = mount(RadarCanvas, { props: { states: {} } })

    expect(wrapper.findAll('.orb-radar__card')).toHaveLength(0)
    expect(wrapper.find('.orb-radar__empty').exists()).toBe(true)
    expect(wrapper.text()).toContain('No objects found')
  })

  it('emits object-click with a synthesized board object', async () => {
    const wrapper = mount(RadarCanvas, { props: { states: sampleStates } })

    await wrapper.findAll('.orb-radar__card')[0]!.trigger('click')
    const emitted = wrapper.emitted('object-click')
    expect(emitted).toHaveLength(1)
    expect(emitted![0]![0]).toMatchObject({
      type: 'service',
      host_name: 'db-01',
      service_description: 'Disk usage'
    })
  })
})

describe('RadarCanvas – service states on host cards', () => {
  const summary = { ok: 137, warning: 1, critical: 2, unknown: 0, pending: 0 }
  const states: Record<string, ObjectState> = {
    'web-01': makeState({ object_id: 'web-01', output: 'PING OK', services_summary: summary }),
    'db-01;Disk usage': makeState({
      object_id: 'db-01;Disk usage',
      type: 'service',
      state: 'CRITICAL'
    })
  }

  const counts = (wrapper: ReturnType<typeof mount>) => wrapper.findAll('.orb-radar__service-count')

  it('shows CRIT, WARN, UNKNOWN and OK counts below the host output', () => {
    const wrapper = mount(RadarCanvas, { props: { states, showServiceSummary: true } })
    const cells = counts(wrapper)
    expect(cells.map((c) => c.text())).toEqual(['2', '1', '0', '137'])
    expect(cells.map((c) => c.attributes('title'))).toEqual([
      '2 CRIT',
      '1 WARN',
      '0 UNKNOWN',
      '137 OK'
    ])
    expect(cells[0]!.classes()).toContain('orb-radar__badge--crit')
    expect(cells[2]!.classes()).toContain('orb-radar__service-count--zero')
    // The row follows the output inside the host card.
    const card = wrapper.findAll('.orb-radar__card').find((c) => c.text().includes('web-01'))!
    const children = Array.from(card.element.children).map((e) => e.className)
    expect(children.indexOf('orb-radar__services')).toBeGreaterThan(
      children.findIndex((c) => c.includes('orb-radar__output'))
    )
  })

  it('is off by default', () => {
    const wrapper = mount(RadarCanvas, { props: { states } })
    expect(counts(wrapper)).toHaveLength(0)
  })

  it('is hidden in the compact preview', () => {
    const wrapper = mount(RadarCanvas, {
      props: { states, showServiceSummary: true, compact: true }
    })
    expect(counts(wrapper)).toHaveLength(0)
  })

  it('only appears on host cards', () => {
    const wrapper = mount(RadarCanvas, { props: { states, showServiceSummary: true } })
    expect(wrapper.findAll('.orb-radar__services')).toHaveLength(1)
  })
  describe('sort order', () => {
    const svc = (critical: number, warning: number, unknown: number) => ({
      ok: 10,
      warning,
      critical,
      unknown,
      pending: 0
    })
    const hosts: Record<string, ObjectState> = {
      'host-10': makeState({ object_id: 'host-10', services_summary: svc(0, 0, 0) }),
      'host-2': makeState({ object_id: 'host-2', services_summary: svc(0, 0, 0) }),
      'host-warn': makeState({ object_id: 'host-warn', services_summary: svc(0, 5, 0) }),
      'host-unknown': makeState({ object_id: 'host-unknown', services_summary: svc(0, 0, 3) }),
      'host-crit-1': makeState({ object_id: 'host-crit-1', services_summary: svc(1, 9, 0) }),
      'host-crit-3': makeState({ object_id: 'host-crit-3', services_summary: svc(3, 0, 0) }),
      'host-down': makeState({
        object_id: 'host-down',
        state: 'DOWN',
        services_summary: svc(0, 0, 0)
      })
    }
    const order = (wrapper: ReturnType<typeof mount>) =>
      wrapper.findAll('.orb-radar__card').map((c) => c.find('.orb-radar__name').text())

    it('sorts hosts of the same state by CRIT, WARN and UNKNOWN services, then by name', () => {
      const wrapper = mount(RadarCanvas, { props: { states: hosts, showServiceSummary: true } })
      expect(order(wrapper)).toEqual([
        'host-down',
        'host-crit-3',
        'host-crit-1',
        'host-warn',
        'host-unknown',
        'host-2',
        'host-10'
      ])
    })

    it('ignores the service counts while the option is off', () => {
      const wrapper = mount(RadarCanvas, { props: { states: hosts } })
      expect(order(wrapper)).toEqual([
        'host-down',
        'host-2',
        'host-10',
        'host-crit-1',
        'host-crit-3',
        'host-unknown',
        'host-warn'
      ])
    })
  })
})
