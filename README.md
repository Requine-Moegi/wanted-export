# wanted-export

A [DroppedNeedle](https://droppedneedle.com) plugin that exports the albums and songs DroppedNeedle has not got yet (Wanted, retrying, and failed) as JSON and CSV, for a local picker app. It is read-only and sends no notifications.

## Install

DroppedNeedle only installs plugins from **public** GitHub repositories, with `plugin.toml` at the repository root. This repository is public for that reason.

1. In DroppedNeedle, open **Settings › Plugins** (in the System group).
2. Paste this address into **Install from GitHub**:

   `https://github.com/Requine-Moegi/wanted-export`

3. Press **Preview**. The card shows the name, version, author, the exact commit, and what the plugin asks to do.
4. Press **I trust it, install**. The plugin arrives disabled.
5. Enter a DroppedNeedle **admin username and password** in the plugin's settings (see below), enable the plugin, and press **Save**.

A plain repository URL installs the latest [GitHub release](https://github.com/Requine-Moegi/wanted-export/releases), pinned to that release's commit. To pin a specific release, use:

`https://github.com/Requine-Moegi/wanted-export/releases/tag/v1.0.0`

## Settings

This plugin needs a DroppedNeedle **admin username and password** in its settings before it can build the list. Use an admin account so the export covers every user's requests. The plugin only reads lists with those credentials; the password is stored encrypted by DroppedNeedle and is used only to sign in to the same server.

- **DroppedNeedle address** — where the plugin reaches DroppedNeedle from inside the container. Leave empty for `http://127.0.0.1:8688`.
- **DroppedNeedle username** — an admin account.
- **DroppedNeedle password** — kept encrypted by DroppedNeedle.
- **Include downloads still in progress** — type `on` to also list requests that are queued or downloading right now. Empty or anything else leaves them out.

The plugin builds the export on load and every 15 minutes.

## What it exports

- Wanted watches (watching, stopped) and still-retrying albums
- Failed and incomplete requests, albums and songs (anything already in the library is skipped)
- Optionally, requests still in progress

Each entry includes type (`album` / `single`), artist, album, title, year, status, MusicBrainz ids, requester, last error, and a track list (disc, number, title, length, recording id).

## Get the export

Routes require a DroppedNeedle admin sign-in. Open these on your DroppedNeedle address:

- JSON: `/api/v3/plugins/ext/wanted-export/export` — save the page as `wanted.json`. Add `?refresh=1` first to rebuild now, then open it again a minute later.
- CSV: `/api/v3/plugins/ext/wanted-export/csv` (JSON answer with a `csv` field; the picker app accepts that JSON too).
- Status: `/api/v3/plugins/ext/wanted-export/status`.

On the server, snapshots are also written under the plugin data folder as `wanted.json` and `wanted.csv` (usually `/app/plugins/.data/wanted-export/`). Do not commit those files.

DroppedNeedle allows a route 5 seconds and 1 MiB, so the routes serve a snapshot built in the background.

A companion local app that can import this list is [dn-yt-picker](https://github.com/Requine-Moegi/dn-yt-picker).

## Update

When a new release is published, open **Settings › Plugins** and press **Update** on this plugin's card. Settings are kept. Nothing updates on its own.

## Layout

```
plugin.toml
plugin.py
README.md
```

This is a single-plugin repository. DroppedNeedle does not install from a multi-plugin monorepo or an index file; each plugin needs its own repository with `plugin.toml` at the root.
