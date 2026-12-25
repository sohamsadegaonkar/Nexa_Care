import { apiClient } from '../utils/apiClient'

export type ConsentAssurance =
  | 'standard'
  | 'push_approved'
  | 'biometric_confirmed'
  | 'bypassed_emergency'
  | 'standard_fallback_from_push'

export interface ConsentResponse {
  consent_token: string
  expires_at: string
}

export type ConsentErrorCode =
  | 'CONSENT_INVALID'
  | 'CONSENT_UNAUTHORIZED'
  | 'CONSENT_UNAVAILABLE'
  | 'CONSENT_FAILED'

export class ConsentError extends Error {
  public readonly code: ConsentErrorCode
  public readonly status?: number

  constructor(message: string, code: ConsentErrorCode, status?: number) {
    super(message)
    this.name = 'ConsentError'
    this.code = code
    this.status = status
  }
}

/**
 * Validate consent token
 */
export async function validateConsent(
  consentToken: string,
  patientUuid?: string
): Promise<ConsentResponse | null> {
  try {
    const params = new URLSearchParams()
    if (patientUuid) params.append('patient_id', patientUuid)
    const query = params.toString()

    const response = await apiClient.get<ConsentResponse>(
      `/api/v2/consent/validate${query ? `?${query}` : ''}`,
      { headers: { 'X-Consent-Token': consentToken } }
    )
    return response.data
  } catch {
    return null
  }
}
