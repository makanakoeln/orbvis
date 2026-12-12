<template>
  <div
    ref="canvasEl"
    class="orb-canvas"
    :class="canvasCursorClass"
    :style="canvasStyle"
    :data-native-width="canvasWidth"
    :data-native-height="canvasHeight"
    @click="onCanvasClick"
    @pointerdown="onCanvasPointerDown"
    @pointermove.prevent="onCanvasPointerMove"
    @pointerup="onCanvasPointerUp"
    @pointercancel="onCanvasPointerUp"
    @wheel="onCanvasWheel"
  >
    <!-- Grid overlay — viewBox keeps coords in native canvas space so the
             snap intervals match drag-quantised object positions even after
             the canvas asymmetric-stretches into the pane. -->
    <svg
      v-if="editMode && (snapGrid ?? 0) > 0"
      class="orb-canvas__grid"
      :viewBox="`0 0 ${canvasWidth} ${canvasHeight}`"
      preserveAspectRatio="none"
    >
      <defs>
        <pattern
          :id="`grid-${snapGrid}`"
          :width="snapGrid"
          :height="snapGrid"
          patternUnits="userSpaceOnUse"
        >
          <path
            :d="`M ${snapGrid} 0 L 0 0 0 ${snapGrid}`"
            fill="none"
            stroke="rgba(99,102,241,0.6)"
            stroke-width="1"
          />
        </pattern>
      </defs>
      <rect width="100%" height="100%" :fill="`url(#grid-${snapGrid})`" />
    </svg>

    <!-- Alignment guides while dragging: % positions like the objects, so
             they stay crisp and on the anchors when the canvas stretches. -->
    <div
      v-if="alignGuides.vertical"
      class="orb-canvas__guide orb-canvas__guide--vertical"
      :style="guideStyle(alignGuides.vertical, 'vertical')"
    />
    <div
      v-if="alignGuides.horizontal"
      class="orb-canvas__guide orb-canvas__guide--horizontal"
      :style="guideStyle(alignGuides.horizontal, 'horizontal')"
    />

    <!-- Marquee (rubber-band) selection rectangle -->
    <div
      v-if="marqueeVisible"
      class="orb-canvas__marquee"
      :style="{
        left: `${marqueeRect.left}px`,
        top: `${marqueeRect.top}px`,
        width: `${marqueeRect.width}px`,
        height: `${marqueeRect.height}px`
      }"
    />

    <!-- One SVG layer per distinct line-z so lines interleave with the HTML
             object divs by z-index. pointer-events:none lets empty areas of a
             higher layer pass clicks through to objects below; the inner <g>
             re-enables events for the painted line + its handles. SVG renders at
             display-pixel coords (no viewBox) so strokes/arrowheads/labels keep
             natural proportions when the canvas asymmetric-stretches; BoardLine
             scales obj.x/y by `canvasScale` to stay aligned with object icons. -->
    <svg
      v-for="layer in lineLayers"
      :key="`linelayer-${layer.z}`"
      class="orb-canvas__line-layer"
      :style="{ zIndex: layer.z, pointerEvents: 'none' }"
    >
      <g
        v-for="line in layer.lines"
        :key="line.id"
        :data-object-id="line.id"
        :style="lineDimStyle(line)"
      >
        <BoardLine
          :object="line"
          :state="states[line.id]"
          :edit-mode="editMode"
          v-bind="lineDragProps(line.id)"
          :bound-coords="boundCoordsFor(line)"
          :connection-id="config.connection_id"
          :label-options="boardLabel"
          @line-drag-start="(evt, mode) => $emit('line-drag-start', evt, line, mode)"
          @context-menu="(evt) => onObjectContextMenu(evt, line)"
          @line-click="onLineClick(line)"
          @hover="openHoverMenu($event, line)"
          @hover-leave="objectHover.scheduleClose()"
        />
      </g>
    </svg>

    <!-- Map objects: each wrapped in a positioned div -->
    <div
      v-for="obj in nonLineObjects"
      :key="obj.id"
      class="orb-canvas__object"
      :class="{
        'orb-canvas__object--bind-target': obj.id === lineBindCandidate,
        'orb-canvas__object--selected': editMode && isSelected(obj.id)
      }"
      :data-object-id="obj.id"
      :style="objectWrapperStyle(obj)"
      @pointerdown="onObjectPointerDown($event, obj)"
      @dragstart.prevent
      @click.stop="onObjectClick(obj, $event)"
      @dblclick.stop="emit('object-dblclick', obj)"
      @contextmenu.prevent="onObjectContextMenu($event, obj)"
    >
      <BoardObject
        :object="obj"
        :state="states[obj.id]"
        :icon-size="
          obj.display?.image_size ??
          (obj.display?.mode === 'gadget'
            ? GADGET_DEFAULT_SIZE
            : (iconSizeOverride ?? config.icon_size ?? settingsStore.settings.icon_size))
        "
        :selected="isSelected(obj.id)"
        :edit-mode="editMode"
        :resize-override="localResizeDimensions[obj.id]"
        :connection-id="config.connection_id"
        :render-mode="config.render_mode ?? 'default'"
        :label-options="boardLabel"
        @hover="!editMode && openHoverMenu($event, obj)"
        @hover-leave="!editMode && objectHover.scheduleClose()"
        @graph-resize-start="onGraphResizeStart($event, obj)"
        @subtree-enter="
          (subObj, subState, evt) => !editMode && openSubtreeHover(evt, subObj, subState)
        "
        @subtree-leave="!editMode && objectHover.scheduleClose()"
      />
    </div>

    <BoardZoomResetPill
      :zoom="userZoom"
      :visible="userZoom !== 1 && !editMode && !preview"
      @reset="resetZoom"
    />

    <!-- Hover popup -->
    <HoverMenu
      v-if="objectHover.hover.visible && objectHover.hover.object"
      :object="objectHover.hover.object"
      :state="objectHover.state.value"
      :x="objectHover.hover.x"
      :y="objectHover.hover.y"
      :anchor-rect="objectHover.hover.anchorRect"
      :connection-id="props.config.connection_id"
      :checkmk-url="checkmkUrl ?? null"
      :template="
        resolveTemplate(
          objectHover.hover.object.hover_template,
          props.config.hover_template,
          settingsStore.settings.hover_template
        )
      "
      @card-enter="objectHover.cancelClose()"
      @card-leave="objectHover.scheduleClose()"
    />

    <!-- Context menu -->
    <ContextMenu
      v-if="contextMenu.visible && contextMenu.object"
      :object="contextMenu.object"
      v-bind="contextMenuStateProps"
      :x="contextMenu.x"
      :y="contextMenu.y"
      :checkmk-url="checkmkUrl ?? null"
      :show-edit="isAdmin && editMode"
      :edit-mode="editMode"
      :template="
        resolveTemplate(
          contextMenu.object.context_template,
          props.config.context_template,
          settingsStore.settings.context_template
        )
      "
      @close="closeMenus"
      @edit="onContextMenuEdit"
      @duplicate="onContextMenuDuplicate"
      @delete="onContextMenuDelete"
      @straighten="onContextMenuStraighten"
      @detach="onContextMenuDetach"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, provide, reactive, ref, watch } from 'vue'

