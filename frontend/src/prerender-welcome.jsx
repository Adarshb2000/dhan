// Build time only (see paisaWelcomePage in vite.config.js): the public page as static HTML, for crawlers
// and link previews that do not run JavaScript. It renders the same component the app shows.
import { renderToStaticMarkup } from 'react-dom/server'
import { StaticRouter } from 'react-router-dom'
import Welcome from './pages/Welcome.jsx'

export function render() {
  return renderToStaticMarkup(
    <StaticRouter location="/welcome">
      <Welcome />
    </StaticRouter>,
  )
}
