"""Standalone checks for wanted-export. Run: python3 tests/test_plugin.py [sdk-path]"""
from __future__ import annotations

import json, logging, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

HERE = Path(__file__).resolve().parent.parent
SDK = sys.argv[1] if len(sys.argv) > 1 else str(HERE.parent / "ytdlp-plugin/dn-src/sdk/python")
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE))
from droppedneedle_plugin import HttpClient  # noqa: E402
import plugin  # noqa: E402

TOKEN = "tok123"
RG_DN = "rg-hellsinger"
RG_MB = "rg-pendulum"
RG_RETRY = "rg-only-retry"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def sendj(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/v3/auth/login":
            if body.get("username") == "kai" and body.get("password") == "pw" and body.get("transport") == "bearer":
                return self.sendj(200, {"token": TOKEN, "user": {}})
            return self.sendj(401, {"error": "no"})
        self.sendj(404, {})

    def do_GET(self):
        u = urlparse(self.path)
        # MusicBrainz (same server, used by the test Http wrapper via rewritten URLs)
        if u.path.startswith("/ws/2/release-group/"):
            rg = u.path.split("/")[-1]
            return self.sendj(200, {"id": rg, "releases": [{"id": "rel-" + rg, "status": "Official", "date": "2022-01-01"}]})
        if u.path.startswith("/ws/2/release/"):
            rid = u.path.split("/")[-1]
            return self.sendj(200, {"id": rid, "media": [{"position": 1, "tracks": [
                {"position": 1, "title": "MB track 1", "length": 180000, "recording": {"id": "rec-1"}},
                {"position": 2, "title": "MB track 2", "length": 200000, "recording": {"id": "rec-2"}},
            ]}]})
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.sendj(401, {})
        q = parse_qs(u.query)
        p = u.path
        if p == "/api/v3/requests/wanted":
            return self.sendj(200, {
                "count": 3,
                "items": [
                    {"musicbrainz_id": RG_DN, "artist_name": "Two Feathers", "album_title": "Metal: Hellsinger",
                     "kind": "missing", "state": "watching", "year": 2022, "user_name": "fenn_foxx",
                     "created_at": 1764000000, "artist_mbid": "a1", "check_count": 1, "new_candidate_count": 0},
                    {"musicbrainz_id": RG_MB, "artist_name": "Shawn James", "album_title": "Pendulum Swing",
                     "kind": "missing", "state": "stopped", "year": None, "user_name": "Waltah",
                     "created_at": 1764100000, "check_count": 0, "new_candidate_count": 0},
                    {"musicbrainz_id": "rg-found", "artist_name": "Done", "album_title": "Found",
                     "kind": "missing", "state": "fulfilled", "created_at": 1, "check_count": 0, "new_candidate_count": 0},
                ],
                "retrying": [
                    {"musicbrainz_id": RG_MB, "artist_name": "Shawn James", "album_title": "Pendulum Swing",
                     "retry_count": 1, "max_attempts": 5},
                    {"musicbrainz_id": RG_RETRY, "artist_name": "Retry Only", "album_title": "Still Hunting",
                     "retry_count": 2, "max_attempts": 5, "user_name": "kai"},
                ],
            })
        if p == "/api/v3/requests/history":
            st = q.get("status", [""])[0]
            items = []
            if st == "failed":
                items = [
                    {"musicbrainz_id": "rg-danzig", "request_kind": "album", "album_title": "Danzig",
                     "artist_name": "Danzig", "status": "failed", "error_message": "not on disk",
                     "requested_at": 1764000000, "requested_by_name": "root"},
                    {"musicbrainz_id": RG_MB, "request_kind": "album", "album_title": "Pendulum Swing",
                     "artist_name": "Shawn James", "status": "failed", "error_message": "no source",
                     "requested_at": 1764100000, "requested_by_name": "Waltah"},
                    {"musicbrainz_id": "rec-7", "request_kind": "track", "track_title": "恋愛サーキュレーション",
                     "album_title": "化物語 劇伴音楽集", "artist_name": "〈物語〉シリーズ",
                     "track_release_group_mbid": "rg-3", "status": "failed", "error_message": "held",
                     "requested_at": 1764100000, "duration_seconds": 255, "requested_by_name": "root"},
                    {"musicbrainz_id": "rg-owned", "request_kind": "album", "album_title": "Owned",
                     "artist_name": "Z", "status": "failed", "in_library": True},
                ]
            return self.sendj(200, {"items": items, "page": 1, "page_size": 100, "total": len(items), "total_pages": 1})
        if p == "/api/v3/requests/active":
            return self.sendj(200, {"count": 1, "items": [
                {"musicbrainz_id": "rg-busy", "request_kind": "album", "album_title": "Busy",
                 "artist_name": "Q", "status": "downloading"}
            ]})
        if p.startswith("/api/v3/albums/") and p.endswith("/tracks"):
            rg = p.split("/")[4]
            if rg == RG_MB:
                return self.sendj(200, {"total_tracks": 0, "tracks": []})  # DN knows the album but has no tracks
            if "editions" in p:
                return self.sendj(200, {"total_tracks": 0, "tracks": []})
            if rg == RG_DN:
                return self.sendj(200, {"total_tracks": 2, "tracks": [
                    {"disc_number": 1, "position": 1, "title": "Stygia", "length": 210000, "recording_id": "r-s"},
                    {"disc_number": 1, "position": 2, "title": "Through You", "length": 200000, "recording_id": "r-t"},
                ]})
            return self.sendj(404, {})
        if p.startswith("/api/v3/albums/") and p.endswith("/editions"):
            return self.sendj(200, {"items": [], "selected_release_mbid": None})
        self.sendj(404, {})


class RoutedHttp(HttpClient):
    """Send MusicBrainz calls to the local mock too."""

    def __init__(self, ua, origin):
        super().__init__(ua)
        self.origin = origin

    async def get(self, url, **kw):
        if "musicbrainz.org" in url:
            url = self.origin + url[url.find("/ws/2/"):]
        return await super().get(url, **kw)


class Ctx:
    def __init__(self, settings, d, origin):
        self.settings = settings
        self.data_dir = Path(d)
        self.logger = logging.getLogger("we")
        self.http = RoutedHttp("test", origin)


async def main():
    logging.basicConfig(level=logging.INFO)
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    origin = "http://127.0.0.1:%s" % httpd.server_address[1]
    d = tempfile.mkdtemp()
    ctx = Ctx({"dn_url": origin, "dn_username": "kai", "dn_password": "pw"}, d, origin)
    p = plugin.WantedExport(ctx)

    await p.on_tick()
    r = await p.handle_route("GET", "export", {}, None)
    assert r.status == 200, r.body
    entries = r.body["entries"]
    print("default count", r.body["count"], [(e["artist"], e["status"], e["track_count"], e.get("tracks_note"), e["sources"]) for e in entries])
    assert r.body["count"] == 2, r.body
    by = {e["album"]: e for e in entries}
    assert by["Metal: Hellsinger"]["status"] == "watching"
    assert by["Metal: Hellsinger"]["track_count"] == 2
    assert by["Metal: Hellsinger"]["tracks"][0]["title"] == "Stygia"
    assert by["Pendulum Swing"]["status"] == "stopped", by["Pendulum Swing"]
    assert by["Pendulum Swing"]["sources"] == ["wanted"]
    assert by["Pendulum Swing"]["track_count"] == 2, by["Pendulum Swing"]
    assert by["Pendulum Swing"]["tracks"][0]["title"] == "MB track 1"
    assert "Danzig" not in by and "Still Hunting" not in by

    ctx.settings["include_history"] = "on"
    await p.on_tick()
    names = sorted(e["album"] or e["title"] for e in p._snapshot["entries"])
    print("with history", names)
    assert names == ["Danzig", "Metal: Hellsinger", "Pendulum Swing", "化物語 劇伴音楽集"]
    pend = next(e for e in p._snapshot["entries"] if e["album"] == "Pendulum Swing")
    assert pend["status"] == "stopped"  # history must not overwrite the watch

    ctx.settings["include_history"] = ""
    ctx.settings["include_retrying"] = "on"
    await p.on_tick()
    names = sorted(e["album"] for e in p._snapshot["entries"])
    print("with retrying", names, [e["status"] for e in p._snapshot["entries"]])
    assert names == ["Metal: Hellsinger", "Pendulum Swing", "Still Hunting"]
    pend = next(e for e in p._snapshot["entries"] if e["album"] == "Pendulum Swing")
    assert pend["status"] == "stopped"
    hunt = next(e for e in p._snapshot["entries"] if e["album"] == "Still Hunting")
    assert hunt["status"] == "retrying"

    ctx.settings["include_retrying"] = ""
    ctx.settings["include_in_progress"] = "on"
    await p.on_tick()
    names = sorted(e["album"] for e in p._snapshot["entries"])
    print("with in progress", names)
    assert "Busy" in names and "Danzig" not in names
    assert p._snapshot["count"] == 3

    ctx.settings["include_in_progress"] = ""
    ctx.settings["dn_password"] = "bad"
    p._token = None
    await p.on_tick()
    print("bad pw:", p._last_error)
    assert "refused" in p._last_error

    ctx.settings["dn_password"] = "pw"
    ctx.settings["dn_username"] = ""
    r = await p.handle_route("GET", "export", {}, None)
    assert r.status == 400
    httpd.shutdown()
    print("ok")

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
