import { defineStore } from 'pinia'
import { ref } from 'vue'

import { boardsApi } from '@/api/client'
import type {
  BoardBulkDeleteResult,
  BoardBulkEditResult,
  BoardConfig,
  BoardObject,
  BoardRead,
  RenderMode
} from '@/types/api'

import { useAuthStore } from './auth'

// Ids of the automap's transient host markers (backend ``_AUTO_PREFIX``).
export const AUTO_PREFIX = 'auto:'

function sameHosts(a: string[] | null | undefined, b: string[] | null | undefined): boolean {
  if (a == null || b == null) return (a == null) === (b == null)
  return a.length === b.length && a.every((h, i) => h === b[i])
}

function hasAutomap(cfg: BoardConfig | null): boolean {
  return cfg?.view?.type === 'worldmap' && !!cfg.view.auto_source
}

/** Whether a stored object decides which automap markers show: its host's
 * marker is left out, as are the members of a bundle. */
export function shapesAutomap(o: BoardObject): boolean {
  return o.type === 'host' || !!o.bundle_kind
}

// The fields of a stored object that decide which automap markers show and
// which hosts a location bundle holds.
const AUTOMAP_FIELDS = [
  'host_name',
  'lat',
  'lng',
  'bundle_kind',
  'bundle_hosts',
  'bundle_precision'
] as const

/** Whether an edit from ``before`` to ``after`` can change the automap. */
export function changesAutomap(before: BoardObject, after: BoardObject): boolean {
  if (!shapesAutomap(before) && !shapesAutomap(after)) return false
  return AUTOMAP_FIELDS.some((k) => JSON.stringify(before[k]) !== JSON.stringify(after[k]))
}

function automapSource(cfg: BoardConfig | null): string {
  const v = cfg?.view?.type === 'worldmap' ? cfg.view : null
  return JSON.stringify([cfg?.connection_id, v?.auto_source, v?.auto_filter_value])
}

