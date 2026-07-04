"""
tests/test_feed.py — Mixtape

Regression test for Issue #2: "Friends Listening Now shows people from
yesterday". Before the fix, RECENT_THRESHOLD in services/feed_service.py
was 24 hours, so a friend who last listened many hours ago (e.g. the
previous evening) would still show up in the "listening now" feed.
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def two_friends(app):
    """Two mutually-friended users and one song, ready for listening events."""
    with app.app_context():
        alice = User(username="alice", email="alice@example.com")
        bob = User(username="bob", email="bob@example.com")
        db.session.add_all([alice, bob])
        db.session.flush()

        db.session.execute(friendships.insert().values(user_id=alice.id, friend_id=bob.id))
        db.session.execute(friendships.insert().values(user_id=bob.id, friend_id=alice.id))

        song = Song(title="Test Track", artist="Test Artist", shared_by=alice.id)
        db.session.add(song)
        db.session.commit()

        yield {"alice": alice, "bob": bob, "song": song}


def test_friend_listening_20_hours_ago_does_not_appear_as_listening_now(app, two_friends):
    """
    A friend whose only listening event was ~20 hours ago (i.e. sometime
    the previous day) should NOT appear in "Friends Listening Now". This
    is the exact scenario from Issue #2: with a 24-hour threshold, this
    stale event incorrectly passed the recency filter.
    """
    with app.app_context():
        bob = two_friends["bob"]
        alice = two_friends["alice"]
        song = two_friends["song"]

        event = ListeningEvent(
            user_id=bob.id,
            song_id=song.id,
            listened_at=datetime.now(timezone.utc) - timedelta(hours=20),
        )
        db.session.add(event)
        db.session.commit()

        result = get_friends_listening_now(alice.id)
        friend_usernames = [r["friend"]["username"] for r in result]
        assert "bob" not in friend_usernames


def test_friend_listening_5_minutes_ago_appears_as_listening_now(app, two_friends):
    """A friend who listened moments ago should still appear -- the fix
    must not make the feed *too* strict."""
    with app.app_context():
        bob = two_friends["bob"]
        alice = two_friends["alice"]
        song = two_friends["song"]

        event = ListeningEvent(
            user_id=bob.id,
            song_id=song.id,
            listened_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        db.session.add(event)
        db.session.commit()

        result = get_friends_listening_now(alice.id)
        friend_usernames = [r["friend"]["username"] for r in result]
        assert "bob" in friend_usernames
