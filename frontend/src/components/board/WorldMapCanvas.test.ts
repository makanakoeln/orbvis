import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { useAuthStore } from '@/stores/auth'
import type { BoardConfig, BoardObject, ObjectState } from '@/types/api'

import WorldMapCanvas from './WorldMapCanvas.vue'

// Minimal Leaflet stand-in covering exactly what WorldMapCanvas touches during
// mount (L.map / tileLayer / divIcon / marker + syncMarkers/syncLines) and
// unmount (map.remove). jsdom has no real layout, so nothing renders for real.
const leaflet = vi.hoisted(() => {
  const mapStub = {
    on: vi.fn(),
    remove: vi.fn(),
    getPane: vi.fn(() => undefined),
    fitBounds: vi.fn(),
    getCenter: vi.fn(() => {
      const center = { lat: 51, lng: 10 }
      return { ...center, wrap: () => center }
    }),
    getZoom: vi.fn(() => 5),
    setView: vi.fn(),
    invalidateSize: vi.fn(),
    boxZoom: { disable: vi.fn() },
    dragging: { enable: vi.fn(), disable: vi.fn() },
    mouseEventToContainerPoint: vi.fn(() => ({ x: 0, y: 0 })),
    latLngToContainerPoint: vi.fn(() => ({ x: 0, y: 0, distanceTo: () => 0 })),
    containerPointToLatLng: vi.fn(() => ({ lat: 0, lng: 0 }))
  }
  const makeMarker = () => ({
    on: vi.fn(),
    addTo: vi.fn().mockReturnThis(),
    remove: vi.fn(),
    setLatLng: vi.fn(),
    setIcon: vi.fn(),
    setZIndexOffset: vi.fn(),
    setOpacity: vi.fn(),
    getLatLng: vi.fn(() => ({ lat: 0, lng: 0 })),
    getElement: vi.fn(() => null),
    dragging: { enable: vi.fn(), disable: vi.fn() }
  })
  const makePolyline = () => ({
    on: vi.fn(),
    addTo: vi.fn().mockReturnThis(),
    remove: vi.fn(),
    setLatLngs: vi.fn(),
    setStyle: vi.fn(),
    bringToFront: vi.fn(),
    getElement: vi.fn(() => null)
  })
  const makeTileLayer = () => ({
    addTo: vi.fn().mockReturnThis(),
    remove: vi.fn(),
    setUrl: vi.fn()
  })
  const L = {
    map: vi.fn(() => mapStub),
    tileLayer: vi.fn(makeTileLayer),
    marker: vi.fn(makeMarker),
    polyline: vi.fn((_latlngs: [number, number][], _opts?: object) => makePolyline()),
    divIcon: vi.fn((opts: { html?: string }) => opts),
    point: vi.fn((x: number, y: number) => ({ x, y, distanceTo: () => 0 })),
    latLngBounds: vi.fn((pts: unknown) => pts),
    DomEvent: { stopPropagation: vi.fn(), preventDefault: vi.fn() }
  }
  return { L, mapStub }
})

vi.mock('leaflet', () => ({ default: leaflet.L }))

vi.mock('@/api/client', () => ({
  ACCESS_TOKEN_KEY: 'orbvis_access_token',
  ApiError: class ApiError extends Error {},
  authApi: {
    streamTicket: vi.fn().mockResolvedValue({ ticket: 'tile-ticket', expires_in: 300 }),
    login: vi.fn(),
    logout: vi.fn(),
    refresh: vi.fn(),
    me: vi.fn(),
    sso: vi.fn().mockRejectedValue(new Error('no sso'))
  },
  settingsApi: { get: vi.fn(), update: vi.fn() },
  systemSettingsApi: { get: vi.fn(), update: vi.fn() }
}))

const sampleConfig = (): BoardConfig => ({
  name: 'geo',
  alias: 'Geo',
  icon_size: 30,
  connection_id: 'test',
  rotation_interval: 0,
  sort_order: 0,
  click_action: 'link',
  view: { type: 'worldmap', lat: 51, lng: 10, zoom: 5 },
  objects: [
    {
      id: 'h1',
      type: 'host',
      x: 0,
      y: 0,
      lat: 52.52,
      lng: 13.405,
      host_name: 'berlin-host',
      url_target: '_blank',
      z: 1
    }
  ]
})

const sampleStates: Record<string, ObjectState> = {
  h1: {
    object_id: 'h1',
    type: 'host',
    state: 'UP',
    output: 'PING OK',
    perf_data: '',
    acknowledged: false,
    in_downtime: false,
    stale: false
  }
}

const baseProps = {
  config: sampleConfig(),
  states: sampleStates,
  editMode: false,
  placing: false,
  selectedObjectId: null
}

