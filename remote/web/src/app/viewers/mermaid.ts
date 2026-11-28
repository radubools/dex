// Markdown's diagrams. The application is one module loaded from a blob URL,
// so it cannot load chunks of its own; mermaid (several MB, and itself split
// into chunks) is imported from a CDN the first time a diagram is drawn, at
// the version dex itself uses (__MERMAID_VERSION__, from vite.app.config.ts).
declare const __MERMAID_VERSION__: string

type Mermaid = {
  initialize: (config: unknown) => void
  render: (id: string, source: string) => Promise<{ svg: string }>
}

let config: unknown = {}
let loaded: Promise<Mermaid> | null = null

const load = () =>
  (loaded ??= import(
    /* @vite-ignore */ `https://cdn.jsdelivr.net/npm/mermaid@${__MERMAID_VERSION__}/dist/mermaid.esm.min.mjs`
  ).then((m: { default: Mermaid }) => {
    m.default.initialize(config)
    return m.default
  }))

const mermaid = {
  initialize(next: unknown) {
    config = next
  },
  async render(id: string, source: string) {
    return (await load()).render(id, source)
  },
}

export default mermaid
