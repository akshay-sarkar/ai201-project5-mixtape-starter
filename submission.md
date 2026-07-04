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

