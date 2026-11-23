import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { BoardConfig, BoardObject, BoardRead } from '@/types/api'

import { useBoardsStore } from './boards'

const { mockBoardsApi } = vi.hoisted(() => ({
  mockBoardsApi: {
    list: vi.fn(),
    get: vi.fn(),
    autoObjects: vi.fn(),
    create: vi.fn(),
    delete: vi.fn()
  }
}))

vi.mock('@/api/client', () => ({
  boardsApi: mockBoardsApi,
  authApi: {
    login: vi.fn(),
    sso: vi.fn().mockRejectedValue(new Error('no sso')),
    me: vi.fn(),
    refresh: vi.fn(),
    logout: vi.fn()
  },
  settingsApi: { get: vi.fn(), update: vi.fn() },
  connectionsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() }
}))

vi.mock('@/router', () => ({
  default: { push: vi.fn(), currentRoute: { value: { query: {} } } }
}))
vi.mock('@/i18n', () => ({ i18n: { global: { locale: { value: 'en' } } } }))

const sampleBoards: BoardRead[] = [
  {
    name: 'board1',
    alias: 'Board 1',
    background_image: null,
    icon_size: 30,
    connection_id: 'live_1',
    view_type: 'static',
    view: { type: 'static' },
    object_count: 0,
    rotation_interval: 0,
    sort_order: 0,
    click_action: 'link',
    readonly: false,
    show_in_lists: true,
    hover_template: null,
    context_template: null
  }
]