import { useMarquee } from '@/composables/useMarquee'
import { useObjectHoverMenu } from '@/composables/useObjectHoverMenu'
import { useSettingsStore } from '@/stores/settings'
import type { BoardConfig, BoardObject as BoardObjectType, ObjectState } from '@/types/api'
import { type AlignResult, type Guide, NO_ALIGNMENT, alignToObjects } from '@/utils/alignmentGuides'
import { backgroundAssetUrl } from '@/utils/assetUrl'
import { GADGET_DEFAULT_SIZE } from '@/utils/gadget'
import { type GroupMember, applyGroupDelta, collectGroupMembers } from '@/utils/groupDrag'
import {
  DIMMED_FILTER,
  DIMMED_OPACITY,
  objectMatchesFilter,
  passesProblemFilter
} from '@/utils/objectFilter'
import { resolveBoardLabelOptions } from '@/utils/objectLabel'
import { resolveTemplate } from '@/utils/template'

import BoardLine from './BoardLine.vue'
import BoardObject from './BoardObject.vue'
import BoardZoomResetPill from './BoardZoomResetPill.vue'
import ContextMenu from './ContextMenu.vue'
import HoverMenu from './HoverMenu.vue'

const settingsStore = useSettingsStore()

// Board-wide label overrides, merged with the global defaults once here instead
// of in every object and line.
const boardLabel = computed(() => resolveBoardLabelOptions(props.config, settingsStore.settings))

const props = defineProps<{
  config: BoardConfig
  states: Record<string, ObjectState>
  editMode: boolean
  placing: boolean
  lineDragPositions: Record<
    string,
    {
      x: number
      y: number
      x2: number
      y2: number
      mid_x?: number | null
      mid_y?: number | null
    }
  >
  selectedObjectId: string | null
  selectedIds?: string[]
  lineBindCandidate?: string | null
  checkmkUrl?: string | null
  iconSizeOverride?: number
  isAdmin?: boolean
  snapGrid?: number
  /**
   * Search needle from the top-level board search bar. Non-matching objects
   * dim to 25% so the operator's eye snaps to matches without losing the
   * spatial layout — same approach as FlowBoard's filter.
   */
  filterNeedle?: string
  problemsOnly?: boolean
  preview?: boolean
}>()

const emit = defineEmits<{
  'object-drag-start': [id: string]
  'object-drag-end': [id: string, x: number, y: number]
  'objects-drag-end': [moves: { id: string; x: number; y: number }[]]
  'object-click': [obj: BoardObjectType, event?: MouseEvent]
  'object-contextmenu': [
    obj: BoardObjectType,
    anchor: { left: number; top: number; right: number; bottom: number } | null
  ]
  'object-dblclick': [obj: BoardObjectType]
  'object-delete': [obj: BoardObjectType]
  'object-duplicate': [obj: BoardObjectType]
  'object-straighten': [obj: BoardObjectType]
  'object-detach': [obj: BoardObjectType]
  'line-drag-start': [
    event: MouseEvent,
    obj: BoardObjectType,
    mode: 'move' | 'start' | 'end' | 'mid'
  ]
  'canvas-click': [event: MouseEvent]
  'marquee-select': [ids: string[], additive: boolean]
  'graph-resize-end': [id: string, width: number, height: number]
}>()

const canvasEl = ref<HTMLDivElement | null>(null)

// Local pointer-capture drag state
const _dragId = ref<string | null>(null)
const _dragObj = ref<BoardObjectType | null>(null)
const _dragPointerId = ref<number | null>(null)
const _dragOffX = ref(0)
const _dragOffY = ref(0)
const _dragInitX = ref(0)
const _dragInitY = ref(0)
const _didMove = ref(false)
const localDragPositions = reactive<Record<string, { x: number; y: number }>>({})
// Other selected objects that move together with the grabbed one (group drag).
let _groupMembers: GroupMember[] = []
// Anchors of the objects the dragged one can align to (not itself, not lines,
// not other members of a group drag), collected once per drag.
let _alignTargets: { x: number; y: number }[] = []
// Reach of the alignment snap in screen pixels, so it feels the same at any
// window size; converted to board units per axis while dragging.
const GUIDE_SNAP_PX = 6
const alignGuides = ref<AlignResult>(NO_ALIGNMENT)

function guideStyle(guide: Guide, axis: 'vertical' | 'horizontal') {
  const w = canvasWidth.value || 1
  const h = canvasHeight.value || 1
  return axis === 'vertical'
    ? {
        left: `${(guide.at / w) * 100}%`,
        top: `${(guide.from / h) * 100}%`,
        height: `${((guide.to - guide.from) / h) * 100}%`
      }
    : {
        top: `${(guide.at / h) * 100}%`,
        left: `${(guide.from / w) * 100}%`,
        width: `${((guide.to - guide.from) / w) * 100}%`
      }
}

