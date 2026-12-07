import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { join, relative, resolve, sep } from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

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
          .filter((rel) => rel !== 'sw.js' && !rel.endsWith('.map'))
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
  plugins: [react(), paisaServiceWorker()],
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
