import { useMemo } from 'react'
import { useTheme } from '../context/ThemeContext.jsx'

const SERIES = [1, 2, 3, 4, 5, 6, 7, 8]

// The chart palette of the active theme, read from the computed tokens. Recharts draws SVG marks whose
// colours it wants as plain values, so it cannot lean on var() everywhere (tooltips, opacity maths). The
// result is recomputed when the theme or the resolved light/dark mode changes, which is when the tokens do.
export function readChartColors(root = document.documentElement) {
  const style = getComputedStyle(root)
  const get = (name) => style.getPropertyValue(`--${name}`).trim()
  return {
    series: SERIES.map((i) => get(`chart-${i}`)),
    other: get('chart-other'),
    grid: get('chart-grid'),
    axis: get('text-2'),
    text: get('text-1'),
    tooltipBg: get('surface-3'),
    tooltipBorder: get('border-2'),
  }
}

export function useChartColors() {
  const { name, resolvedMode } = useTheme()
  // name and resolvedMode are the dependencies on purpose: the tokens are read from the DOM, which they drive.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  return useMemo(() => readChartColors(), [name, resolvedMode])
}
