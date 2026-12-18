"""Build a thematic Spotify playlist from songs whose lyrics mention a search term.

The pipeline:
    1. Search Spotify and/or Genius for candidate songs.
    2. Pull each candidate's lyrics from Genius.
    3. Keep a song only if the search term(s) make up enough of the lyric text
       (see :func:`match_percentage` / :func:`is_match`).
    4. Add matches to a Spotify playlist, skipping duplicates -- both the same
       Spotify track ID *and* the same underlying song released under a
       different ID (album vs. single vs. remaster).

The pure matching/de-duplication helpers at the top of this module have no
third-party or network dependencies, so they can be unit tested without ever
calling Spotify or Genius. Heavy imports (spotipy, lyricsgenius) are done
lazily inside the client factories for the same reason.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import string
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional


# --------------------------------------------------------------------------- #
# Pure helpers (no network, safe to unit test)
# --------------------------------------------------------------------------- #

# ASCII punctuation plus every Unicode punctuation mark in the Basic Multilingual
# Plane: Genius writes curly apostrophes and quotes (’ “ ”), en dashes and CJK
# marks, and Spotify/LRCLIB often don't, so "We’re" and "We're" must normalize alike.
_UNICODE_PUNCTUATION = "".join(
    chr(cp) for cp in range(0x80, 0x10000) if unicodedata.category(chr(cp)).startswith("P"))
_PUNCTUATION_TABLE = str.maketrans("", "", string.punctuation + _UNICODE_PUNCTUATION)

# Things that distinguish *releases* of a song but not the song itself.
_PAREN_RE = re.compile(r"[\(\[][^\)\]]*[\)\]]")          # "(Remastered 2011)", "[Live]"
_DASH_SUFFIX_RE = re.compile(r"\s[-\u2013\u2014]\s.*$")              # " - 2011 Remaster", " - Single Version"
_FEAT_RE = re.compile(r"\b(?:feat|ft|featuring|with)\b.*", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

# Genius scaffolding that isn't part of the actual lyric:
#   [Verse]/[Chorus]/[Kristen:] section & speaker labels (speaker labels carry
#   featured-artist names, which otherwise get counted as lyric matches).
_SECTION_HEADER_RE = re.compile(r"\[[^\]]*\]")
_CONTRIBUTORS_RE = re.compile(r"^\s*\d*\s*Contributors?", re.IGNORECASE)
_LYRICS_HEADER_RE = re.compile(r"^.*?Lyrics")  # "<Title> Lyrics" preamble (case-sensitive)
_EMBED_RE = re.compile(r"\d*Embed\s*$")


def normalize_text(text: Optional[str]) -> str:
    """Lowercase, strip punctuation, and collapse whitespace.

    Used for lyric/term comparison so matching is case- and punctuation
    insensitive.
    """
    if not text:
        return ""
    stripped = text.translate(_PUNCTUATION_TABLE).lower()
    return _WHITESPACE_RE.sub(" ", stripped).strip()


def clean_genius_lyrics(lyrics: Optional[str]) -> str:
    """Strip Genius scaffolding so only the actual lyric words are matched.

    Removes, in order: a leading "<n> Contributors" marker, the "<Title> Lyrics"
    header, bracketed section/speaker labels (``[Chorus]``, ``[Kristen:]`` -- the
    latter carries featured-artist names that would otherwise be counted as lyric
    hits), and a trailing "<count>Embed". Bracketed labels become a space so
    adjacent words don't merge.
    """
    if not lyrics:
        return ""
    text = lyrics.strip()
    text = _CONTRIBUTORS_RE.sub("", text).lstrip()
    text = _LYRICS_HEADER_RE.sub("", text, count=1)
    text = _SECTION_HEADER_RE.sub(" ", text)
    text = _EMBED_RE.sub("", text)
    return text.strip()


def match_percentage(lyrics: Optional[str], searches: Iterable[str]) -> float:
    """Percentage of the lyric text (by character count) made up of the terms.

    Both the lyrics and each search term are normalized the same way, so
    ``"Hotdogs"`` matches ``"hot dogs are great"`` occurrences of ``"hotdogs"``
    regardless of casing. Returns ``0.0`` for empty / restricted lyrics rather
    than raising.
    """
    normalized_lyrics = normalize_text(lyrics)
    total_chars = len(normalized_lyrics)
    if total_chars == 0:
        return 0.0

    matched_chars = 0
    for search in searches:
        term = normalize_text(search)
        if not term:
            continue
        matched_chars += normalized_lyrics.count(term) * len(term)
    return matched_chars / total_chars * 100.0


def is_match(lyrics: Optional[str], searches: Iterable[str], threshold: float) -> bool:
    """True if the search terms occupy at least ``threshold`` percent of the lyrics.

    Empty / restricted lyrics never match: a song we cannot read the lyrics for
    is not a themed hit, regardless of threshold.
    """
    if not normalize_text(lyrics):
        return False
    return match_percentage(lyrics, searches) >= threshold


def assemble_terms(*groups) -> list[str]:
    """Flatten terms from strings/lists (splitting on commas) into a de-duped list.

    Accepts any mix of a string ("kristen, kristin") or a list
    (["kristen", "kristin"]). Trims blanks and de-duplicates case-insensitively
    while preserving order. Used so a search can span several terms -- each is
    searched for discovery, and all of them are matched against the lyrics.
    """
    terms: list[str] = []
    for group in groups:
        if not group:
            continue
        items = [group] if isinstance(group, str) else list(group)
        for item in items:
            for part in str(item).split(","):
                part = part.strip()
                if part:
                    terms.append(part)

    seen = set()
    unique = []
    for term in terms:
        low = term.lower()
        if low not in seen:
            seen.add(low)
            unique.append(term)
    return unique


def song_key(title: Optional[str], artist: Optional[str]) -> tuple[str, str]:
    """A normalized identity for a song, collapsing different releases of it.

    ``"Song (Remastered 2011)"`` by ``"Band feat. Guest"`` and ``"Song - Single
    Version"`` by ``"Band"`` produce the same key, so they de-duplicate against
    each other even though their Spotify IDs differ.
    """
    primary_artist = (artist or "").split(",")[0]
    return (normalize_text(strip_release_info(title)),
            normalize_text(strip_release_info(primary_artist)))


def strip_release_info(value: Optional[str]) -> str:
    """Drop release details from a title or artist, keeping its original text.

    ``"Lovesick Blues (Walmart Performance)"`` -> ``"Lovesick Blues"``,
    ``"Song - 2011 Remaster"`` -> ``"Song"``, ``"Band feat. Guest"`` -> ``"Band"``.
    Casing and punctuation are kept, so the result still works as a search query.
    """
    value = value or ""
    value = _PAREN_RE.sub("", value)
    value = _DASH_SUFFIX_RE.sub("", value)
    value = _FEAT_RE.sub("", value)
    return _WHITESPACE_RE.sub(" ", value).strip()


def lyric_fingerprint(lyrics: Optional[str]) -> Optional[str]:
    """A stable hash of the normalized lyrics, or ``None`` for empty lyrics.

    Two songs with identical lyric text share a fingerprint, which catches
    duplicates whose titles/artists are formatted differently (or missing).
    Empty lyrics return ``None`` so restricted/unavailable lyrics never collapse
    unrelated songs together.
    """
    normalized = normalize_text(lyrics)
    if not normalized:
        return None
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


# Console verdicts for a song with no lyric text, by why it's empty.
_EMPTY_VERDICTS = {"none": "no lyrics", "instrumental": "instrumental",
                   "not_found": "not found", "unchecked": "couldn't check",
                   "genius_only": "on Genius, not readable"}

LRCLIB_RECHECK_DAYS = 30   # after LRCLIB has nothing for a song, wait this long before asking again


def is_confident_match(
    candidate_title: Optional[str],
    candidate_artist: Optional[str],
    wanted_title: Optional[str],
    wanted_artist: Optional[str],
) -> bool:
    """True if a Spotify search result really is the song we were looking for.

    Guards the lossy Genius -> Spotify hand-off: a strict text query can return
    a cover, a live cut, or an unrelated track, so we verify before trusting it.
    Reuses ``song_key`` normalization, so release variants (``feat.``,
    remasters, parentheticals) and pure spacing differences (``"Hot Dog"`` vs
    ``"Hotdog"``) still count as a match, while a different title or artist does
    not.
    """
    cand_title, cand_artist = song_key(candidate_title, candidate_artist)
    want_title, want_artist = song_key(wanted_title, wanted_artist)

    if not cand_title or not want_title:
        return False

    title_ok = (
        cand_title == want_title
        or cand_title.replace(" ", "") == want_title.replace(" ", "")
    )
    if not title_ok:
        return False

    if cand_artist == want_artist:
        return True
    # One artist string containing the other handles "Band" vs "Band & Guests".
    if cand_artist and want_artist and (cand_artist in want_artist or want_artist in cand_artist):
        return True
    return False


# Version details that don't make a different recording: remasters, years,
# mono/stereo, "Original Mix", and featured-artist credits.
_FEATURING_RE = re.compile(r"^(?:feat|ft|featuring|with)\b")
_VERSION_SPLIT_RE = re.compile(r"\s[-\u2013\u2014]\s")
_VERSION_NOISE_RE = re.compile(
    r"\b(?:original\s+(?:mix|version)|(?:digitally\s+)?remaster(?:ed)?(?:\s+version)?"
    r"|mono|stereo|(?:19|20)\d\d)\b")


def title_version(title: Optional[str]) -> tuple[str, str]:
    """Split a title into (song, version), both normalized.

    ``"La La Land - Original Mix"`` -> ``("la la land", "")``: an original mix,
    a remaster or a featured artist is the same recording. ``"Vitamin C -
    U.N.K.L.E. Mix"`` -> ``("vitamin c", "unkle mix")``: a different one.
    """
    base = normalize_text(strip_release_info(title))
    # Version details live in "(...)"/"[...]" groups and " - ..." segments. Each is
    # read on its own, so "(feat. X) - Radio Edit" keeps "radio edit".
    text = title or ""
    parts = [m.group(0)[1:-1] for m in _PAREN_RE.finditer(text)]
    suffix = _DASH_SUFFIX_RE.search(_PAREN_RE.sub(" ", text))
    if suffix:
        parts += _VERSION_SPLIT_RE.split(" " + suffix.group(0).strip() + " ")
    version = []
    for part in parts:
        part = normalize_text(part)
        if not part or _FEATURING_RE.match(part):
            continue
        part = _WHITESPACE_RE.sub(" ", _VERSION_NOISE_RE.sub(" ", part)).strip()
        if part:
            version.append(part)
    return base, " ".join(version)


def is_exact_title(candidate_title: Optional[str], wanted_title: Optional[str]) -> bool:
    """True if two titles name the same song *and* the same version of it."""
    cand, want = title_version(candidate_title), title_version(wanted_title)
    if not cand[0] or not want[0]:
        return False
    same_song = cand[0] == want[0] or cand[0].replace(" ", "") == want[0].replace(" ", "")
    return same_song and cand[1].replace(" ", "") == want[1].replace(" ", "")


def match_rank(candidate_title: Optional[str], wanted_title: Optional[str]) -> int:
    """0 = exact version, 1 = plain version (no version details), 2 = another version."""
    if is_exact_title(candidate_title, wanted_title):
        return 0
    return 1 if not title_version(candidate_title)[1] else 2


@dataclass
class TrackMatch:
    """The Spotify track chosen for a requested song (see ``resolve_spotify_match``)."""
    track_id: Optional[str] = None
    reason: Optional[str] = None   # why nothing was found, when track_id is None
    name: str = ""
    artist: str = ""
    exact: bool = False            # same title *and* version as requested


# --------------------------------------------------------------------------- #
# Playlist building
# --------------------------------------------------------------------------- #

@dataclass
class PlaylistBuilder:
    """Collects matching, de-duplicated songs into a Spotify playlist.

    ``sp`` is a spotipy client and ``genius`` a lyricsgenius client. They are
    only invoked by the ``from_*`` search methods, so the de-duplication logic
    (:meth:`register` / :meth:`add_song`) can be exercised in tests with light
    fakes.
    """

    sp: object
    genius: object
    searches: list[str]
    threshold: float
    playlist_id: Optional[str] = None
    track_ids: set = field(default_factory=set)
    seen_keys: set = field(default_factory=set)
    seen_fingerprints: set = field(default_factory=set)
    # Songs found in a lyrics DB but not placeable on Spotify (title/artist + reason).
    misses: list = field(default_factory=list)
    # Seams for the web UI (both optional -> CLI behavior is unchanged):
    #   on_event: called with a structured event dict for every notable step;
    #             when None, events fall back to printing to stdout.
    #   stop_flag: set to request a cooperative stop between songs/pages.
    on_event: Optional[Callable[[dict], None]] = None
    stop_flag: threading.Event = field(default_factory=threading.Event)
    # Current Genius backoff (seconds); grows on 429, resets on success.
    genius_backoff: float = 0.0
    # Optional persistent lyric cache (a LyricStore); None -> no caching.
    lyric_store: object = None
    # Cached Spotify user id (avoids an sp.me() call on every add).
    _user_id: Optional[str] = None
    # True when the last fetch failed transiently (error/429) rather than
    # authoritatively returning no lyrics -- so we don't cache it as "no lyrics".
    _last_fetch_error: bool = False
    # Why the last cached_lyrics() call came back empty, for the console:
    # "found", "none" (the song has no lyrics), "instrumental", "not_found"
    # (no source has the song), or "unchecked" (an error or refusal).
    lyrics_status: Optional[str] = None
    _genius_status: str = "unchecked"
    # Backup lyrics source used when Genius has no lyrics or refuses us:
    # ``(title, artist) -> text | "" (instrumental) | None (unknown)``, e.g.
    # ``lrclib.lookup_lyrics``. None -> Genius only.
    lyrics_fallback: Optional[Callable[[str, str], Optional[str]]] = None
    # Set once Genius refuses lyric requests (HTTP 403); it isn't asked again
    # for the rest of the run.
    genius_blocked: bool = False

    # -- progress + control seams ------------------------------------------ #
    def emit(self, kind: str, message: str = "", **data) -> None:
        """Report a step as a structured event (web UI) or a printed line (CLI)."""
        event = {"kind": kind, "message": message, **data}
        if self.on_event is not None:
            self.on_event(event)
        elif message:
            print(message)

    def request_stop(self) -> None:
        """Ask an in-progress run to stop at the next song/page boundary."""
        self.stop_flag.set()

    def should_stop(self) -> bool:
        return self.stop_flag.is_set()

    # -- de-duplication ---------------------------------------------------- #
    def is_new_song(
        self,
        track_id: Optional[str],
        title: str,
        artist: str,
        lyrics: Optional[str] = None,
    ) -> bool:
        """True if this song has not been seen before.

        A song is a duplicate if it matches an already-seen track on *any* of:
        Spotify track ID, normalized (title, artist), or lyric fingerprint.
        """
        if not track_id:
            return False
        if track_id in self.track_ids:
            return False
        if song_key(title, artist) in self.seen_keys:
            return False
        fingerprint = lyric_fingerprint(lyrics)
        if fingerprint is not None and fingerprint in self.seen_fingerprints:
            return False
        return True

    def register(
        self,
        track_id: Optional[str],
        title: str,
        artist: str,
        lyrics: Optional[str] = None,
    ) -> None:
        """Record a song as seen without adding it to the playlist (seeding)."""
        if track_id:
            self.track_ids.add(track_id)
        self.seen_keys.add(song_key(title, artist))
        fingerprint = lyric_fingerprint(lyrics)
        if fingerprint is not None:
            self.seen_fingerprints.add(fingerprint)

    def add_song(
        self,
        track_id: Optional[str],
        title: str,
        artist: str,
        lyrics: Optional[str] = None,
    ) -> bool:
        """Add a song to the playlist if it is new; return whether it was added."""
        if not self.is_new_song(track_id, title, artist, lyrics):
            self.emit("duplicate", "Skipping duplicate: {} - {}".format(title, artist),
                      title=title, artist=artist)
            return False
        self.register(track_id, title, artist, lyrics)
        try:
            if self._user_id is None:
                self._user_id = self.sp.me()["id"]  # fetched once, then reused
            self.sp.user_playlist_add_tracks(
                user=self._user_id,
                playlist_id=self.playlist_id,
                tracks=[track_id],
            )
            self.emit("added", "Added: {} - {}".format(title, artist),
                      title=title, artist=artist, track_id=track_id)
            return True
        except Exception:
            self.emit("error", "Error adding song to playlist :( {} - {}".format(title, artist),
                      title=title, artist=artist)
            return False

    # -- Genius rate-limit handling --------------------------------------- #
    @staticmethod
    def _is_rate_limited(exc: Exception) -> bool:
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 429:
            return True
        return "429" in str(exc)

    def _genius_cooldown(self) -> None:
        """Back off when Genius returns 429, pausing the run so the limit recovers.

        The delay grows on repeated 429s (capped) and the sleep is broken up so a
        Stop request is still honored promptly. `genius_backoff` resets to 0 on
        the next successful fetch.
        """
        self.genius_backoff = min(60.0, self.genius_backoff * 2 if self.genius_backoff else 10.0)
        self.emit("progress",
                  "Genius rate-limited (429) -- pausing {:.0f}s to recover".format(self.genius_backoff),
                  backoff=self.genius_backoff)
        waited = 0.0
        while waited < self.genius_backoff and not self.should_stop():
            time.sleep(0.5)
            waited += 0.5

    @staticmethod
    def _is_forbidden(exc: Exception) -> bool:
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 403:
            return True
        return "403" in str(exc)

    def _handle_genius_error(self, exc: Exception, context: str) -> None:
        """On 429 back off; on 403 stop asking Genius; otherwise surface the error."""
        if self._is_rate_limited(exc):
            self._genius_cooldown()
        elif self._is_forbidden(exc):
            if not self.genius_blocked:
                self.genius_blocked = True
                self.emit("error",
                          "Genius is refusing lyric requests (403). Not asking it again this run"
                          + ("; using LRCLIB instead." if self.lyrics_fallback else "."),
                          error="Forbidden")
        else:
            self.emit("error", "Error {} ({}: {})".format(context, type(exc).__name__, exc),
                      error=type(exc).__name__)

    def already_have(self, title: str, artist: str, track_id: Optional[str] = None) -> bool:
        """True if this song is already in the playlist (by track ID or title/artist).

        Checked before fetching lyrics so we skip known songs cheaply -- no cache
        lookup, no Genius call, no misleading "[MATCH] then Skipping" output. The
        lyric-fingerprint check still runs later in add_song as a final guard.
        """
        if track_id and track_id in self.track_ids:
            return True
        return song_key(title, artist) in self.seen_keys

    # -- lyric lookups (cache-aware) -------------------------------------- #
    def _lrclib_missed_recently(self, record: Optional[dict]) -> bool:
        """True if LRCLIB had nothing for this song within LRCLIB_RECHECK_DAYS."""
        missed = (record or {}).get("lrclib_miss_at")
        if missed is None:
            return False
        from datetime import datetime, timedelta, timezone
        if missed.tzinfo is None:
            missed = missed.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - missed < timedelta(days=LRCLIB_RECHECK_DAYS)

    def cached_lyrics(self, title: str, artist: str, url: Optional[str] = None) -> str:
        """Return a song's lyrics, using the persistent cache when available.

        On a cache hit, nothing is fetched. On a miss, asks Genius (via its
        search or the given lyric URL) unless Genius has refused us this run,
        then the backup source (LRCLIB) if Genius came up empty, and stores the
        result. "No lyrics" is cached only when every source gave a definite
        answer; a transient failure, or a Genius refusal, is NOT cached, so the
        song is retried later (and Genius gets another chance if it relents).
        When LRCLIB has nothing for such a song, that is noted, and LRCLIB isn't
        asked about it again for LRCLIB_RECHECK_DAYS.
        """
        key = "\x1f".join(song_key(title, artist))
        store = self.lyric_store
        record = store.get(key) if store is not None else None
        if record is not None and record.get("has_lyrics") is not None:
            self.emit("cache", "cache hit: {} - {}".format(title, artist),
                      title=title, artist=artist)
            self.lyrics_status = "found" if record.get("has_lyrics") else "none"
            return record.get("lyrics") or ""
        skip_lrclib = self._lrclib_missed_recently(record)

        lyrics, definite, status = "", True, "unchecked"
        if self.genius_blocked:
            definite = False
        else:
            lyrics = self.fetch_lyrics_by_url(url) if url else self.get_lyrics_from_genius(title, artist)
            definite = not self._last_fetch_error
            status = self._genius_status
        if not lyrics and self.lyrics_fallback is not None and skip_lrclib:
            if status != "none":
                status = "not_found"
            self.emit("cache", "LRCLIB had nothing recently, not asking again: {} - {}".format(
                title, artist), title=title, artist=artist)
        elif not lyrics and self.lyrics_fallback is not None:
            try:
                backup = self.lyrics_fallback(title, artist)
            except Exception as exc:  # noqa: BLE001 -- report, don't cache, keep going
                self.emit("error", "Error fetching lyrics from LRCLIB for {} - {} ({})".format(
                    title, artist, type(exc).__name__), error=type(exc).__name__)
                definite = False
                if status != "none":
                    status = "unchecked"
            else:
                if backup:
                    lyrics, definite, status = backup, True, "found"
                elif backup == "":
                    status = "instrumental"
                elif status != "none":
                    status = "not_found"
                elif backup is None and self.genius_blocked:
                    definite = False   # unknown to LRCLIB; Genius might know it later
                if backup is None and not definite and store is not None and hasattr(store, "note_lrclib_miss"):
                    store.note_lrclib_miss(key, title, artist)   # skip LRCLIB for a while

        if store is not None and definite:
            store.put({
                "song_key": key, "title": title, "artist": artist,
                "lyrics": lyrics, "has_lyrics": bool(lyrics),
            })
        self.lyrics_status = "found" if lyrics else status
        return lyrics

    def get_lyrics_from_genius(self, title: str, artist: str) -> str:
        try:
            song = self.genius.search_song(title, artist=artist, get_full_info=False)
        except Exception as exc:
            self._handle_genius_error(exc, "fetching lyrics for {} - {}".format(title, artist))
            self._last_fetch_error = True
            self._genius_status = "unchecked"
            return ""
        self._last_fetch_error = False
        self.genius_backoff = 0.0  # success -> stop backing off
        if song is None:
            self._genius_status = "not_found"
            return ""
        text = clean_genius_lyrics(song.lyrics)
        self._genius_status = "found" if text else "none"
        return text

    def fetch_lyrics_by_url(self, url: str) -> str:
        try:
            text = self.genius.lyrics(song_url=url)
        except Exception as exc:
            self._handle_genius_error(exc, "fetching lyrics from {}".format(url))
            self._last_fetch_error = True
            self._genius_status = "unchecked"
            return ""
        self._last_fetch_error = False
        self.genius_backoff = 0.0
        text = clean_genius_lyrics(text)
        self._genius_status = "found" if text else "none"   # the page exists, so the song does
        return text

    def resolve_spotify_track(
        self, title: str, artist: str
    ) -> tuple[Optional[str], Optional[str]]:
        """Spotify track ID for a song, as ``(track_id, None)`` or ``(None, reason)``.

        ``reason`` is ``"not_found"`` (Spotify returned nothing),
        ``"no_confident_match"`` (results, but none verified) or ``"search_error"``.
        See :meth:`resolve_spotify_match` for how the track is chosen.
        """
        match = self.resolve_spotify_match(title, artist)
        return match.track_id, match.reason

    def resolve_spotify_match(self, title: str, artist: str) -> TrackMatch:
        """Find the Spotify track for a requested song, preferring the exact version.

        Every candidate must pass :func:`is_confident_match` (same song, same
        artist). Among those, the exact version wins ("La La Land - Original Mix"
        over a re-work; plain "Only Human" over "Only Human - MPH Remix"), then a
        plain version, then any other version, which comes back with
        ``exact=False`` so callers can flag it.

        The first query keeps the version words, so Spotify returns that version.
        A plain title stops at the first query with a verified match, as before;
        a title that names a version keeps trying the looser queries until it
        finds that exact version, to keep calls (and rate-limit exposure) down.
        """
        norm_title, norm_artist = song_key(title, artist)
        full_title = normalize_text(title)
        queries = [
            "track:{} artist:{}".format(full_title, norm_artist) if norm_artist and full_title else None,
            "track:{} artist:{}".format(norm_title, norm_artist) if norm_artist else None,
            "{} {}".format(title, artist).strip(),
            norm_title or title,
        ]
        wants_version = bool(title_version(title)[1])

        best, best_key, saw_any_results, tried = None, (3, 0), False, set()
        for query in queries:
            if not query or query in tried:
                continue
            tried.add(query)
            try:
                result = self.sp.search(q=query, type="track", limit=10)
            except Exception:
                self.emit("error", "Error searching Spotify for {} - {}".format(title, artist))
                return TrackMatch(reason="search_error")
            items = result["tracks"]["items"]
            if items:
                saw_any_results = True
            for item in items:
                name = item.get("name")
                found_artist = (item.get("artists") or [{}])[0].get("name")
                if not is_confident_match(name, found_artist, title, artist):
                    continue
                # Ties go to fewer credited artists: an original usually credits only
                # its artist, while a re-work with the same title adds the remixers.
                key = (match_rank(name, title), len(item.get("artists") or []))
                if key < best_key:
                    best, best_key = (item.get("id"), name or "", found_artist or ""), key
            if best_key[0] == 0 or (best is not None and not wants_version):
                break

        if best is None:
            return TrackMatch(reason="no_confident_match" if saw_any_results else "not_found")
        track_id, name, found_artist = best
        return TrackMatch(track_id=track_id, name=name, artist=found_artist, exact=best_key[0] == 0)

    # -- match evaluation (with visible QA output) ------------------------- #
    def evaluate_match(self, title: str, artist: str, lyrics: Optional[str]) -> bool:
        """Score a song against the search terms and print the result; return whether it matches.

        Restores the per-song visibility the original script had, so you can
        watch the threshold decisions during a run. The scoring itself lives in
        the pure ``match_percentage`` / ``is_match`` helpers.
        """
        pct = match_percentage(lyrics, self.searches)
        matched = is_match(lyrics, self.searches, self.threshold)
        if not normalize_text(lyrics):
            verdict = _EMPTY_VERDICTS.get(self.lyrics_status, "no lyrics")
        elif matched:
            verdict = "MATCH"
        else:
            verdict = "below"
        self.emit(
            "evaluate",
            "  {:6.2f}% / {:.2f}% threshold  [{}]  {} - {}".format(
                pct, self.threshold, verdict, title, artist),
            title=title, artist=artist, match_pct=pct,
            threshold=self.threshold, verdict=verdict,
        )
        return matched

    # -- search engines ---------------------------------------------------- #
    def from_saved_lyrics(self) -> None:
        """Search the lyric cache: every saved song, scored against all the terms.

        No Genius or LRCLIB requests at all -- only Spotify, to place matches
        that don't have a remembered track yet (the track found is saved back
        so the next search skips that lookup). Strongest matches go first.
        """
        store = self.lyric_store
        if store is None or not hasattr(store, "songs_mentioning"):
            self.emit("search", "No lyric cache connected -- skipping saved lyrics", engine="saved")
            return
        candidates = store.songs_mentioning(self.searches)
        self.emit("search", "Searching your saved lyrics ({} possible songs)".format(len(candidates)),
                  engine="saved", candidates=len(candidates))
        scored = sorted(((match_percentage(r["lyrics"], self.searches), r) for r in candidates),
                        key=lambda pair: -pair[0])
        for _pct, record in scored:
            if self.should_stop():
                break
            title, artist, track_id = record["title"], record["artist"], record.get("spotify_id")
            if self.already_have(title, artist, track_id):
                self.emit("duplicate", "Skipping duplicate: {} - {}".format(title, artist),
                          title=title, artist=artist)
                continue
            if not self.evaluate_match(title, artist, record["lyrics"]):
                break   # sorted by score, so nothing after this clears the threshold
            if not track_id:
                track_id, reason = self.resolve_spotify_track(title, artist)
                if track_id is None:
                    self.record_miss(title, artist, reason)
                    continue
                store.remember_track(record["song_key"], track_id)
            self.add_song(track_id, title, artist, lyrics=record["lyrics"])
        self.emit("progress", "Playlist size so far: {}".format(len(self.track_ids)),
                  playlist_size=len(self.track_ids))

    def from_list(self, entries: Iterable[tuple[str, str]]) -> None:
        """Check the lyrics of songs you list yourself, as ``(title, artist)`` pairs.

        For a list pasted into the app (e.g. a Spotify title search copied over
        from the Track list). Each song goes through the same lyric lookup and
        threshold as the other engines; matches are placed on the playlist.
        """
        entries = list(entries)
        self.emit("search", "Checking {} song(s) from your list".format(len(entries)), engine="list")
        for title, artist in entries:
            if self.should_stop():
                break
            if self.already_have(title, artist):
                self.emit("duplicate", "Skipping duplicate: {} - {}".format(title, artist),
                          title=title, artist=artist)
                continue
            lyrics = self.cached_lyrics(title, artist)
            if not self.evaluate_match(title, artist, lyrics):
                continue
            track_id, reason = self.resolve_spotify_track(title, artist)
            if track_id is None:
                self.record_miss(title, artist, reason)
                continue
            self.add_song(track_id, title, artist, lyrics=lyrics)
        self.emit("progress", "Playlist size so far: {}".format(len(self.track_ids)),
                  playlist_size=len(self.track_ids))

    def from_genius(self, main_search: str, start_page: int = 1) -> None:
        """Use Genius as the discovery engine, matching on its lyrics."""
        self.emit("search", "Searching Genius for '{}'".format(main_search), engine="genius")
        page = start_page
        while True:
            if self.should_stop():
                break
            try:
                response = self.genius.search_songs(main_search, per_page=5, page=page)
            except Exception as exc:
                if self._is_rate_limited(exc):
                    self._genius_cooldown()
                    continue  # retry the same page after backing off
                self.emit("error", "Error searching Genius on page {} ({}: {})".format(
                    page, type(exc).__name__, exc))
                break
            self.genius_backoff = 0.0
            hits = response.get("hits", [])
            if not hits:
                break
            for hit in hits:
                if self.should_stop():
                    break
                result = hit["result"]
                title = result["title"]
                artist = result["primary_artist"].get("name")
                if self.already_have(title, artist):
                    self.emit("duplicate", "Skipping duplicate: {} - {}".format(title, artist),
                              title=title, artist=artist)
                    continue
                lyrics = self.cached_lyrics(title, artist, url=result["url"])
                if (not lyrics and self.genius_blocked and self.lyrics_status == "not_found"
                        and result.get("lyrics_state") == "complete"):
                    # Genius has the full lyrics; it just won't serve them to this app.
                    self.lyrics_status = "genius_only"
                if not self.evaluate_match(title, artist, lyrics):
                    continue
                track_id, reason = self.resolve_spotify_track(title, artist)
                if track_id is None:
                    self.record_miss(title, artist, reason)
                    continue
                self.add_song(track_id, title, artist, lyrics=lyrics)
            if self.should_stop():
                break
            page += 1
            self.emit("progress", "Genius page now {}".format(page), page=page)
        self.emit("progress", "Playlist size so far: {}".format(len(self.track_ids)),
                  playlist_size=len(self.track_ids))

    # -- miss tracking ----------------------------------------------------- #
    def record_miss(self, title: str, artist: str, reason: Optional[str]) -> None:
        """Record a lyric-matched song we could not place on Spotify."""
        self.misses.append({"title": title, "artist": artist, "reason": reason})
        self.emit("miss", "Could not place on Spotify ({}): {} - {}".format(reason, title, artist),
                  title=title, artist=artist, reason=reason)

    def report_misses(self) -> None:
        """Report songs that matched the lyrics but never reached the playlist."""
        if not self.misses:
            self.emit("summary", "\nNo missed songs -- every lyric match was placed on Spotify.",
                      miss_count=0)
            return
        self.emit("summary",
                  "\n{} lyric match(es) could not be added to the playlist:".format(len(self.misses)),
                  miss_count=len(self.misses))
        for miss in self.misses:
            self.emit("summary", "  [{}] {} - {}".format(miss["reason"], miss["title"], miss["artist"]),
                      title=miss["title"], artist=miss["artist"], reason=miss["reason"])


# --------------------------------------------------------------------------- #
# Spotify / playlist plumbing (network side, not unit tested)
# --------------------------------------------------------------------------- #

def build_spotify_client():
    """Authenticate against Spotify. Imported lazily so the module stays import-safe."""
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    print("Authenticating with Spotify")
    # Private playlists need the -private scopes (to create them, and to find
    # them again by name). Changing scopes makes Spotify ask to log in once more.
    scope = "playlist-modify-public playlist-modify-private playlist-read-private"
    # requests_timeout bounds any single call (no indefinite hangs); retries
    # kept modest so a rate-limited call doesn't block Stop for too long.
    return spotipy.Spotify(
        auth_manager=SpotifyOAuth(show_dialog=True, scope=scope, cache_path="cache.txt"),
        requests_timeout=10,
        retries=2,
    )


def build_genius_client():
    import lyricsgenius

    token = os.environ.get("GENIUS_TOKEN")
    if not token:
        raise SystemExit("GENIUS_TOKEN environment variable is not set.")
    # sleep_time paces requests to stay under Genius' rate limit (the biggest
    # lever against 429s); tune via GENIUS_SLEEP. retries kept low so we don't
    # amplify a 429 -- the builder's own cooldown handles throttling instead.
    sleep_time = float(os.environ.get("GENIUS_SLEEP", "1.0"))
    return lyricsgenius.Genius(
        token, remove_section_headers=True, verbose=False,
        retries=1, timeout=10, sleep_time=sleep_time,
    )


def _seed_from_playlist_tracks(sp, builder: "PlaylistBuilder", playlist_id: str) -> None:
    """Record the tracks already in a playlist so we don't re-add them (every page, not just 100)."""
    page = sp.playlist_tracks(playlist_id)
    while page:
        for item in page.get("items") or []:
            track = item.get("track") or {}
            artists = track.get("artists") or [{}]
            builder.register(track.get("id"), track.get("name", ""), artists[0].get("name", ""))
        page = sp.next(page) if page.get("next") else None


