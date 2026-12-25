import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { Provider } from '../../provider'
import { renderWithTamagui } from '../../../../test/test-utils'
import { ApiError, NexaApiClient } from '../../utils/apiClient'
import { PatientRecordViewerScreen } from './PatientRecordViewerScreen'

const push = vi.fn()
const clearAccessGrant = vi.fn()
let accessGrant: any = null

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push }),
}))

vi.mock('@tamagui/lucide-icons', () => {
  const Icon = () => null
  return {
    AlertTriangle: Icon,
    Clock: Icon,
    ShieldCheck: Icon,
    FileText: Icon,
    Heart: Icon,
    Pill: Icon,
    FlaskConical: Icon,
    AlertOctagon: Icon,
    Activity: Icon,
  }
})

vi.mock('./ProviderAuthContext', () => ({
  useProviderAuth: () => ({
    providerId: 'provider-1',
    isAuthenticated: true,
    session: { hospital: { hospital_id: 'hospital-1' } },
    accessGrant,
    clearAccessGrant,
  }),
}))

describe('PatientRecordViewerScreen capability handoff', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    push.mockReset()
    clearAccessGrant.mockReset()
    accessGrant = null
  })

  it('fails safely after refresh when the in-memory capability is absent', async () => {
    const summary = vi.spyOn(NexaApiClient, 'getPatientSummary')
    renderWithTamagui(<PatientRecordViewerScreen />)
    await act(async () => {
      await Promise.resolve()
    })
    expect(await screen.findByText('Access Error')).toBeTruthy()
    expect(summary).not.toHaveBeenCalled()
  })

  it('uses the claimed patient, capability, and hospital from memory-only access state', async () => {
    accessGrant = {
      requestId: 'request-1',
      patientId: 'patient-1',
      consentToken: 'capability-secret',
      purpose: 'treatment',
      scope: 'clinical',
      expiresAt: '2099-01-01T00:00:00Z',
    }
    const summary = vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: 'Patient', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '',
        allergies: [],
        chronic_conditions: [],
        active_medications: [],
      },
      shard_scope: 'clinical',
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue({
      patient_id: 'patient-1',
      events: [],
      next_cursor: null,
    })
    renderWithTamagui(<PatientRecordViewerScreen />)
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(summary).toHaveBeenCalledWith(
      'patient-1',
      'capability-secret',
      'hospital-1',
      'clinical_summary'
    )
    expect(await screen.findByText('Patient Record')).toBeTruthy()
  })
  it('retains an active capability after a transient record validation failure', async () => {
    accessGrant = {
      requestId: 'request-1',
      patientId: 'patient-1',
      consentToken: 'capability-secret',
      purpose: 'treatment',
      scope: 'clinical',
      expiresAt: '2099-01-01T00:00:00Z',
    }

    vi.spyOn(NexaApiClient, 'getPatientSummary').mockRejectedValue(
      new ApiError('Network interrupted', 0, 'NETWORK_ERROR', true)
    )

    renderWithTamagui(<PatientRecordViewerScreen />)

    expect(await screen.findByText('Access Error')).toBeTruthy()
    expect(await screen.findByText('Retry Secure Validation')).toBeTruthy()
    expect(clearAccessGrant).not.toHaveBeenCalled()
  })

  it('clears the capability after a terminal server-side consent rejection', async () => {
    accessGrant = {
      requestId: 'request-1',
      patientId: 'patient-1',
      consentToken: 'capability-secret',
      purpose: 'treatment',
      scope: 'clinical',
      expiresAt: '2099-01-01T00:00:00Z',
    }

    vi.spyOn(NexaApiClient, 'getPatientSummary').mockRejectedValue(
      new ApiError('Consent expired', 403, 'FORBIDDEN', false)
    )

    renderWithTamagui(<PatientRecordViewerScreen />)

    expect(await screen.findByText('Access Error')).toBeTruthy()
    expect(clearAccessGrant).toHaveBeenCalled()
  })
  it.each(['clinical', 'full'])(
    'shows a sourced allergy warning and fetches timeline for V3 %s read scope',
    async (scope) => {
      accessGrant = {
        requestId: 'request-1',
        patientId: 'patient-1',
        consentToken: 'capability-secret',
        purpose: 'treatment',
        scope,
        expiresAt: '2099-01-01T00:00:00Z',
      }
      vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
        patient_id: 'patient-1',
        pii: { patient_name: '[REDACTED]', phone: '', aadhaar_abha_id: '' },
        clinical_summary: {
          blood_group: '',
          allergies: ['Penicillin (severe)'],
          chronic_conditions: [],
          active_medications: [],
        },
        shard_scope: 'clinical',
      })
      const timeline = vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue({
        patient_id: 'patient-1',
        events: [{
          event_id: 'event-1',
          event_type: 'ALLERGY',
          title: 'Allergy observation',
          summary: 'Documented allergy',
          event_date: '2026-09-18T12:00:00Z',
          source: 'manual',
        }],
        next_cursor: null,
      } as any)

      renderWithTamagui(<PatientRecordViewerScreen />)
      expect(await screen.findByText('ALLERGIES: Penicillin (severe)')).toBeTruthy()
      await waitFor(() => {
        expect(timeline).toHaveBeenCalledWith(
          'patient-1',
          'capability-secret',
          'hospital-1'
        )
      })
      fireEvent.click(screen.getByText('Timeline'))
      expect(await screen.findByText('Allergy observation')).toBeTruthy()
    }
  )

  it('treats absent allergy entries as unknown, never confirmed allergy-free', async () => {
    accessGrant = {
      requestId: 'request-1', patientId: 'patient-1',
      consentToken: 'capability-secret', purpose: 'treatment',
      scope: 'clinical', expiresAt: '2099-01-01T00:00:00Z',
    }
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: '[REDACTED]', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', allergies: [], chronic_conditions: [], active_medications: [],
      },
      shard_scope: 'clinical',
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue({
      patient_id: 'patient-1', events: [], next_cursor: null,
    })
    renderWithTamagui(<PatientRecordViewerScreen />)
    await screen.findByText('Patient Record')
    fireEvent.click(screen.getByText('Allergies'))
    expect(await screen.findByText('No allergy information recorded in available Nexa Care records.')).toBeTruthy()
    expect(screen.queryByText('No known allergies.')).toBeNull()
  })

  it('does not present a failed history request as an empty clinical timeline', async () => {
    accessGrant = {
      requestId: 'request-1', patientId: 'patient-1',
      consentToken: 'capability-secret', purpose: 'treatment',
      scope: 'clinical', expiresAt: '2099-01-01T00:00:00Z',
    }
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: '[REDACTED]', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', allergies: [], chronic_conditions: [], active_medications: [],
      },
      shard_scope: 'clinical',
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockRejectedValue(new Error('network unavailable'))
    renderWithTamagui(<PatientRecordViewerScreen />)
    await screen.findByText('Patient Record')
    fireEvent.click(screen.getByText('Timeline'))
    expect(await screen.findByText(/Clinical timeline could not be loaded/)).toBeTruthy()
    expect(screen.queryByText('No timeline events recorded in the available history.')).toBeNull()
  })

  it('fails closed when a timeline read reports revoked consent after summary retrieval', async () => {
    accessGrant = {
      requestId: 'request-1', patientId: 'patient-1',
      consentToken: 'capability-secret', purpose: 'treatment',
      scope: 'clinical', expiresAt: '2099-01-01T00:00:00Z',
    }
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: '[REDACTED]', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', allergies: ['Penicillin (severe)'],
        chronic_conditions: [], active_medications: [],
      },
      shard_scope: 'clinical',
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockRejectedValue(
      new ApiError('Grant revoked', 403, 'CONSENT_REVOKED', false)
    )
    renderWithTamagui(<PatientRecordViewerScreen />)
    expect(await screen.findByText('Access Error')).toBeTruthy()
    expect(clearAccessGrant).toHaveBeenCalled()
    expect(screen.queryByText('ALLERGIES: Penicillin (severe)')).toBeNull()
  })

  it('never displays a hardcoded or inferred verified document for a patient', async () => {
    accessGrant = {
      requestId: 'request-1', patientId: 'patient-1',
      consentToken: 'capability-secret', purpose: 'treatment',
      scope: 'full', expiresAt: '2099-01-01T00:00:00Z',
    }
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: 'Patient', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', allergies: [], chronic_conditions: [], active_medications: [],
      },
      shard_scope: 'full',
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue({
      patient_id: 'patient-1', events: [], next_cursor: null,
    })
    vi.spyOn(NexaApiClient, 'getProviderPatientDocuments').mockResolvedValue({
      items: [], next_cursor: null,
    })
    renderWithTamagui(<PatientRecordViewerScreen />)
    await screen.findByText('Patient Record')
    fireEvent.click(screen.getByText('Documents'))
    expect(await screen.findByText(/No document references recorded/)).toBeTruthy()
    expect(screen.queryByText('External Health Summary & Diagnostic Report')).toBeNull()
    expect(screen.queryByText('Clinician verified')).toBeNull()
    expect(screen.queryByText('+ Add External Record')).toBeNull()
  })

})

