/**
 * Patient record viewer screen — view consent-gated patient data.
 *
 * SECURITY ARCHITECTURE:
 * - The frontend lock is a UX control ONLY — it is NOT the security boundary.
 * - Every data request must check consent server-side (backend enforces this).
 * - The consent token is passed as X-Consent-Token header on every API call.
 *   It is NEVER displayed in the UI or stored in URLs.
 * - Scope-restricted access: tabs not in the consent scope are disabled and
 *   their data is NOT fetched.
 * - Consent revalidation every 10 seconds (backend still validates every request).
 * - AI-extracted fields show provenance + verification status, not just confidence.
 *
 * ALPHA: Per-section scope-gated endpoints not yet deployed on the backend.
 * When available, each tab should call its own scope-gated endpoint.
 *
 * Route: /doctor/patient-record
 */

'use client'

import {
  Card,
  Text,
  YStack,
  Button,
  XStack,
  Separator,
  Spinner,
  Paragraph,
  ScrollView,
} from '@my/ui'
import {
  AlertTriangle,
  Clock,
  ShieldCheck,
  FileText,
  Heart,
  Pill,
  FlaskConical,
  AlertOctagon,
  Activity,
} from '@tamagui/lucide-icons'
import { useState, useEffect, useCallback, useRef, useMemo } from 'react'
import { useRouter } from 'next/navigation'
import { ApiError, NexaApiClient, type EmergencySummaryResponse } from '../../utils/apiClient'
import { useProviderAuth } from './ProviderAuthContext'
import { ProviderDocumentInventory } from './ProviderDocumentInventory'

// ── Data types ──────────────────────────────────────────────────────────────

interface VitalEntry {
  type: string
  value: string
  unit: string
  recorded_at: string
  source?: string
  confidence?: number | null
  verified?: boolean | null
}

interface MedicationEntry {
  prescribed_at?: string | null
  name: string
  dosage: string
  frequency: string
  source?: string
  confidence?: number | null
  verified?: boolean | null
}

interface LabResultEntry {
  test_name: string
  value: string
  unit: string
  reference_range?: string | null
  is_abnormal?: boolean
  recorded_at: string
  source?: string
  confidence?: number | null
  verified?: boolean | null
}

interface TimelineEntry {
  event_id: string
  event_type: string
  title: string
  summary: string
  event_date: string
  source?: string
  source_display?: string
  confidence?: number | null
  verified?: boolean | null
  risk_level?: string | null
  badges?: string[]
}

interface PatientSummary {
  patient_id: string
  pii: {
    patient_name: string
    phone: string
    aadhaar_abha_id?: string
  }
  clinical_summary: {
    blood_group?: string
    allergies?: string[]
    emergencyCategories?: string[]
    chronic_conditions: string[]
    active_conditions?: string[]
    medication_history?: MedicationEntry[]
    medication_history_has_more?: boolean
    latest_vitals: VitalEntry[]
    recent_labs?: LabResultEntry[]
  }
  shard_scope: string
}

interface ConsentValidation {
  valid: boolean
  expires_at?: string
  scope?: string[]
  purpose?: string
}

type ViewerState = 'loading' | 'active' | 'expired' | 'error'

// ── Scope → Tab mapping ─────────────────────────────────────────────────────

const SCOPE_TO_TABS: Record<string, string[]> = {
  clinical: ['summary', 'vitals', 'prescriptions', 'labs', 'allergies', 'documents', 'timeline'],
  full: [
    'summary',
    'vitals',
    'prescriptions',
    'labs',
    'allergies',
    'documents',
    'timeline',
    'access',
  ],
  patient_summary: ['summary'],
  vitals: ['vitals'],
  medications: ['prescriptions'],
  allergies: ['allergies', 'summary'],
  lab_results: ['labs'],
  clinical_record: [
    'summary',
    'vitals',
    'prescriptions',
    'labs',
    'allergies',
    'documents',
    'timeline',
  ],
}

const ALL_TABS = [
  'summary',
  'vitals',
  'prescriptions',
  'labs',
  'allergies',
  'documents',
  'timeline',
  'access',
]

// ── Provenance badge ────────────────────────────────────────────────────────
// Distinguishes AI-extracted + verification status from clinician-verified.
// For high-risk fields, AI confidence should never replace human verification.

function ProvenanceBadge({
  confidence,
  source,
  verified,
}: {
  confidence?: number | null
  source?: string
  verified?: boolean | null
}) {
  if (!source) return null
  const isAI = source === 'ai_extracted' || (source && source.toLowerCase().includes('ai'))

  if (verified) {
    return (
      <Card
        backgroundColor="$green2"
        borderRadius="$2"
        padding="$1"
        paddingHorizontal="$2"
      >
        <Text
          color="$green10"
          fontSize={11}
          fontWeight="600"
        >
          Clinician verified
        </Text>
      </Card>
    )
  }

  if (isAI) {
    const pct = confidence != null ? Math.round(confidence * 100) : null
    const color =
      pct != null ? (pct >= 90 ? '$yellow10' : pct >= 70 ? '$orange10' : '$red10') : '$blue10'
    const label = pct != null ? `AI extracted · ${pct}% model confidence` : 'AI extracted'

    return (
      <YStack gap="$1">
        <Card
          backgroundColor="$blue2"
          borderRadius="$2"
          padding="$1"
          paddingHorizontal="$2"
        >
          <Text
            color={color}
            fontSize={11}
            fontWeight="600"
          >
            {label}
          </Text>
        </Card>
        <Text
          color="$orange9"
          fontSize={10}
        >
          Not yet verified
        </Text>
      </YStack>
    )
  }

  return (
    <Card
      backgroundColor="$gray2"
      borderRadius="$2"
      padding="$1"
      paddingHorizontal="$2"
    >
      <Text
        color="$gray10"
        fontSize={11}
      >
        {source === 'human_adjudicated'
          ? 'Human reviewed'
          : source === 'patient_import' || source === 'patient_uploaded'
            ? 'Patient imported'
            : source === 'unknown'
              ? 'Origin unknown'
              : source === 'clinician_recorded' ? 'Clinician recorded' : 'Manual entry'}
      </Text>
    </Card>
  )
}