// Rubber-band (marquee) selection on empty canvas in edit mode. Coords are
// viewport px relative to the canvas element; the pointer id stays local for
// pointer capture.
const {
  rect: marqueeRect,
  visible: marqueeVisible,
  active: marqueeActive,
  moved: marqueeMoved,
  additive: marqueeAdditive,
  begin: marqueeBegin,
  update: marqueeUpdate,
  reset: marqueeReset
} = useMarquee()
const _marqueePointerId = ref<number | null>(null)
// When the user taps an object (no drag, no placing), pointer capture redirects
// the synthetic click to the canvas div. Suppress that canvas-click so it doesn't
// deselect the just-selected object.
const _suppressNextCanvasClick = ref(false)

// Pan-drag state (view mode, zoomed > 1)
const _panActive = ref(false)
const _panPointerId = ref<number | null>(null)
const _panStartX = ref(0)
const _panStartY = ref(0)
const _panStartScrollLeft = ref(0)
const _panStartScrollTop = ref(0)
const _panScroller = ref<HTMLElement | null>(null)

// Graph resize state
const _resizeId = ref<string | null>(null)
const _resizeInitW = ref(0)
const _resizeInitH = ref(0)
const _resizeStartX = ref(0)
const _resizeStartY = ref(0)
const localResizeDimensions = reactive<Record<string, { width: number; height: number }>>({})

function _snap(v: number): number {
  if (!props.snapGrid) return v
  return Math.round(v / props.snapGrid) * props.snapGrid
}

const bgImageUrl = computed(() => {
  const bg = props.config.background_image
  if (!bg) return null
  // A live settings preview may patch in a blob:/data: URL for a background
  // that hasn't been uploaded yet — use it verbatim instead of resolving it
  // as a server-side filename.
  if (/^(blob:|data:)/.test(bg)) return bg
  // Every upload gets a new name, so the browser may keep each one.
  return backgroundAssetUrl(bg)
})

// Canvas extents are sticky: a live `computed` would re-resize on every drag
// and re-anchor all other objects under the percent-based positioning below.
const _widthExtent = (o: BoardObjectType) =>
  o.x + (o.type === 'graph' ? (o.graph_width ?? 400) : 150)
const _heightExtent = (o: BoardObjectType) =>
  o.y + (o.type === 'graph' ? (o.graph_height ?? 200) : 150)
const _bboxW = ref(800)
const _bboxH = ref(600)
const isNagvisClassic = computed(() => props.config.render_mode === 'nagvis_classic')
function _setIfChanged(ref_: typeof _bboxW, next: number) {
  if (ref_.value !== next) ref_.value = next
}
// A persisted size is authoritative — using it verbatim is what keeps the reload
// divisor equal to the editor's. Only clamp up past it for stray objects placed
// beyond the canvas (e.g. via the API), using raw coords so the +150 padding
// can't silently re-inflate the locked size.
const _derivedW = () =>
  props.config.canvas_width != null
    ? props.config.objects.reduce((m, o) => Math.max(m, o.x), props.config.canvas_width)
    : props.config.objects.reduce((m, o) => Math.max(m, _widthExtent(o)), 800)
const _derivedH = () =>
  props.config.canvas_height != null
    ? props.config.objects.reduce((m, o) => Math.max(m, o.y), props.config.canvas_height)
    : props.config.objects.reduce((m, o) => Math.max(m, _heightExtent(o)), 600)
watch(
  () => props.config,
  () => {
    _setIfChanged(_bboxW, _derivedW())
    _setIfChanged(_bboxH, _derivedH())
  },
  { immediate: true }
)
watch(
  () => props.config.objects.length,
  () => {
    _setIfChanged(_bboxW, Math.max(_bboxW.value, _derivedW()))
    _setIfChanged(_bboxH, Math.max(_bboxH.value, _derivedH()))
  }
)

const bgImageNaturalSize = ref<{ w: number; h: number } | null>(null)
let _bgImageLoadToken = 0
watch(
  [bgImageUrl, isNagvisClassic],
  ([url, classic]) => {
    const token = ++_bgImageLoadToken
    if (!classic || !url) {
      bgImageNaturalSize.value = null
      return
    }
    const img = new Image()
    img.onload = () => {
      if (token !== _bgImageLoadToken) return
      if (img.naturalWidth > 0 && img.naturalHeight > 0) {
        bgImageNaturalSize.value = { w: img.naturalWidth, h: img.naturalHeight }
      }
    }
    img.onerror = () => {
      if (token === _bgImageLoadToken) bgImageNaturalSize.value = null
    }
    img.src = url
  },
  { immediate: true }
)

const canvasWidth = computed(() =>
  isNagvisClassic.value && bgImageNaturalSize.value ? bgImageNaturalSize.value.w : _bboxW.value
)
const canvasHeight = computed(() =>
  isNagvisClassic.value && bgImageNaturalSize.value ? bgImageNaturalSize.value.h : _bboxH.value
)

// Settings-preview fit: when rendered inside the Settings modal iframe the
// pane is much smaller than the parent canvas, so object pixel-positions
// look oversized against the shrunk-to-fit background image. Compute a
// shrink factor that maps the parent-sized content into the preview pane.
const previewFitZoom = computed(() => {
  if (!props.preview) return 1
  const pane = paneSize.value
  if (!pane.width || !pane.height || !canvasWidth.value || !canvasHeight.value) return 1
  return Math.min(1, pane.width / canvasWidth.value, pane.height / canvasHeight.value)
})

