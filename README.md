# wanted-export (DroppedNeedle plugin)

Read-only export of DroppedNeedle's Wanted tab, for the DN YouTube Picker app.
Installed at `/opt/droppedneedle/plugins/wanted-export` (CT 118). It sends no notifications.

Version 1.0.1.

## What it exports (default)
Exactly the albums on **Requests > Wanted**: watches that are `watching` or `stopped`, with that status as the tab shows it. Fulfilled ("Found") rows, still-hunting retries, and failed History requests are left out unless you turn a setting on.

Each entry: type (`album` / `single`), artist, album, title, year, status, MusicBrainz ids, requester, last error, and a track list (disc, number, title, length, recording id). Track lists come from DroppedNeedle's album page, then MusicBrainz if that page has none.

## Optional settings
- **Also include failed requests from History** — type `on` to also export failed and incomplete requests that are not already on the Wanted tab.
- **Also include still-hunting retries** — type `on` to also export the Wanted tab's "Still hunting" retry-ladder cards that are not already a watch.
- **Include downloads still in progress** — type `on` to also list queued or downloading requests.

## How it reads DN
DroppedNeedle gives plugins no direct access to the Wanted list. The plugin signs in to the same server
(default `http://127.0.0.1:8688`, from inside the container) with the DN username and password entered in its
settings (the password is stored encrypted by DN) and reads `/api/v3/requests/wanted` (and, if enabled,
`/requests/history`, `/requests/active`) plus `/albums/{id}/tracks`. It falls back to the MusicBrainz web
service when a track list is empty. It only reads. Use an admin account to cover every user's requests.

## Turn on
Settings > Plugins > Wanted list export: enter the DN username and password, enable, Save.
It builds the export on load and every 15 minutes. After a code change, Save the plugin or restart the container.

## Get the export
- Browser, signed in to DN as admin: open
  `https://music.bloodstream-cafe.xyz/api/v3/plugins/ext/wanted-export/export` and save the page as `wanted.json`
  (add `?refresh=1` first to rebuild now, then open it again a minute later).
- CSV text: `.../wanted-export/csv` (JSON answer with a `csv` field; the app accepts that JSON too).
- Status: `.../wanted-export/status`.
- Files on the server: `/opt/droppedneedle/plugins/.data/wanted-export/wanted.json` and `wanted.csv`.

The DN YouTube Picker has buttons for these links and a "Load newest from Downloads" shortcut.

Limits: DN allows a route 5 s and 1 MiB, so routes serve a snapshot built in the background.
