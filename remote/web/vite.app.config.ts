import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import postcss, { type AtRule, type Rule } from 'postcss'
import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

// The private application: one ES module, app.js, uploaded to the files
// bucket (not the public one) by Terraform and loaded by the shell after the
// authorisation check. Library mode does not replace NODE_ENV on its own.
//
// It shows a task's files with dex's own viewers, imported straight from
// web/src/components so the two never drift: `dexViewers` points their
// `../api` and `../assetChanges` at src/app/viewers/, which answer from the
// bucket, and builds their stylesheet out of dex's (`virtual:dex-viewer-css`).
// A task's Subtasks tab draws its graph with dex's FamilyGraph the same way
// (components/FamilyGraph.tsx, which needs no server); its rules join the
// viewers' stylesheet.

const here = dirname(fileURLToPath(import.meta.url))
const web = resolve(here, '../../web/src')
const viewers = resolve(here, 'src/app/viewers')
const rootModules = resolve(here, '../../node_modules')
const local = createRequire(join(here, 'package.json'))
const mermaidVersion = JSON.parse(readFileSync(join(rootModules, 'mermaid/package.json'), 'utf8')).version

const SHIMS: Record<string, string> = {
  [join(web, 'api')]: join(viewers, 'api.ts'),
  [join(web, 'assetChanges')]: join(viewers, 'assetChanges.ts'),
}

/** The source of Viewer.tsx, FamilyGraph.tsx, KnowledgeGraph.tsx, the views
 *  the page mounts from local dex (TaskGraph, LineageView, PackageLibrary,
 *  CostDashboard, Markdown) and every component they import, transitively. */
function viewerSources(): string[] {
  const seen = new Map<string, string>()
  const visit = (file: string) => {
    if (seen.has(file)) return
    const text = readFileSync(file, 'utf8')
    seen.set(file, text)
    for (const m of text.matchAll(/(?:from|import\()\s*'(\.\/[^']+)'/g)) {
      const next = resolve(dirname(file), m[1])
      for (const candidate of [next, `${next}.tsx`, `${next}.ts`]) {
        try {
          if (candidate.endsWith('.tsx') || candidate.endsWith('.ts')) { readFileSync(candidate); visit(candidate); break }
        } catch { /* try the next extension */ }
      }
    }
  }
  visit(join(web, 'components', 'Viewer.tsx'))
  visit(join(web, 'components', 'FamilyGraph.tsx'))
  visit(join(web, 'components', 'KnowledgeGraph.tsx'))
  visit(join(web, 'components', 'TaskGraph.tsx'))
  visit(join(web, 'components', 'LineageView.tsx'))
  visit(join(web, 'components', 'PackageLibrary.tsx'))
  visit(join(web, 'components', 'CostDashboard.tsx'))
  visit(join(web, 'components', 'Markdown.tsx'))
  // The toggle lives beside the components, not in them: TaskGraph and
  // LineageView reach it by a `../` import the walk below does not follow,
  // and without its source here its rules would not be extracted.
  visit(join(web, 'LineageToggle.tsx'))
  return [...seen.values()]
}

/** The CSS of dex's viewers: every rule of web/src/styles.css naming a class
 *  their source uses, scoped under `.dex-viewer` so it cannot restyle the
 *  page around them (what they portal to <body> is matched where it lands),
 *  plus highlight.js's theme, which Viewer imports. */
function viewerCss(): string {
  const source = viewerSources().join('\n')
  const portaled = new Set(
    [...source.matchAll(/createPortal\(\s*<div className="([^"]+)"/g)].flatMap((m) => m[1].split(/\s+/)),
  )
  const used = (cls: string) => new RegExp(`(^|[^\\w-])${cls.replace(/-/g, '\\-')}([^\\w-]|$)`).test(source)
  const classesOf = (sel: string) => [...sel.matchAll(/\.([A-Za-z_][\w-]*)/g)].map((m) => m[1])
  const tree = postcss.parse(readFileSync(join(web, 'styles.css'), 'utf8'))
  tree.walkRules((rule: Rule) => {
    if (rule.parent?.type === 'atrule' && /keyframes/.test((rule.parent as AtRule).name)) return
    const kept = rule.selectors.filter((sel) => classesOf(sel).some(used))
    if (!kept.length) return void rule.remove()
    rule.selectors = kept.map((sel) => (classesOf(sel).some((c) => portaled.has(c)) ? sel : `.dex-viewer ${sel}`))
  })
  let declarations = ''
  tree.walkDecls((d) => {
    if (!(d.parent?.parent?.type === 'atrule' && /keyframes/.test((d.parent.parent as AtRule).name))) {
      declarations += ` ${d.value}`
    }
  })
  tree.walkAtRules((at: AtRule) => {
    if (/keyframes/.test(at.name) && !declarations.includes(at.params)) at.remove()
    else if (at.name === 'media' && !at.nodes?.length) at.remove()
  })
  const theme = readFileSync(join(rootModules, 'highlight.js/styles/github-dark.css'), 'utf8')
  return `${tree.toString()}\n${theme}`
}

function dexViewers(): Plugin {
  return {
    name: 'dex-viewers',
    enforce: 'pre',
    resolveId(source, importer) {
      if (source === 'virtual:dex-viewer-css') return '\0dex-viewer-css'
      if (!importer || !importer.startsWith(web)) return null
      // One React: theirs would otherwise come from the repository's root
      // node_modules, and two Reacts cannot share hooks.
      if (/^react(-dom)?(\/|$)/.test(source)) return local.resolve(source)
      if (source === 'mermaid') return join(viewers, 'mermaid.ts')
      // Viewer's highlight.js theme is in the viewer CSS instead.
      if (source.endsWith('.css')) return '\0dex-empty-css'
      if (source.startsWith('.')) {
        const target = resolve(dirname(importer), source).replace(/\.tsx?$/, '')
        if (SHIMS[target]) return SHIMS[target]
      }
      return null
    },
    load(id) {
      if (id === '\0dex-viewer-css') return `export default ${JSON.stringify(viewerCss())}`
      if (id === '\0dex-empty-css') return 'export default ""'
      return null
    },
  }
}

export default defineConfig({
  plugins: [dexViewers(), react()],
  define: {
    'process.env.NODE_ENV': JSON.stringify('production'),
    __MERMAID_VERSION__: JSON.stringify(mermaidVersion),
  },
  build: {
    outDir: 'dist-app',
    emptyOutDir: true,
    lib: { entry: 'src/app/entry.tsx', formats: ['es'], fileName: () => 'app.js' },
    // One file: it is imported from a blob URL, which has nowhere to load chunks from.
    rollupOptions: { output: { inlineDynamicImports: true } },
  },
})