const canvasStyle = computed(() => {
  const bg = props.config.background_image
  const url = bgImageUrl.value
  const color = props.config.background_color
  // Anchor the canvas to the pane's pixel dimensions (not 100%) so CSS
  // `zoom` actually grows the element visually — on a percentage-sized
  // element Chrome divides the layout box by zoom and multiplies it back,
  // leaving the visual size unchanged (only descendants with pixel sizes
  // would visibly grow, which is why bg-image stayed put while objects
  // scaled).
  const pane = paneSize.value
  const fit = previewFitZoom.value
  let base: Record<string, string>
  if (props.preview && fit < 1 && canvasWidth.value && canvasHeight.value) {
    // Lay the element out at full content size so absolute-positioned
    // objects keep their coordinates, then shrink the whole thing via
    // CSS zoom — content + bg-image scale together.
    base = {
      width: `${canvasWidth.value}px`,
      height: `${canvasHeight.value}px`,
      zoom: String(fit)
    }
  } else if (isNagvisClassic.value && canvasWidth.value && canvasHeight.value) {
    // NagVis renders at native pixel size with scrollbars instead of
    // asymmetric-stretching to fit the pane.
    base = {
      width: `${canvasWidth.value}px`,
      height: `${canvasHeight.value}px`
    }
    if (userZoom.value !== 1) base.zoom = String(userZoom.value)
  } else if (userZoom.value !== 1 && pane.width && pane.height) {
    // Zoomed: anchor to the pane's pixel size so CSS `zoom` grows the element
    // visually (see note above) and the scroll container can pan it.
    base = { width: `${pane.width}px`, height: `${pane.height}px`, zoom: String(userZoom.value) }
  } else {
    // Fit (zoom 1): size via CSS 100% so the canvas tracks the pane without a
    // JS resize round-trip. Driving the pixel size from the observed pane size
    // lets a space-stealing scrollbar toggle the pane → re-size the canvas →
    // re-toggle the scrollbar, a flicker seen in Chrome fullscreen.
    base = { width: '100%', height: '100%' }
    // Only reachable while zoomed if the pane hasn't been measured yet.
    if (userZoom.value !== 1) base.zoom = String(userZoom.value)
  }
  if (color) base.backgroundColor = color
  if (bg) {
    base.backgroundImage = `url(${url})`
    base.backgroundRepeat = 'no-repeat'
    base.backgroundSize = '100% 100%'
  }
  return base
})

const ZOOM_MIN = 1
const ZOOM_MAX = 4
const ZOOM_STEP = 1.05
const userZoom = ref(1)
const paneSize = ref<{ width: number; height: number }>({ width: 0, height: 0 })

function onCanvasWheel(event: WheelEvent): void {
  if (props.editMode) return
  event.preventDefault()
  const factor = event.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP
  const next = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, userZoom.value * factor))
  if (next === userZoom.value) return
  const outer = findScrollAncestor(canvasEl.value)
  if (outer) {
    const rect = canvasEl.value!.getBoundingClientRect()
    const cx = event.clientX - rect.left
    const cy = event.clientY - rect.top
    const ratio = next / userZoom.value
    userZoom.value = next
    requestAnimationFrame(() => {
      outer.scrollLeft += cx * (ratio - 1)
      outer.scrollTop += cy * (ratio - 1)
    })
  } else {
    userZoom.value = next
  }
}

function resetZoom(): void {
  userZoom.value = 1
}

const canvasCursorClass = computed(() => {
  if (props.placing) return 'orb-canvas--placing'
  if (_panActive.value) return 'orb-canvas--panning'
  if (!props.editMode && (userZoom.value > 1 || isNagvisClassic.value))
    return 'orb-canvas--pannable'
  return ''
})

function onCanvasPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return
  // Edit mode: start a marquee selection on empty canvas (not on an object).
  if (props.editMode) {
    if (props.placing) return
    if ((event.target as HTMLElement | null)?.closest('[data-object-id]')) return
    const rect = canvasEl.value?.getBoundingClientRect()
    if (!rect) return
    marqueeBegin(
      event.clientX - rect.left,
      event.clientY - rect.top,
      event.shiftKey || event.ctrlKey || event.metaKey
    )
    _marqueePointerId.value = event.pointerId
    return
  }
  if (props.placing) return
  // Pan-on-drag activates whenever the canvas overflows the pane: either
  // the user zoomed in, or nagvis_classic renders at native size.
  if (userZoom.value <= 1 && !isNagvisClassic.value) return
  if ((event.target as HTMLElement | null)?.closest('[data-object-id]')) return
  const scroller = findScrollAncestor(canvasEl.value)
  if (!scroller) return
  _panActive.value = true
  _panPointerId.value = event.pointerId
  _panStartX.value = event.clientX
  _panStartY.value = event.clientY
  _panStartScrollLeft.value = scroller.scrollLeft
  _panStartScrollTop.value = scroller.scrollTop
  _panScroller.value = scroller
  canvasEl.value?.setPointerCapture(event.pointerId)
}

// canvasScale feeds child SVG layers (lines, arrows, line labels) that draw
// in display-px so their stroke widths and glyph shapes don't distort under
// the asymmetric bg-image stretch at zoom=1.
const canvasDisplaySize = ref<{ width: number; height: number }>({ width: 0, height: 0 })
const canvasScale = computed(() => ({
  sx: canvasWidth.value > 0 ? canvasDisplaySize.value.width / canvasWidth.value : 1,
  sy: canvasHeight.value > 0 ? canvasDisplaySize.value.height / canvasHeight.value : 1
}))
provide('canvasScale', canvasScale)
let canvasResizeObserver: ResizeObserver | null = null
let paneResizeObserver: ResizeObserver | null = null

function setIfChanged(
  target: { value: { width: number; height: number } },
  width: number,
  height: number
): void {
  if (target.value.width !== width || target.value.height !== height) {
    target.value = { width, height }
  }
}

onMounted(() => {
  const el = canvasEl.value
  if (!el) return
  canvasDisplaySize.value = { width: el.clientWidth, height: el.clientHeight }
  const pane = findScrollAncestor(el)
  if (pane) paneSize.value = { width: pane.clientWidth, height: pane.clientHeight }
  if (typeof ResizeObserver === 'undefined') return
  canvasResizeObserver = new ResizeObserver((entries) => {
    const entry = entries[0]
    if (!entry) return
    const box = entry.contentBoxSize?.[0]
    const w = box ? box.inlineSize : el.clientWidth
    const h = box ? box.blockSize : el.clientHeight
    setIfChanged(canvasDisplaySize, w, h)
  })
  canvasResizeObserver.observe(el)
  if (pane) {
    paneResizeObserver = new ResizeObserver(() => {
      setIfChanged(paneSize, pane.clientWidth, pane.clientHeight)
    })
    paneResizeObserver.observe(pane)
  }
})
onBeforeUnmount(() => {
  canvasResizeObserver?.disconnect()
  canvasResizeObserver = null
  paneResizeObserver?.disconnect()
  paneResizeObserver = null
})

