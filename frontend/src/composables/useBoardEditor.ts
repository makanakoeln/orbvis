/**
 * Map edit-mode state: drag & drop, line editing, object selection, placing new objects.
 */
import { type Ref, computed, getCurrentInstance, onBeforeUnmount, reactive, ref, toRaw } from 'vue'

import { boardsApi } from '@/api/client'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { changesAutomap, shapesAutomap, useBoardsStore } from '@/stores/boards'
import { useSettingsStore } from '@/stores/settings'
import type { BoardObject, ObjectType } from '@/types/api'
import { BEND_EXACT_TOLERANCE, type BendAngle, snapBendAngle } from '@/utils/bendAngle'
import usei18n from '@/vendor/cmk/lib/i18n'

export interface NewObjectDraft {
  type: ObjectType | ''
  host_name: string
  service_description: string
  group_name: string
  board_name: string
  aggregation_id: string
  object_types: 'host' | 'service'
  object_filter: string
  expand_depth: number
  label_text: string
  image_src: string
  graph_url: string
}

interface LineCoords {
  x: number
  y: number
  x2: number
  y2: number
  mid_x: number | null
  mid_y: number | null
  start_bend_x: number | null
  start_bend_y: number | null
  end_bend_x: number | null
  end_bend_y: number | null
  // Bends that sit on an exact right angle or straight run during a drag;
  // drive the short angle hints on the line. Never saved.
  angle_marks?: { at: BendKey; angle: BendAngle }[]
}

type BendKey = 'mid' | 'start_bend' | 'end_bend'

export type LineDragMode = 'move' | 'start' | 'end' | 'mid' | 'start_bend' | 'end_bend'

type DragTarget = {
  kind: 'line'
  id: string
  mode: LineDragMode
  init: LineCoords
  mouseStartX: number
  mouseStartY: number
}

