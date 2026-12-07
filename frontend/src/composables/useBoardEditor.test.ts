// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { type Ref, ref } from 'vue'

import { useBoardsStore } from '@/stores/boards'
import type { BoardConfig, BoardObject } from '@/types/api'

import { useBoardEditor } from './useBoardEditor'

const { mockBoardsApi } = vi.hoisted(() => ({
  mockBoardsApi: {
    updateObject: vi.fn().mockResolvedValue({}),
    deleteObject: vi.fn().mockResolvedValue({}),
    addObject: vi.fn(),
    autoObjects: vi.fn().mockResolvedValue([])
  }
}))

vi.mock('@/api/client', () => ({
  boardsApi: mockBoardsApi,
  authApi: { login: vi.fn(), sso: vi.fn(), me: vi.fn(), refresh: vi.fn(), logout: vi.fn() },
  settingsApi: { get: vi.fn(), update: vi.fn() },
  connectionsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() }
}))
vi.mock('@/router', () => ({
  default: { push: vi.fn(), currentRoute: { value: { query: {} } } }
}))
vi.mock('@/i18n', () => ({ i18n: { global: { locale: { value: 'en' } } } }))

function makeObject(o: Partial<BoardObject> & { id: string; type: string }): BoardObject {
  return o as BoardObject
}

// A canvas element whose mouse→board mapping is the identity (rect at origin,
// no native-image dims so the scroll-based branch in _mouseToCanvas applies).
function makeCanvas(): HTMLElement {
  const el = document.createElement('div')
  document.body.appendChild(el)
  el.getBoundingClientRect = () =>
    ({ left: 0, top: 0, width: 1000, height: 1000, right: 1000, bottom: 1000 }) as DOMRect
  return el
}

function mouse(clientX: number, clientY: number): MouseEvent {
  return new MouseEvent('mousedown', { clientX, clientY })
}

describe('useBoardEditor line drag — bound endpoints', () => {
  let mapName: Ref<string>

  beforeEach(() => {
    setActivePinia(createPinia())
    mapName = ref('board1')
    mockBoardsApi.updateObject.mockClear()
  })

  afterEach(() => {
    // End any in-flight drag so the composable tears down its document
    // listeners before the canvas element is removed (avoids a cross-test leak).
    document.dispatchEvent(new MouseEvent('mouseup'))
    document.body.innerHTML = ''
  })

  // Regression: a line bound to an object renders at the object's *live*
  // position (BoardCanvas.boundCoordsFor), but the line's stored x/y is only a
  // bind-time fallback. After the object moves, that stored coordinate is stale.
  // Grabbing the line must seed the drag from the live object, not the stale
  // coordinate, or the endpoint snaps wildly across the canvas.
  function boardWithStaleBoundLine(): BoardConfig {
    const host = makeObject({ id: 'host1', type: 'host', x: 500, y: 400 })
    const line = makeObject({
      id: 'line1',
      type: 'line',
      // Stale bind-time coordinate — the host has since moved to (500, 400).
      x: 200,
      y: 100,
      x2: 700,
      y2: 600,
      start_ref: 'host1',
      end_ref: null
    })
    return { objects: [host, line] } as unknown as BoardConfig
  }

  it('seeds a move drag of a bound line from the live object, not the stale stored coord', () => {
    const store = useBoardsStore()
    store.currentBoard = boardWithStaleBoundLine()
    const editor = useBoardEditor(mapName, async () => {})
    const line = store.currentBoard.objects.find((o) => o.id === 'line1')!

    editor.startLineDrag(mouse(300, 300), line, 'move', makeCanvas())

    const seeded = editor.lineDragPositions['line1']!
    expect(seeded.x).toBe(500) // live host x, not stale 200
    expect(seeded.y).toBe(400) // live host y, not stale 100
  })

  it('keeps the bound endpoint glued to the live object while the line is moved', () => {
    const store = useBoardsStore()
    store.currentBoard = boardWithStaleBoundLine()
    const editor = useBoardEditor(mapName, async () => {})
    const line = store.currentBoard.objects.find((o) => o.id === 'line1')!

    editor.startLineDrag(mouse(300, 300), line, 'move', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 360, clientY: 320 }))

    const dragged = editor.lineDragPositions['line1']!
    // Bound start stays on the host; the free end follows the cursor delta.
    expect(dragged.x).toBe(500)
    expect(dragged.y).toBe(400)
    expect(dragged.x2).toBe(760) // 700 + 60
    expect(dragged.y2).toBe(620) // 600 + 20
  })

  it('seeds a start-handle drag of a bound endpoint from the live object', () => {
    const store = useBoardsStore()
    store.currentBoard = boardWithStaleBoundLine()
    const editor = useBoardEditor(mapName, async () => {})
    const line = store.currentBoard.objects.find((o) => o.id === 'line1')!

    editor.startLineDrag(mouse(300, 300), line, 'start', makeCanvas())

    const seeded = editor.lineDragPositions['line1']!
    expect(seeded.x).toBe(500)
    expect(seeded.y).toBe(400)
  })
})

