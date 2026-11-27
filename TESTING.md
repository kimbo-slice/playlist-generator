# Testing

How this project is tested today, in plain language, and what's still open.
The to-do to review it lives in [ROADMAP.md](ROADMAP.md).

Run the suite:

    python3 -m unittest discover -s tests

## What the tests are

258 tests in 18 files, of three kinds.

### 1. Pure logic -- no outside services at all (~95 tests)

Give a function an input, check the output.

- **Matching and de-duplication** (`test_matching.py`, 41): the 3% math, curly
  apostrophes, "is this the same song" across remasters and features.
- **Ordering math** (`test_vibe_order.py`, 22): tempo gaps, the circle of fifths,
  half and double time.
- **Reorder details** (`test_reorder.py`, 32): picking a tempo when sources
  disagree, reading typed keys, the BPM + key table.
- **Cache migration planning** (`test_migrate.py`, 5).

### 2. Real code, stand-in services (~130 tests)

The app's code runs for real, but Spotify, Genius, LRCLIB, ReccoBeats,
GetSongBPM, Deezer and the database are replaced by small fakes that give canned
answers. For example, a fake Genius that always refuses checks the "ask once,
then switch to LRCLIB" behavior.

| File | Tests | Covers |
|---|---|---|
| `test_lrclib.py` | 35 | LRCLIB backup, Genius refusals, "not found" labels |
| `test_tracklist.py` | 24 | Track list -> playlist |
| `test_tempo_sources.py` | 18 | Reading ReccoBeats / GetSongBPM answers |
| `test_resolver.py` | 14 | Finding a Genius song on Spotify |
| `test_audio_analysis.py` | 10 | Preview-clip tempo (no real downloads) |
| `test_saved_lyrics.py` | 8 | Searching saved lyrics |
| `test_cache.py` | 6 | The lyric cache |
| `test_playlists.py` | 6 | Private playlists, reusing one you already have |
| `test_tempo_store.py` | 4 | Saved tempo lookups |
| `test_pipeline.py` | 4 | Full lyric-search runs, end to end |

### 3. The web app's endpoints (~30 tests)

Requests go to the real server code (Start, Stop, events, track list, reorder,
the BPM + key table), with the same fake services behind them:
`test_app.py`, `test_seams.py`, `test_app_tracklist.py`, `test_app_reorder.py`.

## What they don't cover

- **Whether the real services still behave like the fakes.** If Genius changes
  its site (as with the 403s in November 2026), the tests keep passing. A fake
  can only answer the way it was written to.
- **The page itself.** Buttons, panels and copy-to-clipboard have no automated
  tests. They're checked by hand in a browser against a separate copy of the app.
- **The real database code.** Tests use in-memory stand-ins; the Postgres code
  runs only in live checks and real use.
- **Real audio accuracy.** Tempo-from-clip and key-detection quality come from
  separate live measurements (see [CHANGELOG.md](CHANGELOG.md)), not the suite.

## Staying offline

The tests are designed never to contact a real service, because an earlier test
suite got this project rate limited. Nothing in the repo *enforces* that yet:
when Claude runs the suite it adds a temporary network cut-off, so any attempt to
go online fails instead of reaching a server. Twice that cut-off caught a test
about to reach something real (a preview-clip download; the real database), and
both were fixed before shipping. A plain run like the command above has no
cut-off.

## Live checks

When real answers are needed, they come from small one-off scripts run against
the real services -- dozens to a few hundred paced requests, never part of the
suite. Those produced the measurements in the changelog (LRCLIB coverage, the
apostrophe fix, clip tempo and key accuracy).

## Open questions

- Should anything ever check the real services -- e.g. a tiny opt-in check, run
  by hand, that confirms Genius, LRCLIB and the others still respond as expected?
- Should the page's buttons get automated tests, or are hand checks enough for a
  personal tool?
- Should the offline cut-off become a permanent part of the suite?
