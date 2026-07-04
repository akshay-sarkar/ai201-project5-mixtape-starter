# Mixtape Bug Hunt — Submission

## AI Usage

*(This section is finalized in Milestone 4, after all bugs are fixed — see bottom of the investigation for the final version. Draft notes kept during work below.)*

## Codebase Map

### Main files and their roles

**`app.py`** — Flask application factory (`create_app`). Instantiates the shared `db = SQLAlchemy()` object, loads config (DB URI, secret key), registers the four blueprints (`songs`, `playlists`, `users`, `feed`), and calls `db.create_all()`. This is the single entry point; nothing else builds the Flask app.

**`models.py`** — All SQLAlchemy models: `User`, `Tag`, `Song`, `ListeningEvent`, `Rating`, `Playlist`, `Notification`, plus three association tables (`friendships`, `song_tags`, `playlist_entries`). Notable details:
- `friendships` is a symmetric self-referential many-to-many on `User` (friendship rows are inserted in both directions by the seed script).
- `playlist_entries` is the join table between `Playlist` and `Song`, and it is *not* a plain many-to-many — it carries extra columns (`position`, `added_by`, `added_at`). Position is what gives a playlist an explicit song order instead of relying on insertion order.
- `Rating` has a unique constraint on `(user_id, song_id)` — one rating per user per song, updated in place on re-rating.
- Every model has a `to_dict()` used directly as the JSON representation returned by routes.

**`routes/`** — Thin HTTP layer, one blueprint per resource (`songs.py`, `playlists.py`, `users.py`, `feed.py`). Every route: parses request args/JSON, calls exactly one service function, and wraps the result in `jsonify(...)`, catching `ValueError` from the service layer and turning it into a 400/404 JSON error. No business logic lives in `routes/` — this is a consistent pattern across all four files.

**`services/`** — All business logic:
- `streak_service.py` — `record_listening_event()` creates a `ListeningEvent` and calls `update_listening_streak()`, which increments/resets `User.listening_streak` based on the gap between `last_listened_at` and `now`.
- `feed_service.py` — `get_friends_listening_now()` (recent-window feed) and `get_activity_feed()` (last-N feed, no time filter) — both query `ListeningEvent` restricted to the current user's `friends`.
- `search_service.py` — `search_songs()` does a case-insensitive `ilike` match against `Song.title`/`Song.artist`; `get_song()` fetches one song by id.
- `notification_service.py` — `create_notification()` is the single low-level constructor; `add_to_playlist()` and `rate_song()` are the two "user action" entry points that are supposed to call it when the action affects another user's song; `get_notifications()` / `mark_as_read()` handle retrieval.
- `playlist_service.py` — `create_playlist()`, `get_playlist()`, `get_playlist_songs()` (position-ordered), `get_user_playlists()`.