function isBreakGlassGrant(purpose?: string): boolean {
  return purpose === 'EMERGENCY'
}

/** Maps the category-filtered emergency-summary response into the same
 * shape the routine /summary rendering already understands, so a
 * break-glass grant only ever shows the categories it was actually
 * granted -- everything else stays empty, not fetched. */
function mapEmergencySummary(data: EmergencySummaryResponse): PatientSummary {
  const categories = data.categories ?? {}

  const allergiesCat = categories['allergies']
  const vitalsCat = categories['vitals']
  const labsCat = categories['lab_results']
  const bloodGroupCat = categories['blood_group']

  return {
    patient_id: data.patient_id,
    pii: { patient_name: 'Emergency access (identity not requested)', phone: '' },
    clinical_summary: {
      // Blood group is only ever populated once a real verified source
      // exists on the backend -- otherwise it must stay absent, never a
      // fabricated/default value.
      blood_group: bloodGroupCat?.verified ? String(bloodGroupCat.value ?? '') : undefined,
      emergencyCategories: Object.keys(categories),
      allergies: allergiesCat?.items?.map((a) => `${a.allergen} (${a.severity})`),
      chronic_conditions: [],
      // Never promote an older server's prescription rows into confirmed use.
      medication_history: [],
      latest_vitals: ((vitalsCat?.items as any[]) ?? []).map((v) => ({
        type: v.type,
        value: v.value,
        unit: v.unit,
        recorded_at: v.recorded_at,
        source: v.source,
        confidence: v.confidence,
        verified: v.verified,
      })),
      recent_labs: ((labsCat?.items as any[]) ?? []).map((l) => ({
        test_name: l.test_name,
        value: l.value,
        unit: l.unit,
        reference_range: l.reference_range,
        is_abnormal: l.is_abnormal,
        recorded_at: l.recorded_at,
        source: l.source,
        confidence: l.confidence,
        verified: l.verified,
      })),
    },
    shard_scope: 'clinical',
  }
}

// ── Mask token for display ──────────────────────────────────────────────────

function maskToken(token: string): string {
  if (!token || token.length < 12) return '••••••••'
  return `${token.slice(0, 6)}••••${token.slice(-4)}`
}

// ── Main component ──────────────────────────────────────────────────────────

