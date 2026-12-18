"""Local web UI for the playlist generator (v1).

Runs the pipeline in-process on a background thread, streams its progress events
to the browser (polled via /api/events), embeds a Spotify player for the
resulting playlist, and exposes a Stop button.

Designed as the on-ramp to a hosted version: the pieces that would change when
hosting (who Spotify authenticates as, and how the run executes) are isolated
behind `Manager.executor` and the client factories, so hosting swaps those
without touching the console/player/stop plumbing.

Run it:
    uvicorn app:app --reload --port 8000
    # then open http://127.0.0.1:8000
"""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

import lrclib
import tempo_store
import reorder
import tracklist

HERE = Path(__file__).parent


# --------------------------------------------------------------------------- #
# Run state
# --------------------------------------------------------------------------- #

class RunParams(BaseModel):
    query: str
    title: Optional[str] = None
    threshold: float = 3.0
    saved: bool = True      # search the lyric cache first (no lyric requests)
    genius: bool = True     # Genius as a discovery engine; lyrics always use Genius
    matches: Optional[List[str]] = None
    songs: Optional[str] = None   # songs to check, one "Title - Artist" per line


class TracklistParams(BaseModel):
    text: str                     # one track per line, "Title - Artist"
    title: Optional[str] = None   # name of the playlist to create
    dry_run: bool = False         # look the tracks up but create nothing
    known: Optional[Dict[str, str]] = None   # line -> track id, from a loaded playlist


class ReorderParams(BaseModel):
    text: str                                # one track per line, "Title - Artist"
    known: Optional[Dict[str, str]] = None   # line -> track id, from a loaded playlist
    tempos: Optional[Dict[str, float]] = None   # line -> BPM the user typed in
    keys: Optional[Dict[str, str]] = None       # line -> key the user typed in ("8A", "A minor"...)


class PlaylistLink(BaseModel):
    link: str


class SpotifySearchParams(BaseModel):
    query: str   # words to find in song titles


class TableParams(BaseModel):
    link: str                                   # a Spotify playlist link
    tempos: Optional[Dict[str, float]] = None   # line -> BPM the user typed in
    keys: Optional[Dict[str, str]] = None       # line -> key the user typed in


class Run:
    """A single playlist-building run and its collected progress events."""

    def __init__(self, run_id: str, params: BaseModel):
        self.id = run_id
        self.params = params
        self.events: List[dict] = []
        self.status = "running"  # running | complete | stopped | error
        self.playlist_id: Optional[str] = None
        self.stop_flag = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def emit(self, event: dict) -> None:
        """on_event sink: append a structured event (thread-safe)."""
        with self._lock:
            self.events.append(event)

    def should_stop(self) -> bool:
        return self.stop_flag.is_set()

    def slice(self, cursor: int) -> List[dict]:
        with self._lock:
            return self.events[cursor:]


def default_executor(run: Run) -> None:
    """Real execution: build clients, resolve the playlist, run the engines.

    Imported lazily so the web app (and its tests) load without spotipy/genius.
    """
    from generate_playlist import (
        PlaylistBuilder, assemble_terms, build_spotify_client, build_genius_client,
        resolve_playlist,
    )
    from lyric_store import build_lyric_store

    p = run.params
    searches = assemble_terms(p.query, p.matches)  # comma-separated query supported
    sp = build_spotify_client()
    genius = build_genius_client()
    store = build_lyric_store()  # Postgres if DATABASE_URL is set, else None

    builder = PlaylistBuilder(
        sp=sp, genius=genius, searches=searches, threshold=p.threshold,
        on_event=run.emit, stop_flag=run.stop_flag, lyric_store=store,
        lyrics_fallback=lrclib.lookup_lyrics,
    )
    args = SimpleNamespace(playlistId=None, title=p.title, query=p.query)
    builder.playlist_id = resolve_playlist(sp, builder, args)
    run.playlist_id = builder.playlist_id
    # track_count reflects songs already in the playlist (seeded) -> lets the UI
    # mount the player immediately when re-running against a non-empty playlist.
    run.emit({"kind": "playlist", "message": "Playlist ready.",
              "playlist_id": builder.playlist_id, "track_count": len(builder.track_ids)})

    if p.saved:
        builder.from_saved_lyrics()   # all terms at once; no lyric requests
    songs = tracklist.parse_tracklist(p.songs or "")
    if songs:
        builder.from_list(songs)      # the user's own list, before any Genius search
    # Discover candidates for every term; matching still uses the whole set.
    for term in searches:
        if p.genius:
            builder.from_genius(term)
    builder.report_misses()


def _spotify_client():
    """Spotify client for list runs; a seam so tests can swap in a fake."""
    from generate_playlist import build_spotify_client

    return build_spotify_client()


def tracklist_executor(run: Run) -> None:
    """Look up a pasted track list and write it to a new playlist, in order."""
    p = run.params

    def emit(kind: str, message: str, **data) -> None:
        run.emit({"kind": kind, "message": message, **data})

    summary = tracklist.run(
        _spotify_client(), p.text, title=p.title, dry_run=p.dry_run,
        emit=emit, should_stop=run.should_stop, known=p.known,
    )
    run.playlist_id = summary["playlist_id"]


