# OS Sync

A small Mac menu-bar app that keeps a folder filing system on the Desktop in step with a
Notion workspace, and optionally Zotero:

```
~/Desktop/<Area>/Projects/<Project>/Library/
~/Desktop/<Area>/Topics/<Topic>/Library/
```

Each Project or Topic folder is linked to its page in Notion (a hidden `.os.json` file).
When a folder is created, renamed, archived or moved to another Area, the app proposes the same
change in Notion, and the other way round. Every change it makes on disk is written to a
journal, so each one can be undone by hand. Nothing is deleted.

**Status: early.** It is built around one particular Notion setup (an *Areas & Topics*
database and a *Projects* database with a few specific properties). A setup assistant is
planned; until then the settings file is written by hand (`config.example.toml`).

## Install (Apple silicon Macs, macOS 13 or later)

1. Download `OS-Sync-<version>-arm64.zip` from the [Releases](../../releases) page and open it.
2. Move **OS Sync** to your Applications folder and open it.
3. macOS says it can't check the app for malware, because it is a free app without a paid
   Apple developer account. Click **Done**.
4. Open **System Settings > Privacy & Security**, scroll down to *Security*, and click
   **Open Anyway** next to "OS Sync was blocked". Confirm with your password.
   This is needed only once.
5. The app opens in the menu bar. Until it is set up, it shows **Not set up yet** and does nothing.
   On a MacBook with a notch the icon can be hidden behind it: open the app again from
   Applications and the panel appears in a window.

The app carries its own copy of Python (see `THIRD_PARTY_NOTICES.md`); nothing else is needed.

## Set up

1. Copy `config.example.toml` to `~/.config/ossync/config.toml`. Fill in your Areas and
   the IDs of your Notion databases.
2. Make a Notion internal integration, share your databases with it, and store its token
   in the Keychain (never in a file):
   `security add-generic-password -s ossync-notion -a notion -w`
3. Quit and open the app. It starts in **dry run**: it shows what it would do and changes
   nothing until you turn on *Apply changes* in its Settings.

## Build from source

Needs Apple's Command Line Tools (`xcode-select --install`) and nothing else.

```
mac/build.sh real        # builds "OS Sync" into ~/Applications, using ./ossync.toml
mac/release.sh --adhoc   # the downloadable app with its own Python, zipped
cd tests && python3 -m unittest
```

The engine is Python 3.9+ with the standard library only (`src/ossync`); the Mac app
(`mac/Sources`) is a thin SwiftUI panel that draws what the engine sends.

## Licence

MIT (`LICENSE`). The bundled Python and its libraries: `THIRD_PARTY_NOTICES.md`.
