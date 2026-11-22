// Mirrors the backend color rule (hex, named, "transparent") plus rgb()/rgba(),
// which the state palette uses. Markers built as HTML strings take only these.
const SAFE_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|[a-zA-Z]{1,32}|rgba?\([\d\s.,%]+\))$/

export function cssColor(value: string | null | undefined, fallback: string): string {
  const v = value?.trim()
  return v && SAFE_COLOR_RE.test(v) ? v : fallback
}