// mapName is a Ref so that this composable stays in sync when Vue Router reuses
// the MapView component for a different map (avoids stale closure over the old name).
export function useBoardEditor(mapName: Ref<string>, onMapChange: () => Promise<void>) {
  const auth = useAuthStore()
  const boardsStore = useBoardsStore()
  const toast = useToast()
  const { _t } = usei18n()

  // A silent console.error reads as "my click did nothing" to the operator —
  // every failed persistence call surfaces as a toast. Call sites that changed
  // local state optimistically additionally revert via onMapChange().
  function _reportError(message: string, e: unknown) {
    console.error(message, e)
    toast.error(e instanceof Error && e.message ? `${message}: ${e.message}` : message)
  }

  const editMode = ref(false)
  function toggleEditMode() {
    editMode.value = !editMode.value
    if (!editMode.value) {
      selectObject(null)
      placing.value = false
    }
  }

  // `selectedObjectId` is the primary selection (action-bar anchor, props
  // modal); `selectedIds` is the full multi-selection. Additive clicks
  // (Shift/Ctrl) toggle membership; a plain click collapses back to one.
  const selectedObjectId = ref<string | null>(null)
  const selectedIds = ref<string[]>([])
  const selectedCount = computed(() => selectedIds.value.length)
  function selectObject(id: string | null, additive = false) {
    if (id === null) {
      selectedIds.value = []
      selectedObjectId.value = null
      return
    }
    if (additive) {
      if (selectedIds.value.includes(id)) {
        selectedIds.value = selectedIds.value.filter((x) => x !== id)
        selectedObjectId.value = selectedIds.value.at(-1) ?? null
      } else {
        selectedIds.value = [...selectedIds.value, id]
        selectedObjectId.value = id
      }
    } else {
      selectedIds.value = [id]
      selectedObjectId.value = id
    }
  }

  // Marquee selection: replace (or extend, when additive) the selection with a
  // set of ids in one shot.
  function selectObjects(ids: string[], additive = false) {
    const merged = additive ? [...new Set([...selectedIds.value, ...ids])] : ids
    selectedIds.value = merged
    selectedObjectId.value = merged.at(-1) ?? null
  }

  async function moveSelectedLayer(direction: 'front' | 'back') {
    const board = boardsStore.currentBoard
    if (!board) return
    const ids = selectedIds.value.length
      ? selectedIds.value
      : selectedObjectId.value
        ? [selectedObjectId.value]
        : []
    if (!ids.length) return
    const zOf = (o: BoardObject) => o.z ?? board.default_z ?? 1
    const allZ = board.objects.map(zOf)
    const maxZ = allZ.length ? Math.max(...allZ) : 1
    const minZ = allZ.length ? Math.min(...allZ) : 1
    const targets = board.objects.filter((o) => ids.includes(o.id)).sort((a, b) => zOf(a) - zOf(b))
    const ordered = direction === 'front' ? targets : [...targets].reverse()
    let step = 1
    for (const obj of ordered) {
      const newZ = direction === 'front' ? maxZ + step : minZ - step
      step += 1
      obj.z = newZ
      try {
        await boardsApi.updateObject(mapName.value, obj.id, { z: newZ }, auth.accessToken!)
      } catch (e) {
        _reportError(_t('Changing the layer failed'), e)
        await onMapChange()
        return
      }
    }
  }

  async function deleteAllSelected() {
    const ids = selectedIds.value.length
      ? [...selectedIds.value]
      : selectedObjectId.value
        ? [selectedObjectId.value]
        : []
    if (!ids.length) return
    selectObject(null)
    try {
      for (const id of ids) {
        await boardsApi.deleteObject(mapName.value, id, auth.accessToken!)
      }
      const shaping = _shapesAutomap(ids)
      if (boardsStore.currentBoard) {
        boardsStore.currentBoard.objects = boardsStore.currentBoard.objects.filter(
          (o) => !ids.includes(o.id)
        )
        _clearDanglingRefs(ids)
      }
      if (shaping) void boardsStore.refreshAutoObjects()
    } catch (e) {
      _reportError(_t('Deleting failed'), e)
      await onMapChange()
    }
  }

  function _shapesAutomap(ids: string[]): boolean {
    return (boardsStore.currentBoard?.objects ?? []).some(
      (o) => ids.includes(o.id) && shapesAutomap(o)
    )
  }

  function _clearDanglingRefs(removedIds: string[]) {
    for (const o of boardsStore.currentBoard?.objects ?? []) {
      if (o.start_ref && removedIds.includes(o.start_ref)) o.start_ref = null
      if (o.end_ref && removedIds.includes(o.end_ref)) o.end_ref = null
    }
  }

  let _onDragSaved: ((id: string) => void) | null = null
  function setDragSavedCallback(cb: (id: string) => void) {
    _onDragSaved = cb
  }

  const snapGrid = ref(0) // 0 = off, 10 or 20 = snap to grid
  function _snap(v: number): number {
    if (!snapGrid.value) return v
    return Math.round(v / snapGrid.value) * snapGrid.value
  }

  const dragTarget = ref<DragTarget | null>(null)
  let _canvasEl: HTMLElement | null = null

  const lineDragPositions = reactive<Record<string, LineCoords>>({})

  function _mouseToCanvas(event: MouseEvent, canvasEl: HTMLElement) {
    const rect = canvasEl.getBoundingClientRect()
    // When canvas fills its parent (background image mode), positions are percentages
    // of native image size — read native dims from data attributes set by BoardCanvas.
    const nativeW = parseFloat(canvasEl.dataset.nativeWidth ?? '0')
    const nativeH = parseFloat(canvasEl.dataset.nativeHeight ?? '0')
    if (nativeW > 0 && nativeH > 0) {
      return {
        x: ((event.clientX - rect.left) / rect.width) * nativeW,
        y: ((event.clientY - rect.top) / rect.height) * nativeH
      }
    }
    const parent = canvasEl.parentElement!
    return {
      x: event.clientX - rect.left + parent.scrollLeft,
      y: event.clientY - rect.top + parent.scrollTop
    }
  }

  function _onDocMouseMove(event: MouseEvent) {
    event.preventDefault()
    if (!_canvasEl) return
    const t = dragTarget.value
    if (!t) return
    const pos = _mouseToCanvas(event, _canvasEl)

    const dx = pos.x - t.mouseStartX
    const dy = pos.y - t.mouseStartY
    const { init, mode } = t
    // A bend only exists once the user starts dragging the mid handle; until
    // then mid stays null so the renderer keeps using the geometric center.
    const hasMid = init.mid_x != null && init.mid_y != null
    const baseMidX = init.mid_x ?? (init.x + init.x2) / 2
    const baseMidY = init.mid_y ?? (init.y + init.y2) / 2
    // The extra bends keep their stored spot unless their own handle is dragged.
    const bends = {
      start_bend_x: init.start_bend_x,
      start_bend_y: init.start_bend_y,
      end_bend_x: init.end_bend_x,
      end_bend_y: init.end_bend_y
    }
    const shift = (v: number | null, d: number) => (v == null ? null : _snap(Math.round(v + d)))
    if (mode === 'move') {
      // A bound endpoint stays glued to its object while the line is dragged;
      // only the free end(s) and the bend follow the cursor.
      const objects = boardsStore.currentBoard?.objects ?? []
      const lineObj = objects.find((o) => o.id === t.id)
      const startRef = lineObj?.start_ref ? objects.find((o) => o.id === lineObj.start_ref) : null
      const endRef = lineObj?.end_ref ? objects.find((o) => o.id === lineObj.end_ref) : null
      lineDragPositions[t.id] = {
        x: startRef ? startRef.x : _snap(Math.round(init.x + dx)),
        y: startRef ? startRef.y : _snap(Math.round(init.y + dy)),
        x2: endRef ? endRef.x : _snap(Math.round(init.x2 + dx)),
        y2: endRef ? endRef.y : _snap(Math.round(init.y2 + dy)),
        mid_x: hasMid ? _snap(Math.round(baseMidX + dx)) : null,
        mid_y: hasMid ? _snap(Math.round(baseMidY + dy)) : null,
        start_bend_x: shift(init.start_bend_x, dx),
        start_bend_y: shift(init.start_bend_y, dy),
        end_bend_x: shift(init.end_bend_x, dx),
        end_bend_y: shift(init.end_bend_y, dy)
      }
    } else if (mode === 'start') {
      lineDragPositions[t.id] = {
        x: _snap(Math.round(init.x + dx)),
        y: _snap(Math.round(init.y + dy)),
        x2: init.x2,
        y2: init.y2,
        mid_x: init.mid_x,
        mid_y: init.mid_y,
        ...bends
      }
    } else if (mode === 'end') {
      lineDragPositions[t.id] = {
        x: init.x,
        y: init.y,
        x2: _snap(Math.round(init.x2 + dx)),
        y2: _snap(Math.round(init.y2 + dy)),
        mid_x: init.mid_x,
        mid_y: init.mid_y,
        ...bends
      }
    } else if (mode === 'start_bend' || mode === 'end_bend') {
      // Like the mid bend, an extra bend only exists once its handle is
      // dragged; it starts halfway between the mid bend and its endpoint.
      const atStart = mode === 'start_bend'
      const bx = atStart ? init.start_bend_x : init.end_bend_x
      const by = atStart ? init.start_bend_y : init.end_bend_y
      const baseX = bx ?? (baseMidX + (atStart ? init.x : init.x2)) / 2
      const baseY = by ?? (baseMidY + (atStart ? init.y : init.y2)) / 2
      lineDragPositions[t.id] = {
        x: init.x,
        y: init.y,
        x2: init.x2,
        y2: init.y2,
        mid_x: init.mid_x,
        mid_y: init.mid_y,
        ...bends,
        [atStart ? 'start_bend_x' : 'end_bend_x']: _snap(Math.round(baseX + dx)),
        [atStart ? 'start_bend_y' : 'end_bend_y']: _snap(Math.round(baseY + dy))
      }
    } else {
      lineDragPositions[t.id] = {
        x: init.x,
        y: init.y,
        x2: init.x2,
        y2: init.y2,
        mid_x: _snap(Math.round(baseMidX + dx)),
        mid_y: _snap(Math.round(baseMidY + dy)),
        ...bends
      }
    }
    if (mode !== 'move') {
      _bendAngles(lineDragPositions[t.id]!, mode === 'start' || mode === 'end' ? null : mode)
    }
    if (mode === 'start' || mode === 'end') {
      const lp = lineDragPositions[t.id]!
      const px = mode === 'start' ? lp.x : lp.x2
      const py = mode === 'start' ? lp.y : lp.y2
      lineBindCandidate.value = _objectNearPoint(px, py, t.id)?.id ?? null
    } else {
      lineBindCandidate.value = null
    }
  }

  // Snap the dragged bend onto an exact 90° corner or 180° straight run when it
  // comes close, against its neighbours along the line (the other bends, else
  // the endpoints). Then flag every bend of the line that sits on an exact
  // angle, so the operator also sees the corners the drag keeps or breaks.
  function _bendAngles(lp: LineCoords, dragged: BendKey | null) {
    // Angles are judged as drawn: the canvas may stretch x and y differently,
    // so work in screen space and map a snapped point back to board units.
    const { sx, sy } = _canvasStretch()
    const screen = (x: number | null, y: number | null) =>
      x != null && y != null ? { x: x * sx, y: y * sy } : null
    const neighbours = (at: BendKey) => {
      const start = { x: lp.x * sx, y: lp.y * sy }
      const end = { x: lp.x2 * sx, y: lp.y2 * sy }
      // Extra bends only count while the line has a mid bend (as drawn).
      const mid = screen(lp.mid_x, lp.mid_y)
      const startBend = mid && screen(lp.start_bend_x, lp.start_bend_y)
      const endBend = mid && screen(lp.end_bend_x, lp.end_bend_y)
      if (at === 'mid') return [mid, startBend ?? start, endBend ?? end] as const
      if (at === 'start_bend') return [startBend, start, mid] as const
      return [endBend, mid, end] as const
    }
    if (dragged) {
      const [p, a, b] = neighbours(dragged)
      const snapped = p && a && b ? snapBendAngle(p, a, b) : null
      if (snapped) {
        const round = (v: number) => Math.round(v * 100) / 100
        lp[`${dragged}_x` as const] = round(snapped.x / sx)
        lp[`${dragged}_y` as const] = round(snapped.y / sy)
      }
    }
    const marks: { at: BendKey; angle: BendAngle }[] = []
    for (const at of ['start_bend', 'mid', 'end_bend'] as const) {
      const [p, a, b] = neighbours(at)
      const exact = p && a && b ? snapBendAngle(p, a, b, BEND_EXACT_TOLERANCE) : null
      if (exact) marks.push({ at, angle: exact.angle })
    }
    lp.angle_marks = marks
  }

  // Screen pixels per board unit along x and y (see _mouseToCanvas).
  function _canvasStretch(): { sx: number; sy: number } {
    const el = _canvasEl
    const nativeW = parseFloat(el?.dataset.nativeWidth ?? '0')
    const nativeH = parseFloat(el?.dataset.nativeHeight ?? '0')
    if (!el || nativeW <= 0 || nativeH <= 0) return { sx: 1, sy: 1 }
    const rect = el.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return { sx: 1, sy: 1 }
    return { sx: rect.width / nativeW, sy: rect.height / nativeH }
  }

  // Track whether this composable has registered document listeners so the
  // unmount cleanup can tear them down without double-removing (the capture
  // flag has to match what was used at addEventListener time, hence the flag).
  let _docListenersActive = false

  function _removeDocListeners() {
    if (!_docListenersActive) return
    document.removeEventListener('mousemove', _onDocMouseMove, { capture: true })
    document.removeEventListener('mouseup', _onDocMouseUp, { capture: true })
    _docListenersActive = false
  }

  function _onDocMouseUp() {
    _removeDocListeners()
    endLineDrag()
  }

  function _startDocDrag(canvasEl: HTMLElement) {
    _canvasEl = canvasEl
    if (_docListenersActive) return
    // Use capture phase so we receive events before any child element that may
    // call stopPropagation() (e.g. D3 internal handlers).
    document.addEventListener('mousemove', _onDocMouseMove, { capture: true })
    document.addEventListener('mouseup', _onDocMouseUp, { capture: true })
    _docListenersActive = true
  }

  // Critical cleanup: if the component using this composable unmounts while a
  // drag is in flight (e.g. router navigation mid-drag), the document-level
  // listeners would otherwise linger and hold references to stale state.
  if (getCurrentInstance()) {
    onBeforeUnmount(() => {
      _removeDocListeners()
      _canvasEl = null
    })
  }

  async function saveObjectPosition(id: string, x: number, y: number) {
    const objects = boardsStore.currentBoard?.objects ?? []
    // Nudge to free spot if the drop lands on top of another object — otherwise
    // they overlap pixel-perfect and the lower one becomes invisible.
    const adjusted = _avoidOverlap(id, x, y, objects)
    const obj = objects.find((o) => o.id === id)
    if (obj) {
      obj.x = adjusted.x
      obj.y = adjusted.y
    }
    try {
      await boardsApi.updateObject(
        mapName.value,
        id,
        { x: adjusted.x, y: adjusted.y },
        auth.accessToken!
      )
      if (_onDragSaved) _onDragSaved(id)
    } catch (e) {
      _reportError(_t('Saving the move failed'), e)
      await onMapChange()
    }
  }

  // Group drag: persist each moved object at its exact position. No overlap
  // nudge — the selection keeps the relative layout the user arranged.
  async function saveObjectPositions(moves: { id: string; x: number; y: number }[]) {
    const objects = boardsStore.currentBoard?.objects ?? []
    // Apply all positions synchronously first so the next render lands at the
    // final spot in one frame — otherwise objects flash at their old position
    // while the per-object API calls resolve one after another.
    for (const m of moves) {
      const obj = objects.find((o) => o.id === m.id)
      if (obj) {
        obj.x = m.x
        obj.y = m.y
      }
    }
    try {
      for (const m of moves) {
        await boardsApi.updateObject(mapName.value, m.id, { x: m.x, y: m.y }, auth.accessToken!)
        if (_onDragSaved) _onDragSaved(m.id)
      }
    } catch (e) {
      _reportError(_t('Saving the move failed'), e)
      await onMapChange()
    }
  }

  // Snapshot the renderer's current canvas size onto the board so a later reload
  // reuses this exact divisor instead of re-deriving a larger one. Idempotent: a
  // no-op once the stored size matches. PUT without If-Match — object saves don't
  // lock either, so there's no version to race.
  async function ensureCanvasSize(width: number, height: number) {
    const board = boardsStore.currentBoard
    if (!board) return
    const w = Math.round(width)
    const h = Math.round(height)
    if (!w || !h || (board.canvas_width === w && board.canvas_height === h)) return
    try {
      const updated = await boardsApi.update(
        mapName.value,
        { canvas_width: w, canvas_height: h },
        auth.accessToken!
      )
      board.canvas_width = w
      board.canvas_height = h
      if (typeof updated.version === 'number') board.version = updated.version
    } catch (e) {
      _reportError(_t('Saving the board size failed'), e)
    }
  }

  function _avoidOverlap(id: string, x: number, y: number, objects: readonly BoardObject[]) {
    const COLLISION_RADIUS = 12
    const STEP = 28
    const MAX_STEPS = 8
    for (let i = 0; i < MAX_STEPS; i++) {
      const hit = objects.some(
        (o) =>
          o.id !== id &&
          o.type !== 'line' &&
          Math.abs(o.x - x) < COLLISION_RADIUS &&
          Math.abs(o.y - y) < COLLISION_RADIUS
      )
      if (!hit) return { x: _snap(x), y: _snap(y) }
      x += STEP
      y += STEP
    }
    return { x: _snap(x), y: _snap(y) }
  }

  function startLineDrag(
    event: MouseEvent,
    obj: BoardObject,
    mode: LineDragMode,
    canvasEl: HTMLElement
  ) {
    const mouse = _mouseToCanvas(event, canvasEl)
    // A bound endpoint renders at its connected object's live position
    // (BoardCanvas.boundCoordsFor), while the line's stored x/y is only a bind-time
    // fallback that goes stale once the object is moved. Seed init from the live
    // object so grabbing the line doesn't snap the endpoint to the stale coordinate.
    const objects = boardsStore.currentBoard?.objects ?? []
    const startRef = obj.start_ref ? objects.find((o) => o.id === obj.start_ref) : null
    const endRef = obj.end_ref ? objects.find((o) => o.id === obj.end_ref) : null
    const x2 = obj.x2 ?? obj.x + 100
    const y2 = obj.y2 ?? obj.y + 100
    const init: LineCoords = {
      x: startRef ? startRef.x : obj.x,
      y: startRef ? startRef.y : obj.y,
      x2: endRef ? endRef.x : x2,
      y2: endRef ? endRef.y : y2,
      mid_x: obj.mid_x ?? null,
      mid_y: obj.mid_y ?? null,
      start_bend_x: obj.start_bend_x ?? null,
      start_bend_y: obj.start_bend_y ?? null,
      end_bend_x: obj.end_bend_x ?? null,
      end_bend_y: obj.end_bend_y ?? null
    }
    lineDragPositions[obj.id] = { ...init }
    dragTarget.value = {
      kind: 'line',
      id: obj.id,
      mode,
      init,
      mouseStartX: mouse.x,
      mouseStartY: mouse.y
    }
    selectObject(obj.id)
    _startDocDrag(canvasEl)
    event.preventDefault()
    event.stopPropagation()
  }

  // Object whose icon a dragged line endpoint currently hovers over — drives
  // the snap highlight while binding. `null` when no candidate is in range.
  const lineBindCandidate = ref<string | null>(null)
  const LINE_BIND_RADIUS = 30

  function _objectNearPoint(x: number, y: number, lineId: string): BoardObject | null {
    const objects = boardsStore.currentBoard?.objects ?? []
    let best: BoardObject | null = null
    let bestDist = LINE_BIND_RADIUS
    for (const o of objects) {
      if (o.id === lineId || o.type === 'line') continue
      const d = Math.hypot(o.x - x, o.y - y)
      if (d <= bestDist) {
        bestDist = d
        best = o
      }
    }
    return best
  }

  async function endLineDrag() {
    const t = dragTarget.value
    if (!t || t.kind !== 'line') return
    dragTarget.value = null
    lineBindCandidate.value = null
    const lp = lineDragPositions[t.id]
    if (!lp) return
    const updates: Record<string, number | string | null> = {
      x: lp.x,
      y: lp.y,
      x2: lp.x2,
      y2: lp.y2,
      mid_x: lp.mid_x ?? null,
      mid_y: lp.mid_y ?? null,
      start_bend_x: lp.start_bend_x ?? null,
      start_bend_y: lp.start_bend_y ?? null,
      end_bend_x: lp.end_bend_x ?? null,
      end_bend_y: lp.end_bend_y ?? null
    }
    // Sticky connectors: dropping an endpoint onto an object binds it; dropping
    // it in empty space clears any existing binding for that endpoint.
    if (t.mode === 'start' || t.mode === 'end') {
      const px = t.mode === 'start' ? lp.x : lp.x2
      const py = t.mode === 'start' ? lp.y : lp.y2
      const hit = _objectNearPoint(px, py, t.id)
      const refKey = t.mode === 'start' ? 'start_ref' : 'end_ref'
      if (hit) {
        updates[refKey] = hit.id
        if (t.mode === 'start') {
          updates.x = hit.x
          updates.y = hit.y
        } else {
          updates.x2 = hit.x
          updates.y2 = hit.y
        }
      } else {
        updates[refKey] = null
      }
    }
    try {
      await boardsApi.updateObject(mapName.value, t.id, updates, auth.accessToken!)
      const obj = boardsStore.currentBoard?.objects.find((o) => o.id === t.id)
      if (obj) Object.assign(obj, updates)
      delete lineDragPositions[t.id]
      if (_onDragSaved) _onDragSaved(t.id)
    } catch (e) {
      _reportError(_t('Saving the line failed'), e)
      await onMapChange()
    }
  }

  async function updateObjectProperties(id: string, updates: Record<string, unknown>) {
    const updated = await boardsApi.updateObject(mapName.value, id, updates, auth.accessToken!)
    const objects = boardsStore.currentBoard?.objects
    if (objects && updated) {
      const idx = objects.findIndex((o) => o.id === id)
      const current = objects[idx]
      if (current) {
        // The saved object carries no live members. Keep the shown ones unless
        // the edit changed the place or the hosts; those are unknown until refreshed.
        const changed = changesAutomap(current, updated)
        objects[idx] = changed ? updated : (boardsStore.keepTransient([updated])[0] ?? updated)
        if (changed) {
          boardsStore.forgetLiveMembers(updated)
          void boardsStore.refreshAutoObjects()
        }
      }
    }
  }

  const placing = ref(false)
  const draft = reactive<NewObjectDraft>({
    type: '',
    host_name: '',
    service_description: '',
    group_name: '',
    board_name: '',
    aggregation_id: '',
    object_types: 'host' as 'host' | 'service',
    object_filter: '',
    expand_depth: 0,
    label_text: '',
    image_src: '',
    graph_url: ''
  })

  function startPlacing() {
    if (!draft.type) return
    placing.value = true
    selectObject(null)
  }

  function resetDraft() {
    draft.type = ''
    draft.host_name = ''
    draft.service_description = ''
    draft.group_name = ''
    draft.board_name = ''
    draft.aggregation_id = ''
    draft.object_types = 'host'
    draft.object_filter = ''
    draft.expand_depth = 0
    draft.label_text = ''
    draft.image_src = ''
    draft.graph_url = ''
  }

  // The shared part of a Draft → BoardObject mapping: id, monitoring binding,
  // label and display defaults. Position/coordinate fields and type-specific
  // extras stay with the two placement paths (pixel vs. geo).
  function _draftToObject(id: string): BoardObject {
    const s = useSettingsStore().settings
    return {
      id,
      type: draft.type as ObjectType,
      x: 0,
      y: 0,
      host_name: draft.host_name || null,
      service_description: draft.service_description || null,
      group_name: draft.group_name || null,
      map_name: draft.board_name || null,
      aggregation_id: draft.aggregation_id || null,
      object_types: draft.type === 'dyngroup' ? draft.object_types : null,
      object_filter: draft.type === 'dyngroup' ? draft.object_filter || null : null,
      ...(draft.expand_depth ? { expand_depth: draft.expand_depth } : {}),
      label: {
        show: s.label_show,
        text: draft.label_text || null,
        x: 0,
        y: 0,
        size: s.label_size,
        color: s.label_color,
        background: s.label_background
      },
      display: {
        mode: s.view_type as 'icon' | 'text' | 'gadget',
        image: draft.image_src || null,
        image_size: null
      },
      url_target: s.url_target,
      z: s.z
    }
  }

  function _newDraftId(): string {
    // crypto.randomUUID() avoids collisions from rapid or concurrent placements.
    return `${draft.type}_${crypto.randomUUID?.() ?? Math.random().toString(36).slice(2) + Date.now().toString(36)}`
  }

  async function placeAt(x: number, y: number) {
    if (!placing.value || !draft.type) return
    placing.value = false
    const s = useSettingsStore().settings
    const id = _newDraftId()
    const existing = boardsStore.currentBoard?.objects ?? []
    const placePos =
      draft.type === 'line'
        ? { x: _snap(Math.round(x)), y: _snap(Math.round(y)) }
        : _avoidOverlap(id, Math.round(x), Math.round(y), existing)
    const base = _draftToObject(id)
    if (!base.label!.text && draft.type === 'image' && draft.image_src) {
      // Image objects default their label to the file name.
      base.label!.text =
        draft.image_src
          .split('/')
          .pop()
          ?.replace(/\.[^/.]+$/, '') ?? null
    }
    const obj: BoardObject = {
      ...base,
      x: placePos.x,
      y: placePos.y,
      display: draft.type === 'line' || draft.type === 'graph' ? null : (base.display ?? null),
      image_src: draft.type === 'image' ? draft.image_src || null : null,
      ...(draft.type === 'line'
        ? {
            x2: _snap(Math.round(x)) + 150,
            y2: _snap(Math.round(y)),
            line_style: s.line_style ?? 'plain'
          }
        : {}),
      ...(draft.type === 'graph'
        ? {
            graph_url: draft.graph_url || null,
            graph_width: 400,
            graph_height: 200,
            graph_embed_type: 'img',
            graph_refresh_interval: 0
          }
        : {})
    }
    await _persistNewObject(obj)
  }

  // Shared persist step for both placement paths (pixel + geo).
  async function _persistNewObject(obj: BoardObject) {
    try {
      const newConfig = await boardsApi.addObject(mapName.value, obj, auth.accessToken!)
      if (boardsStore.currentBoard)
        boardsStore.currentBoard.objects = boardsStore.keepTransient(newConfig.objects)
      if (shapesAutomap(obj)) void boardsStore.refreshAutoObjects()
      selectObject(obj.id)
      resetDraft()
    } catch (e) {
      _reportError(_t('Adding the object failed'), e)
    }
  }

  async function placeAtLatLng(lat: number, lng: number) {
    if (!placing.value || !draft.type) return
    placing.value = false
    const obj: BoardObject = {
      ..._draftToObject(_newDraftId()),
      lat,
      lng,
      ...(draft.type === 'line' ? { lat2: lat + 2, lng2: lng + 4 } : {})
    }
    await _persistNewObject(obj)
  }

  async function moveObjectToLatLng(id: string, lat: number, lng: number, endpoint: 1 | 2 = 1) {
    const keys = endpoint === 2 ? ({ lat2: lat, lng2: lng } as const) : ({ lat, lng } as const)
    // A location bundle takes the hosts at its new place; the old ones go now,
    // so a refresh returning meanwhile cannot bring them back.
    const moving = boardsStore.currentBoard?.objects.find((o) => o.id === id)
    const bundle = moving?.bundle_kind === 'location' ? moving : null
    if (bundle) boardsStore.forgetLiveMembers(bundle)
    try {
      await boardsApi.updateObject(mapName.value, id, keys, auth.accessToken!)
      const obj = boardsStore.currentBoard?.objects.find((o) => o.id === id)
      if (obj) Object.assign(obj, keys)
      if (bundle) void boardsStore.refreshAutoObjects()
    } catch (e) {
      _reportError(_t('Saving the position failed'), e)
      await onMapChange()
    }
  }

  function moveObjectToLatLng2(id: string, lat: number, lng: number) {
    return moveObjectToLatLng(id, lat, lng, 2)
  }

  // Group drag on geo boards: persist each moved object's lat/lng.
  async function saveLatLngs(moves: { id: string; lat: number; lng: number }[]) {
    const objects = boardsStore.currentBoard?.objects ?? []
    for (const m of moves) {
      const obj = objects.find((o) => o.id === m.id)
      if (obj) {
        obj.lat = m.lat
        obj.lng = m.lng
        if (obj.bundle_kind === 'location') boardsStore.forgetLiveMembers(obj)
      }
    }
    const movedBundle = moves.some(
      (m) => objects.find((o) => o.id === m.id)?.bundle_kind === 'location'
    )
    try {
      for (const m of moves) {
        await boardsApi.updateObject(
          mapName.value,
          m.id,
          { lat: m.lat, lng: m.lng },
          auth.accessToken!
        )
      }
      if (movedBundle) void boardsStore.refreshAutoObjects()
    } catch (e) {
      _reportError(_t('Saving the move failed'), e)
      await onMapChange()
    }
  }

  function resetForNewMap() {
    editMode.value = false
    selectObject(null)
    placing.value = false
    dragTarget.value = null
    draft.type = ''
    draft.host_name = ''
    draft.service_description = ''
    draft.group_name = ''
    draft.board_name = ''
    draft.object_types = 'host'
    draft.object_filter = ''
    draft.label_text = ''
    draft.image_src = ''
    draft.graph_url = ''
    Object.keys(toRaw(lineDragPositions)).forEach((k) => delete lineDragPositions[k])
  }

  async function deleteSelected() {
    const id = selectedObjectId.value
    if (!id) return
    selectObject(null)
    try {
      await boardsApi.deleteObject(mapName.value, id, auth.accessToken!)
      const shaping = _shapesAutomap([id])
      if (boardsStore.currentBoard) {
        boardsStore.currentBoard.objects = boardsStore.currentBoard.objects.filter(
          (o) => o.id !== id
        )
        _clearDanglingRefs([id])
      }
      // A deleted bundle or host hid automap markers that now show again.
      if (shaping) void boardsStore.refreshAutoObjects()
    } catch (e) {
      _reportError(_t('Deleting failed'), e)
      await onMapChange()
    }
  }

  async function duplicateSelected() {
    const id = selectedObjectId.value
    if (!id || !boardsStore.currentBoard) return
    const src = boardsStore.currentBoard.objects.find((o) => o.id === id)
    if (!src) return
    const newId = `${src.type}_${crypto.randomUUID?.() ?? Math.random().toString(36).slice(2) + Date.now().toString(36)}`
    const { live_bundle_hosts: _liveHosts, live_object_filter: _liveFilter, ...stored } = src
    const clone: BoardObject = {
      ...JSON.parse(JSON.stringify(stored)),
      id: newId,
      x: _snap(src.x + 30),
      y: _snap(src.y + 30)
    }
    if (clone.x2 !== undefined && clone.x2 !== null) {
      clone.x2 = (clone.x2 as number) + 30
      clone.y2 = (clone.y2 as number) + 30
    }
    // Geo objects are placed by lat/lng — offset those too so the clone doesn't
    // land exactly on top of the original.
    if (src.lat != null && src.lng != null) {
      clone.lat = src.lat - 0.05
      clone.lng = src.lng + 0.05
      if (src.lat2 != null && src.lng2 != null) {
        clone.lat2 = src.lat2 - 0.05
        clone.lng2 = src.lng2 + 0.05
      }
    }
    try {
      const newConfig = await boardsApi.addObject(mapName.value, clone, auth.accessToken!)
      if (boardsStore.currentBoard)
        boardsStore.currentBoard.objects = boardsStore.keepTransient(newConfig.objects)
      if (shapesAutomap(clone)) void boardsStore.refreshAutoObjects()
      selectObject(newId)
    } catch (e) {
      _reportError(_t('Duplicating the object failed'), e)
    }
  }

  async function bundleSelected(name: string, kind: 'static' | 'location') {
    const board = boardsStore.currentBoard
    if (!board) return
    const ids = selectedIds.value.length ? selectedIds.value : []
    const members = board.objects.filter(
      (o) =>
        ids.includes(o.id) && o.type === 'host' && o.host_name && o.lat != null && o.lng != null
    )
    const hosts = [...new Set(members.map((o) => o.host_name as string))]
    if (hosts.length < 2) return
    // Location bundles snap to the most common member coordinate so coordinate
    // auto-join matches that spot; static bundles just sit at the centroid.
    let lat: number, lng: number
    if (kind === 'location') {
      const counts = new Map<string, { lat: number; lng: number; n: number }>()
      for (const o of members) {
        const key = `${o.lat}|${o.lng}`
        const e = counts.get(key) ?? { lat: o.lat as number, lng: o.lng as number, n: 0 }
        e.n += 1
        counts.set(key, e)
      }
      const best = [...counts.values()].reduce((a, b) => (b.n > a.n ? b : a))
      lat = best.lat
      lng = best.lng
    } else {
      lat = members.reduce((a, o) => a + (o.lat as number), 0) / members.length
      lng = members.reduce((a, o) => a + (o.lng as number), 0) / members.length
    }
    const objectFilter =
      hosts.map((h) => `Filter: name = ${h}`).join('\n') +
      (hosts.length > 1 ? `\nOr: ${hosts.length}` : '') +
      '\n'
    const s = useSettingsStore().settings
    const id = `dyngroup_${crypto.randomUUID?.() ?? Math.random().toString(36).slice(2) + Date.now().toString(36)}`
    const bundle: BoardObject = {
      id,
      type: 'dyngroup',
      x: 0,
      y: 0,
      lat,
      lng,
      object_types: 'host',
      object_filter: objectFilter,
      bundle_kind: kind,
      bundle_hosts: hosts,
      label: {
        show: s.label_show,
        text: name || null,
        x: 0,
        y: 0,
        size: s.label_size,
        color: s.label_color,
        background: s.label_background
      },
      display: { mode: 'icon', image: null, image_size: null },
      url_target: s.url_target,
      z: s.z
    }
    try {
      await boardsApi.addObject(mapName.value, bundle, auth.accessToken!)
      // Refetch so the automap re-runs suppression and re-merges transient markers.
      await onMapChange()
      selectObject(id)
    } catch (e) {
      _reportError(_t('Bundling failed'), e)
    }
  }

  async function unbundleSelected() {
    const id = selectedObjectId.value
    const obj = boardsStore.currentBoard?.objects.find((o) => o.id === id)
    if (!id || !obj?.bundle_kind) return
    try {
      await boardsApi.deleteObject(mapName.value, id, auth.accessToken!)
      await onMapChange()
      selectObject(null)
    } catch (e) {
      _reportError(_t('Unbundling failed'), e)
    }
  }

  function cancelPlacing() {
    placing.value = false
  }

  return {
    editMode,
    toggleEditMode,
    selectedObjectId,
    selectedIds,
    selectedCount,
    selectObject,
    selectObjects,
    moveSelectedLayer,
    deleteAllSelected,
    lineBindCandidate,
    snapGrid,
    setDragSavedCallback,
    lineDragPositions,
    saveObjectPosition,
    saveObjectPositions,
    ensureCanvasSize,
    startLineDrag,
    updateObjectProperties,
    placing,
    draft,
    resetDraft,
    startPlacing,
    placeAt,
    placeAtLatLng,
    moveObjectToLatLng,
    moveObjectToLatLng2,
    saveLatLngs,
    deleteSelected,
    duplicateSelected,
    bundleSelected,
    unbundleSelected,
    cancelPlacing,
    resetForNewMap
  }
}
