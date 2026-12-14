/** URL builders for the preview window's file and directory endpoints. */

import type { PreviewTarget } from '../types/pipeline'

const API_BASE = '/api'

/** Remote assets are fetched directly, bypassing the local content endpoint. */
export const isRemoteUrl = (path: string): boolean =>
  path.startsWith('http://') || path.startsWith('https://')

/** Join a display/relative path onto a base, tolerating leading and empty parts. */
export function joinRel(base: string, rel: string): string {
  if (!rel) return base
  if (!base) return rel
  return base.endsWith('/') ? `${base}${rel}` : `${base}/${rel}`
}

function targetParams(target: PreviewTarget): URLSearchParams {
  const params = new URLSearchParams()
  if (target.rootKey) {
    params.set('key', target.rootKey)
    if (target.relPath) params.set('rel', target.relPath)
  } else {
    params.set('path', target.path)
  }
  return params
}

/** Raw-content endpoint for the preview window (remote URLs pass through). */
export function contentUrl(target: PreviewTarget): string {
  if (isRemoteUrl(target.path)) return target.path
  return `${API_BASE}/content/by-path?${targetParams(target).toString()}`
}

/** Directory listing endpoint for directory data nodes. */
export function filesUrl(target: PreviewTarget): string {
  return `${API_BASE}/data/files?${targetParams(target).toString()}`
}