describe('authorized history continuation', () => {
  const event = (title: string) => ({
    event_id: title, event_type: 'DOCUMENT', title, summary: 'Synthetic report',
    event_date: '2026-09-18T12:00:00Z', source: 'unknown',
  })
  const first = { patient_id: 'patient-1', events: [event('Latest report')], next_cursor: 'page-two' }
  const second = { patient_id: 'patient-1', events: [event('Older report')], next_cursor: null }

  beforeEach(() => {
    vi.restoreAllMocks()
    clearAccessGrant.mockReset()
    accessGrant = {
      requestId: 'request-1', patientId: 'patient-1', consentToken: 'memory-only',
      purpose: 'treatment', scope: 'clinical', expiresAt: '2099-01-01T00:00:00Z',
    }
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1',
      pii: { patient_name: '[REDACTED]', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', allergies: ['Synthetic allergy'], chronic_conditions: [], active_medications: [],
      },
      shard_scope: 'clinical',
    })
  })

  async function openTimeline() {
    const view = renderWithTamagui(<PatientRecordViewerScreen />)
    fireEvent.click(await screen.findByText('Timeline'))
    await screen.findByText('Latest report')
    return view
  }

  async function failOlderDocuments(error: ApiError) {
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue(first)
    const documents = vi.spyOn(NexaApiClient, 'getProviderPatientDocuments')
      .mockResolvedValueOnce({
        items: [{
          document_id: 'doc-1', document_type: 'LAB_REPORT',
          uploaded_at: '2026-09-10T12:00:00Z',
          source_origin: 'patient_imported_external',
          verification_status: 'patient_reviewed_not_clinician_verified',
          original_access: 'separate_authorization_required',
        }],
        next_cursor: 'older-documents',
      })
      .mockRejectedValueOnce(error)
    await openTimeline()
    fireEvent.click(screen.getByText('Documents'))
    await screen.findByText('LAB REPORT')
    expect(screen.getByText('ALLERGIES: Synthetic allergy')).toBeTruthy()
    fireEvent.click(screen.getByText('Load older documents'))
    expect(documents).toHaveBeenNthCalledWith(
      2, 'patient-1', 'memory-only', 'hospital-1', 'older-documents'
    )
    return documents
  }

  it('clears the viewer and grant when document pagination reports erasure', async () => {
    await failOlderDocuments(new ApiError('Erased', 410, 'PATIENT_DATA_ERASED', false))
    await screen.findByText('Access Error')
    expect(clearAccessGrant).toHaveBeenCalledOnce()
    expect(screen.queryByText('LAB REPORT')).toBeNull()
    expect(screen.queryByText('Load older documents')).toBeNull()
    expect(screen.queryByText('Retry document list')).toBeNull()
    expect(screen.queryByText('ALLERGIES: Synthetic allergy')).toBeNull()
    expect(screen.queryByText('Timeline')).toBeNull()
    expect(screen.queryByText('Latest report')).toBeNull()
  })

  it('keeps the authorized viewer usable after a transient document failure', async () => {
    const documents = await failOlderDocuments(new ApiError('Unavailable', 503, 'UNAVAILABLE', true))
    await screen.findByText('Retry document list')
    expect(screen.getByText('LAB REPORT')).toBeTruthy()
    expect(screen.getByText('ALLERGIES: Synthetic allergy')).toBeTruthy()
    documents.mockResolvedValueOnce({ items: [], next_cursor: null })
    fireEvent.click(screen.getByText('Retry document list'))
    await screen.findByText(/No document references recorded/)
    fireEvent.click(screen.getByText('Timeline'))
    await screen.findByText('Latest report')
    expect(clearAccessGrant).not.toHaveBeenCalled()
  })

  it('retries the same cursor and goes back without retaining earlier rows', async () => {
    const read = vi.spyOn(NexaApiClient, 'getPatientTimeline')
      .mockResolvedValueOnce(first)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(second)
      .mockResolvedValue(first)
    await openTimeline()
    fireEvent.click(screen.getByText('Older events'))
    await screen.findByText(/Could not load that page/)
    expect(screen.getByText('Latest report')).toBeTruthy()
    fireEvent.click(screen.getByText('Older events'))
    await screen.findByText('Older report')
    expect(read).toHaveBeenNthCalledWith(3, 'patient-1', 'memory-only', 'hospital-1', 20, 'page-two')
    expect(screen.queryByText('Latest report')).toBeNull()
    expect(screen.queryByText('Older events')).toBeNull()
    fireEvent.click(screen.getByText('Newer events'))
    await screen.findByText('Latest report')
    expect(screen.queryByText('Older report')).toBeNull()
    expect(clearAccessGrant).not.toHaveBeenCalled()
  })

  it.each([401, 403, 410])('discards clinical data on page rejection %s', async (status) => {
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValueOnce(first)
      .mockRejectedValue(new ApiError('Denied', status, 'ACCESS_DENIED', false))
    await openTimeline()
    fireEvent.click(screen.getByText('Older events'))
    await screen.findByText('Access Error')
    expect(clearAccessGrant).toHaveBeenCalled()
    expect(screen.queryByText('Latest report')).toBeNull()
  })

  it('discards an earlier request that resolves after the grant is removed', async () => {
    let resolvePage!: (result: typeof second) => void
    const pending = new Promise<typeof second>(resolve => { resolvePage = resolve })
    const read = vi.spyOn(NexaApiClient, 'getPatientTimeline')
      .mockResolvedValueOnce(first).mockReturnValueOnce(pending)
    const view = await openTimeline()
    fireEvent.click(screen.getByText('Older events'))
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2))
    accessGrant = null
    view.rerender(<Provider defaultTheme="light"><PatientRecordViewerScreen /></Provider>)
    await screen.findByText('Access Error')
    await act(async () => { resolvePage(second); await pending })
    expect(screen.queryByText('Older report')).toBeNull()
    expect(screen.queryByText('Latest report')).toBeNull()
  })
})

