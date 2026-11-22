import { describe, expect, it } from 'vitest'

import { hasSafeUrlAuthority, sanitizeTemplateHtml } from './sanitize'

describe('sanitizeTemplateHtml', () => {
  it('keeps allowed markup', () => {
    const html = '<b>bold</b> <span class="x" style="color:red">red</span><br><ul><li>a</li></ul>'
    expect(sanitizeTemplateHtml(html)).toBe(
      '<b>bold</b> <span class="x" style="color:red">red</span><br /><ul><li>a</li></ul>'
    )
  })

  it('keeps table layouts and images (NagVis template convention)', () => {
    expect(sanitizeTemplateHtml('<table><tbody><tr><td>cell</td></tr></tbody></table>')).toBe(
      '<table><tbody><tr><td>cell</td></tr></tbody></table>'
    )
    expect(sanitizeTemplateHtml('<img src="images/icon.png" alt="x" />')).toBe(
      '<img src="images/icon.png" alt="x" />'
    )
  })

  it('drops an image source that is external or no image file (render-time beacon)', () => {
    for (const src of ['https://example.com/icon.png', '//evil.example/x.png', 'view.py?x=1']) {
      expect(sanitizeTemplateHtml(`<img src="${src}" alt="x" />`)).toBe('<img alt="x" />')
    }
  })

  it('keeps links with http/https/mailto/tel schemes', () => {
    for (const href of ['https://example.com', 'mailto:a@b.c', 'tel:+4912345']) {
      expect(sanitizeTemplateHtml(`<a href="${href}" target="_self">x</a>`)).toBe(
        `<a href="${href}" target="_blank" rel="noopener noreferrer nofollow">x</a>`
      )
    }
  })

  it('strips script tags entirely', () => {
    expect(sanitizeTemplateHtml('before<script>alert(1)</script>after')).toBe('beforeafter')
  })

  it('strips event handler attributes', () => {
    expect(sanitizeTemplateHtml('<b onclick="alert(1)">x</b>')).toBe('<b>x</b>')
    expect(sanitizeTemplateHtml('<span onmouseover="alert(1)">x</span>')).toBe('<span>x</span>')
    expect(sanitizeTemplateHtml('<img src="x.png" onerror="alert(1)" />')).toBe(
      '<img src="x.png" />'
    )
  })

  it('strips javascript: URLs', () => {
    expect(sanitizeTemplateHtml('<a href="javascript:alert(1)">x</a>')).toBe(
      '<a rel="noopener noreferrer nofollow" target="_blank">x</a>'
    )
  })

  it('keeps target and rel off every tag but a link', () => {
    expect(sanitizeTemplateHtml('<span target="_top" rel="opener">x</span>')).toBe('<span>x</span>')
  })

  it('drops a remote access link a handler would read as options', () => {
    expect(sanitizeTemplateHtml('<a href="ssh://-oProxyCommand=x@host">x</a>')).toBe(
      '<a rel="noopener noreferrer nofollow" target="_blank">x</a>'
    )
  })

  it('blocks url() spelled with escapes, comments or line breaks', () => {
    for (const v of ['u\\72l(x)', 'u/**/rl(x)', 'red\nurl(x)']) {
      expect(sanitizeTemplateHtml(`<div style="color:${v}">x</div>`)).toBe('<div>x</div>')
    }
  })

  it('blocks overlay/positioning styles but keeps cosmetic ones', () => {
    expect(
      sanitizeTemplateHtml('<div style="position:fixed;inset:0;z-index:9999;color:red">x</div>')
    ).toBe('<div style="color:red">x</div>')
    expect(sanitizeTemplateHtml('<span style="opacity:0">x</span>')).toBe('<span>x</span>')
  })

  it('blocks url() values in styles (exfiltration ping)', () => {
    expect(
      sanitizeTemplateHtml('<div style="background-color:url(https://evil.example)">x</div>')
    ).toBe('<div>x</div>')
  })

  it('drops disallowed tags but keeps their text content', () => {
    expect(sanitizeTemplateHtml('<button>t</button><form>f</form>')).toBe('tf')
  })
})

describe('hasSafeUrlAuthority', () => {
  it('accepts [user@]host[:port] and every non-handler URL', () => {
    for (const url of ['ssh://root@db01:22', 'vnc://[::1]:5900', 'https://x/-o', '/rel']) {
      expect(hasSafeUrlAuthority(url)).toBe(true)
    }
  })

  it('refuses handler URLs carrying options, also after browser normalisation', () => {
    for (const url of [
      'ssh://-oProxyCommand=x@host',
      ' ssh://-oProxyCommand=x@host',
      's\tsh://-oProxyCommand=x@host',
      'rdp://host%20/admin',
      'telnet://host x'
    ]) {
      expect(hasSafeUrlAuthority(url)).toBe(false)
    }
  })
})
