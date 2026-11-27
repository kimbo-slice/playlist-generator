"""Tests for creating and finding the app's playlists (fake Spotify; no network)."""

import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import generate_playlist as gp
import tracklist


def owned(pid, name, owner="me", public=False):
    return {"id": pid, "name": name, "public": public, "owner": {"id": owner}}


class FakeSpotify:
    """Your playlists in pages of 50; each playlist's tracks in pages of 100."""

    def __init__(self, playlists=(), tracks_in=None):
        self.playlists, self.tracks_in = list(playlists), tracks_in or {}
        self.created, self.pages_read = [], 0

    def me(self):
        return {"id": "me"}

    def current_user_playlists(self, limit=50, offset=0):
        items = self.playlists[offset:offset + limit]
        return {"items": items, "next": "more" if offset + limit < len(self.playlists) else None}

    def user_playlist_create(self, user, name, public=True, description=""):
        self.created.append({"name": name, "public": public, "description": description})
        return {"id": "new-playlist"}

    def _track_page(self, pid, offset):
        tracks = self.tracks_in.get(pid, [])
        self.pages_read += 1
        return {"items": [{"track": t} for t in tracks[offset:offset + 100]], "pid": pid,
                "offset": offset, "next": "more" if offset + 100 < len(tracks) else None}

    def playlist_tracks(self, pid):
        return self._track_page(pid, 0)

    def next(self, page):
        return self._track_page(page["pid"], page["offset"] + 100)


def args(title):
    return types.SimpleNamespace(playlistId=None, title=title, query=title)


def builder(sp):
    return gp.PlaylistBuilder(sp=sp, genius=None, searches=["x"], threshold=3.0,
                              on_event=lambda e: None)


class CreateTests(unittest.TestCase):
    def test_new_search_playlist_is_private_with_the_description(self):
        sp = FakeSpotify()
        self.assertEqual(gp.resolve_playlist(sp, builder(sp), args("pocket")), "new-playlist")
        self.assertEqual(sp.created, [{"name": "pocket", "public": False,
                                       "description": "just the bangers"}])

    def test_new_track_list_playlist_is_private_with_the_description(self):
        sp = FakeSpotify()
        sp.playlist_add_items = lambda pid, items: None
        tracklist.write_playlist(sp, ["id1"], title="Bike ride")
        self.assertEqual(sp.created, [{"name": "Bike ride", "public": False,
                                       "description": "just the bangers"}])


class FindExistingTests(unittest.TestCase):
    def test_reuses_a_private_playlist_of_yours(self):
        sp = FakeSpotify([owned("p1", "pocket", public=False)])
        self.assertEqual(gp.resolve_playlist(sp, builder(sp), args("pocket")), "p1")
        self.assertEqual(sp.created, [])

    def test_finds_it_past_your_first_50_playlists(self):
        playlists = [owned("x%d" % i, "other %d" % i) for i in range(120)] + [owned("old", "pocket")]
        self.assertEqual(gp.find_own_playlist(FakeSpotify(playlists), "pocket"), "old")

    def test_ignores_someone_elses_playlist_you_follow(self):
        sp = FakeSpotify([owned("theirs", "pocket", owner="friend", public=True)])
        self.assertIsNone(gp.find_own_playlist(sp, "pocket"))

    def test_existing_songs_past_100_are_not_re_added(self):
        songs = [{"id": "t%d" % i, "name": "Song %d" % i, "artists": [{"name": "Band"}]} for i in range(250)]
        sp = FakeSpotify([owned("p1", "pocket")], {"p1": songs})
        b = builder(sp)
        gp.resolve_playlist(sp, b, args("pocket"))
        self.assertEqual(sp.pages_read, 3)
        self.assertTrue(b.already_have("Song 249", "Band", "t249"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
