"""wanted-export: a read-only export of what DroppedNeedle has not got yet.

DroppedNeedle gives plugins no direct way to read the Wanted list, so this
plugin signs in to the same server over its own HTTP API with an account the
admin enters in the plugin settings, and reads three lists:

  GET /api/v3/requests/wanted            watches (watching / stopped) + retrying
  GET /api/v3/requests/history?status=   failed and incomplete requests
  GET /api/v3/requests/active            (optional) requests still in progress
  GET /api/v3/albums/{id}/tracks         the track list of each album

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

from droppedneedle_plugin import PluginRouteResponse, ServiceStatus

FORMAT = "dn-wanted-export"
VERSION = 1
TRACKS_TTL = 7 * 86400
MAX_NEW_TRACKLISTS_PER_BUILD = 60
LOGIN_BACKOFF = 600
RESPONSE_LIMIT = 900_000  # DroppedNeedle drops a route answer over 1 MiB
STATUS_RANK = {"watching": 0, "retrying": 1, "stopped": 2, "failed": 3, "incomplete": 4}
CSV_COLUMNS = [
    "type", "artist", "album", "year", "disc", "track_no", "title", "length_seconds",
    "status", "wanted_kind", "mbid", "release_group_mbid", "artist_mbid",
    "requested_by", "last_error",
]


def _iso(epoch):
    if not epoch:
        return None
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        self._load_disk()

    # -- settings --

    def _s(self, key):
        return str(self.ctx.settings.get(key) or "").strip()

    def _base(self):
        return (self._s("dn_url") or "http://127.0.0.1:8688").rstrip("/")

    def _configured(self):
        return bool(self._s("dn_username") and self._s("dn_password"))

    def _in_progress(self):
        return self._s("include_in_progress").lower() in ("on", "yes", "true", "1")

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

    # -- build --

    async def _tracklist(self, album_mbid, budget):
        """Tracks of an album (release group) from cache or DroppedNeedle."""
        hit = self._tracks_cache.get(album_mbid)
        if hit and time.time() - hit.get("at", 0) < TRACKS_TTL:
            return hit["tracks"], None
        if budget["left"] <= 0:
            return (hit or {}).get("tracks"), "not fetched yet"
        budget["left"] -= 1
        try:
            data = await self._get("/api/v3/albums/%s/tracks" % album_mbid, timeout=45.0)
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            return (hit or {}).get("tracks"), "track list unavailable (%s)" % exc
        tracks = []
        for t in (data or {}).get("tracks") or []:
            tracks.append({
                "disc": t.get("disc_number") or 1,
                "no": t.get("position"),
                "title": t.get("title") or "",
                "length_seconds": round(t["length"] / 1000) if t.get("length") else None,
                "recording_mbid": t.get("recording_id"),
            })
        self._tracks_cache[album_mbid] = {"at": time.time(), "tracks": tracks}
        return tracks, None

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

    def _merge(self, entries, key, entry, source):
        cur = entries.get(key)
        if cur is None:
            entry["sources"] = [source]
            entries[key] = entry
            return
        if source not in cur["sources"]:
            cur["sources"].append(source)
        if STATUS_RANK.get(entry["status"], 9) < STATUS_RANK.get(cur["status"], 9):
            cur["status"] = entry["status"]
        for k, v in entry.items():
            if k in ("sources", "status"):
                continue
            if cur.get(k) in (None, "", []) and v not in (None, "", []):
                cur[k] = v

    async def _build(self, with_tracks=True):
        self._last_attempt = _iso(time.time())
        entries = {}

        wanted = await self._get("/api/v3/requests/wanted")
        for it in (wanted or {}).get("items") or []:
            state = it.get("state")
            if state == "fulfilled":
                continue
            self._merge(entries, ("album", it["musicbrainz_id"]), {
                "type": "album", "artist": it.get("artist_name") or "", "album": it.get("album_title") or "",
                "title": it.get("album_title") or "", "year": it.get("year"),
                "mbid": it["musicbrainz_id"], "release_group_mbid": it["musicbrainz_id"],
                "artist_mbid": it.get("artist_mbid"), "release_mbid": None,
                "status": state or "watching", "wanted_kind": it.get("kind"),
                "requested_by": it.get("user_name"), "requested_at": _iso(it.get("created_at")),
                "last_error": None,
            }, "wanted")
        for it in (wanted or {}).get("retrying") or []:
            self._merge(entries, ("album", it["musicbrainz_id"]), {
                "type": "album", "artist": it.get("artist_name") or "", "album": it.get("album_title") or "",
                "title": it.get("album_title") or "", "year": it.get("year"),
                "mbid": it["musicbrainz_id"], "release_group_mbid": it["musicbrainz_id"],
                "artist_mbid": it.get("artist_mbid"), "release_mbid": None,
                "status": "retrying", "wanted_kind": None,
                "requested_by": it.get("user_name"), "requested_at": None, "last_error": None,
            }, "retrying")

        rows = []
        for st in ("failed", "incomplete"):
            rows.extend(await self._paged_history(st))
        if self._in_progress():
            act = await self._get("/api/v3/requests/active")
            rows.extend((act or {}).get("items") or [])
        for it in rows:
            if it.get("in_library"):
                continue
            is_track = it.get("request_kind") == "track"
            status = it.get("status") or "failed"
            mbid = it["musicbrainz_id"]
            rg = it.get("track_release_group_mbid") if is_track else mbid
            self._merge(entries, ("single" if is_track else "album", mbid), {
                "type": "single" if is_track else "album",
                "artist": it.get("artist_name") or "",
                "album": it.get("album_title") or "",
                "title": (it.get("track_title") or "") if is_track else (it.get("album_title") or ""),
                "year": it.get("year"), "mbid": mbid, "release_group_mbid": rg,
                "artist_mbid": it.get("artist_mbid"), "release_mbid": it.get("release_mbid"),
                "status": status, "wanted_kind": None,
                "requested_by": it.get("requested_by_name"), "requested_at": _iso(it.get("requested_at")),
                "last_error": it.get("error_message"),
                "duration_seconds": it.get("duration_seconds"),
            }, "history" if status in ("failed", "incomplete") else "active")

        budget = {"left": MAX_NEW_TRACKLISTS_PER_BUILD if with_tracks else 0}
        out = []
        for e in sorted(entries.values(), key=lambda x: (x["artist"].lower(), (x["album"] or x["title"]).lower())):
            e.setdefault("duration_seconds", None)
            tracks, note = [], None
            rg = e.get("release_group_mbid")
            if rg and with_tracks:
                full, note = await self._tracklist(rg, budget)
                full = full or []
                if e["type"] == "album":
                    tracks = full
                else:
                    match = [t for t in full if t.get("recording_mbid") == e["mbid"]]
                    if match:
                        tracks = [dict(match[0], title=e["title"] or match[0]["title"])]
                    elif e["title"]:
                        low = e["title"].strip().lower()
                        tracks = [t for t in full if t["title"].strip().lower() == low][:1]
            elif rg and not with_tracks:
                cached = (self._tracks_cache.get(rg) or {}).get("tracks")
                if cached and e["type"] == "album":
                    tracks = cached
            if e["type"] == "single" and not tracks and e["title"]:
                tracks = [{"disc": 1, "no": None, "title": e["title"],
                           "length_seconds": e.get("duration_seconds"), "recording_mbid": e["mbid"]}]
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
