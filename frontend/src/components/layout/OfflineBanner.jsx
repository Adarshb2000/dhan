import { usePwa } from '../../context/PwaContext.jsx'
import './Shell.css'

export default function OfflineBanner() {
  const { online } = usePwa()
  if (online) return null
  return (
    <div className="offline-banner" role="status">
      You are offline. Changes can&apos;t be saved until you reconnect.
    </div>
  )
}
