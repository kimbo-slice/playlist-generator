"""Spotify title search -> "Replay scratch" -> Track list box, and "Songs to check".

Offline like the rest of the suite: fake Spotify and Genius clients, no database,
zero network calls.
"""

import os
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import app as webapp
import generate_playlist as gp
import tracklist as tl


def track(track_id, name, artist):
    return {"id": track_id, "name": name, "artists": [{"name": artist}]}


class FakeSpotify:
    """Title search over a catalog (paged), plus enough playlist calls for the scratch playlist."""

    def __init__(self, catalog, playlists=None):
        self.catalog = catalog
        self.searches = []                 # (q, limit, offset)
        self.playlists = playlists or {}   # id -> {"name", "owner", "ids"}
        self.created, self.replaced, self.added = [], [], []
        self.short_pages = set()   # offsets whose page comes back 2 short
        self.next_says_done = False  # "next" is null even when more results exist

    def me(self):
        return {"id": "kim"}

    def search(self, q, type="track", limit=10, offset=0):
        self.searches.append((q, limit, offset))
        items = self.catalog[offset:offset + limit]
        more = offset + limit < len(self.catalog)
        # Like Spotify: some pages come back a little short (unavailable tracks),
        # and "next" can say "no more" while more results exist.
        if offset in self.short_pages:
            items = items[:-2]
        if self.next_says_done:
            more = False
        return {"tracks": {"items": items, "next": "next-page" if more else None}}

    def current_user_playlists(self, limit=50, offset=0):
        items = [{"id": pid, "name": p["name"], "owner": {"id": p["owner"]}}
                 for pid, p in self.playlists.items()]
        return {"items": items[offset:offset + limit], "next": None}

    def user_playlist_create(self, user, name, public=True, description=""):
        self.created.append({"name": name, "public": public, "description": description})
        self.playlists["scratch-new"] = {"name": name, "owner": user, "ids": []}
        return {"id": "scratch-new"}

    def playlist_replace_items(self, playlist_id, items):
        self.replaced.append(playlist_id)
        self.playlists[playlist_id]["ids"] = list(items)

    def playlist_add_items(self, playlist_id, items):
        self.added.append(playlist_id)
        self.playlists[playlist_id]["ids"] += list(items)

    def playlist(self, playlist_id, fields=None):
        return {"name": self.playlists[playlist_id]["name"]}

    def playlist_items(self, playlist_id, fields=None, limit=100, offset=0, additional_types=()):
        by_id = {t["id"]: t for t in self.catalog}
        ids = self.playlists[playlist_id]["ids"][offset:offset + limit]
        more = offset + limit < len(self.playlists[playlist_id]["ids"])
        return {"items": [{"track": by_id[i]} for i in ids], "next": "more" if more else None}


def catalog(n, word="Eyeball"):
    return [track("id{}".format(i), "{} {}".format(word, i), "Band {}".format(i)) for i in range(n)]


def quiet(kind, message, **data):
    pass


