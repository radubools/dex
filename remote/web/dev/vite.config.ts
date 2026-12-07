// Development only: serves dev/fixture.html with the application's own build
// setup (vite.app.config.ts: dex's viewers and their CSS), adjusted for a dev
// server. `npx vite --config dev/vite.config.ts --port <44xx>`, then open
// /dev/fixture.html.
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, type Plugin, type UserConfig } from 'vite'
import app from '../vite.app.config.ts'

const here = dirname(fileURLToPath(import.meta.url))
const web = resolve(here, '../../../web/src')
const anApp = resolve(here, '../src/app/App.tsx')

/** dex's components get the React the page itself gets (the dev server's
 *  pre-bundled copy), not the file the build points them at: two Reacts
 *  cannot share hooks. */
const oneReact: Plugin = {
  name: 'fixture-one-react',
  enforce: 'pre',
  resolveId(source, importer) {
    if (!importer?.startsWith(web) || !/^react(-dom)?(\/|$)/.test(source)) return null
    return this.resolve(source, anApp, { skipSelf: true })
  },
}

const base = app as UserConfig
export default defineConfig({
  ...base,
  build: undefined,
  root: resolve(here, '..'),
  plugins: [oneReact, ...(base.plugins ?? [])],
  // The build pins NODE_ENV to production for library mode; a dev server must not.
  define: { ...base.define, 'process.env.NODE_ENV': JSON.stringify('development') },
})
