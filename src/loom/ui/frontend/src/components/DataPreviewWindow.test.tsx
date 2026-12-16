import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import DataPreviewWindow from './DataPreviewWindow'
import type { PreviewTarget } from '../types/pipeline'

const target = (over: Partial<PreviewTarget> = {}): PreviewTarget => ({
  rootKey: 'report',
  name: 'report.html',
  path: 'output/report.html',
  type: 'txt',
  ...over,
})

function mockFetch(text: string) {
  vi.stubGlobal(
    'fetch',
    vi.fn(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        text: () => Promise.resolve(text),
      } as Response),
    ),
  )
}

const noop = () => {}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('DataPreviewWindow HTML rendering', () => {
  it('renders .html content in a sandboxed iframe instead of code', async () => {
    mockFetch('<h1>Report</h1>')
    render(<DataPreviewWindow target={target()} onClose={noop} onOpenInOS={noop} />)

    const iframe = await waitFor(() => screen.getByTitle('HTML preview'))
    expect(iframe.getAttribute('sandbox')).toBe('allow-scripts')
    expect(iframe.getAttribute('srcdoc')).toContain('<h1>Report</h1>')
    expect(document.querySelector('pre')).toBeNull()
  })

  it('renders non-html text as highlighted code', async () => {
    mockFetch('plain text')
    render(
      <DataPreviewWindow
        target={target({ path: 'output/notes.txt', name: 'notes.txt' })}
        onClose={noop}
        onOpenInOS={noop}
      />,
    )

    await waitFor(() => expect(document.querySelector('pre')?.textContent).toContain('plain text'))
    expect(screen.queryByTitle('HTML preview')).toBeNull()
  })

  it('shows code for html when sourceOnly is set', async () => {
    mockFetch('<h1>Report</h1>')
    render(
      <DataPreviewWindow target={target({ sourceOnly: true })} onClose={noop} onOpenInOS={noop} />,
    )

    await waitFor(() =>
      expect(document.querySelector('pre')?.textContent).toContain('<h1>Report</h1>'),
    )
    expect(screen.queryByTitle('HTML preview')).toBeNull()
  })

  it('swaps from rendered iframe to source code via the Code toggle', async () => {
    mockFetch('<h1>Report</h1>')
    render(<DataPreviewWindow target={target()} onClose={noop} onOpenInOS={noop} />)

    const codeButton = await waitFor(() => screen.getByRole('button', { name: 'Code' }))
    fireEvent.click(codeButton)

    await waitFor(() =>
      expect(document.querySelector('pre')?.textContent).toContain('<h1>Report</h1>'),
    )
    expect(screen.queryByTitle('HTML preview')).toBeNull()
  })
})
