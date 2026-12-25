import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { renderWithTamagui } from '../../../../test/test-utils'
import { BreakGlassScreen } from './BreakGlassScreen'
import { SearchScreen } from './SearchScreen'

const push = vi.fn()
vi.mock('solito/navigation', () => ({ useRouter: () => ({ push }) }))

describe('Emergency access entry points', () => {
  it.each([SearchScreen, BreakGlassScreen])('opens clinician discovery without patient data', (Entry) => {
    push.mockClear()
    renderWithTamagui(<Entry />)
    expect(screen.queryByRole('textbox')).toBeNull()
    fireEvent.click(screen.getByText('Continue to clinician emergency access'))
    expect(push.mock.calls).toEqual([['/doctor/emergency-access']])
  })
})
