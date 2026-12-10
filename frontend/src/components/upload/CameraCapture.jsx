import { useEffect, useRef, useState } from 'react'

// Live camera via getUserMedia. When unavailable or denied, falls back to the
// native camera through <input type="file" capture="environment">.
export default function CameraCapture({ onFile, disabled }) {
  const videoRef = useRef(null)
  const streamRef = useRef(null)
  const fallbackRef = useRef(null)
  const [live, setLive] = useState(false)
  const mountedRef = useRef(true)
  const startingRef = useRef(false)
  const [starting, setStarting] = useState(false)
  const [needFallback, setNeedFallback] = useState(false)
  const [error, setError] = useState('')

  function stopStream() {
    streamRef.current?.getTracks().forEach((track) => track.stop())
    streamRef.current = null
    setLive(false)
  }

  // Release the camera when the component unmounts.
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      stopStream()
    }
  }, [])

  async function start() {
    if (startingRef.current || streamRef.current) return
    setError('')
    setNeedFallback(false)
    if (!navigator.mediaDevices?.getUserMedia) {
      fallbackRef.current?.click() // still inside the click gesture: no await yet
      return
    }
    startingRef.current = true
    setStarting(true)
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' } },
        audio: false,
      })
      if (!mountedRef.current || streamRef.current) {
        stream.getTracks().forEach((track) => track.stop())
        return
      }
      streamRef.current = stream
      setLive(true)
      // The <video> mounts after setLive; attach on the next frame.
      requestAnimationFrame(() => {
        if (videoRef.current) {
          videoRef.current.srcObject = stream
          videoRef.current.play?.().catch(() => {})
        }
      })
    } catch {
      // User activation may have expired after the await, so offer a button instead of auto-clicking.
      if (mountedRef.current) {
        setError('Camera not available.')
        setNeedFallback(true)
      }
    } finally {
      startingRef.current = false
      if (mountedRef.current) setStarting(false)
    }
  }

  function capture() {
    const video = videoRef.current
    if (!video || !video.videoWidth) return
    const canvas = document.createElement('canvas')
    canvas.width = video.videoWidth
    canvas.height = video.videoHeight
    canvas.getContext('2d').drawImage(video, 0, 0)
    canvas.toBlob(
      (blob) => {
        if (!blob) return
        stopStream()
        onFile(new File([blob], `receipt-${Date.now()}.jpg`, { type: 'image/jpeg' }))
      },
      'image/jpeg',
      0.92,
    )
  }

  return (
    <div className="upload-camera glass">
      {live ? (
        <>
          <video ref={videoRef} className="upload-camera__video" playsInline muted />
          <div className="upload-camera__actions">
            <button type="button" className="btn btn-primary" onClick={capture}>
              Capture
            </button>
            <button type="button" className="btn btn-secondary" onClick={stopStream}>
              Cancel
            </button>
          </div>
        </>
      ) : (
        <button type="button" className="btn btn-primary btn-block" disabled={disabled || starting} onClick={start}>
          {starting ? 'Starting camera...' : 'Take a photo'}
        </button>
      )}
      {needFallback && !live && (
        <button type="button" className="btn btn-secondary btn-block" onClick={() => fallbackRef.current?.click()}>
          Use camera app
        </button>
      )}
      <input
        ref={fallbackRef}
        type="file"
        accept="image/*"
        capture="environment"
        hidden
        onChange={(e) => {
          const file = e.target.files?.[0]
          if (file) onFile(file)
          e.target.value = ''
        }}
      />
      {error && <p className="upload-error">{error}</p>}
    </div>
  )
}
