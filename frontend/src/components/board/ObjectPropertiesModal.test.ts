import { flushPromises, shallowMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { BoardObject } from '@/types/api'

import ObjectPropertiesModal from './ObjectPropertiesModal.vue'

// The dialog loads metric / board / image choices on mount; any API call
// resolves empty so the test only exercises the form layout.
vi.mock('@/api/client', () => {
  const empty = new Proxy({}, { get: () => vi.fn().mockResolvedValue([]) })
  return { boardsApi: empty, connectionsApi: empty, imagesApi: empty }
})

function makeObject(mode: 'icon' | 'text', show: boolean, stateBorder = false): BoardObject {
  // stateBorder also switches the state background on, so one mount covers both.
  return {
    id: 'svc_1',
    type: 'service',
    x: 0,
    y: 0,
    host_name: 'web01',
    service_description: 'CPU load',
    display: { mode, state_border: stateBorder, state_background: stateBorder },
    label: { show, x: 0, y: 0, size: 11, color: '#ffffff', background: 'transparent' },
    url_target: '_blank'
  }
}

async function mountModal(mode: 'icon' | 'text', show: boolean, stateBorder = false) {
  const wrapper = shallowMount(ObjectPropertiesModal, {
    props: { object: makeObject(mode, show, stateBorder), connectionId: 'c1' },
    global: { renderStubDefaultSlot: true }
  })
  await flushPromises()
  return wrapper
}

function fieldLabels(wrapper: Awaited<ReturnType<typeof mountModal>>, disabledOnly: boolean) {
  return wrapper
    .findAll('.field-row')
    .filter(
      (row) =>
        !disabledOnly ||
        row.classes('orb-props__disabled') ||
        row.element.closest('.orb-props__disabled')
    )
    .map((row) => row.find('label.field-label').text())
}

describe('ObjectPropertiesModal – text only', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('greys out the fields without effect and keeps the effective label fields editable', async () => {
    const disabled = fieldLabels(await mountModal('text', false), true)
    expect(disabled).toEqual(expect.arrayContaining(['Show label', 'Color', 'Size', 'Custom icon']))
    expect(disabled).not.toContain('Label text')
    expect(disabled).not.toContain('Offset X')
  })

  it('still greys out the label fields when an icon hides its label', async () => {
    const disabled = fieldLabels(await mountModal('icon', false), true)
    expect(disabled).toEqual(expect.arrayContaining(['Label text', 'Color', 'Offset X']))
    expect(disabled).not.toContain('Show label')
    expect(disabled).not.toContain('Custom icon')
  })

  it('offers a state border only for text-only objects and greys out the border color then', async () => {
    // The "Background & border" fields sit behind a collapsed toggle.
    const text = await mountModal('text', true, true)
    await text.find('button.orb-props__toggle').trigger('click')
    expect(fieldLabels(text, false)).toEqual(
      expect.arrayContaining(['Border by state', 'Background by state'])
    )
    expect(fieldLabels(text, true)).toEqual(expect.arrayContaining(['Border color', 'Background']))

    const icon = await mountModal('icon', true)
    await icon.find('button.orb-props__toggle').trigger('click')
    expect(fieldLabels(icon, false)).not.toContain('Border by state')
    expect(fieldLabels(icon, false)).not.toContain('Background by state')
    expect(fieldLabels(icon, true)).not.toContain('Border color')
    expect(fieldLabels(icon, true)).not.toContain('Background')
  })
})

describe('ObjectPropertiesModal – geo bundle', () => {
  beforeEach(() => setActivePinia(createPinia()))

  const bundle: BoardObject = {
    id: 'dyngroup_1',
    type: 'dyngroup',
    x: 0,
    y: 0,
    lat: 1,
    lng: 2,
    object_types: 'host',
    object_filter: 'Filter: name = srv1\nFilter: name = srv2\nOr: 2\n',
    bundle_kind: 'location',
    bundle_hosts: ['srv1', 'srv2'],
    label: { show: true, x: 0, y: 0, size: 11, color: '#ffffff', background: 'transparent' },
    url_target: '_blank'
  }

  it('lists the members instead of an editable filter and saves no filter', async () => {
    const wrapper = shallowMount(ObjectPropertiesModal, {
      props: { object: bundle, connectionId: 'c1' },
      global: { renderStubDefaultSlot: true }
    })
    await flushPromises()
    expect(wrapper.find('textarea.orb-props__code-input').exists()).toBe(false)
    expect(wrapper.text()).toContain('srv1, srv2')
    expect(wrapper.text()).toContain('Hosts placed at this location join automatically.')

    await (wrapper.vm as unknown as { save: () => Promise<void> }).save()
    const saved = wrapper.emitted('save')?.[0]?.[0] as Record<string, unknown>
    expect(saved).toBeDefined()
    expect(saved).not.toHaveProperty('object_filter')
    expect(saved).not.toHaveProperty('object_types')
  })

  async function saved(obj: BoardObject, precision?: number) {
    const wrapper = shallowMount(ObjectPropertiesModal, {
      props: { object: obj, connectionId: 'c1' },
      global: { renderStubDefaultSlot: true }
    })
    await flushPromises()
    const select = wrapper.find('#orb-props-bundle-precision')
    if (precision !== undefined) await select.setValue(String(precision))
    await (wrapper.vm as unknown as { save: () => Promise<void> }).save()
    return {
      offered: select.exists(),
      updates: wrapper.emitted('save')?.[0]?.[0] as Record<string, unknown>
    }
  }

  it('lets a location bundle match hosts within a chosen distance', async () => {
    const { offered, updates } = await saved(bundle, 2)
    expect(offered).toBe(true)
    expect(updates.bundle_precision).toBe(2)
  })

  it('leaves the precision alone on a save that does not change it', async () => {
    expect((await saved(bundle)).updates).not.toHaveProperty('bundle_precision')
  })

  it('shows a stored precision outside the offered distances', async () => {
    const wrapper = shallowMount(ObjectPropertiesModal, {
      props: { object: { ...bundle, bundle_precision: 7 }, connectionId: 'c1' },
      global: { renderStubDefaultSlot: true }
    })
    await flushPromises()
    const select = wrapper.find<HTMLSelectElement>('#orb-props-bundle-precision')
    expect(select.element.value).toBe('7')
    expect(select.text()).toContain('7 decimal places')
  })

  it('offers no distance for a static bundle', async () => {
    const { offered, updates } = await saved({ ...bundle, bundle_kind: 'static' })
    expect(offered).toBe(false)
    expect(updates).not.toHaveProperty('bundle_precision')
  })
})