function findScrollAncestor(el: HTMLElement | null): HTMLElement | null {
  let node: HTMLElement | null = el?.parentElement ?? null
  while (node) {
    const overflow = getComputedStyle(node).overflow
    if (/(auto|scroll)/.test(overflow)) return node
    node = node.parentElement
  }
  return null
}

watch(
  () => props.editMode,
  (edit) => {
    if (edit) userZoom.value = 1
  }
)

const nonLineObjects = computed(() => props.config.objects.filter((o) => o.type !== 'line'))

function isSelected(id: string): boolean {
  return props.selectedIds && props.selectedIds.length
    ? props.selectedIds.includes(id)
    : props.selectedObjectId === id
}

// An object without an explicit z inherits the board's default_z (NagVis-style
// global default), falling back to 1 for boards saved before that field existed.
function resolveZ(obj: BoardObjectType): number {
  return obj.z ?? props.config.default_z ?? 1
}

// Lines grouped into one SVG layer per distinct z so they interleave with the
// HTML object divs by z-index instead of always sitting in a single backdrop.
const lineLayers = computed(() => {
  const groups = new Map<number, BoardObjectType[]>()
  for (const obj of props.config.objects) {
    if (obj.type !== 'line') continue
    const z = resolveZ(obj)
    const bucket = groups.get(z)
    if (bucket) bucket.push(obj)
    else groups.set(z, [obj])
  }
  return [...groups.entries()].sort((a, b) => a[0] - b[0]).map(([z, lines]) => ({ z, lines }))
})

function objectWrapperStyle(obj: BoardObjectType) {
  const pos = localDragPositions[obj.id] ?? { x: obj.x, y: obj.y }
  const canDrag = props.editMode || props.isAdmin
  const clickable = props.config.click_action !== 'none'
  const cursor = canDrag
    ? _dragId.value === obj.id
      ? 'grabbing'
      : 'grab'
    : clickable
      ? 'pointer'
      : 'default'
  const matches = matchesSearch(obj)
  // Raise matches above other objects but stay below the z-50 hover/context
  // menu so it keeps receiving clicks while a filter is active.
  const zIndex = _dragId.value === obj.id ? 100 : filterActive.value && matches ? 49 : resolveZ(obj)
  // % positioning anchors the object to a fraction of the native coord
  // space; combined with bg-image at 100% 100%, the object stays on the
  // same bg-pixel regardless of how the canvas is scaled to fit the pane.
  const w = canvasWidth.value || 1
  const h = canvasHeight.value || 1
  // nagvis_classic anchors top-left; default centers on (x, y).
  const transform = isNagvisClassic.value ? 'none' : 'translate(-50%, -50%)'
  return {
    left: `${(pos.x / w) * 100}%`,
    top: `${(pos.y / h) * 100}%`,
    transform,
    cursor,
    zIndex,
    opacity: matches ? 1 : DIMMED_OPACITY,
    filter: matches ? undefined : DIMMED_FILTER,
    transition: 'opacity 120ms ease, filter 120ms ease'
  }
}

function matchesSearch(obj: BoardObjectType): boolean {
  return (
    objectMatchesFilter(obj, props.filterNeedle ?? '') &&
    passesProblemFilter(obj, props.problemsOnly, props.states[obj.id]?.state)
  )
}

const filterActive = computed(
  () => (props.filterNeedle ?? '').trim() !== '' || !!props.problemsOnly
)

function lineDimStyle(line: BoardObjectType) {
  const matches = matchesSearch(line)
  return {
    opacity: matches ? 1 : DIMMED_OPACITY,
    filter: matches ? undefined : DIMMED_FILTER,
    transition: 'opacity 120ms ease, filter 120ms ease',
    pointerEvents: 'auto' as const
  }
}

// ---- Pointer-capture drag handlers ----

// Translate a viewport-px coord (event.clientX/Y minus canvas rect.left/top)
// into the canvas's native coord space — the asymmetric-stretch canvas means
// 1px on screen != 1px in obj.x. Used by every drag/resize/place handler.
function viewportToNative(viewportX: number, viewportY: number, rect: DOMRect) {
  const sx = (canvasWidth.value || 1) / Math.max(rect.width, 1)
  const sy = (canvasHeight.value || 1) / Math.max(rect.height, 1)
  return { x: viewportX * sx, y: viewportY * sy }
}

function onObjectPointerDown(event: PointerEvent, obj: BoardObjectType) {
  if (event.button === 2) return // right-click: let contextmenu event fire normally
  _suppressNextCanvasClick.value = false
  if (!props.editMode) return
  const canvas = canvasEl.value
  if (!canvas) return
  const rect = canvas.getBoundingClientRect()
  const cursorNative = viewportToNative(event.clientX - rect.left, event.clientY - rect.top, rect)
  _dragOffX.value = cursorNative.x - obj.x
  _dragOffY.value = cursorNative.y - obj.y
  _dragInitX.value = obj.x
  _dragInitY.value = obj.y
  _didMove.value = false
  _dragId.value = obj.id
  _dragObj.value = obj
  _dragPointerId.value = event.pointerId
  localDragPositions[obj.id] = { x: obj.x, y: obj.y }
  // Group drag: when the grabbed object is part of a multi-selection, the other
  // selected non-line objects move with it by the same delta.
  _groupMembers = collectGroupMembers(props.config.objects, props.selectedIds, obj.id, (o) => [
    o.x,
    o.y
  ])
  for (const m of _groupMembers) localDragPositions[m.id] = { x: m.init[0], y: m.init[1] }
  const moving = new Set([obj.id, ..._groupMembers.map((m) => m.id)])
  _alignTargets = props.config.objects
    .filter((o) => o.type !== 'line' && !moving.has(o.id))
    .map((o) => ({ x: o.x, y: o.y }))
  alignGuides.value = NO_ALIGNMENT
}

