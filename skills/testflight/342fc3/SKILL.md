---
name: testflight
description: Deploy a game to TestFlight, mandatory as the last step of every task that changes a game's assets — pull its dex assets into the game, build its native web payload, regenerate the Xcode project, then archive, export and upload it to App Store Connect from the logged-in GUI session.
---

# Deploying a game to TestFlight

The games under `~/games` ship as native iOS/macOS apps (`~/games/native`,
one Xcode scheme per game; engine design 23). This skill runs the whole
release in one call:

```bash
<python> -m utils.testflight romans
```

or `from utils import testflight; rep = testflight.deploy("romans")`.

| Game | Scheme | App |
|---|---|---|
| `romans` | `Romans` | Aeterna |
| `many-builders` | `ManyBuilders` | Many Builders |
| `model-workshop` | `ModelWorkshop` | Model Workshop |
| `chinese` | `Chinese` | Chinese |

The build flags per game live in `GAMES` (`utils/testflight.py`); each game
ships the speech engine it speaks with, and no other: `romans` ships
`--m5` (its Chinese-character lessons are spoken by M5-TTS in real
characters, engine design 21), `model-workshop` `--phonon --pyodide`,
`chinese` `--phonon`.

## What it does, in order

1. **Copies the assets**: `~/games/tools/pull_dex_assets.py <game>` with
   dex's Python installs the project's validated packages into the game
   (`public/assets/…`). Packages that fail validation are skipped and
   returned in the report's `skipped`: say in your final message what was
   skipped.
2. **Builds it**: `node engine/tools/native-web.mjs <game>
   native/Resources/<game>/web <flags>` (the vite build plus the native
   payload, the same flags as `npm run native:web`), then `xcodegen generate`
   in `~/games/native`. It refuses a game whose stories have texts without
   spoken words; fix the captions (the voice task) rather than forcing it.
3. **Uploads it**: writes `native/build/tf-<game>.command` and opens it with
   `open -g`, which runs `tools/testflight.sh <Scheme>` in a Terminal of the
   logged-in session (codesign cannot reach the login keychain from dex's
   own process or SSH), and follows `native/build/testflight.log` until it
   says `uploaded (build N)` or fails. Archive and export take a few
   minutes; the upload about a minute. The build number rises by one per
   upload (`native/build/.testflight/<Scheme>`).

`--no-pull` skips step 1, `--no-build` step 2 (only when nothing changed
since the last build), `--dry-run` prints the commands and runs nothing:
use it first when you are unsure.

## When to deploy

**Every task that changes a game's assets deploys that game, as its last
step.** Mandatory, without being asked: a new or changed package (model,
sound, music, voice, story, reading, catalog, scenery, anything the game
pulls from its dex project) reaches testers only through a TestFlight build.
The dex project decides the game: `romans` → `romans`, `ml` →
`model-workshop`, `games` → `many-builders`. The deploy pulls every valid
package of the project, so a task deploys once at its end, after its own
packages pass their checks, even when it made several.

Not in these cases:
- the task changed no assets (research, a question, a plan, an answer), or
  its packages failed their checks and were not installed;
- it is a test (`DEX_FAKE_AGENT`, pytest, the qa skill): never upload;
- it starts subtasks that make the assets: each of them deploys at its own
  end, and the parent deploys again only when it changed assets itself
  after they finished.

One deploy per task. Deploys queue on one lock per machine
(`native/build/.testflight/deploy.lock`, every game): a second one waits,
so several tasks finishing together each upload in turn. If it fails, report
the error (`DeployError` says which step, with the end of its output)
instead of retrying in a loop. A signing error (`errSecInternalComponent`,
no profile) means the run did not happen in the GUI session or Xcode is
signed out of the team: say so.

Packages that fail validation do not stop the deploy: the pull installs the
valid ones and the report's `skipped` lists the others (`package`, `task`,
`reason`). Name them in your final message, and say whether one of them is
this task's own.

After it succeeds, report the game, the build number and that TestFlight
takes a few minutes to process the build before testers see it.

## Setup (once, by the operator)

- An App Store Connect API key (App Store Connect → Users & Access →
  Integrations → Team Keys, role App Manager): `asc_key_id` and
  `asc_issuer_id` in `~/.dex/testflight.json` (or `ASC_KEY_ID` /
  `ASC_ISSUER_ID`), the `.p8` at `~/.private_keys/AuthKey_<key id>.p8`.
- Xcode signed in to the team (`78UFLEV8N5`), and the app record created
  once (`~/games/native/tools/asc-setup.mjs`).
- dex running in the logged-in GUI session (pm2 started from a Terminal),
  so `open -g` reaches it.
