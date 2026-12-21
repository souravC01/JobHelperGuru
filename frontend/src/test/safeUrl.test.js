import { describe, expect, it } from 'vitest'
import { safeExternalUrl } from '../utils/safeUrl'

describe('safeExternalUrl', () => {
  it('allows https URLs', () => {
    expect(safeExternalUrl('https://example.com/job')).toBe('https://example.com/job')
  })

  it('allows http URLs and normalizes href', () => {
    expect(safeExternalUrl('http://example.com')).toBe('http://example.com/')
  })

  it('rejects javascript: URLs', () => {
    expect(safeExternalUrl('javascript:alert(1)')).toBeNull()
  })

  it('rejects data: URLs', () => {
    expect(safeExternalUrl('data:text/html,<script>alert(1)</script>')).toBeNull()
  })

  it('rejects empty, null, and invalid URLs', () => {
    expect(safeExternalUrl('')).toBeNull()
    expect(safeExternalUrl(null)).toBeNull()
    expect(safeExternalUrl('not-a-url')).toBeNull()
  })
})
