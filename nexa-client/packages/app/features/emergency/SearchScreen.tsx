'use client'

import { Button, Paragraph, Text, YStack } from '@my/ui'
import { Platform } from 'react-native'
import { useRouter } from 'solito/navigation'

/** Legacy entry points never collect patient details or carry a grant between apps. */
export function SearchScreen() {
  const router = useRouter()
  return (
    <YStack padding="$5" gap="$4">
      <Text fontSize={22} fontWeight="700">Emergency access</Text>
      {Platform.OS === 'web' ? (
        <Button onPress={() => router.push('/doctor/emergency-access')}>
          Continue to clinician emergency access
        </Button>
      ) : (
        <Paragraph>
          Open Emergency Access in the Nexa Care clinician web portal and identify the patient there.
        </Paragraph>
      )}
      <Paragraph>
        If the portal is unavailable, follow your facility’s emergency downtime procedure.
        Do not delay urgent care.
      </Paragraph>
    </YStack>
  )
}