**`seed_data.py`** — Populates a fresh DB with 5 users (with friendships), 25 songs (with 0/1/3+ tags — deliberately structured to expose the search-duplicate issue), 3 playlists, a mix of very-recent (10–20 min ago) and older (2–58 hours ago) listening events, and one working "song added to playlist" notification (to show the correct pattern for Issue #4).

**`tests/`** — `test_streaks.py`, `test_search.py`, `test_playlists.py`. These are pre-written and already encode the expected (fixed) behavior — several fail out of the box, which is intentional; they are effectively regression tests for three of the five issues. There is no `test_feed.py` or `test_notifications.py` in the starter.

### Pattern I noticed

Every route delegates immediately to a same-named or clearly-named service function and does no business logic itself; all logic and all DB queries live in `services/`. Service functions consistently: (1) load the referenced row(s) with `db.session.get(...)`, (2) raise `ValueError` with a descriptive message if not found (routes translate this to a 404/400), (3) mutate/query, (4) `db.session.commit()`, (5) return either a model instance (for internal reuse, e.g. `rate_song` returns a `Rating`) or a plain `dict`/`list[dict]` (for anything returned straight from a route). Timestamps are stored as UTC via `datetime.now(timezone.utc)`, though SQLite silently drops the tzinfo on write/read (confirmed while investigating Issue #2 — see RCA below), so anything comparing `user.last_listened_at`/`ListeningEvent.listened_at` against a fresh `datetime.now(timezone.utc)` has to re-attach `tzinfo=utc` before doing Python-side arithmetic, which `update_listening_streak()` already does correctly.

### Data flow — a user adds a friend's song to a playlist (notification path)

1. Client sends `POST /playlists/<playlist_id>/songs` with `{song_id, added_by}` → `routes/playlists.py:add_song()`.
2. The route does minimal validation (both fields present) and calls `services/notification_service.add_to_playlist(playlist_id, song_id, added_by_user_id)`.
3. `add_to_playlist` loads the `Song`, the adding `User`, and the `Playlist` (raising `ValueError` → 400 if any is missing), appends the song to `playlist.songs` if not already present (this is what actually inserts a `playlist_entries` row, with `position`/`added_by` implicitly handled by the SQLAlchemy secondary-table relationship), and commits.
4. It then compares `song.shared_by` to `added_by_user_id`. If the person adding the song isn't the person who originally shared it, it calls `create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)`.
5. `create_notification` builds a `Notification` row and commits — that's the only place `Notification` rows are ever inserted.
6. The song's original sharer later sees it via `GET /users/<user_id>/notifications` → `routes/users.py:notifications()` → `services/notification_service.get_notifications()`.

This "check song.shared_by != actor, then create_notification(...)" pattern is the one Issue #4 is about: `rate_song()` in the same file follows steps 1–3 of an analogous flow (`POST /songs/<id>/rate` → `routes/songs.py:rate()` → `notification_service.rate_song()`) but never reaches an equivalent step 4/5 — it saves the `Rating` and returns, with no notification call at all. That comparison — the working `add_to_playlist` path vs. the incomplete `rate_song` path — is the basis of the Issue #4 investigation below.

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting

**How I reproduced it.** Ran the existing (pre-written) `tests/test_streaks.py::test_streak_increments_on_sunday`, which calls `update_listening_streak()` directly with two fixed, known datetimes: a Saturday (`2024-06-15`) followed by a Sunday (`2024-06-16`), i.e. one calendar day apart. Before touching any code, this test failed: the streak went from 1 → 1 instead of 1 → 2. I also reproduced it independent of pytest with a plain Python REPL call to `update_listening_streak(user, sunday_datetime)` after seeding `user.last_listened_at` to the previous day, to confirm the failure wasn't a test-fixture artifact.

**How I found the root cause.** `routes/songs.py:listen()` → `services/streak_service.record_listening_event()` → `update_listening_streak()`. The whole function is 25 lines, so I read it top to bottom rather than guessing. The branch structure is `days_since_last == 0` (no-op) / `elif days_since_last == 1 and today.weekday() != 6` (increment) / `else` (reset to 1). The `and today.weekday() != 6` on the increment branch was the only condition in the function that referenced weekday at all, and it doesn't appear anywhere else (not on the reset branch, not on the first-listen branch) — so it's clearly special-casing one weekday for the *increment* path specifically. I confirmed `datetime(2024, 6, 16).weekday() == 6` in a REPL (Python's `weekday()` is 0=Monday..6=Sunday), which is exactly the Sunday in the failing test, so this was the specific line causing it, not just "a suspicious area."

**The root cause.** `update_listening_streak()` only increments the streak when `days_since_last == 1 and today.weekday() != 6`. Since `datetime.weekday()` returns `6` for Sunday, this condition is `False` every time a user's second-consecutive-day listen happens to fall on a Sunday, even though `days_since_last == 1` (i.e., a genuinely consecutive day) is true. On a Sunday, execution falls through to the `else` branch and `user.listening_streak` is set back to `1` instead of being incremented — indistinguishable, from the user's point of view, from the streak resetting for no reason once a week.

**My fix and side-effect check.** Removed the `and today.weekday() != 6` clause so the branch is simply `elif days_since_last == 1: user.listening_streak += 1`. This is a one-line change; the `else` reset-to-1 branch (`days_since_last > 1`, skipped a day) and the `days_since_last == 0` no-op branch (already listened today) are untouched. I re-ran all 5 tests in `tests/test_streaks.py` (start-at-1, consecutive-day increment, same-day no-double-count, reset-after-skip, and the Sunday case) — all pass, confirming the fix doesn't loosen the "skip a day → reset" rule or the "same day → no change" rule, only removes the incorrect Sunday exception on the increment path.

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it.** Queried the seeded "Late Night Vibes" playlist (created with 7 songs in `seed_data.py`) directly through `services/playlist_service.get_playlist_songs()`: it returned 6 songs, missing "Free Throws," the 7th/last song by position. I also ran the pre-written `tests/test_playlists.py`, which builds its own 5-song playlist fixture and asserts `len(songs) == 5` and that the titles equal `["Track 1", ..., "Track 5"]` — both failed (4 songs back, missing "Track 5"), and did so for every playlist size I tried (7 songs and 5 songs alike), not just one particular size, which told me this was an unconditional off-by-one rather than something specific to the seed data.

**How I found the root cause.** `routes/playlists.py:get_songs()` → `services/playlist_service.get_playlist_songs()`. The function is short: load the playlist, run one query joining `playlist_entries` and ordering by `position` ascending, then return dicts. I printed the raw `songs` query result length right before the return statement and it was correct (7, and separately 5) — so the bug wasn't in the query, the join, or the ordering. The very last line, `return [song.to_dict() for song in songs[:-1]]`, was the only place after that correct list where anything could still go wrong, and `songs[:-1]` is a slice that drops the last element of any list, regardless of its length — that's the exact mechanism, not just a "suspicious area."

**The root cause.** The SQL query in `get_playlist_songs()` is correct and returns every song in the playlist in the right position order. The bug is purely in the final list comprehension: `songs[:-1]` instead of `songs`. This silently discards the last song in *every* playlist, no matter how many songs it has (confirmed on both a 7-song and a 5-song playlist) — which explains the exact user-facing symptom ("the last song in a playlist never shows up") without needing any special data condition to trigger it.

**My fix and side-effect check.** Changed `songs[:-1]` to `songs` — a one-token change, since the query itself needed no modification. Verified: (1) all three `tests/test_playlists.py` cases pass (5-of-5 songs, correct order, and the empty-playlist edge case still returns `[]` without error — an empty list sliced with `[:-1]` was already `[]`, so that path was unaffected either way); (2) manually re-checked the seeded "Late Night Vibes" playlist now returns all 7 songs including "Free Throws" in the correct position order; (3) checked `get_playlist()` and `get_user_playlists()` in the same file, which don't touch `playlist_entries` or slicing at all, so they were never affected by this bug and needed no changes.

### Issue #4 — I got notified when a friend added my song to a playlist but not when they rated it

**How I reproduced it.** Picked a seeded song ("Block Party," shared by `darius`) and a different user (`nova`). Confirmed `nova` had zero existing notifications for `darius`, called `services/notification_service.rate_song(nova.id, song.id, 4)` directly, then re-checked `get_notifications(darius.id)` — still zero. For comparison, I called `add_to_playlist(...)` with the same two users and confirmed that path *does* create a notification for `darius`, so the asymmetry was real and specific to rating, not a general notification-system outage.

**How I found the root cause.** `routes/songs.py:rate()` → `services/notification_service.rate_song()`. Per the hint, I didn't look for a typo — I opened `add_to_playlist()` (the known-working notification path, in the same file) side by side with `rate_song()`. `add_to_playlist()` has four steps after loading its rows: mutate the playlist, commit, **compare `song.shared_by` to the actor and call `create_notification(...)` if they differ**, and no explicit return. `rate_song()` has the same first two steps (upsert the `Rating`, commit) but stops there and returns the `Rating` — there is no third step at all, not a broken one. Reading `rate_song()` end to end confirmed `create_notification` is never referenced in it, and grepping the file for `create_notification(` showed it's only called from `add_to_playlist()`.

**The root cause.** This isn't a logic error in an existing comparison — it's a missing step. `notification_service.py` has exactly one established pattern for "an action affecting someone else's song should notify that song's original sharer": load the actor and the song, do the write, then `if song.shared_by != actor_id: create_notification(...)`. `add_to_playlist()` implements all of it; `rate_song()` was written to only implement the "do the write" half and never had the notify half added, even though its docstring and the surrounding module docstring ("Notifications are generated when friends interact with a user's shared songs") describe exactly the behavior that's missing.

**My fix and side-effect check.** Added the same three-line pattern to `rate_song()` right after the `db.session.commit()`: if `song.shared_by != user_id`, call `create_notification(user_id=song.shared_by, notification_type="song_rated", body=f"{rater.username} rated your song '{song.title}' {score}/5.")`. `rater` was already loaded earlier in the function for validation, so no extra query was needed. Verified: (1) rating a friend's song now produces exactly one `song_rated` notification for the sharer; (2) rating your *own* song produces no notification, mirroring `add_to_playlist()`'s self-add behavior, using the same `!=` check; (3) re-rating the same song creates a second notification, which matches `add_to_playlist()`'s existing behavior on repeated calls (it isn't itself deduplicated either — not one of the five listed issues, so I left that behavior as-is rather than changing behavior beyond what Issue #4 describes); (4) all 13 existing tests still pass, confirming nothing in the rating-storage logic (the upsert-by-`user_id`+`song_id` behavior) was touched.

