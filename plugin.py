"""wanted-export: a read-only export of DroppedNeedle's Wanted tab.

DroppedNeedle gives plugins no direct way to read the Wanted list, so this
plugin signs in to the same server over its own HTTP API with an account the
admin enters in the plugin settings, and reads:

  GET /api/v3/requests/wanted            watches (default: watching + stopped)
  GET /api/v3/requests/wanted.retrying   only if "Also include still-hunting retries" is on
  GET /api/v3/requests/history?status=   only if "Also include failed requests from History" is on
  GET /api/v3/requests/active            only if "Include downloads still in progress" is on
  GET /api/v3/albums/{id}/tracks         the track list of each album
  MusicBrainz WS                         fallback when DroppedNeedle returns no tracks

It never changes anything in DroppedNeedle and sends no notifications. The
snapshot is rebuilt on a schedule (a route only has 5 s) and kept in the
plugin's data folder as wanted.json and wanted.csv; admin-only routes serve it.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote

from droppedneedle_plugin import PluginRouteResponse, ServiceStatus

FORMAT = "dn-wanted-export"
VERSION = 1
TRACKS_TTL = 7 * 86400
MAX_NEW_TRACKLISTS_PER_BUILD = 60
LOGIN_BACKOFF = 600
RESPONSE_LIMIT = 900_000  # DroppedNeedle drops a route answer over 1 MiB
MB_UA = "wanted-export/1.0.1 (https://github.com/Requine-Moegi/wanted-export)"
CSV_COLUMNS = [
    "type", "artist", "album", "year", "disc", "track_no", "title", "length_seconds",
    "status", "wanted_kind", "mbid", "release_group_mbid", "artist_mbid",
    "requested_by", "last_error",
]


def _iso(epoch):
    if not epoch:
        return None
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _flag(value):
    return str(value or "").strip().lower() in ("on", "yes", "true", "1")


def _parse_tracks(data):
    tracks = []
    for t in (data or {}).get("tracks") or []:
        title = t.get("title") or ""
        if not title and t.get("no") is None and t.get("position") is None:
            continue
        length = t.get("length_seconds")
        if length is None and t.get("length"):
            length = round(t["length"] / 1000)
        tracks.append({
            "disc": t.get("disc") or t.get("disc_number") or 1,
            "no": t.get("no") or t.get("position"),
            "title": title,
            "length_seconds": length,
            "recording_mbid": t.get("recording_mbid") or t.get("recording_id"),
        })
    return tracks


class AuthError(Exception):
    pass


class WantedExport:
    def __init__(self, ctx):
        self.ctx = ctx
        self._token = None
        self._cred_key = None
        self._login_blocked_until = 0.0
        self._build_lock = asyncio.Lock()
        self._bg = None
        self._snapshot = None
        self._last_error = None
        self._last_attempt = None
        self._tracks_cache = {}
        self._mb_next = 0.0
        self._load_disk()

    # -- settings --

    def _s(self, key):
        return str(self.ctx.settings.get(key) or "").strip()

    def _base(self):
        return (self._s("dn_url") or "http://127.0.0.1:8688").rstrip("/")

    def _configured(self):
        return bool(self._s("dn_username") and self._s("dn_password"))

    def _include_history(self):
        return _flag(self._s("include_history"))

    def _include_retrying(self):
        return _flag(self._s("include_retrying"))

    def _in_progress(self):
        return _flag(self._s("include_in_progress"))

    # -- disk --

    def _path(self, name):
        return os.path.join(str(self.ctx.data_dir), name)

    def _write_atomic(self, name, text):
        tmp = self._path(name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, self._path(name))

    def _load_disk(self):
        try:
            with open(self._path("wanted.json"), encoding="utf-8") as fh:
                self._snapshot = json.load(fh)
        except Exception:
            self._snapshot = None
        try:
            with open(self._path("tracks-cache.json"), encoding="utf-8") as fh:
                self._tracks_cache = json.load(fh)
        except Exception:
            self._tracks_cache = {}

    # -- DroppedNeedle HTTP --

    async def _login(self):
        now = time.time()
        if now < self._login_blocked_until:
            raise AuthError("sign-in paused after a failure; it retries within 10 minutes or when settings change")
        resp = await self.ctx.http.post(
            self._base() + "/api/v3/auth/login",
            json={"username": self._s("dn_username"), "password": self._s("dn_password"), "transport": "bearer"},
            timeout=20.0,
        )
        if resp.status_code != 200:
            self._login_blocked_until = now + LOGIN_BACKOFF
            if resp.status_code == 401:
                raise AuthError("DroppedNeedle refused the username or password")
            raise AuthError("sign-in failed with HTTP %s" % resp.status_code)
        token = (resp.json() or {}).get("token")
        if not token:
            self._login_blocked_until = now + LOGIN_BACKOFF
            raise AuthError("sign-in gave no token")
        self._token = token
        self._login_blocked_until = 0.0

    async def _get(self, path, params=None, timeout=30.0):
        key = (self._s("dn_url"), self._s("dn_username"), self._s("dn_password"))
        if key != self._cred_key:
            self._cred_key = key
            self._token = None
            self._login_blocked_until = 0.0
        for attempt in (0, 1):
            if not self._token:
                await self._login()
            resp = await self.ctx.http.get(
                self._base() + path,
                params=params,
                headers={"Authorization": "Bearer " + self._token},
                timeout=timeout,
            )
            if resp.status_code == 401 and attempt == 0:
                self._token = None
                continue
            if resp.status_code != 200:
                raise RuntimeError("HTTP %s from %s" % (resp.status_code, path))
            return resp.json()
        raise AuthError("DroppedNeedle did not accept the session")

    async def _mb_get(self, url):
        wait = self._mb_next - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        resp = await self.ctx.http.get(url, headers={"User-Agent": MB_UA, "Accept": "application/json"}, timeout=25.0)
        self._mb_next = time.time() + 1.1
        if resp.status_code != 200:
            raise RuntimeError("MusicBrainz HTTP %s" % resp.status_code)
        return resp.json()

    async def _mb_tracklist(self, release_group_mbid):
        """Release-group → official (or first) release → recordings."""
        rg = await self._mb_get(
            "https://musicbrainz.org/ws/2/release-group/%s?inc=releases&fmt=json" % quote(release_group_mbid)
        )
        rels = [r for r in (rg.get("releases") or []) if r.get("id")]
        rels.sort(key=lambda r: (r.get("status") != "Official", r.get("date") or "9999"))
        if not rels:
            raise RuntimeError("MusicBrainz lists no releases for this album")
        rel = await self._mb_get(
            "https://musicbrainz.org/ws/2/release/%s?inc=recordings&fmt=json" % quote(rels[0]["id"])
        )
        tracks = []
        for media in rel.get("media") or []:
            disc = media.get("position") or 1
            for t in media.get("tracks") or []:
                rec = t.get("recording") or {}
                length = t.get("length") or rec.get("length")
                tracks.append({
                    "disc": disc,
                    "no": t.get("position"),
                    "title": t.get("title") or rec.get("title") or "",
                    "length_seconds": round(length / 1000) if length else None,
                    "recording_mbid": rec.get("id"),
                })
        if not tracks:
            raise RuntimeError("MusicBrainz returned no tracks")
        return tracks

    # -- build --

    async def _tracklist(self, album_mbid, budget, release_mbid=None):
        """Tracks of an album from cache, DroppedNeedle, or MusicBrainz."""
        hit = self._tracks_cache.get(album_mbid)
        cached = (hit or {}).get("tracks") or []
        if cached and time.time() - hit.get("at", 0) < TRACKS_TTL:
            return cached, None
        if budget["left"] <= 0:
            return cached or None, "not fetched yet"
        budget["left"] -= 1
        errors = []

        async def from_dn(path):
            data = await self._get(path, timeout=45.0)
            return _parse_tracks(data)

        tracks = []
        try:
            tracks = await from_dn("/api/v3/albums/%s/tracks" % album_mbid)
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append("DN tracks: %s" % exc)

        if not tracks and release_mbid:
            try:
                tracks = await from_dn("/api/v3/albums/%s/editions/%s/tracks" % (album_mbid, release_mbid))
            except AuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append("DN edition: %s" % exc)

        if not tracks:
            try:
                eds = await self._get("/api/v3/albums/%s/editions" % album_mbid, timeout=45.0)
                rid = (eds or {}).get("selected_release_mbid") or (eds or {}).get("pinned_release_mbid")
                if not rid:
                    items = (eds or {}).get("items") or []
                    rid = items[0].get("mbid") or items[0].get("release_mbid") if items else None
                if rid:
                    tracks = await from_dn("/api/v3/albums/%s/editions/%s/tracks" % (album_mbid, rid))
            except AuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append("DN editions: %s" % exc)

        if not tracks:
            try:
                tracks = await self._mb_tracklist(album_mbid)
                self.ctx.logger.info("track list for %s came from MusicBrainz (%s tracks)", album_mbid, len(tracks))
            except Exception as exc:  # noqa: BLE001
                errors.append("MusicBrainz: %s" % exc)

        if tracks:
            self._tracks_cache[album_mbid] = {"at": time.time(), "tracks": tracks}
            return tracks, None
        # Do not cache an empty result; try again next build.
        note = "track list unavailable"
        if errors:
            note += " (%s)" % "; ".join(errors)
            self.ctx.logger.info("no track list for %s: %s", album_mbid, "; ".join(errors))
        return cached or None, note

    async def _paged_history(self, status):
        out = []
        for page in range(1, 11):
            data = await self._get(
                "/api/v3/requests/history",
                params={"status": status, "page": page, "page_size": 100, "sort": "newest"},
            )
            items = (data or {}).get("items") or []
            out.extend(items)
            if page >= int((data or {}).get("total_pages") or 1) or not items:
                break
        return out

    def _entry(self, typ, *, artist, album, title, year, mbid, release_group_mbid,
               artist_mbid, release_mbid, status, wanted_kind, requested_by,
               requested_at, last_error, duration_seconds=None, sources=None):
        return {
            "type": typ, "artist": artist or "", "album": album or "", "title": title or album or "",
            "year": year, "mbid": mbid, "release_group_mbid": release_group_mbid,
            "artist_mbid": artist_mbid, "release_mbid": release_mbid, "status": status,
            "wanted_kind": wanted_kind, "requested_by": requested_by, "requested_at": requested_at,
            "last_error": last_error, "duration_seconds": duration_seconds,
            "sources": list(sources or []),
        }

    async def _build(self, with_tracks=True):
        self._last_attempt = _iso(time.time())
        entries = []
        seen = set()

        def add(entry):
            typ, mbid = entry["type"], entry["mbid"]
            if not mbid or (typ, mbid) in seen:
                return
            seen.add((typ, mbid))
            entries.append(entry)

        wanted = await self._get("/api/v3/requests/wanted")
        # Default: the Wanted tab's watches, watching and stopped, with the
        # state the tab itself shows. Fulfilled ("Found") rows are left out.
        for it in (wanted or {}).get("items") or []:
            state = it.get("state")
            if state not in ("watching", "stopped"):
                continue
            add(self._entry(
                "album", artist=it.get("artist_name"), album=it.get("album_title"),
                title=it.get("album_title"), year=it.get("year"), mbid=it["musicbrainz_id"],
                release_group_mbid=it["musicbrainz_id"], artist_mbid=it.get("artist_mbid"),
                release_mbid=None, status=state, wanted_kind=it.get("kind"),
                requested_by=it.get("user_name"), requested_at=_iso(it.get("created_at")),
                last_error=None, sources=["wanted"],
            ))

        if self._include_retrying():
            for it in (wanted or {}).get("retrying") or []:
                add(self._entry(
                    "album", artist=it.get("artist_name"), album=it.get("album_title"),
                    title=it.get("album_title"), year=it.get("year"), mbid=it["musicbrainz_id"],
                    release_group_mbid=it["musicbrainz_id"], artist_mbid=it.get("artist_mbid"),
                    release_mbid=None, status="retrying", wanted_kind=None,
                    requested_by=it.get("user_name"), requested_at=None, last_error=None,
                    sources=["retrying"],
                ))

        extra_rows = []
        if self._include_history():
            for st in ("failed", "incomplete"):
                extra_rows.extend(await self._paged_history(st))
        if self._in_progress():
            act = await self._get("/api/v3/requests/active")
            extra_rows.extend((act or {}).get("items") or [])
        for it in extra_rows:
            if it.get("in_library"):
                continue
            is_track = it.get("request_kind") == "track"
            typ = "single" if is_track else "album"
            mbid = it["musicbrainz_id"]
            # A wanted watch for the same album already represents the tab.
            if (typ, mbid) in seen or (not is_track and ("album", mbid) in seen):
                continue
            rg = it.get("track_release_group_mbid") if is_track else mbid
            status = it.get("status") or "failed"
            add(self._entry(
                typ, artist=it.get("artist_name"), album=it.get("album_title"),
                title=(it.get("track_title") or "") if is_track else (it.get("album_title") or ""),
                year=it.get("year"), mbid=mbid, release_group_mbid=rg,
                artist_mbid=it.get("artist_mbid"), release_mbid=it.get("release_mbid"),
                status=status, wanted_kind=None, requested_by=it.get("requested_by_name"),
                requested_at=_iso(it.get("requested_at")), last_error=it.get("error_message"),
                duration_seconds=it.get("duration_seconds"),
                sources=["history" if status in ("failed", "incomplete") else "active"],
            ))

        budget = {"left": MAX_NEW_TRACKLISTS_PER_BUILD if with_tracks else 0}
        out = []
        for e in sorted(entries, key=lambda x: (x["artist"].lower(), (x["album"] or x["title"]).lower())):
            tracks, note = [], None
            rg = e.get("release_group_mbid")
            if rg and with_tracks:
                full, note = await self._tracklist(rg, budget, e.get("release_mbid"))
                full = full or []
                if e["type"] == "album":
                    tracks = full
                else:
                    match = [t for t in full if t.get("recording_mbid") == e["mbid"]]
                    if match:
                        tracks = [dict(match[0], title=e["title"] or match[0]["title"])]
                    elif e["title"]:
                        low = e["title"].strip().lower()
                        tracks = [t for t in full if (t["title"] or "").strip().lower() == low][:1]
            elif rg and not with_tracks:
                cached = (self._tracks_cache.get(rg) or {}).get("tracks")
                if cached and e["type"] == "album":
                    tracks = cached
            if e["type"] == "single" and not tracks and e["title"]:
                tracks = [{"disc": 1, "no": None, "title": e["title"],
                           "length_seconds": e.get("duration_seconds"), "recording_mbid": e["mbid"]}]
                note = None
            e["tracks"] = tracks
            e["track_count"] = len(tracks)
            if note and e["type"] == "album" and not tracks:
                e["tracks_note"] = note
            out.append(e)

        snap = {
            "format": FORMAT, "version": VERSION, "generated_at": _iso(time.time()),
            "count": len(out),
            "counts": {
                "albums": sum(1 for e in out if e["type"] == "album"),
                "singles": sum(1 for e in out if e["type"] == "single"),
            },
            "entries": out,
        }
        self._snapshot = snap
        self._last_error = None
        self._write_atomic("wanted.json", json.dumps(snap, ensure_ascii=False, indent=1))
        self._write_atomic("wanted.csv", self._csv(snap))
        self._write_atomic("tracks-cache.json", json.dumps(self._tracks_cache, ensure_ascii=False))
        self.ctx.logger.info("wanted export built: %s entries", len(out))

    def _csv(self, snap):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(CSV_COLUMNS)
        for e in snap["entries"]:
            base = [e["type"], e["artist"], e["album"], e.get("year") or ""]
            tail = [e["status"], e.get("wanted_kind") or "", e["mbid"], e.get("release_group_mbid") or "",
                    e.get("artist_mbid") or "", e.get("requested_by") or "", e.get("last_error") or ""]
            tracks = e.get("tracks") or [{"disc": "", "no": "", "title": "" if e["type"] == "album" else e["title"],
                                          "length_seconds": ""}]
            for t in tracks:
                w.writerow(base + [t.get("disc") or "", t.get("no") or "", t.get("title") or "",
                                   t.get("length_seconds") or ""] + tail)
        return buf.getvalue()

    async def _safe_build(self, with_tracks=True):
        if self._build_lock.locked():
            return
        async with self._build_lock:
            try:
                await self._build(with_tracks)
            except AuthError as exc:
                self._last_error = str(exc)
                self.ctx.logger.warning("wanted export: %s", exc)
            except Exception as exc:  # noqa: BLE001
                self._last_error = "build failed: %s" % exc
                self.ctx.logger.warning("wanted export: build failed: %s", exc)

    # -- capabilities --

    def is_configured(self):
        return self._configured()

    async def health_check(self):
        if not self._configured():
            return ServiceStatus(status="error", message="Enter a DroppedNeedle username and password in the plugin settings")
        if self._last_error:
            return ServiceStatus(status="error", message=self._last_error)
        if self._snapshot:
            return ServiceStatus(status="ok", message="%s entries, built %s" % (self._snapshot.get("count"), self._snapshot.get("generated_at")))
        return ServiceStatus(status="ok", message="No export built yet")

    async def on_tick(self):
        if self._configured():
            await self._safe_build(True)

    @staticmethod
    def _resp(status, body):
        return PluginRouteResponse(status=status, body=body)

    def _fit(self, snap):
        if len(json.dumps(snap, ensure_ascii=False)) <= RESPONSE_LIMIT:
            return snap
        slim = dict(snap)
        slim["entries"] = [{k: v for k, v in e.items() if k != "tracks"} for e in snap["entries"]]
        slim["note"] = "Too large to send with track lists; the full file is wanted.json in the plugin data folder."
        return slim

    async def handle_route(self, method, subpath, query, body):
        if method != "GET":
            return self._resp(404, None)
        if not self._configured():
            return self._resp(400, {"error": "Enter a DroppedNeedle username and password in this plugin's settings first."})
        if subpath == "status":
            snap = self._snapshot or {}
            return self._resp(200, {
                "generated_at": snap.get("generated_at"), "count": snap.get("count"), "counts": snap.get("counts"),
                "building": self._build_lock.locked(), "last_attempt": self._last_attempt,
                "last_error": self._last_error,
            })
        if subpath not in ("export", "csv"):
            return self._resp(404, None)
        refresh = str((query or {}).get("refresh", "")).lower() in ("1", "true", "yes", "on")
        if self._snapshot is None:
            try:
                await asyncio.wait_for(self._safe_build(False), timeout=3.5)
            except asyncio.TimeoutError:
                pass
        elif refresh and not self._build_lock.locked():
            self._bg = asyncio.ensure_future(self._safe_build(True))
        snap = self._snapshot
        if snap is None:
            if self._last_error:
                return self._resp(400, {"error": self._last_error})
            return self._resp(202, {"status": "building", "message": "The first export is still being built; reload in a minute."})
        if subpath == "csv":
            text = self._csv(snap)
            return self._resp(200, {
                "filename": "dn-wanted-%s.csv" % (snap["generated_at"] or "now").replace(":", "").replace("-", ""),
                "generated_at": snap["generated_at"], "csv": text,
            })
        out = self._fit(snap)
        if refresh or self._build_lock.locked():
            out = dict(out)
            out["refreshing"] = True
        return self._resp(200, out)