describe('useBoardEditor line drag — extra bends', () => {
  let mapName: Ref<string>

  beforeEach(() => {
    setActivePinia(createPinia())
    mapName = ref('board1')
    mockBoardsApi.updateObject.mockClear()
  })

  afterEach(() => {
    document.dispatchEvent(new MouseEvent('mouseup'))
    document.body.innerHTML = ''
  })

  // Start (0,0), mid bend (200,200), end (400,0); the end half already has a bend.
  function boardWithBentLine(): BoardConfig {
    const line = makeObject({
      id: 'line1',
      type: 'line',
      x: 0,
      y: 0,
      x2: 400,
      y2: 0,
      mid_x: 200,
      mid_y: 200,
      end_bend_x: 350,
      end_bend_y: 150
    })
    return { objects: [line] } as unknown as BoardConfig
  }

  function setup() {
    const store = useBoardsStore()
    store.currentBoard = boardWithBentLine()
    const editor = useBoardEditor(mapName, async () => {})
    const line = store.currentBoard.objects.find((o) => o.id === 'line1')!
    return { editor, line }
  }

  it('adds a start bend halfway between start and mid bend and moves only that point', () => {
    const { editor, line } = setup()

    editor.startLineDrag(mouse(100, 100), line, 'start_bend', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 70, clientY: 140 }))

    const dragged = editor.lineDragPositions['line1']!
    expect([dragged.start_bend_x, dragged.start_bend_y]).toEqual([70, 140]) // (100,100) − 30 + 40
    expect([dragged.mid_x, dragged.mid_y]).toEqual([200, 200])
    expect([dragged.end_bend_x, dragged.end_bend_y]).toEqual([350, 150])
    expect([dragged.x, dragged.y, dragged.x2, dragged.y2]).toEqual([0, 0, 400, 0])
  })

  it('moves the mid bend and every set extra bend with the line', () => {
    const { editor, line } = setup()

    editor.startLineDrag(mouse(300, 300), line, 'move', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 310, clientY: 320 }))

    const dragged = editor.lineDragPositions['line1']!
    expect([dragged.mid_x, dragged.mid_y]).toEqual([210, 220])
    expect([dragged.end_bend_x, dragged.end_bend_y]).toEqual([360, 170])
    // A bend that was never set stays unset.
    expect([dragged.start_bend_x, dragged.start_bend_y]).toEqual([null, null])
  })

  it('keeps the extra bends when the mid bend is dragged', () => {
    const { editor, line } = setup()

    editor.startLineDrag(mouse(200, 200), line, 'mid', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 200, clientY: 250 }))

    const dragged = editor.lineDragPositions['line1']!
    expect([dragged.mid_x, dragged.mid_y]).toEqual([200, 250])
    expect([dragged.end_bend_x, dragged.end_bend_y]).toEqual([350, 150])
  })

  it('snaps a dragged bend onto an exact right angle and flags the angle hint', () => {
    const { editor, line } = setup()

    // Start bend between start (0,0) and mid (200,200): (4,198) is almost a
    // right angle (start → straight down → across to the mid bend).
    editor.startLineDrag(mouse(100, 100), line, 'start_bend', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 4, clientY: 198 }))

    const dragged = editor.lineDragPositions['line1']!
    expect(dragged.angle_marks).toContainEqual({ at: 'start_bend', angle: 90 })
    const v1 = { x: 0 - dragged.start_bend_x!, y: 0 - dragged.start_bend_y! }
    const v2 = { x: 200 - dragged.start_bend_x!, y: 200 - dragged.start_bend_y! }
    expect(v1.x * v2.x + v1.y * v2.y).toBeCloseTo(0, 0)
  })

  it('judges the right angle as drawn on a canvas stretched more in y than in x', () => {
    const { editor, line } = setup()
    // Board 1000×500 drawn at 1000×1000 px: y is stretched twice as much as x.
    const canvas = makeCanvas()
    canvas.dataset.nativeWidth = '1000'
    canvas.dataset.nativeHeight = '500'

    // Board (100,100) is screen (100,200); drop near the screen right angle
    // between start (0,0) and mid bend (200,400 on screen).
    editor.startLineDrag(mouse(100, 200), line, 'start_bend', canvas)
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 4, clientY: 398 }))

    const dragged = editor.lineDragPositions['line1']!
    expect(dragged.angle_marks).toContainEqual({ at: 'start_bend', angle: 90 })
    const px = dragged.start_bend_x!
    const py = dragged.start_bend_y! * 2
    // Perpendicular on screen (the stored point is rounded to 0.01 units).
    const v1 = { x: -px, y: -py }
    const v2 = { x: 200 - px, y: 400 - py }
    const cos = (v1.x * v2.x + v1.y * v2.y) / (Math.hypot(v1.x, v1.y) * Math.hypot(v2.x, v2.y))
    expect(Math.abs(cos)).toBeLessThan(1e-3)
  })

  it('snaps the mid bend onto the straight run between its neighbours', () => {
    const { editor, line } = setup()

    // Mid neighbours: start (0,0) and the end bend (350,150).
    editor.startLineDrag(mouse(200, 200), line, 'mid', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 175, clientY: 78 }))

    const dragged = editor.lineDragPositions['line1']!
    expect(dragged.angle_marks).toContainEqual({ at: 'mid', angle: 180 })
    // On the line y = 150/350 · x.
    expect(dragged.mid_y!).toBeCloseTo((dragged.mid_x! * 150) / 350, 1)
  })

  it('shows no angle hint for other angles', () => {
    const { editor, line } = setup()

    editor.startLineDrag(mouse(200, 200), line, 'mid', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 200, clientY: 250 }))

    expect(editor.lineDragPositions['line1']!.angle_marks).toEqual([])
  })

  // Start (0,0) → start bend (0,200) → mid (200,200) → end bend (400,100) → end (400,0):
  // the start bend is an exact right angle.
  function boardWithRightAngle() {
    const store = useBoardsStore()
    store.currentBoard = {
      objects: [
        makeObject({
          id: 'line1',
          type: 'line',
          x: 0,
          y: 0,
          x2: 400,
          y2: 0,
          mid_x: 200,
          mid_y: 200,
          start_bend_x: 0,
          start_bend_y: 200,
          end_bend_x: 400,
          end_bend_y: 100
        })
      ]
    } as unknown as BoardConfig
    const editor = useBoardEditor(mapName, async () => {})
    return { editor, line: store.currentBoard.objects[0]! }
  }

  it('also flags the other bends that sit on an exact angle', () => {
    const { editor, line } = boardWithRightAngle()

    // Drag the end bend; the untouched start bend keeps its right angle.
    editor.startLineDrag(mouse(400, 100), line, 'end_bend', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 380, clientY: 120 }))

    expect(editor.lineDragPositions['line1']!.angle_marks).toEqual([
      { at: 'start_bend', angle: 90 }
    ])
  })

  it('drops the hint of a bend whose angle the drag breaks', () => {
    const { editor, line } = boardWithRightAngle()

    // Moving the mid bend down tilts the run from the start bend.
    editor.startLineDrag(mouse(200, 200), line, 'mid', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 200, clientY: 260 }))

    const marks = editor.lineDragPositions['line1']!.angle_marks!
    expect(marks.some((m) => m.at === 'start_bend')).toBe(false)
  })

  it('saves the extra bends when the drag ends', async () => {
    const { editor, line } = setup()

    editor.startLineDrag(mouse(100, 100), line, 'start_bend', makeCanvas())
    document.dispatchEvent(new MouseEvent('mousemove', { clientX: 100, clientY: 150 }))
    document.dispatchEvent(new MouseEvent('mouseup'))
    await Promise.resolve()

    expect(mockBoardsApi.updateObject).toHaveBeenCalledWith(
      'board1',
      'line1',
      expect.objectContaining({
        start_bend_x: 100,
        start_bend_y: 150,
        end_bend_x: 350,
        end_bend_y: 150
      }),
      null
    )
  })
})