describe('clinical summary accuracy', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    clearAccessGrant.mockReset()
    accessGrant = {
      requestId: 'req', patientId: 'patient-1', consentToken: 'synthetic',
      scope: 'clinical', purpose: 'treatment', expiresAt: '2099-01-01T00:00:00Z',
    }
  })

  it('shows the eleventh allergy and identifies recent medication as history', async () => {
    vi.spyOn(NexaApiClient, 'getPatientSummary').mockResolvedValue({
      patient_id: 'patient-1', shard_scope: 'clinical',
      pii: { patient_name: '', phone: '', aadhaar_abha_id: '' },
      clinical_summary: {
        blood_group: '', chronic_conditions: [], active_medications: [],
        allergies: [...Array(10).fill('Repeated (mild)'), 'Final entry (severe)'],
        medication_history: [{
          name: 'Synthetic dose', dosage: '5 mg', frequency: 'daily',
          prescribed_at: '2026-12-22', source: 'manual', use_status: 'unknown',
        }],
      },
    })
    vi.spyOn(NexaApiClient, 'getPatientTimeline').mockResolvedValue({
      patient_id: 'patient-1', events: [], next_cursor: null,
    })
    renderWithTamagui(<PatientRecordViewerScreen />)
    fireEvent.click(await screen.findByText('Allergies'))
    expect(await screen.findByText('⚠️ Final entry (severe)')).toBeTruthy()
    expect(screen.getAllByText('⚠️ Repeated (mild)')).toHaveLength(10)
    fireEvent.click(screen.getByText('Prescriptions'))
    expect(await screen.findByText('Synthetic dose')).toBeTruthy()
    expect(screen.getByText('Current medication use is unconfirmed.')).toBeTruthy()
    expect(screen.queryByText('Active Medications')).toBeNull()
  })

  it('keeps legacy history and excluded allergies out of emergency access', async () => {
    accessGrant.purpose = 'EMERGENCY'
    const routine = vi.spyOn(NexaApiClient, 'getPatientSummary')
    vi.spyOn(NexaApiClient, 'getEmergencySummary').mockResolvedValue({
      patient_id: 'patient-1', retrieved_at: '2026-12-23',
      categories: {
        active_medications: {
          category: 'active_medications', available: true, items: [{ name: 'Unconfirmed legacy row' }],
        },
      },
    })
    renderWithTamagui(<PatientRecordViewerScreen />)
    fireEvent.click(await screen.findByText('Prescriptions'))
    expect(await screen.findByText('Current medication use is unconfirmed.')).toBeTruthy()
    expect(screen.queryByText('Unconfirmed legacy row')).toBeNull()
    expect(screen.queryByText('Allergies')).toBeNull()
    expect(screen.queryByText(/No allergy information/)).toBeNull()
    expect(routine).not.toHaveBeenCalled()
  })
})
