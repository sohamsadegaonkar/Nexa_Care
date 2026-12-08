const TIME_UNAVAILABLE = 'Activity time unavailable'

export function formatActivityTime(value: string | null | undefined): string {
  if (typeof value !== 'string' || !value.trim()) return TIME_UNAVAILABLE
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return TIME_UNAVAILABLE

  return date.toLocaleString('en-IN', {
    dateStyle: 'medium',
    timeStyle: 'short',
  })
}