export const useBoardsStore = defineStore('boards', () => {
  const boards = ref<BoardRead[]>([])
  const currentBoard = ref<BoardConfig | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  function token(): string {
    return useAuthStore().accessToken ?? ''
  }

  async function fetchBoards() {
    loading.value = true
    error.value = null
    try {
      boards.value = await boardsApi.list(token())
    } catch (e: unknown) {
      error.value = e instanceof Error ? e.message : 'Failed to load boards'
    } finally {
      loading.value = false
    }
  }

  // Worldmap boards with auto_source show transient objects on top of the
  // stored set: automap hosts (``auto:`` ids), and location bundles learn the
  // hosts now at their place (``live_bundle_hosts``). Merged here (not in the
  // editor) so the canvas, drawer and live updates all see one object list.
  // Returns null when the transient objects could not be fetched.
  async function withAutoObjects(cfg: BoardConfig): Promise<BoardObject[] | null> {
    const wv = cfg.view?.type === 'worldmap' ? cfg.view : null
    let auto: BoardObject[] = []
    if (wv?.auto_source) {
      try {
        auto = await boardsApi.autoObjects(cfg.name, token())
      } catch {
        return null
      }
    }
    // Read the stored set only now, so edits made meanwhile are kept.
    const stored = cfg.objects.filter((o) => !o.id.startsWith(AUTO_PREFIX))
    const live = new Map(auto.map((o) => [o.id, o]))
    return [
      ...stored.map((o) => {
        const now = o.bundle_kind === 'location' ? live.get(o.id) : undefined
        const hosts = now ? (now.bundle_hosts ?? null) : undefined
        const filter = now ? (now.object_filter ?? null) : undefined
        // Unchanged objects keep their identity, so open views stay attached.
        if (
          sameHosts(o.live_bundle_hosts, hosts) &&
          (o.live_object_filter ?? null) === (filter ?? null)
        )
          return o
        const { live_bundle_hosts: _hosts, live_object_filter: _filter, ...own } = o
        // Only the live members are taken; every stored field stays as it is.
        return now ? { ...own, live_bundle_hosts: hosts, live_object_filter: filter } : own
      }),
      ...auto.filter((o) => o.id.startsWith(AUTO_PREFIX))
    ]
  }

  /** The stored objects ``fresh`` with the transient objects shown now, until
   * the next refresh works them out again. */
  function keepTransient(fresh: BoardObject[]): BoardObject[] {
    if (!hasAutomap(currentBoard.value)) return fresh
    const shown = currentBoard.value?.objects ?? []
    const byId = new Map(shown.map((o) => [o.id, o]))
    return [
      ...fresh.map((o) => {
        const prev = byId.get(o.id)
        return o.bundle_kind === 'location' && prev?.live_bundle_hosts
          ? {
              ...o,
              live_bundle_hosts: prev.live_bundle_hosts,
              live_object_filter: prev.live_object_filter ?? null
            }
          : o
      }),
      ...shown.filter((o) => o.id.startsWith(AUTO_PREFIX))
    ]
  }

  /** Show a board saved from its settings, keeping the automap shown until it
   * is refreshed; a board that lost its automap drops it at once. */
  let refreshSeq = 0

  function adoptBoard(updated: BoardConfig) {
    const sourceChanged = automapSource(currentBoard.value) !== automapSource(updated)
    const objects = hasAutomap(updated) ? keepTransient(updated.objects) : updated.objects
    currentBoard.value = { ...updated, objects }
    if (sourceChanged) void refreshAutoObjects()
  }

  /** Drop a location bundle's live members once it moved; a refresh still in
   * flight was worked out for its old place and must not bring them back. */
  function forgetLiveMembers(obj: BoardObject) {
    refreshSeq += 1
    delete obj.live_bundle_hosts
    delete obj.live_object_filter
  }

  /** Merge the transient objects again after the editor replaced objects with
   * their stored form or moved a location bundle. Only the latest call applies;
   * a failed fetch leaves the shown objects as they are. */
  async function refreshAutoObjects() {
    const cfg = currentBoard.value
    if (!cfg || !hasAutomap(cfg)) return
    const seq = ++refreshSeq
    const objects = await withAutoObjects(cfg)
    if (objects && seq === refreshSeq && currentBoard.value === cfg) cfg.objects = objects
  }

  async function fetchBoard(name: string) {
    loading.value = true
    error.value = null
    currentBoard.value = null // clear stale data immediately
    try {
      const cfg = await boardsApi.get(name, token())
      // Auto-source failures shouldn't block the stored view.
      cfg.objects = (await withAutoObjects(cfg)) ?? cfg.objects
      currentBoard.value = cfg
    } catch (e: unknown) {
      error.value = e instanceof Error ? e.message : 'Failed to load board'
    } finally {
      loading.value = false
    }
  }

  async function createBoard(
    name: string,
    alias: string,
    connectionId = 'live_1',
    boardType = 'static',
    iconSize?: number | null,
    renderMode: RenderMode = 'default'
  ) {
    const cfg = await boardsApi.create(
      {
        name,
        alias,
        connection_id: connectionId,
        ...(iconSize !== undefined ? { icon_size: iconSize } : {}),
        view: { type: boardType },
        render_mode: renderMode
      },
      token()
    )
    // In-place append instead of a full re-fetch. BoardRead is a projection of
    // BoardConfig, so we build the list-shape from the returned config.
    boards.value.push({
      name: cfg.name,
      alias: cfg.alias,
      background_image: cfg.background_image ?? null,
      icon_size: cfg.icon_size,
      connection_id: cfg.connection_id,
      view_type: cfg.view?.type ?? 'static',
      view: cfg.view,
      object_count:
        (cfg.objects?.length ?? 0) +
        (cfg.view?.type === 'presentation' ? (cfg.view.elements?.length ?? 0) : 0),
      rotation_interval: cfg.rotation_interval,
      sort_order: cfg.sort_order,
      click_action: cfg.click_action,
      readonly: cfg.readonly ?? false,
      show_in_lists: true, // BoardConfig does not carry this; list endpoint defaults it
      hover_template: cfg.hover_template ?? null,
      context_template: cfg.context_template ?? null,
      label_show_override: cfg.label_show_override ?? null,
      label_template: cfg.label_template ?? null,
      render_mode: cfg.render_mode ?? 'default',
      can_edit: true // the creator can always edit their new board
    })
    return cfg
  }

  async function deleteBoard(name: string) {
    await boardsApi.delete(name, token())
    boards.value = boards.value.filter((b) => b.name !== name)
  }

  async function bulkDeleteBoards(names: string[]): Promise<BoardBulkDeleteResult> {
    const result = await boardsApi.bulkDelete(names, token())
    if (result.deleted.length > 0) {
      const removed = new Set(result.deleted)
      boards.value = boards.value.filter((b) => !removed.has(b.name))
    }
    return result
  }

  async function bulkEditBoards(
    names: string[],
    updates: Record<string, unknown>
  ): Promise<BoardBulkEditResult> {
    const result = await boardsApi.bulkEdit(names, updates, token())
    if (result.updated.length > 0) {
      await fetchBoards()
    }
    return result
  }

  async function bulkExportBoards(names: string[]): Promise<void> {
    await boardsApi.bulkExport(names, token())
  }

  return {
    boards,
    currentBoard,
    loading,
    error,
    fetchBoards,
    fetchBoard,
    refreshAutoObjects,
    keepTransient,
    adoptBoard,
    forgetLiveMembers,
    createBoard,
    deleteBoard,
    bulkDeleteBoards,
    bulkEditBoards,
    bulkExportBoards
  }
})
