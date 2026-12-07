/**
 * Who made a task's model, for the small logo before its name (TaskPanel). The logos are the
 * makers' Hugging Face organisation avatars, kept in `public/logos/` so the page loads none
 * from elsewhere (the same files as the model router's `scripts/router_logos/`).
 *
 * `match` is tried against the whole model id, prefixes included: `claude-opus-5-5`,
 * `oc:local/splash-qwen4-35b-a3b-q8`, `agy:gemini-4-carbon-medium`.
 */
export interface Maker { name: string; logo: string }

const MAKERS: { match: RegExp; name: string; logo: string }[] = [
  { match: /claude/i, name: 'Anthropic', logo: 'anthropic.webp' },
  { match: /gemini|gemma/i, name: 'Google', logo: 'google.webp' },
  { match: /qwen/i, name: 'Qwen (Alibaba)', logo: 'qwen.webp' },
  { match: /nemotron/i, name: 'NVIDIA', logo: 'nvidia.webp' },
  { match: /ornith/i, name: 'Ornith AI', logo: 'ornith.webp' },
  { match: /glm/i, name: 'Z.ai', logo: 'zai.webp' },
  { match: /inkling/i, name: 'Thinking Machines', logo: 'thinkingmachines.webp' },
  { match: /bge/i, name: 'BAAI', logo: 'baai.webp' },
]

export function makerOf(model: string | null | undefined): Maker | null {
  if (!model) return null
  const m = MAKERS.find((x) => x.match.test(model))
  return m ? { name: m.name, logo: `${import.meta.env.BASE_URL}logos/${m.logo}` } : null
}
