import { describe, expect, it } from 'vitest'

import { isSafeAutoLoadUrl, safeGraphUrl, safeTileUrl } from './autoLoadUrl'
import { resolveImageRef } from './presentationElements'

const own = `${window.location.protocol}//${window.location.hostname}`

describe('isSafeAutoLoadUrl', () => {
  it('lets a URL on another host load anything', () => {
    expect(isSafeAutoLoadUrl('graph', 'https://grafana.example/x.php')).toBe(true)
    expect(isSafeAutoLoadUrl('image', 'https://cdn.example/avatar?id=7')).toBe(true)
    expect(isSafeAutoLoadUrl('graph', 'https://grafana.example/render?var=a\\b')).toBe(true)
  })

  it('keeps read-only pages and files of this site', () => {
    for (const [kind, url] of [
      ['graph', '/site/check_mk/graph_image.py?host=h'],
      ['graph', `${own}:8443/site/check_mk/view.py?view_name=host`],
      ['graph', '/site/pnp4nagios/index.php/image?host=h'],
      ['image', '/site/check_mk/images/icon_host.png'],
      ['tile', '/site/tiles/{z}/{x}/{y}.png']
    ] as const) {
      expect(isSafeAutoLoadUrl(kind, url)).toBe(true)
    }
  })

  it('refuses pages that act, program paths and backgrounds of this site', () => {
    for (const [kind, url] of [
      ['graph', '/site/check_mk/logout.py'],
      ['graph', `${own}/site/check_mk/logout.py`],
      ['graph', '/site/check_mk/wato.py/view.py'],
      ['graph', '/site/check_mk/wato.py/check_mk/view.py'],
      ['graph', '/site/nagvis/ajax_handler.php/grafana/d/x'],
      [
        'graph',
        `${window.location.protocol}//${window.location.hostname}./site/check_mk/logout.py`
      ],
      ['graph', '/site/check_mk\\logout.py'],
      ['graph', '/site/orbvis/boards/%62ackgrounds/a.png'],
      ['graph', 'javascript:alert(1)'],
      ['image', '/site/check_mk/logout.py/x.png'],
      ['tile', '/site/check_mk/logout.py?{z}'],
      ['tile', '/site/check_mk/logout.py{r}?x={z}'],
      ['tile', '/site/orbvis/api/v1/boards?{z}{x}{y}'],
      ['graph', 'http://localhost/site/check_mk/logout.py']
    ] as const) {
      expect(isSafeAutoLoadUrl(kind, url)).toBe(false)
    }
  })
})

describe('load sites', () => {
  it('falls back to the tile proxy and blanks a refused graph', () => {
    expect(safeTileUrl('/site/check_mk/logout.py?{z}')).toBeNull()
    expect(safeTileUrl('https://{s}.t.example/{z}/{x}/{y}.png')).toBe(
      'https://{s}.t.example/{z}/{x}/{y}.png'
    )
    expect(safeGraphUrl('/site/check_mk/logout.py')).toBe('')
  })

  it('resolves library images and refuses pages as images', () => {
    expect(resolveImageRef('logo.png')).toMatch(/images\/logo\.png$/)
    expect(resolveImageRef('https://cdn.example/a.svg?v=2')).toBe('https://cdn.example/a.svg?v=2')
    expect(resolveImageRef('data:image/png;base64,AAAA')).toBe('data:image/png;base64,AAAA')
    for (const ref of ['/site/check_mk/logout.py', '..']) {
      expect(resolveImageRef(ref)).toBe('')
    }
  })
})
