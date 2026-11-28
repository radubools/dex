// dex's viewers reload a file when `useAssetVersion` bumps (web/src/assetChanges.ts,
// fed by the server's event stream). Here it bumps when a poll brings a new
// upload of that file.
import { useEffect, useState } from 'react'
import { onFileChanged } from './api'

export const REFRESH_WINDOW_MS = 10_000

export function notifyAssetChanged(_path: string) {}

export function useAssetVersion(path: string, _windowMs = REFRESH_WINDOW_MS): number {
  const [version, setVersion] = useState(0)
  useEffect(
    () => onFileChanged((changed) => { if (changed === path.replace(/^\/+/, '')) setVersion((v) => v + 1) }),
    [path],
  )
  return version
}