describe('useBoardEditor on a location bundle of an automap', () => {
  const stored = makeObject({
    id: 'bundle_1',
    type: 'dyngroup',
    x: 0,
    y: 0,
    lat: 1,
    lng: 2,
    bundle_kind: 'location',
    bundle_hosts: ['srv1'],
    object_filter: 'Filter: name = srv1\n'
  })
  const shown = { ...stored, live_bundle_hosts: ['srv1', 'srv2'] }

  function loadBoard(bundle: BoardObject) {
    const store = useBoardsStore()
    store.currentBoard = {
      name: 'board1',
      alias: 'Board 1',
      view: { type: 'worldmap', auto_source: 'all_hosts' },
      objects: [structuredClone(bundle)]
    } as BoardConfig
    return store
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    mockBoardsApi.updateObject.mockReset()
    mockBoardsApi.addObject.mockReset()
    mockBoardsApi.autoObjects.mockReset().mockResolvedValue([])
  })

  it('shows the hosts at its new place after its position is saved in the dialog', async () => {
    const store = loadBoard(shown)
    mockBoardsApi.updateObject.mockResolvedValue({
      ...stored,
      lat: 5,
      lng: 6,
      label: { text: 'Nord' }
    })
    mockBoardsApi.autoObjects.mockResolvedValue([
      { ...stored, lat: 5, lng: 6, bundle_hosts: ['srv1', 'srv4'] }
    ])
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.updateObjectProperties('bundle_1', { lat: 5, lng: 6, label: { text: 'Nord' } })
    // The old place's members are gone at once, the new ones follow.
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toBeUndefined()
    await vi.waitFor(() =>
      expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toEqual(['srv1', 'srv4'])
    )
    expect(store.currentBoard?.objects[0]?.label).toEqual({ text: 'Nord' })
  })

  it('takes the hosts at its new place when moved', async () => {
    const store = loadBoard(shown)
    mockBoardsApi.updateObject.mockResolvedValue({})
    mockBoardsApi.autoObjects.mockResolvedValue([
      { ...stored, lat: 5, lng: 6, bundle_hosts: ['srv1', 'srv4'] }
    ])
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.moveObjectToLatLng('bundle_1', 5, 6)
    await vi.waitFor(() =>
      expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toEqual(['srv1', 'srv4'])
    )
  })

  it('keeps the automap shown while a new object is saved', async () => {
    const marker = makeObject({ id: 'auto:srv9', type: 'host', x: 0, y: 0, host_name: 'srv9' })
    const store = loadBoard(shown)
    store.currentBoard?.objects.push(marker)
    mockBoardsApi.addObject.mockResolvedValue({ objects: [stored] })
    mockBoardsApi.autoObjects.mockReturnValue(new Promise(() => {}))
    const editor = useBoardEditor(ref('board1'), vi.fn())
    editor.selectObject('bundle_1')
    await editor.duplicateSelected()
    expect(store.currentBoard?.objects.map((o) => o.id)).toEqual(['bundle_1', 'auto:srv9'])
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toEqual(['srv1', 'srv2'])
  })

  it('forgets the members of its old place as soon as it is dragged', async () => {
    const store = loadBoard(shown)
    mockBoardsApi.updateObject.mockResolvedValue({})
    mockBoardsApi.autoObjects.mockReturnValue(new Promise(() => {}))
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.moveObjectToLatLng('bundle_1', 5, 6)
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toBeUndefined()
  })

  it('does not refetch the automap for an edit that cannot change it', async () => {
    const store = loadBoard(shown)
    store.currentBoard?.objects.push(makeObject({ id: 'text_1', type: 'textbox', x: 0, y: 0 }))
    mockBoardsApi.updateObject.mockResolvedValue({ id: 'text_1', type: 'textbox', x: 0, y: 0 })
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.updateObjectProperties('text_1', { label: { text: 'Hi' } })
    expect(mockBoardsApi.autoObjects).not.toHaveBeenCalled()
  })

  it('ignores a refresh for its old place that returns after the move', async () => {
    const store = loadBoard(shown)
    let late: (v: BoardObject[]) => void = () => {}
    mockBoardsApi.autoObjects
      .mockReturnValueOnce(new Promise<BoardObject[]>((r) => (late = r)))
      .mockReturnValue(new Promise(() => {}))
    const inFlight = store.refreshAutoObjects()
    let saved: (v: object) => void = () => {}
    mockBoardsApi.updateObject.mockReturnValue(new Promise((r) => (saved = r)))
    const editor = useBoardEditor(ref('board1'), vi.fn())
    const move = editor.moveObjectToLatLng('bundle_1', 5, 6)
    // The old refresh returns while the move is still being saved.
    late([{ ...stored, bundle_hosts: ['srv1', 'srv2'] }])
    await inFlight
    saved({})
    await move
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toBeUndefined()
  })

  it('forgets its members when the precision changes', async () => {
    const store = loadBoard(shown)
    mockBoardsApi.updateObject.mockResolvedValue({ ...stored, bundle_precision: 2 })
    mockBoardsApi.autoObjects.mockReturnValue(new Promise(() => {}))
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.updateObjectProperties('bundle_1', { bundle_precision: 2 })
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toBeUndefined()
  })

  it('does not refetch the automap for a label change on a host', async () => {
    const store = loadBoard(shown)
    const host = makeObject({ id: 'host_1', type: 'host', x: 0, y: 0, host_name: 'web01' })
    store.currentBoard?.objects.push(host)
    mockBoardsApi.updateObject.mockResolvedValue({ ...host, label: { text: 'Web' } })
    const editor = useBoardEditor(ref('board1'), vi.fn())
    await editor.updateObjectProperties('host_1', { label: { text: 'Web' } })
    expect(mockBoardsApi.autoObjects).not.toHaveBeenCalled()
  })

  it('stores a copy with its own members only', async () => {
    loadBoard(shown)
    mockBoardsApi.addObject.mockResolvedValue({ objects: [] })
    const editor = useBoardEditor(ref('board1'), vi.fn())
    editor.selectObject('bundle_1')
    await editor.duplicateSelected()
    const copy = mockBoardsApi.addObject.mock.calls[0]?.[1] as BoardObject
    expect(copy.bundle_hosts).toEqual(['srv1'])
    expect(copy).not.toHaveProperty('live_bundle_hosts')
  })
})