PLAYLIST_DESCRIPTION = "just the bangers"   # on every playlist the app creates


def resolve_playlist(sp, builder: "PlaylistBuilder", args) -> str:
    """Find or create the target playlist and seed its existing tracks."""
    if args.playlistId:
        try:
            sp.playlist_tracks(args.playlistId)
            print("Using existing playlist {}".format(args.playlistId))
            _seed_from_playlist_tracks(sp, builder, args.playlistId)
            return args.playlistId
        except Exception:
            print("Could not find playlist {}; creating one instead".format(args.playlistId))

    title = args.title or args.query
    # Reuse a playlist of yours with the same name if there is one (public or private).
    existing = find_own_playlist(sp, title)
    if existing is not None:
        print("Playlist '{}' already exists -- adding to it".format(title))
        _seed_from_playlist_tracks(sp, builder, existing)
        return existing

    print("Creating playlist '{}' for search term '{}'".format(title, args.query))
    response = sp.user_playlist_create(
        sp.me()["id"],
        title,
        public=False,
        description=PLAYLIST_DESCRIPTION,
    )
    return response["id"]


def find_own_playlist(sp, name: str) -> Optional[str]:
    """The id of a playlist *you own* named ``name`` (public or private), or None.

    Looks through all of your playlists, not just the first page of 50, and
    skips ones you only follow (they can't be added to).
    """
    me = sp.me()["id"]
    offset = 0
    while True:
        page = sp.current_user_playlists(limit=50, offset=offset)
        items = page.get("items") or []
        for playlist in items:
            if playlist and playlist.get("name") == name and \
                    (playlist.get("owner") or {}).get("id") == me:
                return playlist["id"]
        if not items or not page.get("next"):
            return None
        offset += len(items)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--query", "-q", required=True, help="Search term for your playlist")
    parser.add_argument("--matches", "-m", nargs="*", help="Additional terms to match on")
    parser.add_argument("--title", "-t", help="Title of your playlist")
    parser.add_argument("--playlistId", "-p", help="Existing Spotify playlist ID to add to")
    parser.add_argument(
        "--bangerThreshold", "-bt", default=3.0, type=float,
        help="Min percent of lyric text the term must occupy to count as a match",
    )
    parser.add_argument("--saved", default="True",
                        help="Search your saved lyrics first (needs DATABASE_URL)")
    parser.add_argument("--songs", metavar="FILE",
                        help='Also check the lyrics of the songs in FILE ("Title - Artist" per line)')
    parser.add_argument("--genius", "-g", default="True",
                        help="Discover songs via Genius search (matches lyrics, not just titles)")
    parser.add_argument(
        "--geniusPage", "-gp", default=1, type=int,
        help="Starting Genius search page (for resuming an interrupted run)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    args = build_parser().parse_args(argv)

    searches = assemble_terms(args.query, args.matches)
    print("Using searches: {}".format(searches))

    sp = build_spotify_client()
    genius = build_genius_client()

    from lyric_store import build_lyric_store
    import lrclib
    store = build_lyric_store()  # Postgres if DATABASE_URL is set, else None
    if store is not None:
        print("Lyric cache: connected")

    builder = PlaylistBuilder(
        sp=sp,
        genius=genius,
        searches=searches,
        threshold=args.bangerThreshold,
        lyric_store=store,
        lyrics_fallback=lrclib.lookup_lyrics,
    )

    builder.playlist_id = resolve_playlist(sp, builder, args)

    if args.saved == "True":
        builder.from_saved_lyrics()   # all terms at once; no lyric requests
    if args.songs:
        from tracklist import parse_tracklist   # here, to avoid a circular import
        with open(args.songs, encoding="utf-8") as handle:
            builder.from_list(parse_tracklist(handle.read()))
    # Discover candidates for every term; matching still uses the whole set.
    for term in searches:
        if args.genius == "True":
            builder.from_genius(term, start_page=args.geniusPage)

    builder.report_misses()
    print("Done. Songs in playlist: {}".format(len(builder.track_ids)))


if __name__ == "__main__":
    main()
