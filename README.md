# DS3 Mod Manager

A small Windows desktop app for **Dark Souls III** that does four things:

1. **Mod profiles** — named sets of mod folders, switchable, launched through [Mod Engine 2](https://github.com/soulsmods/ModEngine2).
2. **Safe save swapping** — keeps a *vanilla* (online) save and a *modded* (offline) save and swaps the live one between them, backing up first every time.
3. **Explore Nexus** — browse and search Dark Souls III mods on [Nexus Mods](https://www.nexusmods.com/darksouls3).
4. **Mod downloads** — click **Mod Manager Download** on nexusmods.com and the app downloads the mod, unpacks it into its own mod library, and lets you add it to a profile.

> **Modded profiles launch OFFLINE. Never go online on a modded save — soft-ban risk.**
> This app does not touch Easy Anti-Cheat and has no ban-evasion logic. It goes online only when you use the **Explore Nexus** tab (public mod listings, no API key), check an API key in **Settings**, or start a download with a **Mod Manager Download** link. It contacts only Nexus Mods and its download servers. The "offline" flag on a profile is a reminder, not enforcement: start the game offline yourself.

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

1. **Settings** tab: set the DS3 `Game` folder (auto-detect looks in your Steam libraries) and the path to `modengine2_launcher.exe`. Your Steam account's save folder is detected automatically. Dark Souls III names it after your SteamID64 in hexadecimal (16 characters starting with `01100001`). Override it only if you have several Steam accounts; the usual 17-digit SteamID64 works too.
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

The backup folder must be an absolute path outside the Dark Souls III save folder, the mod library, and the app's own `saves`, `profiles` and `generated` folders (the Settings tab refuses anything else, and an unsafe value in `settings.json` is ignored in favour of the default).

Data lives in `%APPDATA%\DS3ModManager\`: `settings.json`, `profiles\*.json`, `saves\<slot>\`, `backups\`, `mods\` (the mod library, unless you choose another folder), and `generated\config_darksouls3.toml`.

## Profiles

A profile is a name, an ordered list of **existing mod folders** (top = loaded first; from the mod library or anywhere else, and never copied), an offline flag, an optional save slot, and notes.

**Launch** writes a Mod Engine 2 config generated from the profile to `%APPDATA%\DS3ModManager\generated\` (your own ME2 config files are never modified), switches to the profile's save slot if one is set (after you confirm), then starts `modengine2_launcher.exe -t ds3 -c <config> [--game-path <DarkSoulsIII.exe>]`. If the save switch fails the game is not started.

**The save rule:** a profile with any mods must use a save slot other than `vanilla`. Until it does, the Profiles tab shows a warning and Launch refuses to start it, so modded play never lands in your online save. Profiles without mods are not affected.

Things to know:

- The generated config contains only the profile's mods. Extra ME2 settings you may have in your own config (for example `external_dlls` for Seamless Coop) are not carried over, so DLL mods are not loaded.
- `-t ds3` is inferred from the ME2 release's `launchmod_darksouls3.bat` / `config_darksouls3.toml`. If your launcher rejects it, check that bundled `.bat` for the flag it uses and change `GAME_TYPE` in `ds3modmanager/core/modengine.py`.

## Explore Nexus

The **Explore Nexus** tab lists Dark Souls III mods from Nexus Mods: name, author, endorsements, downloads and last update, with a details panel (thumbnail, version, category, dates, summary). Search by name and sort by *Most endorsed*, *Most downloaded*, *Recently updated* or *Newest*; results come 20 at a time with **Previous** / **Next**.

- Mods marked as adult content are hidden.
- It is browse-only and uses no account or API key. **Open on Nexus** opens the mod's page in your browser; start the download there (see below).
- Requests are made only on your action: the first time you open the tab, Search, a sort change, Previous / Next, and selecting a mod (for its thumbnail). There is no background polling or prefetching, and nothing is sent when the app starts. Requests identify the app with `Application-Name` / `Application-Version` headers.
- Mod names and summaries are shown as plain text, never as HTML.

## Downloading mods

### Set up once

1. **API key** — in **Settings** → *Nexus Mods account*, press **Get your API key**, copy your personal key from that page, paste it and press **Save key**. The app checks it with Nexus Mods and then shows *Connected as …*. Free and Premium accounts both work.
2. **Links** — in **Settings** → *Mod Manager Download links*, press **Use DS3 Mod Manager for these links**. This works only in the built `DS3ModManager.exe` ([Build an .exe](#build-an-exe-optional)), not when you run from source.

### Install a mod

1. Open the mod on nexusmods.com, go to **Files** and click **Mod Manager Download**. (Links work for a limited time and only with the account whose API key is saved.)
2. The app opens, or comes to the front if it is already running, and the **Mods** tab shows the progress. Downloads run one at a time.
3. Under *Mod library*, select the mod and press **Add to profile…**. Give the profile a modded save slot (the save rule, above) before you launch it.

### Where mods go

Mods are installed in `%APPDATA%\DS3ModManager\mods`, one folder per download, or in the **Mod library folder** you choose in Settings. That folder must be outside your saves, backups and the game folder: downloads never touch the game's files. Changing it does not move mods you already installed, and it can't be changed while a download is active. The app has no uninstall button: delete a mod's folder by hand, and remove it from your profiles.

### How downloads are sorted

| The download contains | What happens |
|---|---|
| Game asset folders (`parts`, `chr`, `msg`, …), even inside other folders | Installed as a *Loose* mod. If there are several sets (for example one per version), the app asks which one: select the download and press **Choose version…**. |
| A `.dll` mod | Installed as a *DLL mod*, but it can't be added to a profile yet. |
| Neither | Installed as *Unknown* for you to look at. |
| An `.exe` installer | Saved and **never run**. **Show in folder** opens the folder it is in. |

- `.zip` files are unpacked by the app itself; `.7z` and `.rar` by the `tar.exe` that is part of Windows. Some `.rar` files use features it doesn't support: extract those yourself with 7-Zip or WinRAR and add the folder to a profile.
- An archive with unsafe contents (paths that leave its folder, links, and so on) is refused as a whole.
- The downloaded archive is deleted only after a successful install. If unpacking or installing fails it is kept, and the download's message says where.
- Closing the app cancels downloads in progress; it asks first.

### Your API key

The key is encrypted with Windows DPAPI for your Windows account and stored in `settings.json`; another Windows account can't decrypt it. The app never shows it again, and **Remove key** deletes it. A personal API key is for your own use. If you distribute this app publicly, register it with Nexus Mods as their [API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) asks.

### Sharing links with another mod manager

Windows gives **Mod Manager Download** links (`nxm://`) to one app at a time, for all games. If another mod manager already has them, DS3 Mod Manager tells you which one before it takes over, remembers its registration, and passes links for other games on to it. **Restore previous app** puts that registration back exactly as it was. If yet another app has taken the links since, nothing is changed.

This only changes `HKEY_CURRENT_USER\Software\Classes\nxm`, and only when you press one of those two buttons.

## Layout

```
ds3modmanager/
  app.py            entry point
  context.py        wires settings + managers together
  ipc.py            single instance: a second launch hands its nxm:// link to the running window
  core/             pure Python, no Qt: config, saves, profiles, modengine, nexus (Nexus Mods API client),
                    nxm (links and their Windows handler), secrets (DPAPI), downloads, archive, library,
                    download_manager (the download queue), _fs
  ui/               PySide6: main_window, profiles_tab, mods_tab, explore_tab, saves_tab, settings_tab, dialogs
run_ds3modmanager.py  PyInstaller entry script
tests/              pytest (core + headless UI; they never use the network or change the registry)
```

## Out of scope (v1)

Loading DLL mods (ME2 `external_dlls`) from profiles, uninstalling or updating mods from the app, load-order conflict detection, auto-update, original `dinput8` ME2, and swapping DS3's own `.sl2.bak` file.

## Build an .exe (optional)

```
pip install pyinstaller
pyinstaller ds3modmanager.spec
```

The result is in `dist\DS3ModManager\`. Built and launched on Windows 11 (Python 3.12, PySide6 6.12, PyInstaller 6.22).
