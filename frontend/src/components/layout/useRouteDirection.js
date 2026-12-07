import { useRef } from 'react'
import { useLocation, useNavigationType } from 'react-router-dom'

const TAB_ORDER = ['/', '/transactions', '/accounts', '/categories', '/more']

function tabIndex(pathname) {
  if (pathname === '/') return 0
  const index = TAB_ORDER.findIndex((tab) => tab !== '/' && (pathname === tab || pathname.startsWith(`${tab}/`)))
  return index
}

// 'forward' | 'back' for the page transition. Between two bottom-nav tabs the
// tab order decides; otherwise history direction (POP = back, else forward).
export default function useRouteDirection() {
  const { pathname } = useLocation()
  const navType = useNavigationType()
  const previous = useRef(pathname)
  const direction = useRef('forward')

  if (previous.current !== pathname) {
    const from = tabIndex(previous.current)
    const to = tabIndex(pathname)
    if (from >= 0 && to >= 0 && from !== to) direction.current = to > from ? 'forward' : 'back'
    else direction.current = navType === 'POP' ? 'back' : 'forward'
    previous.current = pathname
  }
  return direction.current
}
