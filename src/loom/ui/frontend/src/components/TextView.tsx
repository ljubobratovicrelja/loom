import { useEffect, useMemo, useState } from 'react'
import type { PreviewTarget } from '../types/pipeline'
import { highlightCode, languageForPath } from '../utils/highlight'
import { contentUrl } from '../utils/preview'

/** Text body: fetch as text and render in a scrollable <pre>. */
export default function TextView({ target }: { target: PreviewTarget }) {
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    setText(null)
    setError(null)
    fetch(contentUrl(target), { signal: controller.signal })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`)
        return res.text()
      })
      .then(setText)
      .catch((e: unknown) => {
        if (e instanceof DOMException && e.name === 'AbortError') return
        setError(e instanceof Error ? e.message : 'Could not read file')
      })
    return () => controller.abort()
  }, [target])

  // Guard against pathological files: only render the first ~5000 lines.
  // Hooks run before the early returns so the hook order stays stable.
  const lines = text?.split('\n') ?? []
  const truncated = lines.length > 5000
  const shown = lines.slice(0, 5000).join('\n')
  const language = languageForPath(target.path)
  const html = useMemo(() => highlightCode(shown, language), [shown, language])

  if (error) return <div className="p-4 text-sm text-red-500">Could not read file: {error}</div>
  if (text === null) return <div className="p-4 text-sm text-slate-500">Loading…</div>

  return (
    <div className="h-full overflow-auto bg-slate-50 dark:bg-slate-900">
      <pre className="p-4 text-xs font-mono text-slate-800 dark:text-slate-200 whitespace-pre">
        <code
          className={language ? `hljs language-${language}` : 'hljs'}
          dangerouslySetInnerHTML={{ __html: html }}
        />
      </pre>
      {truncated && (
        <div className="px-4 pb-4 text-xs text-slate-500">
          Truncated to first 5000 lines ({lines.length.toLocaleString()} total)
        </div>
      )}
    </div>
  )
}