describe('WorldMapCanvas', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      }
    )
  })

  it('mounts a Leaflet map and creates one marker per geo object', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.accessToken = 'token'

    const wrapper = mount(WorldMapCanvas, {
      props: { ...baseProps, config: sampleConfig() },
      global: { plugins: [pinia] }
    })
    await flushPromises()

    expect(wrapper.find('.orb-worldmap__map').exists()).toBe(true)
    expect(leaflet.L.map).toHaveBeenCalledTimes(1)
    expect(leaflet.L.tileLayer).toHaveBeenCalled()
    expect(leaflet.L.marker).toHaveBeenCalledTimes(1)
    expect(leaflet.L.marker).toHaveBeenCalledWith([52.52, 13.405], expect.anything())
    // The marker's divIcon HTML carries the object id the action bar anchors on.
    const iconHtml = leaflet.L.divIcon.mock.calls.map((c) => c[0]?.html ?? '').join('')
    expect(iconHtml).toContain('data-object-id="h1"')

    wrapper.unmount()
    expect(leaflet.mapStub.remove).toHaveBeenCalledTimes(1)
  })

  async function markerHtml(config: BoardConfig, states = sampleStates): Promise<string> {
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().accessToken = 'token'
    const wrapper = mount(WorldMapCanvas, {
      props: { ...baseProps, config, states },
      global: { plugins: [pinia] }
    })
    await flushPromises()
    const html = leaflet.L.divIcon.mock.calls.map((c) => c[0]?.html ?? '').join('')
    wrapper.unmount()
    return html
  }

  it('captions a marker without label config with its name', async () => {
    expect(await markerHtml(sampleConfig())).toContain('berlin-host')
  })

  it('hides marker captions when the board override says never', async () => {
    const config = { ...sampleConfig(), label_show_override: false }
    expect(await markerHtml(config)).not.toContain('berlin-host')
  })

  it('captions markers with the escaped board label template', async () => {
    const config = { ...sampleConfig(), label_template: '{{host}} @ {{label:rack}}' }
    const h1 = sampleStates.h1!
    const html = await markerHtml(config, { h1: { ...h1, labels: { rack: '<b>R12</b>' } } })
    expect(html).toContain('berlin-host @ &lt;b&gt;R12&lt;/b&gt;')
  })

  it('keeps stored style values and ids inside their marker attributes', async () => {
    const payload = 'red" onmouseover="alert(1)'
    const base = sampleConfig().objects[0]!
    const config: BoardConfig = {
      ...sampleConfig(),
      objects: [
        {
          ...base,
          id: 'h1" onclick="alert(1)',
          label: { show: true, x: 0, y: 0, size: 11, color: payload, background: payload }
        },
        {
          ...base,
          id: 't1',
          type: 'textbox',
          host_name: '',
          textbox_background: payload,
          textbox_border: payload,
          label: { show: true, x: 0, y: 0, size: 11, color: payload, background: 'transparent' }
        }
      ]
    }
    const doc = new DOMParser().parseFromString(await markerHtml(config), 'text/html')
    expect(doc.querySelectorAll('[onmouseover], [onclick]')).toHaveLength(0)
    expect(doc.querySelector('[data-object-id]')?.getAttribute('data-object-id')).toBe(
      'h1" onclick="alert(1)'
    )
  })

  it('unmounts cleanly even before the async mount setup resolved', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)

    const wrapper = mount(WorldMapCanvas, {
      props: { ...baseProps, config: sampleConfig() },
      global: { plugins: [pinia] }
    })
    wrapper.unmount()
    await flushPromises()
    expect(wrapper.exists()).toBe(false)
  })
})

describe('WorldMapCanvas with a bundled host', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      }
    )
  })

  const bundle: BoardObject = {
    id: 'bundle_1',
    type: 'dyngroup',
    x: 0,
    y: 0,
    lat: 50,
    lng: 8,
    bundle_kind: 'static',
    bundle_hosts: ['berlin-host'],
    url_target: '_blank'
  }

  function line(extra: Partial<BoardObject>): BoardObject {
    return {
      id: 'line_1',
      type: 'line',
      x: 0,
      y: 0,
      lat: 40,
      lng: 2,
      lat2: 52.52,
      lng2: 13.405,
      url_target: '_blank',
      ...extra
    }
  }

  async function render(objects: BoardObject[], editMode = true) {
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().accessToken = 'token'
    const config = { ...sampleConfig(), objects }
    const wrapper = mount(WorldMapCanvas, {
      props: { ...baseProps, config, editMode },
      global: { plugins: [pinia] }
    })
    await flushPromises()
    const lines = leaflet.L.polyline.mock.calls.map((c) => c[0])
    const html = leaflet.L.divIcon.mock.calls.map((c) => c[0]?.html ?? '').join('')
    wrapper.unmount()
    return { lines, html }
  }

  it('ends a line bound to the host at the bundle standing in for it', async () => {
    const host = sampleConfig().objects[0]!
    const { lines, html } = await render([host, bundle, line({ end_ref: 'h1' })])
    expect(lines).toContainEqual([
      [40, 2],
      [50, 8]
    ])
    expect(html).not.toContain('data-object-id="h1"')
    expect(html).toContain('data-object-id="bundle_1"')
  })

  it('ends a line bound to an automap host that joined a bundle at the bundle', async () => {
    const located = { ...bundle, bundle_kind: 'location' as const, bundle_hosts: ['srv1'] }
    const { lines } = await render([
      { ...located, live_bundle_hosts: ['srv1', 'srv2'] },
      line({ end_ref: 'auto:srv2' })
    ])
    expect(lines).toContainEqual([
      [40, 2],
      [50, 8]
    ])
  })

  it('draws a line whose two ends are in the same bundle only in the editor', async () => {
    const host = sampleConfig().objects[0]!
    const host2 = { ...host, id: 'h2', host_name: 'hamburg-host' }
    const both = { ...bundle, bundle_hosts: ['berlin-host', 'hamburg-host'] }
    const objects = [host, host2, both, line({ start_ref: 'h1', end_ref: 'h2' })]
    expect((await render(objects, false)).lines).toEqual([])
    vi.clearAllMocks()
    expect((await render(objects, true)).lines).toContainEqual([
      [50, 8],
      [50, 8]
    ])
  })
})