function onGraphResizeStart(event: PointerEvent, obj: BoardObjectType) {
  if (!canvasEl.value) return
  canvasEl.value.setPointerCapture(event.pointerId)
  _resizeId.value = obj.id
  if (obj.type === 'textbox') {
    // For ``auto``-sized textboxes (no stored width/height) start the
    // resize from what the user actually sees on screen.
    const handle = event.target as HTMLElement | null
    const rect = handle?.parentElement?.getBoundingClientRect()
    _resizeInitW.value = obj.textbox_width ?? Math.round(rect?.width ?? 200)
    _resizeInitH.value = obj.textbox_height ?? Math.round(rect?.height ?? 40)
  } else {
    _resizeInitW.value = obj.graph_width ?? 400
    _resizeInitH.value = obj.graph_height ?? 200
  }
  _resizeStartX.value = event.clientX
  _resizeStartY.value = event.clientY
  localResizeDimensions[obj.id] = { width: _resizeInitW.value, height: _resizeInitH.value }
}

function onCanvasPointerMove(event: PointerEvent) {
  if (marqueeActive.value && canvasEl.value) {
    const rect = canvasEl.value.getBoundingClientRect()
    const crossed = marqueeUpdate(event.clientX - rect.left, event.clientY - rect.top)
    if (crossed && _marqueePointerId.value !== null) {
      try {
        canvasEl.value.setPointerCapture(_marqueePointerId.value)
      } catch {
        // pointer may have ended already
      }
    }
    return
  }
  if (_panActive.value && _panScroller.value) {
    const scroller = _panScroller.value
    scroller.scrollLeft = _panStartScrollLeft.value - (event.clientX - _panStartX.value)
    scroller.scrollTop = _panStartScrollTop.value - (event.clientY - _panStartY.value)
    return
  }

  const rid = _resizeId.value
  if (rid) {
    const w = Math.max(50, _resizeInitW.value + (event.clientX - _resizeStartX.value))
    const h = Math.max(30, _resizeInitH.value + (event.clientY - _resizeStartY.value))
    localResizeDimensions[rid] = { width: Math.round(w), height: Math.round(h) }
    return
  }

  const id = _dragId.value
  if (!id || !canvasEl.value) return
  const rect = canvasEl.value.getBoundingClientRect()
  const cursorNative = viewportToNative(event.clientX - rect.left, event.clientY - rect.top, rect)
  const rawX = Math.round(cursorNative.x - _dragOffX.value)
  const rawY = Math.round(cursorNative.y - _dragOffY.value)
  // Aligning with another object wins over the grid; Alt drags freely of it.
  const reach = viewportToNative(GUIDE_SNAP_PX, GUIDE_SNAP_PX, rect)
  const align = event.altKey
    ? NO_ALIGNMENT
    : alignToObjects({ x: rawX, y: rawY }, _alignTargets, reach)
  const x = Math.max(0, align.x ?? _snap(rawX))
  const y = Math.max(0, align.y ?? _snap(rawY))
  if (
    !_didMove.value &&
    // Measured on the unsnapped position, so a jittery click on an object near
    // a guide or grid line does not count as a move and pull it there.
    (Math.abs(rawX - _dragInitX.value) > 4 || Math.abs(rawY - _dragInitY.value) > 4)
  ) {
    _didMove.value = true
    if (_dragPointerId.value !== null && canvasEl.value) {
      try {
        canvasEl.value.setPointerCapture(_dragPointerId.value)
      } catch {
        // pointer may have ended between pointerdown and first move
      }
    }
    emit('object-drag-start', id)
  }
  localDragPositions[id] = { x, y }
  alignGuides.value = _didMove.value ? align : NO_ALIGNMENT
  if (_groupMembers.length) {
    const moves = applyGroupDelta(_groupMembers, [x - _dragInitX.value, y - _dragInitY.value], 0)
    for (const [mid, [mx, my]] of moves) localDragPositions[mid] = { x: mx, y: my }
  }
}

function onCanvasPointerUp(event: PointerEvent) {
  if (marqueeActive.value) {
    const wasMoved = marqueeMoved.value
    const r = marqueeRect.value
    const additive = marqueeAdditive.value
    marqueeReset()
    const pid = _marqueePointerId.value
    _marqueePointerId.value = null
    if (pid !== null) {
      try {
        canvasEl.value?.releasePointerCapture(pid)
      } catch {
        // pointer may already be released
      }
    }
    if (wasMoved && canvasEl.value) {
      const rect = canvasEl.value.getBoundingClientRect()
      const a = viewportToNative(r.left, r.top, rect)
      const b = viewportToNative(r.left + r.width, r.top + r.height, rect)
      const ids = props.config.objects
        .filter((o) => o.type !== 'line' && o.x >= a.x && o.x <= b.x && o.y >= a.y && o.y <= b.y)
        .map((o) => o.id)
      emit('marquee-select', ids, additive)
      _suppressNextCanvasClick.value = true
    }
    return
  }
  if (_panActive.value) {
    _panActive.value = false
    if (_panPointerId.value !== null) {
      try {
        canvasEl.value?.releasePointerCapture(_panPointerId.value)
      } catch {
        // pointer may already be released
      }
    }
    _panPointerId.value = null
    _panScroller.value = null
    _suppressNextCanvasClick.value = true
    return
  }

  const rid = _resizeId.value
  if (rid) {
    _resizeId.value = null
    const dims = localResizeDimensions[rid]
    delete localResizeDimensions[rid]
    if (dims) emit('graph-resize-end', rid, dims.width, dims.height)
    return
  }

  const id = _dragId.value
  _dragId.value = null
  _dragObj.value = null
  alignGuides.value = NO_ALIGNMENT
  _alignTargets = []
  _dragPointerId.value = null

  if (!id) {
    if (props.placing) emit('canvas-click', event)
    return
  }
  const pos = localDragPositions[id]
  delete localDragPositions[id]
  const group = _groupMembers
  _groupMembers = []
  // Clear members unconditionally — a no-move click must not leak overrides.
  const moves = [{ id, x: pos?.x ?? 0, y: pos?.y ?? 0 }]
  for (const m of group) {
    const mp = localDragPositions[m.id]
    delete localDragPositions[m.id]
    if (mp) moves.push({ id: m.id, x: mp.x, y: mp.y })
  }
  if (_didMove.value && pos) {
    // Pointer capture redirects the post-drag synthetic click to the canvas;
    // suppress it so it doesn't deselect the just-moved object(s).
    _suppressNextCanvasClick.value = true
    if (group.length) emit('objects-drag-end', moves)
    else emit('object-drag-end', id, pos.x, pos.y)
  } else if (!_didMove.value && props.placing) {
    emit('canvas-click', event)
  }
  // !_didMove && !placing: nothing to do — native click on the object div
  // fires @click.stop="onObjectClick", and @click.stop prevents the event
  // from bubbling to the canvas wrapper, so no spurious canvas-click.
}