const sampleConfig: BoardConfig = {
  name: 'board1',
  alias: 'Board 1',
  icon_size: 30,
  connection_id: 'live_1',
  rotation_interval: 0,
  sort_order: 0,
  click_action: 'link',
  view: { type: 'static' },
  objects: []
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('useBoardsStore', () => {
  it('starts with empty boards', () => {
    const store = useBoardsStore()
    expect(store.boards).toEqual([])
    expect(store.loading).toBe(false)
    expect(store.error).toBeNull()
  })

  it('fetchBoards() populates boards on success', async () => {
    mockBoardsApi.list.mockResolvedValue(sampleBoards)
    const store = useBoardsStore()
    await store.fetchBoards()
    expect(store.boards).toEqual(sampleBoards)
    expect(store.loading).toBe(false)
    expect(store.error).toBeNull()
  })

  it('fetchBoards() sets error on failure', async () => {
    mockBoardsApi.list.mockRejectedValue(new Error('Network error'))
    const store = useBoardsStore()
    await store.fetchBoards()
    expect(store.error).toBe('Network error')
    expect(store.loading).toBe(false)
    expect(store.boards).toEqual([])
  })

  it('fetchBoard() clears currentBoard immediately', async () => {
    const store = useBoardsStore()
    store.currentBoard = sampleConfig
    mockBoardsApi.get.mockResolvedValue(sampleConfig)

    const fetchPromise = store.fetchBoard('board1')
    expect(store.currentBoard).toBeNull()
    await fetchPromise
    expect(store.currentBoard).toEqual(sampleConfig)
  })

  it('fetchBoard() sets error on failure', async () => {
    mockBoardsApi.get.mockRejectedValue(new Error('Not found'))
    const store = useBoardsStore()
    await store.fetchBoard('nonexistent')
    expect(store.error).toBe('Not found')
    expect(store.currentBoard).toBeNull()
  })

  it('createBoard() appends the new board in place without re-fetching', async () => {
    mockBoardsApi.create.mockResolvedValue(sampleConfig)
    const store = useBoardsStore()
    const result = await store.createBoard('board1', 'Board 1')
    expect(mockBoardsApi.create).toHaveBeenCalled()
    // In-place append: no extra list() round-trip.
    expect(mockBoardsApi.list).not.toHaveBeenCalled()
    expect(store.boards).toHaveLength(1)
    expect(store.boards[0]!.name).toBe('board1')
    expect(result).toEqual(sampleConfig)
  })

  it('deleteBoard() removes the board in place without re-fetching', async () => {
    mockBoardsApi.list.mockResolvedValue(sampleBoards)
    mockBoardsApi.delete.mockResolvedValue(undefined)
    const store = useBoardsStore()
    await store.fetchBoards()
    mockBoardsApi.list.mockClear()

    await store.deleteBoard('board1')
    expect(mockBoardsApi.delete).toHaveBeenCalledWith('board1', expect.any(String))
    // No extra list() round-trip — board is removed in place.
    expect(mockBoardsApi.list).not.toHaveBeenCalled()
    expect(store.boards).toEqual([])
  })
})

describe('fetchBoard() on a worldmap with an automap', () => {
  it('shows a location bundle with the hosts now at its place, once', async () => {
    const stored = {
      id: 'bundle_1',
      type: 'dyngroup' as const,
      x: 0,
      y: 0,
      bundle_kind: 'location' as const,
      bundle_hosts: ['srv1']
    }
    mockBoardsApi.get.mockResolvedValue({
      ...sampleConfig,
      view: { type: 'worldmap', auto_source: 'all_hosts' },
      objects: [stored]
    })
    mockBoardsApi.autoObjects.mockResolvedValue([
      { ...stored, bundle_hosts: ['srv1', 'srv2'] },
      { id: 'auto:srv3', type: 'host', x: 0, y: 0, host_name: 'srv3' }
    ])
    const store = useBoardsStore()
    await store.fetchBoard('board1')
    const objects = store.currentBoard?.objects ?? []
    expect(objects.map((o) => o.id)).toEqual(['bundle_1', 'auto:srv3'])
    expect(objects[0]?.live_bundle_hosts).toEqual(['srv1', 'srv2'])
    // The stored members stay as they are.
    expect(objects[0]?.bundle_hosts).toEqual(['srv1'])
  })
})

describe('refreshAutoObjects()', () => {
  it('brings back the automap after the editor replaced the objects', async () => {
    const marker = {
      id: 'auto:srv3',
      type: 'host',
      x: 0,
      y: 0,
      host_name: 'srv3',
      url_target: '_blank'
    } as const
    mockBoardsApi.autoObjects.mockResolvedValue([marker])
    const store = useBoardsStore()
    store.currentBoard = {
      ...sampleConfig,
      view: { type: 'worldmap', lat: 0, lng: 0, zoom: 3, auto_source: 'all_hosts' },
      objects: [
        marker,
        { id: 'host_1', type: 'host', x: 0, y: 0, host_name: 'web01', url_target: '_blank' }
      ]
    }
    await store.refreshAutoObjects()
    expect(store.currentBoard?.objects.map((o) => o.id)).toEqual(['host_1', 'auto:srv3'])
  })
})

describe('refreshAutoObjects() edge cases', () => {
  const marker = {
    id: 'auto:srv3',
    type: 'host',
    x: 0,
    y: 0,
    host_name: 'srv3',
    url_target: '_blank'
  } as const
  const bundle: BoardObject = {
    id: 'bundle_1',
    type: 'dyngroup',
    x: 0,
    y: 0,
    url_target: '_blank',
    bundle_kind: 'location',
    bundle_hosts: ['srv1']
  }

  function load(objects: BoardObject[]) {
    const store = useBoardsStore()
    store.currentBoard = {
      ...sampleConfig,
      view: { type: 'worldmap', lat: 0, lng: 0, zoom: 3, auto_source: 'all_hosts' },
      objects
    }
    return store
  }

  it('keeps the shown objects when the fetch fails', async () => {
    mockBoardsApi.autoObjects.mockRejectedValue(new Error('livestatus down'))
    const store = load([marker])
    await store.refreshAutoObjects()
    expect(store.currentBoard?.objects.map((o) => o.id)).toEqual(['auto:srv3'])
  })

  it('does not bring back a bundle deleted while the fetch ran', async () => {
    mockBoardsApi.autoObjects.mockResolvedValue([{ ...bundle, bundle_hosts: ['srv1', 'srv2'] }])
    const store = load([])
    await store.refreshAutoObjects()
    expect(store.currentBoard?.objects).toEqual([])
  })

  it('applies only the latest of overlapping refreshes', async () => {
    let first: (v: BoardObject[]) => void = () => {}
    mockBoardsApi.autoObjects
      .mockReturnValueOnce(new Promise<BoardObject[]>((r) => (first = r)))
      .mockResolvedValueOnce([{ ...bundle, bundle_hosts: ['srv1', 'srv4'] }])
    const store = load([bundle])
    const older = store.refreshAutoObjects()
    await store.refreshAutoObjects()
    first([{ ...bundle, bundle_hosts: ['srv1', 'srv2'] }])
    await older
    expect(store.currentBoard?.objects[0]?.live_bundle_hosts).toEqual(['srv1', 'srv4'])
  })

  it('drops live members the backend no longer reports', async () => {
    mockBoardsApi.autoObjects.mockResolvedValue([])
    const store = load([{ ...bundle, live_bundle_hosts: ['srv1', 'srv2'] }])
    await store.refreshAutoObjects()
    expect(store.currentBoard?.objects[0]).not.toHaveProperty('live_bundle_hosts')
  })
})

describe('adoptBoard()', () => {
  it('drops the automap at once when the saved board has none', () => {
    mockBoardsApi.autoObjects.mockReset()
    const store = useBoardsStore()
    const marker: BoardObject = { id: 'auto:srv3', type: 'host', x: 0, y: 0, url_target: '_blank' }
    store.currentBoard = {
      ...sampleConfig,
      view: { type: 'worldmap', lat: 0, lng: 0, zoom: 3, auto_source: 'all_hosts' },
      objects: [marker]
    }
    store.adoptBoard({
      ...sampleConfig,
      view: { type: 'worldmap', lat: 0, lng: 0, zoom: 3, auto_source: null },
      objects: []
    })
    expect(store.currentBoard?.objects).toEqual([])
    expect(mockBoardsApi.autoObjects).not.toHaveBeenCalled()
  })
})
