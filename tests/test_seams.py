"""Tests for the web-UI seams: structured event emission and cooperative stop.

Offline as always -- fake clients, zero API calls.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import generate_playlist as gp


def spotify_track(track_id, name, artist):
    return {"id": track_id, "name": name, "artists": [{"name": artist}]}


class FakeGenius:
    """Genius search pages of hits, plus lyrics by song URL."""

    def __init__(self, pages, lyrics_by_url):
        self.pages, self.lyrics_by_url = pages, lyrics_by_url

    def search_songs(self, query, per_page=5, page=1):
        return {"hits": self.pages[page - 1] if page - 1 < len(self.pages) else []}

    def lyrics(self, song_url):
        return self.lyrics_by_url.get(song_url, "")


def genius_hit(url, title, artist):
    return {"result": {"url": url, "title": title, "primary_artist": {"name": artist}}}


class FakeCatalogSpotify:
    """Spotify that places a song when its name is in the search query, and records adds."""

    def __init__(self, catalog):
        self.catalog, self.added = catalog, []

    def me(self):
        return {"id": "u"}

    def search(self, q, type="track", limit=10, offset=0):
        items = [t for t in self.catalog if t["name"].lower() in q.lower()]
        return {"tracks": {"items": items, "total": len(items)}}

    def user_playlist_add_tracks(self, user, playlist_id, tracks):
        self.added.extend(tracks)


class EventEmissionTests(unittest.TestCase):
    def test_events_captured_via_callback(self):
        events = []
        builder = gp.PlaylistBuilder(
            sp=FakeCatalogSpotify([spotify_track("a", "Hotdog", "Band A")]),
            genius=FakeGenius([[genius_hit("u/a", "Hotdog", "Band A")]],
                              {"u/a": "hotdog hotdog hotdog hotdog"}),
            searches=["hotdog"],
            threshold=1.5,
            playlist_id="p",
            on_event=events.append,
        )
        builder.from_genius("hotdog")

        kinds = [e["kind"] for e in events]
        self.assertIn("search", kinds)
        self.assertIn("evaluate", kinds)
        self.assertIn("added", kinds)

        # The 'evaluate' event carries structured fields, not just a string.
        ev = next(e for e in events if e["kind"] == "evaluate")
        self.assertEqual(ev["title"], "Hotdog")
        self.assertIn("match_pct", ev)
        self.assertEqual(ev["threshold"], 1.5)

        added = next(e for e in events if e["kind"] == "added")
        self.assertEqual(added["track_id"], "a")

    def test_callback_suppresses_stdout(self):
        # With a callback set, emit() routes to it instead of printing.
        events = []
        b = gp.PlaylistBuilder(sp=FakeCatalogSpotify([]), genius=FakeGenius([], {}),
                               searches=["x"], threshold=1.5, playlist_id="p",
                               on_event=events.append)
        b.emit("test", "should not print", value=1)
        self.assertEqual(events[-1], {"kind": "test", "message": "should not print", "value": 1})


class CooperativeStopTests(unittest.TestCase):
    def test_stop_flag_halts_before_processing(self):
        # Stop is requested up front, so no songs get evaluated or added.
        events = []
        builder = gp.PlaylistBuilder(
            sp=FakeCatalogSpotify([spotify_track("a", "Hotdog", "Band A"),
                                   spotify_track("b", "Hotdog Two", "Band B")]),
            genius=FakeGenius([[genius_hit("u/a", "Hotdog", "Band A"),
                                genius_hit("u/b", "Hotdog Two", "Band B")]],
                              {"u/a": "hotdog hotdog hotdog", "u/b": "hotdog hotdog hotdog"}),
            searches=["hotdog"],
            threshold=1.5,
            playlist_id="p",
            on_event=events.append,
        )
        builder.request_stop()
        builder.from_genius("hotdog")

        self.assertEqual(builder.sp.added, [])
        self.assertNotIn("evaluate", [e["kind"] for e in events])

    def test_stop_midway_stops_adding_more(self):
        # A callback that trips the stop flag after the first add -> only one song added.
        builder = gp.PlaylistBuilder(
            sp=FakeCatalogSpotify([spotify_track("a", "Hotdog", "Band A"),
                                   spotify_track("b", "Chili Dog", "Band B")]),
            genius=FakeGenius([[genius_hit("u/a", "Hotdog", "Band A"),
                                genius_hit("u/b", "Chili Dog", "Band B")]],
                              # Different lyrics, so the duplicate check can't be what stops "b".
                              {"u/a": "hotdog hotdog hotdog", "u/b": "hotdog hotdog chili"}),
            searches=["hotdog"],
            threshold=1.5,
            playlist_id="p",
        )

        def stop_after_first_add(event):
            if event["kind"] == "added":
                builder.request_stop()

        builder.on_event = stop_after_first_add
        builder.from_genius("hotdog")

        self.assertEqual(builder.sp.added, ["a"])  # stopped before the second


if __name__ == "__main__":
    unittest.main(verbosity=2)
