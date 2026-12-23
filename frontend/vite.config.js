import { createHash } from 'node:crypto'
import { mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, relative, resolve, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import { build, defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const WELCOME_URL = 'https://dhan.232774.xyz/welcome'
const WELCOME_TITLE = 'Paisa — Self-hosted AI expense tracker'
// Only crawlers and link previews use these, so the service worker does not precache them.
const SEO_FILES = ['welcome.html', 'robots.txt', 'sitemap.xml', 'og-image.png']

// Post-build step: write dist/welcome.html, which nginx serves for /welcome. It is the built index.html with the
// public page rendered into #root and its own head tags; index.html stays a neutral shell for every app route. The
// text and the description come from src/pages/Welcome.jsx on every build, so they cannot go stale, and the build
// fails if the page or the shell no longer has the expected shape. main.jsx replaces the static markup on load.
function paisaWelcomePage() {
  let outDir
  let root
  return {
    name: 'paisa-welcome',
    apply: 'build',
    configResolved(config) {
      root = config.root
      outDir = resolve(config.root, config.build.outDir)
    },
    closeBundle: {
      order: 'post',
      sequential: true,
      async handler() {
        // Bundle the page for Node on its own (dependencies included), run it once, then drop the bundle.
        const tmp = mkdtempSync(join(tmpdir(), 'paisa-welcome-'))
        let body
        try {
          await build({
            root,
            configFile: false,
            logLevel: 'error',
            plugins: [react()],
            ssr: { noExternal: true },
            build: {
              ssr: 'src/prerender-welcome.jsx',
              outDir: tmp,
              copyPublicDir: false,
              rollupOptions: { output: { entryFileNames: 'page.mjs' } },
            },
          })
          body = (await import(pathToFileURL(join(tmp, 'page.mjs')))).render()
        } finally {
          rmSync(tmp, { recursive: true, force: true })
        }

        // Already HTML-escaped by React, quotes included, so it is safe inside an attribute.
        const description = body.match(/<p class="welcome__lead">([^<]+)<\/p>/)?.[1]
        if (!description) throw new Error('paisa-welcome: no .welcome__lead text in the rendered page')
        const head = [
          `<title>${WELCOME_TITLE}</title>`,
          `<meta name="description" content="${description}" />`,
          `<link rel="canonical" href="${WELCOME_URL}" />`,
          '<meta property="og:type" content="website" />',
          '<meta property="og:site_name" content="Paisa" />',
          `<meta property="og:title" content="${WELCOME_TITLE}" />`,
          `<meta property="og:description" content="${description}" />`,
          `<meta property="og:url" content="${WELCOME_URL}" />`,
          `<meta property="og:image" content="${new URL('/og-image.png', WELCOME_URL)}" />`,
          '<meta property="og:image:width" content="1200" />',
          '<meta property="og:image:height" content="630" />',
          `<meta property="og:image:alt" content="${WELCOME_TITLE}" />`,
          '<meta name="twitter:card" content="summary_large_image" />',
        ].join('\n    ')

        const swap = (html, pattern, text) => {
          if (html.split(pattern).length !== 2) throw new Error(`paisa-welcome: expected one ${pattern} in index.html`)
          return html.replace(pattern, () => text)
        }
        let html = readFileSync(join(outDir, 'index.html'), 'utf8')
        html = swap(html, /<title>[^<]*<\/title>/, head)
        html = swap(html, '<div id="root"></div>', `<div id="root">${body}</div>`)
        writeFileSync(join(outDir, 'welcome.html'), html)
      },
    },
  }
}

// Post-build step: stamp public/sw.js (already copied into dist/) with the list
// of built files to precache and a cache name derived from their contents, so
// every deploy gets a fresh cache and old ones are deleted on activate. No
// workbox or other dependency.
function paisaServiceWorker() {
  let outDir
  return {
    name: 'paisa-sw',
    apply: 'build',
    configResolved(config) {
      outDir = resolve(config.root, config.build.outDir)
    },
    closeBundle: {
      order: 'post',
      handler() {
        const walk = (dir) =>
          readdirSync(dir).flatMap((name) => {
            const full = join(dir, name)
            return statSync(full).isDirectory() ? walk(full) : [full]
          })
        const files = walk(outDir)
          .map((full) => relative(outDir, full).split(sep).join('/'))
          .filter((rel) => rel !== 'sw.js' && !rel.endsWith('.map') && !SEO_FILES.includes(rel))
          .sort()
        const hash = createHash('sha256')
        for (const rel of files) hash.update(rel).update(readFileSync(join(outDir, rel)))
        const build = hash.digest('hex').slice(0, 12)
        const urls = ['/', ...files.map((rel) => `/${rel}`)]

        const swPath = join(outDir, 'sw.js')
        const source = readFileSync(swPath, 'utf8')
        if (!source.includes("'__BUILD_HASH__'") || !source.includes('[] /*__PRECACHE__*/')) {
          throw new Error('paisa-sw: placeholders missing from public/sw.js')
        }
        writeFileSync(
          swPath,
          source.replace("'__BUILD_HASH__'", JSON.stringify(build)).replace('[] /*__PRECACHE__*/', JSON.stringify(urls)),
        )
      },
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), paisaWelcomePage(), paisaServiceWorker()],
  server: {
    host: '0.0.0.0',
    port: 3000,
    proxy: {
      '/api': {
        target: 'http://backend:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
})
