import sanitizeHtml from 'sanitize-html'

// Single source for every URL sink fed by board data (template hrefs here,
// click navigation in boardNavigation.ts). Mirrors the backend allowlist in
// backend/app/schemas/_validators.py — keep the three in sync. The remote
// access schemes (ssh/rdp/…) are user-mediated OS handlers monitoring boards
// traditionally link on host objects; none of them is script-capable.
export const SAFE_URL_SCHEMES = [
  'http',
  'https',
  'mailto',
  'tel',
  'ssh',
  'telnet',
  'rdp',
  'vnc',
  'ftp'
]

// The remote access schemes are handed to a local OS handler that splits the URL
// into command arguments, so the scheme alone is not enough: a user or host
// starting with "-" arrives as an option (ssh://-oProxyCommand=…@host runs a
// command), whitespace or a percent escape hides one argument inside another.
// Mirrors _OS_HANDLER_URL in backend/app/schemas/_validators.py.
const OS_HANDLER_SCHEMES = ['ssh:', 'telnet:', 'rdp:', 'vnc:']
const OS_HANDLER_URL =
  /^(?:\/\/)?(?:[A-Za-z0-9_.~][A-Za-z0-9_.~-]*@)?(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?(?:[/?#][^\s%\\]*)?$/

export function hasSafeUrlAuthority(url: string): boolean {
  // A browser strips ASCII tab/newline/CR from anywhere in a URL and trims
  // leading control characters and spaces before it parses the scheme, so parse
  // the same normalized form here. Without it " ssh://…" or "s\tsh://…" reads as
  // a non-OS scheme and slips through, yet still launches the OS handler.
  const normalized = url.replace(/[\t\n\r]/g, '').replace(/^[\p{Cc} ]+/u, '')
  const scheme = normalized.slice(0, normalized.indexOf(':') + 1).toLowerCase()
  if (!OS_HANDLER_SCHEMES.includes(scheme)) return true
  return OS_HANDLER_URL.test(normalized.slice(scheme.length))
}

// The browser loads a template image with the viewer's session on every hover,
// so it must be a relative image file.
const IMAGE_FILE_URL = /^[^?#\\]*\.(?:png|gif|jpe?g|svg|webp|bmp|ico)$/i

export function isImageFileUrl(url: string): boolean {
  return IMAGE_FILE_URL.test(url.trim())
}

// Allowlist for user-defined hover/context templates. Interpolated monitoring
// data (plugin output, host names) must never become a script vector. Beyond
// the former DOMPurify set this covers table layouts and inline icons, which
// imported NagVis templates conventionally use. Inline styles are restricted
// to cosmetic properties — positioning/stacking stays blocked so a malicious
// plugin output cannot paint a full-viewport overlay (the template containers'
// paint containment and height cap do the rest); url(...) values are rejected
// to prevent exfiltration pings on render, in the escaped and commented
// spellings a browser still reads as one too.
const SAFE_STYLE_VALUE = [/^(?![\s\S]*(?:url\s*\(|\\|\/\*))[^;{}]*$/i]

const TEMPLATE_SANITIZE_OPTIONS: sanitizeHtml.IOptions = {
  allowedTags: [
    'b',
    'i',
    'u',
    'em',
    'strong',
    'span',
    'div',
    'p',
    'br',
    'hr',
    'a',
    'ul',
    'ol',
    'li',
    'code',
    'img',
    'table',
    'thead',
    'tbody',
    'tr',
    'td',
    'th'
  ],
  allowedAttributes: {
    '*': ['href', 'class', 'style'],
    // target/rel only on <a>, and forced to safe values via transformTags.
    a: ['href', 'class', 'style', 'target', 'rel'],
    img: ['src', 'alt', 'width', 'height', 'class', 'style']
  },
  // Templates render in other users' browsers, so links must not enable reverse
  // tabnabbing (window.opener) or leak the referrer. The scheme allowlist cannot
  // see the authority, so an href a remote access handler would read as options
  // is dropped here.
  transformTags: {
    a: (tagName, attribs) => {
      const hardened: sanitizeHtml.Attributes = {
        ...attribs,
        rel: 'noopener noreferrer nofollow',
        target: '_blank'
      }
      if (hardened.href !== undefined && !hasSafeUrlAuthority(hardened.href)) {
        delete hardened.href
      }
      return { tagName, attribs: hardened }
    },
    img: (tagName, attribs) => {
      const { src, ...rest } = attribs
      return { tagName, attribs: src !== undefined && isImageFileUrl(src) ? attribs : rest }
    }
  },
  // <img> may only load relative URLs — an external src would be a render-time
  // exfiltration beacon (host/output + viewer IP) on every hover.
  // Protocol-relative URLs (//host/...) carry no scheme, so the scheme
  // allowlists alone would let them through.
  allowedSchemesByTag: { img: [] },
  allowProtocolRelative: false,
  allowedStyles: {
    '*': {
      color: SAFE_STYLE_VALUE,
      'background-color': SAFE_STYLE_VALUE,
      'font-size': SAFE_STYLE_VALUE,
      'font-weight': SAFE_STYLE_VALUE,
      'font-style': SAFE_STYLE_VALUE,
      'font-family': SAFE_STYLE_VALUE,
      'text-align': SAFE_STYLE_VALUE,
      'text-decoration': SAFE_STYLE_VALUE,
      'white-space': SAFE_STYLE_VALUE,
      padding: SAFE_STYLE_VALUE,
      'padding-top': SAFE_STYLE_VALUE,
      'padding-right': SAFE_STYLE_VALUE,
      'padding-bottom': SAFE_STYLE_VALUE,
      'padding-left': SAFE_STYLE_VALUE,
      margin: SAFE_STYLE_VALUE,
      'margin-top': SAFE_STYLE_VALUE,
      'margin-right': SAFE_STYLE_VALUE,
      'margin-bottom': SAFE_STYLE_VALUE,
      'margin-left': SAFE_STYLE_VALUE,
      border: SAFE_STYLE_VALUE,
      'border-radius': SAFE_STYLE_VALUE,
      width: SAFE_STYLE_VALUE,
      height: SAFE_STYLE_VALUE,
      'max-width': SAFE_STYLE_VALUE,
      'max-height': SAFE_STYLE_VALUE
    }
  },
  allowedSchemes: SAFE_URL_SCHEMES
}

export function sanitizeTemplateHtml(html: string): string {
  return sanitizeHtml(html, TEMPLATE_SANITIZE_OPTIONS)
}