// ---- Event delegation ----

function onLineClick(line: BoardObjectType) {
  if (props.editMode) {
    emit('object-click', line)
    return
  }
  // In view mode lines navigate the same way icons do (URL → CMK view).
  onObjectClick(line)
}

function onObjectClick(obj: BoardObjectType, event?: MouseEvent) {
  if (props.preview) return
  // Suppress navigation click if the pointer just completed a real drag move
  if (_didMove.value) return
  closeMenus()
  emit('object-click', obj, event)
}

function onObjectContextMenu(event: MouseEvent, obj: BoardObjectType) {
  openContextMenu(event, obj)
}

function onCanvasClick(event: MouseEvent) {
  if (_suppressNextCanvasClick.value) {
    _suppressNextCanvasClick.value = false
    return
  }
  closeMenus()
  emit('canvas-click', event)
}

// ---- Hover / Context menus (view mode only) ----

// Shared hover-card state machine (position, anchor flip, close grace);
// `stateOverride` carries synthetic objects (BI subtree nodes) that aren't
// in `states`. State resolves from the props map so radar boards keep their
// own filtered map.
const objectHover = useObjectHoverMenu({
  resolveState: (obj) => props.states[obj.id]
})
const contextMenu = reactive({
  visible: false,
  object: null as BoardObjectType | null,
  x: 0,
  y: 0
})

// `state?:`-style optional props reject an explicit `undefined` under
// exactOptionalPropertyTypes — spread the prop in only when a value exists.
const contextMenuStateProps = computed<{ state?: ObjectState }>(() => {
  const state = contextMenu.object ? props.states[contextMenu.object.id] : undefined
  return state !== undefined ? { state } : {}
})

function lineDragProps(id: string): { dragCoords?: (typeof props.lineDragPositions)[string] } {
  const dragCoords = props.lineDragPositions[id]
  return dragCoords !== undefined ? { dragCoords } : {}
}

function objectPosById(id: string): { x: number; y: number } | null {
  const live = localDragPositions[id]
  if (live) return { x: live.x, y: live.y }
  const o = props.config.objects.find((obj) => obj.id === id)
  return o ? { x: o.x, y: o.y } : null
}

// Rendered icon footprint (display px) for an object, mirroring the size that
// feeds <BoardObject :icon-size>. Used to anchor bound line endpoints on the
// object's edge rather than its centre.
function objectRenderSize(o: BoardObjectType): number {
  return (
    o.display?.image_size ??
    (o.display?.mode === 'gadget'
      ? GADGET_DEFAULT_SIZE
      : (props.iconSizeOverride ?? props.config.icon_size ?? settingsStore.settings.icon_size))
  )
}

interface Footprint {
  x: number
  y: number
  halfX: number
  halfY: number
}

function objectFootprintById(id: string): Footprint | null {
  const pos = objectPosById(id)
  if (!pos) return null
  // Touch canvasDisplaySize so the measurement re-runs on mount/resize.
  void canvasDisplaySize.value
  const m = measuredIconOffset(id)
  // Anchor on the live position plus the measured icon offset: the offset is
  // layout-stable, so a dragged object's line follows without a frame of lag.
  if (m) return { x: pos.x + m.offX, y: pos.y + m.offY, halfX: m.halfX, halfY: m.halfY }
  const o = props.config.objects.find((obj) => obj.id === id)
  if (!o) return null
  const size = objectRenderSize(o)
  const { sx, sy } = canvasScale.value
  return { x: pos.x, y: pos.y, halfX: size / 2 / sx, halfY: size / 2 / sy }
}

// Board-coord offset of an object's *visible* icon from its (x, y) anchor, plus
// the icon's half-extents — read from the rendered DOM. A caption shifts the
// icon up inside the centred stack, so a line bound to the anchor would end in
// the icon's centre instead of on its edge. The icon is the stack's first
// child; the caption (last child) is excluded.
function measuredIconOffset(
  id: string
): { offX: number; offY: number; halfX: number; halfY: number } | null {
  const canvas = canvasEl.value
  if (!canvas) return null
  const wrapper = canvas.querySelector<HTMLElement>(
    `.orb-canvas__object[data-object-id="${CSS.escape(id)}"]`
  )
  const icon = wrapper?.querySelector('.orb-obj__stack')?.firstElementChild
  if (!wrapper || !icon) return null
  const ir = icon.getBoundingClientRect()
  if (ir.width === 0 || ir.height === 0) return null
  const crect = canvas.getBoundingClientRect()
  const wr = wrapper.getBoundingClientRect()
  // The wrapper is centred on (x, y) by default, or top-left-anchored in classic
  // mode — match that so the offset is measured against the same anchor point.
  const anchorX = isNagvisClassic.value ? wr.left : wr.left + wr.width / 2
  const anchorY = isNagvisClassic.value ? wr.top : wr.top + wr.height / 2
  const anchor = viewportToNative(anchorX - crect.left, anchorY - crect.top, crect)
  const centre = viewportToNative(
    ir.left + ir.width / 2 - crect.left,
    ir.top + ir.height / 2 - crect.top,
    crect
  )
  const dim = viewportToNative(ir.width, ir.height, crect)
  return {
    offX: centre.x - anchor.x,
    offY: centre.y - anchor.y,
    halfX: dim.x / 2,
    halfY: dim.y / 2
  }
}