# Every tempo answer so far (see reorder.lookup), so reordering again after
# typing in a missing tempo doesn't ask the services about every track twice.
_tempo_cache: dict = {}


def _tempo_store():
    """Saved tempo lookups (Postgres when DATABASE_URL is set); a seam tests replace."""
    return tempo_store.build_tempo_store()


def _tempos_for(run: Run, tracks: list, emit):
    """Saved lookups first, then the services and preview clips; saves what's new.

    Returns ``(recco, gsb, clips, api_key)``, or None if the run was stopped.
    """
    api_key = os.environ.get("GETSONGBPM_API_KEY")
    store = _tempo_store()
    loaded = tempo_store.preload(store, tracks, _tempo_cache)
    emit("search", "\nGetting tempos (the first time takes about a second per track)...")
    try:
        recco, gsb = reorder.lookup(tracks, api_key, log=lambda message: emit("error", message),
                                    progress=lambda message: emit("search", message),
                                    should_stop=run.should_stop, cache=_tempo_cache)
        if run.should_stop():
            return
        clips = reorder.measure_missing(
            tracks, recco, gsb, log=lambda message: emit("error", message),
            progress=lambda message: emit("search", message),
            should_stop=run.should_stop, cache=_tempo_cache)
    finally:
        try:
            tempo_store.save_new(store, _tempo_cache, loaded)   # keep what was found, even if stopped
        except Exception as exc:  # noqa: BLE001 -- saving is a bonus; don't fail the reorder
            emit("error", "Couldn't save tempo lookups ({})".format(type(exc).__name__))
    if run.should_stop():
        return None
    return recco, gsb, clips, api_key


def spotify_search_executor(run: Run) -> None:
    """Spotify title search -> the "Replay scratch" playlist -> the Track list box.

    The final "loaded" event carries the playlist's tracks for the box, like
    Load tracks; the "playlist" event lets the player show the scratch playlist.
    """
    p = run.params

    def emit(kind: str, message: str, **data) -> None:
        run.emit({"kind": kind, "message": message, **data})

    playlist_id, name, tracks = tracklist.search_to_scratch(
        _spotify_client(), p.query.strip(), emit=emit, should_stop=run.should_stop)
    if playlist_id is None:
        return
    run.playlist_id = playlist_id
    emit("playlist", "Playlist ready.", playlist_id=playlist_id, track_count=len(tracks))
    emit("loaded", 'The box now has the {} track(s) from "{}".'.format(len(tracks), name),
         name=name, tracks=tracks)


def table_executor(run: Run) -> None:
    """A playlist's tracks in order with BPM and Camelot key, as copyable text.

    Changes nothing on Spotify. The final "table" event carries the rows and the
    plain-text table; tempos/keys the user typed in are used and labelled.
    """
    p = run.params

    def emit(kind: str, message: str, **data) -> None:
        run.emit({"kind": kind, "message": message, **data})

    name, tracks = tracklist.fetch_playlist(_spotify_client(), tracklist.parse_playlist_id(p.link))
    emit("search", 'Getting BPM and key for {} track(s) from "{}"...'.format(len(tracks), name))
    found = _tempos_for(run, tracks, emit)
    if found is None:
        return
    recco, gsb, clips, _api_key = found
    rows = reorder.table_rows(tracks, recco, gsb, clips, tempos=p.tempos, keys=p.keys)
    missing_key = sum(r["key"] == "?" for r in rows)
    emit("table", '\nBPM and key for "{}": {} track(s), {} without a key.'.format(
        name, len(rows), missing_key),
         name=name, rows=rows, text="\n".join(reorder.format_table(rows)))


def reorder_executor(run: Run) -> None:
    """Look a track list up, get tempos, and emit the list in its new order.

    Changes nothing on Spotify. The final "reorder" event carries the new text
    for the Track list box and the tracks that still need a tempo from the user.
    """
    p = run.params

    def emit(kind: str, message: str, **data) -> None:
        run.emit({"kind": kind, "message": message, **data})

    entries = tracklist.parse_tracklist(p.text)
    emit("search", "Looking up {} track(s) on Spotify...".format(len(entries)))
    resolved, skipped = tracklist.resolve_tracklist(
        _spotify_client(), entries, emit=emit, should_stop=run.should_stop, known=p.known)
    if run.should_stop():
        return
    tracks = [{"line": label, "id": track_id} for track_id, label in resolved]

    found = _tempos_for(run, tracks, emit)
    if found is None:
        return
    recco, gsb, clips, api_key = found

    for line, text in (p.keys or {}).items():
        if text.strip() and reorder.parse_key(text) is None:
            emit("error", "Couldn't read the key '{}' for {} -- try 8A, A minor or Am.".format(
                text, line))
    ordered, unplaced = reorder.plan(tracks, recco, gsb, overrides=p.tempos, clips=clips,
                                     key_overrides=p.keys)
    reorder.report(ordered, unplaced, cross_checked=bool(api_key), paste=False,
                   log=lambda message: emit("tempo", message))

    lines = reorder.paste_lines(ordered, unplaced)
    not_found = [miss["line"] for miss in skipped if miss["reason"] != "duplicate"]
    if not_found:
        lines += ["# Not found on Spotify"] + not_found
    emit("reorder", "\nThe track list box now holds the new order.",
         text="\n".join(lines),
         known={track["line"]: track["id"] for track in tracks},
         needs=[{"line": e.line, "flag": e.flag, "readings": [round(r) for r in e.readings]}
                for e in ordered + unplaced if e.flag],
         no_key=[e.line for e in ordered + unplaced if e.key is None],
         typed_keys={e.line: reorder.camelot(e.key, e.mode) for e in ordered + unplaced
                     if e.key_yours})


