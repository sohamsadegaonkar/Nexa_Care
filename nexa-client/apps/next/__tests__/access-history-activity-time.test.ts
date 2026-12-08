import { describe, expect, it } from 'vitest'
import { formatActivityTime } from '../app/patient/access-history/formatActivityTime'

describe('web access history activity time', () => {
  it.each([null, undefined, '', '  ', 'not-a-timestamp'])(
    'does not invent a date for %s',
    (value) => {
      expect(formatActivityTime(value)).toBe('Activity time unavailable')
    }
  )

  it('still displays the recorded time in the user’s local format', () => {
    const value = '2026-12-08T12:00:00.000Z'
    expect(formatActivityTime(value)).toBe(
      new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })
    )
  })
})