// Point on the footprint's edge along the ray from its centre toward
// (towardX, towardY) — the side (left/right/top/bottom) that faces the rest of
// the line, so the stroke and any arrowhead land on the icon's border instead
// of being buried under its centre.
function edgePoint(fp: Footprint, towardX: number, towardY: number): { x: number; y: number } {
  const dx = towardX - fp.x
  const dy = towardY - fp.y
  if (dx === 0 && dy === 0) return { x: fp.x, y: fp.y }
  const tx = dx !== 0 ? fp.halfX / Math.abs(dx) : Infinity
  const ty = dy !== 0 ? fp.halfY / Math.abs(dy) : Infinity
  const t = Math.min(tx, ty)
  return { x: fp.x + dx * t, y: fp.y + dy * t }
}

function boundCoordsFor(line: BoardObjectType): {
  x?: number
  y?: number
  x2?: number
  y2?: number
} {
  const start = line.start_ref ? objectFootprintById(line.start_ref) : null
  const end = line.end_ref ? objectFootprintById(line.end_ref) : null
  // A bend wins as the aim point for both ends; otherwise each end aims at the
  // opposite endpoint (the other object's centre, or the free coordinate).
  const hasMid = line.mid_x != null && line.mid_y != null
  const r: { x?: number; y?: number; x2?: number; y2?: number } = {}
  if (start) {
    const toX = hasMid ? line.mid_x! : (end?.x ?? line.x2 ?? line.x + 50)
    const toY = hasMid ? line.mid_y! : (end?.y ?? line.y2 ?? line.y + 50)
    const p = edgePoint(start, toX, toY)
    r.x = p.x
    r.y = p.y
  }
  if (end) {
    const toX = hasMid ? line.mid_x! : (start?.x ?? line.x)
    const toY = hasMid ? line.mid_y! : (start?.y ?? line.y)
    const p = edgePoint(end, toX, toY)
    r.x2 = p.x
    r.y2 = p.y
  }
  return r
}

function openHoverMenu(event: MouseEvent, obj: BoardObjectType) {
  if (props.preview) return
  objectHover.open(obj, event)
}

function openSubtreeHover(event: MouseEvent, obj: BoardObjectType, state: ObjectState) {
  objectHover.open(obj, event, { stateOverride: state })
}

function openContextMenu(event: MouseEvent, obj: BoardObjectType) {
  if (props.states[obj.id]?.state === 'NO_PERMISSION') return
  contextMenu.object = obj
  contextMenu.x = event.pageX
  contextMenu.y = event.pageY
  contextMenu.visible = true
}

function onContextMenuEdit() {
  const obj = contextMenu.object
  const x = contextMenu.x
  const y = contextMenu.y
  closeMenus()
  if (obj) emit('object-contextmenu', obj, { left: x, top: y, right: x, bottom: y })
}

function onContextMenuDelete() {
  const obj = contextMenu.object
  closeMenus()
  if (obj) emit('object-delete', obj)
}

function onContextMenuDuplicate() {
  const obj = contextMenu.object
  closeMenus()
  if (obj) emit('object-duplicate', obj)
}

function onContextMenuStraighten() {
  const obj = contextMenu.object
  closeMenus()
  if (obj) emit('object-straighten', obj)
}

function onContextMenuDetach() {
  const obj = contextMenu.object
  closeMenus()
  if (obj) emit('object-detach', obj)
}

function closeMenus() {
  objectHover.close()
  contextMenu.visible = false
}

function getMapPosition(event: MouseEvent): { x: number; y: number } {
  if (!canvasEl.value) return { x: 0, y: 0 }
  const rect = canvasEl.value.getBoundingClientRect()
  return viewportToNative(event.clientX - rect.left, event.clientY - rect.top, rect)
}

defineExpose({
  getCanvasEl: () => canvasEl.value,
  getMapPosition,
  resetZoom,
  getNativeSize: () => ({ w: canvasWidth.value, h: canvasHeight.value })
})
</script>

<style scoped>
.orb-canvas {
  position: relative;
  background: var(--bg);
  user-select: none;

  /* Own stacking context so objects sent to back (negative z-index) stay above
     the canvas background instead of vanishing behind it. */
  isolation: isolate;
}

.orb-canvas--placing {
  cursor: crosshair;
}

.orb-canvas--panning {
  cursor: grabbing;
}

.orb-canvas--pannable {
  cursor: grab;
}

.orb-canvas__guide {
  position: absolute;
  z-index: 101;
  pointer-events: none;
}

.orb-canvas__guide--vertical {
  width: 0;
  border-left: 1px dashed #f43f5e;
}

.orb-canvas__guide--horizontal {
  height: 0;
  border-top: 1px dashed #f43f5e;
}

.orb-canvas__grid {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}

.orb-canvas__line-layer {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
}

.orb-canvas__object {
  position: absolute;
}

.orb-canvas__marquee {
  position: absolute;
  z-index: 90;
  border: 1px solid var(--color-corporate-green-50, #4ade80);
  background: rgb(74 222 128 / 12%);
  pointer-events: none;
}

.orb-canvas__object--bind-target {
  outline: 3px solid #22c55e;
  outline-offset: 3px;
  border-radius: 8px;
}

.orb-canvas__object--selected {
  outline: 2px dashed var(--color-corporate-green-50, #4ade80);
  outline-offset: 4px;
  border-radius: 6px;
}
</style>