class SearchToScratchTests(unittest.TestCase):
    def search(self, sp, **kwargs):
        self.pauses = []
        return tl.search_to_scratch(sp, "eyeball", emit=quiet, sleep=self.pauses.append, **kwargs)

    def test_creates_a_private_scratch_playlist_and_reads_the_box_back_from_it(self):
        sp = FakeSpotify(catalog(3))
        playlist_id, name, tracks = self.search(sp)
        self.assertEqual(playlist_id, "scratch-new")
        self.assertEqual(sp.created, [{"name": "Replay scratch", "public": False,
                                       "description": tl.SCRATCH_DESCRIPTION}])
        self.assertEqual(name, "Replay scratch")
        self.assertEqual([t["line"] for t in tracks],
                         ["Eyeball 0 - Band 0", "Eyeball 1 - Band 1", "Eyeball 2 - Band 2"])
        self.assertEqual(tracks[0]["id"], "id0")

    def test_searches_titles(self):
        sp = FakeSpotify(catalog(3))
        self.search(sp)
        self.assertEqual(sp.searches[0][0], "track:eyeball")

    def test_reuses_your_scratch_playlist_and_replaces_its_contents(self):
        sp = FakeSpotify(catalog(2), playlists={
            "scratch-old": {"name": "Replay scratch", "owner": "kim", "ids": ["stale"]}})
        playlist_id, _, tracks = self.search(sp)
        self.assertEqual(playlist_id, "scratch-old")
        self.assertEqual(sp.created, [])
        self.assertEqual(sp.replaced, ["scratch-old"])
        self.assertEqual(sp.playlists["scratch-old"]["ids"], ["id0", "id1"])

    def test_ignores_a_followed_playlist_with_the_same_name(self):
        sp = FakeSpotify(catalog(1), playlists={
            "theirs": {"name": "Replay scratch", "owner": "someone-else", "ids": []}})
        playlist_id, _, _ = self.search(sp)
        self.assertEqual(playlist_id, "scratch-new")
        self.assertEqual(sp.playlists["theirs"]["ids"], [])

    def test_pages_up_to_1000_results_pausing_between_requests(self):
        sp = FakeSpotify(catalog(1200))
        _, _, tracks = self.search(sp)
        self.assertEqual(len(tracks), 1000)
        self.assertEqual(len(sp.searches), 100)
        self.assertEqual(max(offset + limit for _, limit, offset in sp.searches), 1000)
        self.assertEqual(len(self.pauses), 99)

    def test_never_asks_for_more_than_spotifys_documented_10_per_request(self):
        sp = FakeSpotify(catalog(1200))
        self.search(sp)
        self.assertEqual(max(limit for _, limit, _ in sp.searches), 10)

    def test_stops_paging_when_spotify_runs_out(self):
        sp = FakeSpotify(catalog(70))
        _, _, tracks = self.search(sp)
        self.assertEqual(len(tracks), 70)
        self.assertEqual(len(sp.searches), 8)   # 7 full pages, then an empty one

    def test_a_short_page_does_not_end_the_search(self):
        # Found in real use: page one came back with 48 of the 50 asked for.
        sp = FakeSpotify(catalog(120))
        sp.short_pages = {0}
        _, _, tracks = self.search(sp)
        self.assertEqual(len(tracks), 118)

    def test_next_saying_no_more_does_not_end_the_search(self):
        # Found in real use: "next" was null after the first page, with more to come.
        sp = FakeSpotify(catalog(120))
        sp.next_says_done = True
        _, _, tracks = self.search(sp)
        self.assertEqual(len(tracks), 120)

    def test_the_same_track_twice_is_kept_once(self):
        sp = FakeSpotify(catalog(2) + catalog(2))
        _, _, tracks = self.search(sp)
        self.assertEqual([t["id"] for t in tracks], ["id0", "id1"])

    def test_nothing_found_touches_no_playlist(self):
        sp = FakeSpotify([])
        playlist_id, _, tracks = self.search(sp)
        self.assertIsNone(playlist_id)
        self.assertEqual((tracks, sp.created, sp.replaced), ([], [], []))

    def test_stop_keeps_what_was_found_so_far(self):
        sp = FakeSpotify(catalog(200))
        calls = []

        def stop_after_first_page():
            calls.append(1)
            return len(calls) > 1

        _, _, tracks = self.search(sp, should_stop=stop_after_first_page)
        self.assertEqual(len(tracks), 10)
        self.assertEqual(len(sp.searches), 1)


def drain(client, timeout=3.0):
    cursor, events, deadline = 0, [], time.time() + timeout
    while time.time() < deadline:
        data = client.get("/api/events", params={"cursor": cursor}).json()
        cursor = data["cursor"]
        events.extend(data["events"])
        if any(e["kind"] == "done" for e in events):
            return events, data
        time.sleep(0.02)
    return events, {"status": "timeout"}


class SpotifySearchEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(webapp.app)
        webapp.manager.run = None
        patcher = mock.patch.object(tl, "SEARCH_PAUSE", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_search_fills_the_box_and_shows_the_scratch_playlist(self):
        sp = FakeSpotify(catalog(3))
        with mock.patch.object(webapp, "_spotify_client", return_value=sp):
            self.assertEqual(self.client.post("/api/spotify-search",
                                              json={"query": "eyeball"}).status_code, 200)
            events, data = drain(self.client)
        loaded = next(e for e in events if e["kind"] == "loaded")
        self.assertEqual([t["line"] for t in loaded["tracks"]][:1], ["Eyeball 0 - Band 0"])
        self.assertEqual(next(e for e in events if e["kind"] == "playlist")["track_count"], 3)
        self.assertEqual((data["status"], data["playlist_id"]), ("complete", "scratch-new"))

    def test_empty_search_is_rejected_without_starting_a_run(self):
        self.assertEqual(self.client.post("/api/spotify-search", json={"query": "  "}).status_code, 400)
        self.assertIsNone(webapp.manager.run)


class FakeGenius:
    """Lyrics by title through lyricsgenius's search_song."""

    def __init__(self, lyrics_by_title):
        self.lyrics_by_title = lyrics_by_title

    def search_song(self, title, artist=None, get_full_info=False):
        text = self.lyrics_by_title.get(title)
        return types.SimpleNamespace(lyrics=text) if text is not None else None


class PlacingSpotify:
    """Places a song when its title is in the query; records adds."""

    def __init__(self, catalog):
        self.catalog, self.added = catalog, []

    def me(self):
        return {"id": "kim"}

    def search(self, q, type="track", limit=10, offset=0):
        items = [t for t in self.catalog if t["name"].lower() in q.lower()]
        return {"tracks": {"items": items}}

    def user_playlist_add_tracks(self, user, playlist_id, tracks):
        self.added.extend(tracks)


LYRICS = {"Eyeball Kid": "eyeball eyeball eyeball kid", "Eyeball Soup": "soup soup soup soup soup soup"}
PLACED = [track("kid", "Eyeball Kid", "Tom Waits"), track("soup", "Eyeball Soup", "The Uncluded")]


class SongListTests(unittest.TestCase):
    """Lyric search checks the songs you paste, with the same threshold as the other engines."""

    def builder(self, sp, events):
        return gp.PlaylistBuilder(sp=sp, genius=FakeGenius(LYRICS), searches=["eyeball"],
                                  threshold=3.0, playlist_id="pl", on_event=events.append)

    def test_matches_are_added_and_the_rest_are_not(self):
        sp, events = PlacingSpotify(PLACED), []
        self.builder(sp, events).from_list([("Eyeball Kid", "Tom Waits"),
                                            ("Eyeball Soup", "The Uncluded")])
        self.assertEqual(sp.added, ["kid"])
        verdicts = {e["title"]: e["verdict"] for e in events if e["kind"] == "evaluate"}
        self.assertEqual(verdicts, {"Eyeball Kid": "MATCH", "Eyeball Soup": "below"})

    def test_a_song_listed_twice_is_checked_once(self):
        sp, events = PlacingSpotify(PLACED), []
        self.builder(sp, events).from_list([("Eyeball Kid", "Tom Waits")] * 2)
        self.assertEqual(sp.added, ["kid"])
        self.assertEqual([e["kind"] for e in events].count("duplicate"), 1)

    def test_a_match_spotify_cannot_place_is_reported_not_lost(self):
        sp, events = PlacingSpotify([]), []
        builder = self.builder(sp, events)
        builder.from_list([("Eyeball Kid", "Tom Waits")])
        self.assertEqual(sp.added, [])
        self.assertEqual([m["title"] for m in builder.misses], ["Eyeball Kid"])


class SongsToCheckEndpointTests(unittest.TestCase):
    """The Search lyrics tab's "Songs to check" box, through the real /api/run path."""

    def setUp(self):
        self.client = TestClient(webapp.app)
        webapp.manager.run = None
        # Other test files swap in fake executors; this test needs the real one.
        patcher = mock.patch.object(webapp.manager, "executor", webapp.default_executor)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, value in (("build_spotify_client", PlacingSpotify(PLACED)),
                              ("build_genius_client", FakeGenius(LYRICS))):
            patcher = mock.patch.object(gp, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (mock.patch.object(gp, "resolve_playlist", return_value="pl"),
                        mock.patch("lyric_store.build_lyric_store", return_value=None),  # never the real DB
                        mock.patch.object(webapp.lrclib, "lookup_lyrics", return_value=None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_pasted_songs_are_checked(self):
        r = self.client.post("/api/run", json={
            "query": "eyeball", "saved": False, "genius": False,
            "songs": "Eyeball Kid - Tom Waits\nEyeball Soup - The Uncluded"})
        self.assertEqual(r.status_code, 200)
        events, data = drain(self.client)
        self.assertEqual(data["status"], "complete")
        self.assertEqual([e["track_id"] for e in events if e["kind"] == "added"], ["kid"])


if __name__ == "__main__":
    unittest.main()
