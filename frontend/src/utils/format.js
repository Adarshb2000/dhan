const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

const IST_OFFSET_MS = 5.5 * 60 * 60 * 1000
const WITH_ZONE = /^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/

// A moment with a time of day belongs to the Indian calendar day (the banks' day). A date-only value (a manual
// entry or an old row, stored at exactly 00:00:00 UTC) already names its day, and so does a plain date.
function parseDateParts(value) {
  if (!value) return null
  const iso = String(value)
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso)
  if (!match) return null
  const zoned = WITH_ZONE.exec(iso)
  if (zoned && !(zoned[1] === '00' && zoned[2] === '00' && (zoned[3] || '00') === '00')) {
    const moment = new Date(iso)
    if (!Number.isNaN(moment.getTime())) {
      const ist = new Date(moment.getTime() + IST_OFFSET_MS)
      return { year: ist.getUTCFullYear(), month: ist.getUTCMonth() + 1, day: ist.getUTCDate() }
    }
  }
  return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) }
}

// The time of day in India as "14:02" (or "14:02:31"); '' when the precision says the value has no time.
export function formatTime(value, precision) {
  if (!value || !precision || precision === 'day') return ''
  const moment = new Date(String(value))
  if (Number.isNaN(moment.getTime())) return ''
  const ist = new Date(moment.getTime() + IST_OFFSET_MS)
  const two = (n) => String(n).padStart(2, '0')
  const base = `${two(ist.getUTCHours())}:${two(ist.getUTCMinutes())}`
  return precision === 'second' ? `${base}:${two(ist.getUTCSeconds())}` : base
}

export function dateKey(value) {
  const parts = parseDateParts(value)
  return parts ? `${parts.year}-${String(parts.month).padStart(2, '0')}-${String(parts.day).padStart(2, '0')}` : String(value)
}

export function formatDate(value) {
  const parts = parseDateParts(value)
  if (!parts) return ''
  return `${parts.day} ${MONTHS[parts.month - 1]} ${parts.year}`
}
