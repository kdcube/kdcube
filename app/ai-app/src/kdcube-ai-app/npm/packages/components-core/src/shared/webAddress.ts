/**
 * An address somebody else wrote (an agent, a search result, a card) becomes a
 * link only when the browser reads it as a web address. The parsed address
 * decides, not the beginning of the text: capitals, spaces and line breaks
 * change nothing. Returns '' for everything else; show that as plain text.
 *
 * With `baseUrl`, an address of the app's own (`/path`) is a web address too.
 */
export function webAddress(value: unknown, baseUrl?: string): string {
  if (typeof value !== 'string' || !value.trim()) return ''
  try {
    const url = baseUrl ? new URL(value, baseUrl) : new URL(value)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : ''
  } catch {
    return ''
  }
}

const LINKABLE_PICTURES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp'])

/**
 * Whether a picture may be opened in a tab of its own. There it is a page at
 * the app's address, and an SVG can carry a script. `type` is the loaded
 * blob's own type, which is what the browser goes by, not the file's name.
 */
export function pictureMayOpenAlone(type: string | null | undefined): boolean {
  return LINKABLE_PICTURES.has((type || '').split(';')[0].trim().toLowerCase())
}