export function PatientRecordViewerScreen() {
  const router = useRouter()
  const { providerId, isAuthenticated, session, accessGrant, clearAccessGrant } = useProviderAuth()
  const patientId = accessGrant?.patientId ?? ''
  const hospitalId = session?.hospital.hospital_id ?? ''
  const requestId = accessGrant?.requestId ?? ''

  const [summary, setSummary] = useState<PatientSummary | null>(null)
  const [timeline, setTimeline] = useState<TimelineEntry[]>([])
  const [timelineUnavailable, setTimelineUnavailable] = useState(false)
  const nextCursorRef = useRef<string | null>(null)
  const [paging, setPaging] = useState(false)
  const [pageError, setPageError] = useState(false)
  // Only keep the displayed page and the previous cursor positions in memory.
  const positions = useRef<string[]>([])
  const generation = useRef(0)
  const [loadedGrant, setLoadedGrant] = useState<typeof accessGrant | null>(null)
  const consentValidation: ConsentValidation | null = useMemo(
    () =>
      accessGrant
        ? {
            valid: true,
            expires_at: accessGrant.expiresAt,
            scope: [accessGrant.scope],
            purpose: accessGrant.purpose,
          }
        : null,
    [accessGrant]
  )
  const [viewerState, setViewerState] = useState<ViewerState>('loading')
  const [error, setError] = useState<string | null>(null)
  const [secondsRemaining, setSecondsRemaining] = useState<number | null>(null)
  const [activeTab, setActiveTab] = useState<string>('summary')

  const expiryTimerRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const fetchInFlightRef = useRef(false)

  // ── Compute available tabs from consent scope ─────────────────────────

  const availableTabs = useMemo(() => {
    // Emergency authority never permits the routine document inventory.
    if (isBreakGlassGrant(accessGrant?.purpose)) {
      return ['summary', 'vitals', 'prescriptions', 'labs', 'allergies', 'access']
    }
    if (!consentValidation?.scope || consentValidation.scope.length === 0) {
      return ALL_TABS
    }
    const allowedTabKeys = new Set<string>()
    for (const scopeCat of consentValidation.scope) {
      const tabs = SCOPE_TO_TABS[scopeCat]
      if (tabs) {
        for (const t of tabs) allowedTabKeys.add(t)
      }
    }
    allowedTabKeys.add('access')
    if (allowedTabKeys.size <= 1) return ALL_TABS
    return ALL_TABS.filter((t) => allowedTabKeys.has(t))
  }, [consentValidation?.scope, accessGrant?.purpose])

  // ── Fetch patient record ──────────────────────────────────────────────

  const clearRecord = useCallback(() => {
    generation.current += 1
    fetchInFlightRef.current = false
    positions.current = []
    setLoadedGrant(null)
    setSummary(null)
    setTimeline([])
    setTimelineUnavailable(false)
    nextCursorRef.current = null
    setPaging(false)
    setPageError(false)
  }, [])

  const fetchRecord = useCallback(async (direction?: 'older' | 'newer') => {
    if (fetchInFlightRef.current) return

    if (!isAuthenticated || !patientId || !accessGrant || !hospitalId) {
      setError(
        'Approved access is no longer available. Return to consent history and securely reclaim access.'
      )
      setViewerState('error')
      return
    }

    if (direction && isBreakGlassGrant(accessGrant.purpose)) return
    if (direction === 'older' && !nextCursorRef.current) return
    if (direction === 'newer' && !positions.current.length) return
    const epoch = generation.current
    const expires = Date.parse(accessGrant.expiresAt)
    const current = () => {
      if (epoch !== generation.current) return false
      if (Date.now() < expires) return true
      clearRecord()
      clearAccessGrant()
      setViewerState('expired')
      return false
    }
    if (!current()) return
    fetchInFlightRef.current = true
    setPaging(true)
    if (direction) setPageError(false)

    try {
      if (isBreakGlassGrant(accessGrant.purpose)) {
        const data = await NexaApiClient.getEmergencySummary(patientId, accessGrant.consentToken)
        if (data.patient_id !== patientId) throw new Error('Record identity mismatch')
        if (!current()) return
        setLoadedGrant(accessGrant)
        setSummary(mapEmergencySummary(data))
        setTimeline([]) // Emergency summary has no timeline; the routine timeline endpoint rejects break-glass tokens.
        setTimelineUnavailable(false)
        setViewerState('active')
        return
      }

      const data = (await NexaApiClient.getPatientSummary(
        patientId,
        accessGrant.consentToken,
        hospitalId,
        'clinical_summary'
      )) as any
      if (!current()) return
      if (data.patient_id !== patientId) throw new Error('Record identity mismatch')
      const mapped: PatientSummary = {
        patient_id: data.patient_id,
        pii: { patient_name: data.pii?.patient_name ?? 'Unknown', phone: data.pii?.phone ?? '' },
        clinical_summary: {
          blood_group: data.clinical_summary?.blood_group,
          allergies: data.clinical_summary?.allergies ?? data.allergies,
          chronic_conditions: data.clinical_summary?.chronic_conditions ?? [],
          medication_history: data.clinical_summary?.medication_history ??
            data.clinical_summary?.active_medications ?? data.clinical_summary?.current_medications ??
            data.medications,
          medication_history_has_more: data.clinical_summary?.medication_history_has_more,
          latest_vitals: data.clinical_summary?.latest_vitals ?? (data as any).vitals ?? [],
          recent_labs: data.clinical_summary?.recent_labs ?? [],
        },
        shard_scope: data.shard_scope ?? 'clinical',
      }
      setSummary(mapped)

      // Current Signed Consent V3 read grants use "clinical" or "full".
      // Legacy UI category names alone must not suppress an authorized timeline.
      const scopeAllowsTimeline =
        consentValidation?.scope?.some((scope) =>
          ['clinical', 'full', 'clinical_record', 'timeline_view'].includes(scope)
        ) ?? false

      if (scopeAllowsTimeline) {
        const history = positions.current
        const target = direction === 'older'
          ? [...history, nextCursorRef.current!]
          : direction === 'newer' ? history.slice(0, -1) : history
        const cursor = target[target.length - 1]
        try {
          const tlData = cursor
            ? await NexaApiClient.getPatientTimeline(
                patientId, accessGrant.consentToken, hospitalId, 20, cursor
              )
            : await NexaApiClient.getPatientTimeline(
                patientId, accessGrant.consentToken, hospitalId
              )
          if (!current()) return
          if (tlData.patient_id !== patientId || !Array.isArray(tlData.events) ||
              (tlData.next_cursor !== null && (!tlData.next_cursor ||
               typeof tlData.next_cursor !== 'string' || target.includes(tlData.next_cursor)))) {
            throw new Error('Invalid timeline page')
          }
          positions.current = target
          setTimeline(tlData.events)
          nextCursorRef.current = tlData.next_cursor
          setTimelineUnavailable(false)
          if (direction) setPageError(false)
        } catch (timelineError) {
          if (!current()) return
          // A revoked or invalid capability is terminal even if the summary
          // was fetched just before it. Never keep showing previously read PHI.
          if (
            timelineError instanceof ApiError &&
            [401, 403, 410].includes(timelineError.status)
          ) {
            throw timelineError
          }
          if (direction) {
            // Leave the current page and cursor intact for a retry.
            setPageError(true)
          } else {
            setTimeline([])
            setTimelineUnavailable(true)
          }
        }
      }

      setLoadedGrant(accessGrant)
      setViewerState('active')
    } catch (caught) {
      if (!current()) return
      const terminalAccessFailure =
        caught instanceof ApiError && [401, 403, 410].includes(caught.status)

      if (terminalAccessFailure) {
        clearRecord()
        clearAccessGrant()
        setError('Approved access is no longer valid. Request or reclaim access again.')
      } else {
        setError(
          'Secure record validation was interrupted. The capability was not discarded; retry validation.'
        )
      }

      setViewerState('error')
    } finally {
      if (epoch === generation.current) {
        fetchInFlightRef.current = false
        setPaging(false)
      }
    }
  }, [accessGrant, clearAccessGrant, clearRecord, hospitalId, patientId, isAuthenticated, consentValidation?.scope])

  useEffect(() => {
    clearRecord()
    setViewerState('loading')
    void fetchRecord()
    return () => {
      generation.current += 1
      fetchInFlightRef.current = false
    }
  }, [clearRecord, fetchRecord])

  useEffect(() => {
    if (!accessGrant) return
    const remaining = Math.max(
      0,
      Math.floor((Date.parse(accessGrant.expiresAt) - Date.now()) / 1000)
    )
    setSecondsRemaining(remaining)
    if (remaining <= 0) {
      clearRecord()
      clearAccessGrant()
      setViewerState('expired')
    }
  }, [accessGrant, clearAccessGrant, clearRecord])

  // ── Consent expiry countdown ──────────────────────────────────────────

  useEffect(() => {
    if (viewerState !== 'active' || !accessGrant) return
    const expires = Date.parse(accessGrant.expiresAt)
    expiryTimerRef.current = setInterval(() => {
      const remaining = Math.max(0, Math.floor((expires - Date.now()) / 1000))
      setSecondsRemaining(remaining)
      if (!remaining) {
        clearRecord()
        clearAccessGrant()
        setViewerState('expired')
      }
    }, 1000)
    return () => {
      if (expiryTimerRef.current) clearInterval(expiryTimerRef.current)
      expiryTimerRef.current = null
    }
  }, [accessGrant, clearAccessGrant, clearRecord, viewerState])

  // ── Periodic consent revalidation (every 10 seconds) ──────────────────

  // ── Format helpers ────────────────────────────────────────────────────

  useEffect(() => {
    if (viewerState !== 'active' || !accessGrant) return
    const revalidationTimer = setInterval(() => {
      void fetchRecord()
    }, 10000)
    return () => clearInterval(revalidationTimer)
  }, [accessGrant, fetchRecord, viewerState])

  const formatCountdown = (seconds: number) => {
    const m = Math.floor(seconds / 60)
    const s = seconds % 60
    return `${m}:${s.toString().padStart(2, '0')}`
  }

  // ── Session guard ─────────────────────────────────────────────────────
  if (!isAuthenticated) {
    return (
      <YStack
        flex={1}
        bg="$background"
        justifyContent="center"
        alignItems="center"
        gap="$4"
      >
        <Text fontSize={44}>🔒</Text>
        <Text
          fontSize={22}
          fontWeight="900"
          color="$color12"
          textAlign="center"
        >
          Session Required
        </Text>
        <Paragraph
          textAlign="center"
          color="$color11"
        >
          You must be logged in to view patient records.
        </Paragraph>
        <Button
          theme="blue"
          size="$4"
          onPress={() => router.push('/doctor/login')}
        >
          Go to Login
        </Button>
      </YStack>
    )
  }

  // ── Render: Loading ───────────────────────────────────────────────────

  if (viewerState === 'loading') {
    return (
      <YStack
        flex={1}
        bg="$background"
        justifyContent="center"
        alignItems="center"
      >
        <Spinner
          size="large"
          color="$blue10"
        />
        <Paragraph
          color="$color11"
          marginTop="$3"
        >
          Loading patient record...
        </Paragraph>
      </YStack>
    )
  }

  if (viewerState === 'error') {
    return (
      <YStack
        flex={1}
        bg="$background"
        padding="$6"
        gap="$4"
        justifyContent="center"
        alignItems="center"
      >
        <Text fontSize={44}>⚠️</Text>
        <Text
          fontSize={22}
          fontWeight="900"
          color="$color12"
          textAlign="center"
        >
          Access Error
        </Text>
        <Paragraph
          textAlign="center"
          color="$color11"
        >
          {error}
        </Paragraph>
        <XStack
          gap="$3"
          flexWrap="wrap"
          justifyContent="center"
        >
          {accessGrant && (
            <Button
              theme="blue"
              size="$4"
              onPress={() => {
                setError(null)
                setViewerState('loading')
                void fetchRecord()
              }}
            >
              Retry Secure Validation
            </Button>
          )}
          <Button
            size="$4"
            chromeless
            onPress={() => {
              clearAccessGrant()
              router.push('/doctor/dashboard')
            }}
          >
            Back to Dashboard
          </Button>
        </XStack>
      </YStack>
    )
  }

  // ── Render: Expired ───────────────────────────────────────────────────

  if (viewerState === 'expired') {
    return (
      <YStack
        flex={1}
        bg="$background"
        padding="$6"
        gap="$4"
        justifyContent="center"
        alignItems="center"
      >
        <Text fontSize={56}>🔒</Text>
        <Text
          fontSize={24}
          fontWeight="900"
          color="$red10"
          textAlign="center"
        >
          Consent Expired
        </Text>
        <Paragraph
          textAlign="center"
          color="$color11"
        >
          Consent expired. Request access again.
        </Paragraph>
        <Paragraph
          textAlign="center"
          color="$color10"
          fontSize={11}
        >
          The frontend timer is a UX indicator only. All data access is independently validated
          server-side on every request.
        </Paragraph>
        <Button
          theme="blue"
          size="$4"
          onPress={() => router.push('/doctor/dashboard')}
        >
          Back to Dashboard
        </Button>
      </YStack>
    )
  }

  if (!summary || !accessGrant || loadedGrant !== accessGrant) return null

  const emergency = isBreakGlassGrant(accessGrant.purpose)
  const granted = summary.clinical_summary.emergencyCategories ?? []
  const allergyData = summary.clinical_summary.allergies
  const allergies = Array.isArray(allergyData) ? allergyData : []
  const vitals = summary.clinical_summary?.latest_vitals ?? []
  const medications = summary.clinical_summary.medication_history
  const labs = summary.clinical_summary?.recent_labs ?? []
  const conditions =
    summary.clinical_summary?.chronic_conditions ??
    summary.clinical_summary?.active_conditions ??
    []

  const allergiesInScope = emergency ? granted.includes('allergies') :
    consentValidation?.scope?.some((scope) =>
      ['clinical', 'full', 'allergies', 'clinical_record', 'patient_summary'].includes(scope)
    ) ?? false

  // ── Tab definitions ───────────────────────────────────────────────────

  const tabs = [
    { key: 'summary', label: 'Summary', icon: <FileText size={16} /> },
    { key: 'vitals', label: 'Vitals', icon: <Activity size={16} /> },
    { key: 'prescriptions', label: 'Prescriptions', icon: <Pill size={16} /> },
    { key: 'labs', label: 'Lab Reports', icon: <FlaskConical size={16} /> },
    { key: 'allergies', label: 'Allergies', icon: <AlertOctagon size={16} /> },
    { key: 'documents', label: 'Documents', icon: <FileText size={16} /> },
    { key: 'timeline', label: 'Timeline', icon: <Clock size={16} /> },
    { key: 'access', label: 'Access Status', icon: <ShieldCheck size={16} /> },
  ]

  const visibleTabs = tabs.filter(({ key }) => {
    if (!availableTabs.includes(key)) return false
    if (!emergency) return true
    if (key === 'prescriptions') return granted.includes('active_medications')
    if (key === 'allergies') return allergiesInScope
    return true
  })

  return (
    <ScrollView>
      <YStack
        flex={1}
        bg="$background"
        padding="$5"
        gap="$5"
        maxWidth={800}
        marginHorizontal="auto"
      >
        <XStack
          alignItems="center"
          justifyContent="space-between"
          flexWrap="wrap"
          gap="$3"
        >
          <YStack gap="$0.5">
            <Text
              fontSize={28}
              fontWeight="900"
              color="$nexaText"
              letterSpacing={-0.6}
            >
              Patient Record
            </Text>
            <Text
              color="$nexaSecondary"
              fontSize={14}
            >
              Consent-gated clinical health record
            </Text>
          </YStack>
          <Button
            size="$3"
            chromeless
            onPress={() => router.push('/doctor/dashboard')}
          >
            ← Dashboard
          </Button>
        </XStack>

        {/* Emergency access banner — break-glass grants only */}
        {isBreakGlassGrant(accessGrant?.purpose) && (
          <Card
            backgroundColor="$nexaDangerSoft"
            borderWidth={2}
            borderColor="$nexaDanger"
            borderRadius={14}
            padding="$3.5"
          >
            <XStack
              alignItems="center"
              gap="$3"
            >
              <AlertOctagon
                size={24}
                color="$nexaDanger"
              />
              <YStack gap="$0.5">
                <Text
                  color="$nexaDanger"
                  fontSize={15}
                  fontWeight="800"
                  letterSpacing={0.5}
                >
                  EMERGENCY (BREAK-GLASS) ACCESS
                </Text>
                <Text
                  color="$nexaDanger"
                  fontSize={13}
                  lineHeight={18}
                >
                  Showing only the clinical categories approved for this emergency grant. This
                  access is audited.
                </Text>
              </YStack>
            </XStack>
          </Card>
        )}

        {/* Consent expiry countdown bar */}
        {secondsRemaining !== null && (
          <XStack
            backgroundColor={secondsRemaining < 120 ? '$nexaDangerSoft' : '$nexaAccentSoft'}
            borderWidth={1}
            borderColor={secondsRemaining < 120 ? '$nexaDanger' : '$nexaAccent'}
            borderRadius={12}
            paddingVertical="$2.5"
            paddingHorizontal="$4"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            gap="$2"
          >
            <XStack alignItems="center" gap="$2">
              <Clock
                size={16}
                color={secondsRemaining < 120 ? '$nexaDanger' : '$nexaAccent'}
              />
              <Text
                color={secondsRemaining < 120 ? '$nexaDanger' : '$nexaAccent'}
                fontSize={14}
                fontWeight="700"
              >
                {secondsRemaining < 60
                  ? '⚠️ Consent expiring soon'
                  : 'Consent session active and verified'}
              </Text>
            </XStack>
            <XStack alignItems="baseline" gap="$1">
              <Text
                color="$nexaSecondary"
                fontSize={12}
                fontWeight="600"
              >
                Expires in
              </Text>
              <Text
                color={secondsRemaining < 120 ? '$nexaDanger' : '$nexaAccent'}
                fontSize={20}
                fontWeight="900"
              >
                {formatCountdown(secondsRemaining)}
              </Text>
            </XStack>
          </XStack>
        )}

        {/* Allergies banner — visible when in scope */}
        {allergiesInScope && !Array.isArray(allergyData) && (
          <Paragraph color="$nexaDanger">Allergy information unavailable.</Paragraph>
        )}
        {allergiesInScope && allergies.length > 0 && (
          <Card
            backgroundColor="$nexaDangerSoft"
            borderWidth={1}
            borderColor="$nexaDanger"
            borderRadius={10}
            padding="$3"
          >
            <XStack
              alignItems="center"
              gap="$2"
            >
              <AlertTriangle
                size={18}
                color="$nexaDanger"
              />
              <Text
                flex={1}
                color="$nexaDanger"
                fontSize={14}
                fontWeight="800"
              >
                ALLERGIES: {allergies.join(' · ')}
              </Text>
            </XStack>
          </Card>
        )}

        {/* Tab navigation — only tabs in consent scope */}
        <XStack
          gap="$2"
          flexWrap="wrap"
          paddingVertical="$1"
        >
          {visibleTabs.map((tab) => (
            <Button
              key={tab.key}
              size="$3"
              borderRadius={10}
              borderWidth={1}
              backgroundColor={activeTab === tab.key ? '$nexaAccent' : '$nexaSurface'}
              borderColor={activeTab === tab.key ? '$nexaAccent' : '$nexaBorder'}
              hoverStyle={{
                backgroundColor: activeTab === tab.key ? '$nexaAccentHover' : '$nexaMuted',
                borderColor: '$nexaAccent',
              }}
              onPress={() => setActiveTab(tab.key)}
            >
              <XStack alignItems="center" gap="$2">
                {tab.icon}
                <Button.Text
                  color={activeTab === tab.key ? '$nexaOnAccent' : '$nexaText'}
                  fontWeight={activeTab === tab.key ? '700' : '600'}
                  fontSize={14}
                >
                  {tab.label}
                </Button.Text>
              </XStack>
            </Button>
          ))}
        </XStack>

        <Separator />

        {/* Tab content */}
        {activeTab === 'summary' && (
          <YStack gap="$4">
            <Card
              padding="$4"
              backgroundColor="$color2"
              borderWidth={1}
              borderColor="$borderColor"
              gap="$2"
            >
              <Text
                color="$color12"
                fontSize={22}
                fontWeight="900"
              >
                {summary.pii.patient_name}
              </Text>
              <Text
                color="$color11"
                fontSize={14}
              >
                {summary.pii.phone}
              </Text>
              {summary.clinical_summary?.blood_group && (
                <XStack
                  gap="$2"
                  alignItems="center"
                >
                  <Text
                    color="$color11"
                    fontSize={14}
                  >
                    Blood Group:
                  </Text>
                  <Text
                    color="$red10"
                    fontSize={18}
                    fontWeight="700"
                  >
                    {summary.clinical_summary.blood_group}
                  </Text>
                </XStack>
              )}
            </Card>
            {conditions.length > 0 && (
              <YStack gap="$2">
                <Paragraph
                  color="$color11"
                  fontWeight="700"
                >
                  Conditions
                </Paragraph>
                <XStack
                  flexWrap="wrap"
                  gap="$2"
                >
                  {conditions.map((c) => (
                    <Card
                      key={c}
                      backgroundColor="$blue2"
                      borderRadius="$2"
                      padding="$2"
                      paddingHorizontal="$3"
                    >
                      <Text
                        color="$blue10"
                        fontSize={14}
                      >
                        {c}
                      </Text>
                    </Card>
                  ))}
                </XStack>
              </YStack>
            )}
            {allergiesInScope && allergies.length > 0 && (
              <Card
                backgroundColor="$red2"
                borderWidth={2}
                borderColor="$red8"
                padding="$4"
                gap="$2"
              >
                <XStack
                  alignItems="center"
                  gap="$2"
                >
                  <AlertTriangle
                    size={20}
                    color="$red10"
                  />
                  <Text
                    color="$red10"
                    fontSize={16}
                    fontWeight="700"
                  >
                    ALLERGIES — SAFETY CRITICAL
                  </Text>
                </XStack>
                <XStack
                  flexWrap="wrap"
                  gap="$2"
                >
                  {allergies.map((a, index) => (
                    <Card
                      key={index}
                      backgroundColor="$red3"
                      borderRadius="$2"
                      padding="$2"
                      paddingHorizontal="$3"
                      borderWidth={1}
                      borderColor="$red8"
                    >
                      <Text
                        color="$red10"
                        fontWeight="700"
                      >
                        {a}
                      </Text>
                    </Card>
                  ))}
                </XStack>
              </Card>
            )}
            <Paragraph
              color="$color10"
              fontSize={11}
              opacity={0.5}
            >
              Access is consent-gated and audited. Authorization reference: {maskToken(requestId)}
            </Paragraph>
          </YStack>
        )}

        {activeTab === 'vitals' && (
          <YStack gap="$3">
            <Paragraph
              color="$color11"
              fontWeight="700"
            >
              Latest Vitals
            </Paragraph>
            {vitals.length === 0 ? (
              <Paragraph color="$color11">No vitals recorded.</Paragraph>
            ) : (
              vitals.map((v, i) => (
                <XStack
                  key={i}
                  backgroundColor="$color2"
                  borderRadius="$3"
                  padding="$3"
                  gap="$4"
                  alignItems="center"
                >
                  <Text
                    color="$color12"
                    fontWeight="700"
                  >
                    {v.type}
                  </Text>
                  <Text
                    color="$color12"
                    fontWeight="800"
                  >
                    {v.value} {v.unit}
                  </Text>
                  <Text
                    color="$color10"
                    fontSize={12}
                  >
                    {v.recorded_at}
                  </Text>
                  <ProvenanceBadge
                    confidence={v.confidence}
                    source={v.source}
                    verified={v.verified}
                  />
                </XStack>
              ))
            )}
          </YStack>
        )}

        {activeTab === 'prescriptions' && visibleTabs.some(t => t.key === 'prescriptions') && (
          <YStack gap="$3">
            <Paragraph
              color="$color11"
              fontWeight="700"
            >
              Current medication use is unconfirmed.
            </Paragraph>
            {!emergency && (
              <Paragraph color="$color11">
                {summary.clinical_summary.medication_history_has_more
                  ? 'Medication history · Latest 10 entries. See Timeline for older entries.'
                  : 'Medication history'}
              </Paragraph>
            )}
            {emergency ? null : !Array.isArray(medications) ? (
              <Paragraph color="$color11">Medication history unavailable.</Paragraph>
            ) : medications.length === 0 ? (
              <Paragraph color="$color11">No medication history recorded.</Paragraph>
            ) : (
              medications.map((m, i) => (
                <XStack
                  key={i}
                  backgroundColor="$color2"
                  borderRadius="$3"
                  padding="$3"
                  gap="$4"
                  flexWrap="wrap"
                  alignItems="center"
                >
                  <Text
                    color="$color12"
                    fontWeight="700"
                  >
                    {m.name}
                  </Text>
                  <Text color="$color11">
                    {m.dosage} · {m.frequency}
                  </Text>
                  {m.prescribed_at && <Text color="$color10">{m.prescribed_at.slice(0, 10)}</Text>}
                  <ProvenanceBadge
                    confidence={m.confidence}
                    source={m.source}
                    verified={m.verified}
                  />
                </XStack>
              ))
            )}
          </YStack>
        )}

        {activeTab === 'labs' && (
          <YStack gap="$3">
            <Paragraph
              color="$color11"
              fontWeight="700"
            >
              Lab Reports
            </Paragraph>
            {labs.length === 0 ? (
              <Paragraph color="$color11">No lab results available.</Paragraph>
            ) : (
              labs.map((l, i) => (
                <YStack
                  key={i}
                  backgroundColor="$color2"
                  borderRadius="$3"
                  padding="$3"
                  gap="$2"
                >
                  <XStack
                    alignItems="center"
                    gap="$3"
                  >
                    <Text
                      color="$color12"
                      fontWeight="700"
                    >
                      {l.test_name}
                    </Text>
                    <Text
                      color={l.is_abnormal ? '$red10' : '$color12'}
                      fontWeight="800"
                    >
                      {l.value} {l.unit}
                    </Text>
                    {l.is_abnormal && (
                      <Card
                        backgroundColor="$red2"
                        borderRadius="$2"
                        padding="$1"
                        paddingHorizontal="$2"
                      >
                        <Text
                          color="$red10"
                          fontSize={11}
                          fontWeight="700"
                        >
                          ABNORMAL
                        </Text>
                      </Card>
                    )}
                    <ProvenanceBadge
                      confidence={l.confidence}
                      source={l.source}
                      verified={l.verified}
                    />
                  </XStack>
                  {l.reference_range && (
                    <Text
                      color="$color10"
                      fontSize={12}
                    >
                      Ref: {l.reference_range}
                    </Text>
                  )}
                  <Text
                    color="$color10"
                    fontSize={12}
                  >
                    {l.recorded_at}
                  </Text>
                </YStack>
              ))
            )}
          </YStack>
        )}

        {activeTab === 'allergies' && allergiesInScope && (
          <YStack gap="$3">
            <Card
              backgroundColor="$red2"
              borderWidth={2}
              borderColor="$red8"
              padding="$4"
              gap="$2"
            >
              <XStack
                alignItems="center"
                gap="$2"
              >
                <AlertOctagon
                  size={20}
                  color="$red10"
                />
                <Text
                  color="$red10"
                  fontSize={16}
                  fontWeight="700"
                >
                  ALLERGIES — SAFETY CRITICAL
                </Text>
              </XStack>
              <Text
                color="$red9"
                fontSize={13}
              >
                These allergies must be reviewed before any treatment decision. AI-extracted allergy
                values must be verified by a clinician before use in treatment decisions.
              </Text>
            </Card>
            {!Array.isArray(allergyData) ? null : allergies.length === 0 ? (
              <Paragraph color="$color11">No allergy information recorded in available Nexa Care records.</Paragraph>
            ) : (
              <XStack
                flexWrap="wrap"
                gap="$2"
              >
                {allergies.map((a, index) => (
                  <Card
                    key={index}
                    backgroundColor="$red3"
                    borderRadius="$2"
                    padding="$3"
                    paddingHorizontal="$4"
                    borderWidth={1}
                    borderColor="$red8"
                  >
                    <Text
                      color="$red10"
                      fontSize={18}
                      fontWeight="700"
                    >
                      ⚠️ {a}
                    </Text>
                  </Card>
                ))}
              </XStack>
            )}
          </YStack>
        )}

        {activeTab === 'documents' && (
          <YStack gap="$4">
            <XStack
              justifyContent="space-between"
              alignItems="center"
              flexWrap="wrap"
              gap="$3"
            >
              <YStack gap="$1">
                <Text color="$color12" fontSize={18} fontWeight="800">
                  External Medical Records
                </Text>
                <Paragraph color="$color11" fontSize={13}>
                  Records, prescriptions, and test results imported from outside Nexa Care.
                </Paragraph>
              </YStack>

            </XStack>
            <Paragraph color="$color11" fontSize={13}>
              This viewer lists authorized document references only. Opening original
              files requires separately approved document-read authority.
            </Paragraph>

            <ProviderDocumentInventory
              patientId={patientId}
              consentToken={accessGrant?.consentToken ?? ''}
              hospitalId={hospitalId}
              onAuthorizationFailure={() => {
                clearRecord()
                clearAccessGrant()
                setError('Consent is no longer valid. Request or reclaim access again.')
                setViewerState('error')
              }}
            />
          </YStack>
        )}

        {activeTab === 'timeline' && (
          <YStack gap="$3">
            <Paragraph
              color="$color11"
              fontWeight="700"
            >
              Clinical Timeline
            </Paragraph>
            {timelineUnavailable ? (
              <Paragraph color="$orange10">
                Clinical timeline could not be loaded. Retry secure validation before
                interpreting this as an empty history.
              </Paragraph>
            ) : timeline.length === 0 ? (
              <Paragraph color="$color11">No timeline events recorded in the available history.</Paragraph>
            ) : (
              timeline.map((t, index) => (
                <YStack
                  key={`${t.event_type}-${t.event_id}-${index}`}
                  backgroundColor="$color2"
                  borderRadius="$3"
                  padding="$3"
                  gap="$2"
                >
                  <XStack
                    alignItems="center"
                    gap="$2"
                  >
                    <Text
                      color="$color12"
                      fontWeight="700"
                    >
                      {t.title}
                    </Text>
                    <ProvenanceBadge
                      confidence={t.confidence}
                      source={t.source}
                      verified={t.verified}
                    />
                  </XStack>
                  <Text
                    color="$color11"
                    fontSize={14}
                  >
                    {t.summary}
                  </Text>
                  <XStack
                    gap="$2"
                    alignItems="center"
                  >
                    <Text
                      color="$color10"
                      fontSize={12}
                    >
                      {t.event_date}
                    </Text>
                    {t.source_display && (
                      <Text
                        color="$blue9"
                        fontSize={11}
                      >
                        {t.source_display}
                      </Text>
                    )}
                  </XStack>
                  {t.badges && t.badges.length > 0 && (
                    <XStack
                      flexWrap="wrap"
                      gap="$1"
                    >
                      {t.badges.map((badge, bi) => (
                        <Card
                          key={bi}
                          backgroundColor="$blue2"
                          borderRadius="$2"
                          padding="$1"
                          paddingHorizontal="$2"
                        >
                          <Text
                            color="$blue10"
                            fontSize={11}
                          >
                            {badge}
                          </Text>
                        </Card>
                      ))}
                    </XStack>
                  )}
                </YStack>
              ))
            )}
            {pageError && (
              <Paragraph color="$orange10">
                Could not load that page. The current page is unchanged. Try again.
              </Paragraph>
            )}
            {timelineUnavailable ? (
              <Button onPress={() => void fetchRecord()} disabled={paging}>Retry timeline</Button>
            ) : (
              <XStack gap="$3" flexWrap="wrap">
                {positions.current.length > 0 && (
                  <Button onPress={() => void fetchRecord('newer')} disabled={paging}>
                    Newer events
                  </Button>
                )}
                {nextCursorRef.current && (
                  <Button onPress={() => void fetchRecord('older')} disabled={paging}>
                    Older events
                  </Button>
                )}
              </XStack>
            )}
          </YStack>
        )}

        {activeTab === 'access' && (
          <YStack gap="$4">
            <Paragraph
              color="$color11"
              fontWeight="700"
            >
              Access Status
            </Paragraph>
            <Card
              backgroundColor="$color2"
              borderWidth={1}
              borderColor="$borderColor"
              padding="$4"
              gap="$3"
            >
              <XStack
                alignItems="center"
                gap="$2"
              >
                <Text
                  color="$color10"
                  fontSize={14}
                >
                  Authorization:
                </Text>
                <Card
                  backgroundColor="$green2"
                  borderRadius="$2"
                  padding="$1"
                  paddingHorizontal="$2"
                >
                  <Text
                    color="$green10"
                    fontSize={13}
                    fontWeight="600"
                  >
                    Active
                  </Text>
                </Card>
              </XStack>
              <XStack
                alignItems="center"
                gap="$2"
              >
                <Text
                  color="$color10"
                  fontSize={14}
                >
                  Authorization Reference:
                </Text>
                <Text
                  color="$color12"
                  fontSize={13}
                >
                  {maskToken(requestId)}
                </Text>
              </XStack>
              <Separator marginVertical="$2" />
              <XStack
                alignItems="center"
                gap="$2"
              >
                <Text
                  color="$color10"
                  fontSize={14}
                >
                  Access scope:
                </Text>
                <Text color="$color12">{summary.shard_scope}</Text>
              </XStack>
              <Separator marginVertical="$2" />
              <XStack
                alignItems="center"
                gap="$2"
              >
                <Text
                  color="$color10"
                  fontSize={14}
                >
                  Provider:
                </Text>
                <Text color="$color12">{providerId || 'Unknown'}</Text>
              </XStack>
              {secondsRemaining !== null && (
                <>
                  <Separator marginVertical="$2" />
                  <XStack
                    alignItems="center"
                    gap="$2"
                  >
                    <Text
                      color="$color10"
                      fontSize={14}
                    >
                      Time Remaining:
                    </Text>
                    <Text
                      color={secondsRemaining < 60 ? '$red10' : '$color12'}
                      fontWeight="700"
                    >
                      {formatCountdown(secondsRemaining)}
                    </Text>
                  </XStack>
                </>
              )}
            </Card>
            <Paragraph
              color="$color10"
              textAlign="center"
              fontSize={12}
            >
              All data access is consent-gated and audited. This access will be recorded and may
              trigger patient and compliance notifications.
            </Paragraph>
          </YStack>
        )}
      </YStack>
    </ScrollView>
  )
}
