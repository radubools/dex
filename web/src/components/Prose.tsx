import { useLayoutEffect, useMemo, useRef, type MouseEvent } from 'react'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

/**
 * Inline markdown for chat and activity text.
 *
 * Deliberately not the full `Markdown` component: this renders constantly (on
 * every streamed token) and must not pull in mermaid, so fenced blocks are
 * shown as plain code.
 *
 * `links` maps file mentions, exactly as the text writes them, to paths from
 * the assets root: the server found them in the text and checked each exists
 * (dex/summary_links.py). Those mentions, and nothing else, become links that
 * call `onPath`; `hrefOf` gives each an address to open it in a new tab.
 */
export function Prose({
  text,
  inline,
  links,
  onPath,
  hrefOf,
}: {
  text: string
  inline?: boolean
  links?: Record<string, string>
  onPath?: (path: string) => void
  hrefOf?: (path: string) => string
}) {
  const html = useMemo(
    () =>
      DOMPurify.sanitize(
        // `inline` skips the block pass, so there is no <p> to fight with
        // inside a button or a one-line label.
        inline
          ? (marked.parseInline(text, { async: false }) as string)
          : (marked.parse(text, { async: false, breaks: true }) as string),
      ),
    [text, inline],
  )
  // The same object while the text is the same: React rewrites the element's
  // HTML when it gets a new one, which would undo the links set below.
  const inner = useMemo(() => ({ __html: html }), [html])
  const box = useRef<HTMLDivElement & HTMLSpanElement>(null)
  useLayoutEffect(() => {
    if (box.current && links && Object.keys(links).length) linkFiles(box.current, links, hrefOf)
  }, [html, links, hrefOf])

  const onClick = (e: MouseEvent) => {
    const a = (e.target as Element).closest?.('a[data-dex-path]')
    // A modified click opens the link's address in a new tab, as any link does.
    if (!a || !onPath || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return
    e.preventDefault()
    onPath(a.getAttribute('data-dex-path') ?? '')
  }
  if (inline) return <span ref={box} className="prose-md inline" onClick={onClick} dangerouslySetInnerHTML={inner} />
  return <div ref={box} className="prose-md" onClick={onClick} dangerouslySetInnerHTML={inner} />
}

const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

function fileLink(path: string, hrefOf?: (path: string) => string): HTMLAnchorElement {
  const a = document.createElement('a')
  a.className = 'file-link'
  a.setAttribute('data-dex-path', path)
  a.href = hrefOf ? hrefOf(path) : '#'
  a.title = path
  return a
}

/** Wraps each mention `links` names in a link: code spans, Markdown links, and the words in between. */
function linkFiles(root: HTMLElement, links: Record<string, string>, hrefOf?: (path: string) => string) {
  // A Markdown link to a file: kept, pointed at the file.
  for (const a of Array.from(root.querySelectorAll('a[href]'))) {
    if (a.hasAttribute('data-dex-path')) continue
    const path = links[a.getAttribute('href') ?? '']
    if (!path) continue
    a.classList.add('file-link')
    a.setAttribute('data-dex-path', path)
    a.setAttribute('href', hrefOf ? hrefOf(path) : '#')
  }
  // `path` in backticks: the code span, inside a link.
  for (const code of Array.from(root.querySelectorAll('code'))) {
    if (code.closest('pre, a')) continue
    const path = links[(code.textContent ?? '').trim()]
    if (!path) continue
    const a = fileLink(path, hrefOf)
    code.replaceWith(a)
    a.appendChild(code)
  }
  // A bare path in the text: longest first, never part of a longer word or path.
  const keys = Object.keys(links).sort((a, b) => b.length - a.length)
  const re = new RegExp(`(?<![\\w/.~-])(?:${keys.map(escape).join('|')})(?![\\w/-])`, 'g')
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  const texts: Text[] = []
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.parentElement?.closest('a, code, pre')) texts.push(n as Text)
  }
  for (const node of texts) {
    const value = node.nodeValue ?? ''
    re.lastIndex = 0
    if (!re.test(value)) continue
    re.lastIndex = 0
    const frag = document.createDocumentFragment()
    let at = 0
    for (let m = re.exec(value); m; m = re.exec(value)) {
      frag.append(value.slice(at, m.index))
      const a = fileLink(links[m[0]], hrefOf)
      a.textContent = m[0]
      frag.append(a)
      at = m.index + m[0].length
    }
    frag.append(value.slice(at))
    node.replaceWith(frag)
  }
}
