# DS3 Mod Manager

A small Windows desktop app for **Dark Souls III** that does three things:

1. **Mod profiles** — named sets of mod folders, switchable, launched through [Mod Engine 2](https://github.com/soulsmods/ModEngine2).
2. **Safe save swapping** — keeps a *vanilla* (online) save and a *modded* (offline) save and swaps the live one between them, backing up first every time.
3. **Explore Nexus** — browse and search Dark Souls III mods on [Nexus Mods](https://www.nexusmods.com/darksouls3) (read-only; downloads happen on nexusmods.com).

> **Modded profiles launch OFFLINE. Never go online on a modded save — soft-ban risk.**
> This app does not touch Easy Anti-Cheat and has no ban-evasion logic. It goes online only when you use the **Explore Nexus** tab, which reads public mod listings from the Nexus Mods API without an API key. The "offline" flag on a profile is a reminder, not enforcement: start the game offline yourself.

## Requirements

- Windows 10/11, Python 3.11+
- Dark Souls III (Steam), started at least once so the save folder exists
- [Mod Engine 2](https://github.com/soulsmods/ModEngine2) (the `modengine2_launcher.exe` build). The upstream repository is **archived**; its successor is [me3](https://github.com/garyttierney/me3). This app targets the ME2 launcher.

## Run

```
pip install -r requirements.txt
python -m ds3modmanager.app
```

Tests (no Windows or game needed; they only use temp folders and fake save bytes):

```
python -m pytest
```

## First-time setup

1. **Settings** tab: set the DS3 `Game` folder (auto-detect looks in your Steam libraries) and the path to `modengine2_launcher.exe`. The SteamID64 is auto-detected from your save folder; override it only if you have several Steam accounts.
2. **Saves** tab: press **Set up vanilla & modded slots**. This takes a backup, then copies your current live save into both slots. Your live save is not changed.

## Saves — how the swap stays safe

- Every switch first takes a timestamped backup of the live save, then stores your in-progress play back into the slot you are leaving, then installs the target slot's save.
- Copies are staged next to the destination, checked (size and SHA-256), then moved into place atomically. A failure at any step leaves the live save as it was.
- Switching and restoring are refused while `DarkSoulsIII.exe` is running.
- The "which slot is live" record is set to *unknown* just before the live file is replaced and to the new slot just after. If the app is killed mid-swap or settings can't be written, the Saves tab shows the save as not linked to a slot, and the next switch only takes a backup — it never stores your save into the wrong slot. The slot is re-read from disk before every switch.
- An empty (0-byte) save is never copied into a slot, installed, or restored.
- Only one window of the app can run at a time (a lock file in the data folder), so two windows can't disagree about the live slot.
- The app **never deletes** backups or slots. They accumulate in `%APPDATA%\DS3ModManager\backups` (or the folder you choose in Settings). Clean up by hand when you want to.
- Restoring a backup first snapshots the current live save, so a restore is itself undoable.

The backup folder must be an absolute path outside the Dark Souls III save folder and the app's own `saves`, `profiles` and `generated` folders (the Settings tab refuses anything else, and an unsafe value in `settings.json` is ignored in favour of the default).

Data lives in `%APPDATA%\DS3ModManager\`: `settings.json`, `profiles\*.json`, `saves\<slot>\`, `backups\`, and `generated\config_darksouls3.toml`.

## Profiles

A profile is a name, an ordered list of **existing mod folders** (top = loaded first; the app does not copy or manage mods), an offline flag, an optional save slot, and notes.

**Launch** writes a Mod Engine 2 config generated from the profile to `%APPDATA%\DS3ModManager\generated\` (your own ME2 config files are never modified), switches to the profile's save slot if one is set (after you confirm), then starts `modengine2_launcher.exe -t ds3 -c <config> [--game-path <DarkSoulsIII.exe>]`. If the save switch fails the game is not started.

Things to know:

- The generated config contains only the profile's mods. Extra ME2 settings you may have in your own config (for example `external_dlls` for Seamless Coop) are not carried over.
- `-t ds3` is inferred from the ME2 release's `launchmod_darksouls3.bat` / `config_darksouls3.toml`. If your launcher rejects it, check that bundled `.bat` for the flag it uses and change `GAME_TYPE` in `ds3modmanager/core/modengine.py`.

## Explore Nexus

The **Explore Nexus** tab lists Dark Souls III mods from Nexus Mods: name, author, endorsements, downloads and last update, with a details panel (thumbnail, version, category, dates, summary). Search by name and sort by *Most endorsed*, *Most downloaded*, *Recently updated* or *Newest*; results come 20 at a time with **Previous** / **Next**.

- Mods marked as adult content are hidden.
- It is browse-only. **Open on Nexus** opens the mod's page in your browser; downloading and installing happen there. (The Nexus Mods API only gives download links to Premium accounts, and this app uses no account or API key.)
- Requests are made only on your action: the first time you open the tab, Search, a sort change, Previous / Next, and selecting a mod (for its thumbnail). There is no background polling or prefetching, and nothing is sent when the app starts. Requests identify the app with `Application-Name` / `Application-Version` headers.
- Mod names and summaries are shown as plain text, never as HTML.

If you distribute this app publicly, register it with Nexus Mods as their [API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) asks.

## Layout

```
ds3modmanager/
  app.py            entry point
  context.py        wires settings + managers together
  core/             pure Python, no Qt: config, saves, profiles, modengine, nexus (Nexus Mods API client), _fs
  ui/               PySide6: main_window, profiles_tab, saves_tab, settings_tab, explore_tab, dialogs
run_ds3modmanager.py  PyInstaller entry script
tests/              pytest (core + headless UI; they never use the network)
```

## Out of scope (v1)

A managed mod library, Nexus downloads or installs, load-order conflict detection, auto-update, original `dinput8` ME2, and swapping DS3's own `.sl2.bak` file.

## Build an .exe (optional)

```
pip install pyinstaller
pyinstaller ds3modmanager.spec
```

The result is in `dist\DS3ModManager\`. Built and launched on Windows 11 (Python 3.12, PySide6 6.12, PyInstaller 6.22).
