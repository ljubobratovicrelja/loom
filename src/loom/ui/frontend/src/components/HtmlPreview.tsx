import { useEffect, useState } from 'react'
import type { PreviewTarget } from '../types/pipeline'
import { contentUrl } from '../utils/preview'
import TextView from './TextView'

interface HtmlPreviewProps {
  target: PreviewTarget
}

/**
 * Rendered HTML preview. The document is fetched through the content endpoint
 * and injected into a sandboxed iframe (`srcDoc`). The sandbox deliberately
 * omits `allow-same-origin`: scripts run in an opaque origin and cannot touch
 * the Loom UI, its API session, cookies, or the parent DOM.
 */
export default function HtmlPreview({ target }: HtmlPreviewProps) {
  const [html, setHtml] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [showSource, setShowSource] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    setHtml(null)
    setError(null)
    fetch(contentUrl(target), { signal: controller.signal })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`)
        return res.text()
      })
      .then(setHtml)
      .catch((e: unknown) => {
        if (e instanceof DOMException && e.name === 'AbortError') return
        setError(e instanceof Error ? e.message : 'Could not read file')
      })
    return () => controller.abort()
  }, [target])

  if (showSource) {
    return (
      <div className="relative h-full">
        <button
          onClick={() => setShowSource(false)}
          className="absolute top-2 right-2 z-10 px-2 py-1 rounded bg-slate-800/80 text-white text-xs hover:bg-slate-700"
        >
          Rendered
        </button>
        <TextView target={target} />
      </div>
    )
  }

  if (error) return <div className="p-4 text-sm text-red-500">Could not read file: {error}</div>
  if (html === null) return <div className="p-4 text-sm text-slate-500">Loading…</div>

  return (
    <div className="relative h-full bg-white dark:bg-slate-900">
      <button
        onClick={() => setShowSource(true)}
        className="absolute top-2 right-2 z-10 px-2 py-1 rounded bg-slate-800/80 text-white text-xs hover:bg-slate-700"
      >
        Code
      </button>
      <iframe
        title="HTML preview"
        sandbox="allow-scripts"
        srcDoc={html}
        className="h-full w-full border-0"
      />
    </div>
  )
}
