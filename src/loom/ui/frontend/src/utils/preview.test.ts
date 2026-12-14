import { describe, it, expect } from 'vitest'
import type { PreviewTarget } from '../types/pipeline'
import { contentUrl, filesUrl, joinRel } from './preview'

const target = (over: Partial<PreviewTarget>): PreviewTarget => ({
  rootKey: '',
  name: 'x',
  path: 'output/x.json',
  type: 'json',
  ...over,
})

describe('preview urls', () => {
  it('uses key for data node targets', () => {
    expect(contentUrl(target({ rootKey: 'hello', path: 'hello.txt' }))).toBe(
      '/api/content/by-path?key=hello',
    )
  })

  it('appends relative drill-down path', () => {
    expect(contentUrl(target({ rootKey: 'processed', relPath: 'sub/a.json' }))).toBe(
      '/api/content/by-path?key=processed&rel=sub%2Fa.json',
    )
  })

  it('falls back to path for ad-hoc previews', () => {
    expect(contentUrl(target({}))).toBe('/api/content/by-path?path=output%2Fx.json')
  })

  it('passes remote urls through untouched', () => {
    expect(contentUrl(target({ path: 'https://example.com/a.mp4' }))).toBe(
      'https://example.com/a.mp4',
    )
  })

  it('builds the directory listing url', () => {
    expect(filesUrl(target({ rootKey: 'processed', relPath: 'sub' }))).toBe(
      '/api/data/files?key=processed&rel=sub',
    )
  })

  it('joins relative paths', () => {
    expect(joinRel('output/processed', 'sub')).toBe('output/processed/sub')
    expect(joinRel('output/processed/', 'sub')).toBe('output/processed/sub')
    expect(joinRel('', 'sub')).toBe('sub')
  })
})