def _run_thread(run: Run, executor) -> None:
    try:
        executor(run)
        run.status = "stopped" if run.should_stop() else "complete"
        run.emit({"kind": "done", "message": "Stopped." if run.should_stop() else "Done.",
                  "status": run.status})
    except Exception as exc:  # noqa: BLE001 -- surface any failure to the console
        run.status = "error"
        run.emit({"kind": "error", "message": "Run failed: {}".format(exc)})
        run.emit({"kind": "done", "message": "Ended with error.", "status": "error"})


class Manager:
    """Owns the single active run (local, single-user)."""

    def __init__(self):
        self.run: Optional[Run] = None
        self.executor = default_executor  # swappable (tests, hosting)

    def start(self, params: BaseModel, executor=None) -> Run:
        if self.run is not None and self.run.status == "running":
            raise HTTPException(status_code=409, detail="A run is already in progress.")
        run = Run(uuid.uuid4().hex, params)
        run.thread = threading.Thread(
            target=_run_thread, args=(run, executor or self.executor), daemon=True)
        self.run = run
        run.thread.start()
        return run

    def stop(self) -> bool:
        if self.run is None or self.run.status != "running":
            return False
        self.run.stop_flag.set()
        return True


manager = Manager()


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

app = FastAPI(title="Playlist Generator")
app.state.manager = manager


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.post("/api/run")
def start_run(params: RunParams):
    run = manager.start(params)
    return {"run_id": run.id, "status": run.status}


@app.post("/api/tracklist")
def start_tracklist(params: TracklistParams):
    if not tracklist.parse_tracklist(params.text):
        raise HTTPException(status_code=400, detail="The track list is empty.")
    if not params.dry_run and not (params.title or "").strip():
        raise HTTPException(status_code=400, detail="Give the playlist a title.")
    run = manager.start(params, executor=tracklist_executor)
    return {"run_id": run.id, "status": run.status}


@app.post("/api/reorder")
def start_reorder(params: ReorderParams):
    if not tracklist.parse_tracklist(params.text):
        raise HTTPException(status_code=400, detail="The track list is empty.")
    run = manager.start(params, executor=reorder_executor)
    return {"run_id": run.id, "status": run.status}


@app.post("/api/playlist-table")
def start_playlist_table(params: TableParams):
    if tracklist.parse_playlist_id(params.link) is None:
        raise HTTPException(status_code=400, detail="That doesn't look like a Spotify playlist link.")
    run = manager.start(params, executor=table_executor)
    return {"run_id": run.id, "status": run.status}


@app.post("/api/spotify-search")
def start_spotify_search(params: SpotifySearchParams):
    if not params.query.strip():
        raise HTTPException(status_code=400, detail="Type something to search for.")
    run = manager.start(params, executor=spotify_search_executor)
    return {"run_id": run.id, "status": run.status}


@app.post("/api/playlist-tracks")
def playlist_tracks(params: PlaylistLink):
    """Read an existing playlist's tracks, in order, for the Track list box."""
    playlist_id = tracklist.parse_playlist_id(params.link)
    if playlist_id is None:
        raise HTTPException(status_code=400, detail="That doesn't look like a Spotify playlist link.")
    try:
        name, tracks = tracklist.fetch_playlist(_spotify_client(), playlist_id)
    except Exception as exc:  # noqa: BLE001 -- report whatever Spotify said
        raise HTTPException(
            status_code=502,
            detail="Spotify wouldn't return that playlist ({}). "
                   "Private playlists can't be read yet.".format(type(exc).__name__),
        )
    return {"playlist_id": playlist_id, "name": name, "tracks": tracks}


@app.post("/api/stop")
def stop_run():
    return {"stopped": manager.stop()}


@app.get("/api/events")
def get_events(cursor: int = 0):
    run = manager.run
    if run is None:
        return {"events": [], "cursor": 0, "status": "idle", "playlist_id": None}
    events = run.slice(cursor)
    return {
        "events": events,
        "cursor": cursor + len(events),
        "status": run.status,
        "playlist_id": run.playlist_id,
    }
