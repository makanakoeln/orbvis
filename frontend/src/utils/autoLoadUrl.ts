// URLs the board loads by itself, with the viewer's session, as soon as it is
// shown: map tiles, embedded graphs and slide images. One on another host loads
// what it likes; one on this site must not name a page that acts on a GET.
// Boards stored before the server checked them may still hold such a URL, so
// the place that loads it checks again.
// Keep in sync with validate_auto_load_url in backend/app/schemas/_validators.py.
// The server also knows the machine's own names and the forwarded hosts; here
// only the host the viewer uses and loopback count, which is what the
// viewer's cookies go to.

type AutoLoadKind = 'tile' | 'graph' | 'image'

const TILE_PLACEHOLDER = /\{(?:s|z|x|y|-y|r)\}/g
const IMAGE_FILE = /^[^/]+\.(?:png|gif|jpe?g|svg|webp|bmp|ico)$/i
// A path segment the web server runs as a program, whatever path follows it.
const PROGRAM_SEGMENT = /^[^/]*\.(?:py|php|cgi|pl|fcgi)$/i
// Read-only pages of the site a graph object may embed, as the path segments
// they end in; the segments before them must not run a program.
const EMBEDDABLE_SITE_PAGES: readonly (readonly string[])[] = [
  ['check_mk', 'graph_image.py'],
  ['check_mk', 'view.py'],
  ['check_mk', 'dashboard.py'],
  ['pnp4nagios', 'index.php', 'image'],
  ['pnp4nagios', 'index.php', 'popup'],
  ['pnp4nagios', 'image'],
  ['pnp4nagios', 'popup']
]
// Grafana renders a panel or dashboard below these, served by Grafana itself.
const GRAFANA_PAGES = new Set(['render', 'd-solo', 'd'])

function decodedPath(url: URL): string | null {
  try {
    return decodeURIComponent(url.pathname)
  } catch {
    return null
  }
}

function runsNoProgram(segments: string[]): boolean {
  return !segments.some((s) => PROGRAM_SEGMENT.test(s))
}

function isEmbeddablePage(path: string): boolean {
  const segments = path.split('/').filter(Boolean)
  for (const page of EMBEDDABLE_SITE_PAGES) {
    const tail = segments.slice(-page.length)
    if (tail.length === page.length && tail.every((s, i) => s === page[i])) {
      return runsNoProgram(segments.slice(0, -page.length))
    }
  }
  const i = segments.indexOf('grafana')
  if (i < 0) return false
  const next = segments[i + 1]
  return next !== undefined && GRAFANA_PAGES.has(next) && runsNoProgram(segments)
}

// One spelling of a host, as the server compares them.
function plainHost(host: string): string {
  return host.toLowerCase().replace(/\.+$/, '')
}

function isThisSite(host: string): boolean {
  const h = plainHost(host)
  return (
    h === plainHost(window.location.hostname) ||
    h === 'localhost' ||
    h === '[::1]' ||
    /^127\.\d+\.\d+\.\d+$/.test(h)
  )
}

// Each URL Leaflet may request for a tile URL template.
function tileRequests(url: string): string[] {
  return ['a', 'b', 'c'].flatMap((sub) =>
    ['', '@2x'].map((retina) =>
      url.replaceAll('{s}', sub).replaceAll('{r}', retina).replace(TILE_PLACEHOLDER, '0')
    )
  )
}

function isImagePath(path: string): boolean {
  const segments = path.split('/')
  const last = segments.pop() ?? ''
  return IMAGE_FILE.test(last) && !segments.some((s) => PROGRAM_SEGMENT.test(s))
}

/** Whether the board may load *url* by itself. */
export function isSafeAutoLoadUrl(kind: AutoLoadKind, url: string): boolean {
  const plain = url.trim()
  const requests = kind === 'tile' ? tileRequests(plain) : [plain]
  return requests.every((request) => isSafeTarget(kind, request))
}

function isSafeTarget(kind: AutoLoadKind, url: string): boolean {
  // A browser reads a backslash in a web URL as a slash.
  if (url.replace(/\\/g, '/').startsWith('//')) return false
  let parsed: URL
  try {
    parsed = new URL(url, window.location.href)
  } catch {
    return false
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
  if (!isThisSite(parsed.hostname)) return true
  const path = decodedPath(parsed)
  if (path === null || `${path}/`.includes('/boards/backgrounds/')) return false
  if (kind === 'graph') return isEmbeddablePage(path) || isImagePath(path)
  return isImagePath(path)
}

/** The tile server URL to hand Leaflet, or null to use OrbVis' own tile proxy. */
export function safeTileUrl(url: string | null | undefined): string | null {
  return url && isSafeAutoLoadUrl('tile', url) ? url : null
}

/** A graph URL that is safe to embed, or '' when it names another page of the site. */
export function safeGraphUrl(url: string | null | undefined): string {
  return url && isSafeAutoLoadUrl('graph', url) ? url : ''
}
