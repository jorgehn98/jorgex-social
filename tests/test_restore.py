"""`jorgex-social restore`: what a restored database does not know must not be published, answered
or trusted again by itself (cli.cmd_restore, restore.py)."""

import fcntl
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from sqlalchemy import select

from jorgex_social import restore as in_place
from jorgex_social.access import operator
from jorgex_social.access.models import OperatorSession
from jorgex_social.access.tokens import create_token, hash_token, revoke_token
from jorgex_social.account import crypto, scope
from jorgex_social.account.credential import seal
from jorgex_social.account.models import AuditEntry, Connection
from jorgex_social.api import create_app
from jorgex_social.cli import acquire_worker_lock, main, migrate
from jorgex_social.clock import ManualClock
from jorgex_social.instagram.errors import Unavailable
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.instagram.types import ContainerKind, ContainerRequest
from jorgex_social.publishing.media import issue_url
from jorgex_social.publishing.models import Media, Post, PublishAttempt
from jorgex_social.publishing.worker import PublishTask
from jorgex_social.replies.models import Conversation, Delivery
from jorgex_social.replies.rules import bind_to_published
from jorgex_social.replies.task import ReplyTask

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
CAPTION = "A photo #ai"


@pytest.fixture
def clock():
    return ManualClock(NOW)


@pytest.fixture
def app(settings, clock):
    return create_app(settings, clock)


@pytest.fixture
def sessions(app):
    return app.state.sessionmaker


@pytest.fixture
def ig(clock):
    return FakeInstagram(clock)


@pytest.fixture
def publishes(ig):
    calls = []
    original = ig.publish

    def publish(container):
        calls.append(container)
        return original(container)

    ig.publish = publish
    return calls


@pytest.fixture
def env(settings, monkeypatch, clock):
    for name, value in (
        ("DATABASE_PATH", settings.database_path),
        ("SECRET_KEY_FILE", settings.secret_key_file),
        ("MEDIA_DIR", settings.media_dir),
    ):
        monkeypatch.setenv(f"JORGEX_SOCIAL_{name}", str(value))
    monkeypatch.setattr("jorgex_social.cli.SystemClock", lambda: clock)


def backup_of(settings) -> bytes:
    """The bytes of a backup made as INSTALL.md says."""
    path = settings.database_path.with_name("backup.db")
    with (
        closing(sqlite3.connect(settings.database_path)) as live,
        closing(sqlite3.connect(path)) as copy,
    ):
        live.backup(copy)
    data = path.read_bytes()
    path.unlink()
    return data


@pytest.fixture
def restore(env, monkeypatch, capsys):
    def run(data: bytes) -> dict:
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))
        capsys.readouterr()
        main(["restore"])
        return json.loads(capsys.readouterr().out)

    return run


def contents(path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return list(db.iterdump())


def files(settings) -> set[str]:
    return {
        path.name
        for path in settings.database_path.parent.iterdir()
        if not path.name.endswith((".lock", ".db-wal", ".db-shm"))
    }


def add_post(
    sessions,
    account_id,
    post_id,
    status,
    scheduled_for=None,
    *attempts,
    type_="image",
    caption=CAPTION,
):
    with sessions() as session, session.begin():
        session.add(
            Post(
                id=post_id,
                account_id=account_id,
                type=type_,
                status=status,
                caption=caption,
                content_hash="h",
                scheduled_for=scheduled_for,
            )
        )
        session.flush()
        for number, attempt in enumerate(attempts, 1):
            session.add(PublishAttempt(post_id=post_id, number=number, **attempt))


def post_of(sessions, post_id):
    with sessions() as session:
        post = session.get_one(Post, post_id)
        _ = post.attempts
        return post


# The file


def test_restore_brings_the_backup_back_and_keeps_what_was_there(settings, sessions, restore):
    with sessions() as session, session.begin():
        account = scope.current_account(session, "simulation").id
    add_post(sessions, account, "before", "draft")
    data = backup_of(settings)
    add_post(sessions, account, "after", "draft")
    lost = contents(settings.database_path)
    there = files(settings)

    report = restore(data)

    # The API's own connection was open all along: it reads the restored database too.
    with sessions() as session:
        assert session.scalars(select(Post.id)).all() == ["before"]
    [kept] = files(settings) - there
    assert kept == "jorgex_social.db.before-restore-20261029-120000"
    kept = settings.database_path.with_name(kept)
    assert report["previous_database"] == str(kept)
    assert report["previous_database_damaged"] is False
    assert kept.stat().st_mode & 0o777 == 0o600
    assert contents(kept) == lost


def test_a_left_wal_brings_nothing_back(settings, app, restore):
    """What a process that did not close leaves next to the database (audit ops#2)."""
    data = backup_of(settings)
    child = (
        "import os, sqlite3, sys; db = sqlite3.connect(sys.argv[1]);"
        "db.execute(\"INSERT INTO settings VALUES ('newer', '1', 'now')\"); db.commit();"
        "os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", child, str(settings.database_path)], check=True)
    wal = settings.database_path.with_name(settings.database_path.name + "-wal")
    assert wal.stat().st_size > 0

    restore(data)

    with closing(sqlite3.connect(settings.database_path)) as db:
        assert db.execute("SELECT count(*) FROM settings WHERE key = 'newer'").fetchone() == (0,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("damage", ["header", "truncated", "missing"])
def test_restore_works_over_a_database_that_is_lost(settings, sessions, restore, damage):
    with sessions() as session, session.begin():
        scope.current_account(session, "simulation")
    data = backup_of(settings)
    path = settings.database_path
    left = b"what SQLite left"
    if damage == "missing":
        path.unlink()
    else:
        whole = path.read_bytes()
        broken = b"\0" * 4096 + whole[4096:] if damage == "header" else whole[: len(whole) // 2]
        path.write_bytes(broken)
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).write_bytes(left)

    report = restore(data)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT kill_switch FROM connections").fetchall() == [(1,)]
    kept = path.with_name(path.name + ".before-restore-20261029-120000")
    assert kept.with_name(kept.name + "-wal").exists()
    assert report["previous_database_damaged"] is (damage != "missing")
    if damage == "missing":
        assert report["previous_database"] is None
        assert not kept.exists()
    else:
        assert report["previous_database"] == str(kept)
        assert kept.read_bytes() == broken
        assert kept.stat().st_mode & 0o777 == 0o600


def test_restore_migrates_a_backup_of_an_earlier_version(settings, env, restore):
    main(["downgrade", "0018"])
    data = backup_of(settings)
    migrate(settings)
    newest = contents(settings.database_path)

    report = restore(data)

    assert report["backup_revision"] == "0018"
    assert contents(settings.database_path) == newest


def _other_database(settings) -> bytes:
    path = settings.database_path.with_name("other.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE notes (id)")
    data = path.read_bytes()
    path.unlink()
    return data


def _newer(settings) -> bytes:
    path = settings.database_path.with_name("newer.db")
    path.write_bytes(backup_of(settings))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE alembic_version SET version_num = '9999'")
    data = path.read_bytes()
    path.unlink()
    return data


def _broken(settings) -> bytes:
    data = backup_of(settings)
    return data[: len(data) // 2]


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda _: b"", "nothing arrived on standard input"),
        (lambda _: b"-- a dump\n" * 1000, "not a SQLite database"),
        (_broken, "malformed|is damaged"),
        (_other_database, "not a database of jorgex-social"),
        (_newer, "9999.*newer version"),
    ],
)
def test_a_backup_that_cannot_be_used_changes_nothing(settings, app, restore, make, message):
    data = make(settings)
    before, there = contents(settings.database_path), files(settings)

    with pytest.raises(SystemExit, match=message) as refused:
        restore(data)

    assert "live database was not touched" in str(refused.value)
    assert contents(settings.database_path) == before
    assert files(settings) == there


def test_restore_refuses_while_a_worker_runs(settings, app, restore):
    data = backup_of(settings)
    before = contents(settings.database_path)

    with acquire_worker_lock(settings), pytest.raises(SystemExit, match="worker is already"):
        restore(data)

    assert contents(settings.database_path) == before


def test_restore_holds_the_migration_lock_to_the_end(settings, app, monkeypatch, restore):
    held = []
    original = in_place.put_in_place

    def put_in_place(*args):
        with settings.database_path.with_name("jorgex_social.db.migrate.lock").open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        return original(*args)

    monkeypatch.setattr(in_place, "put_in_place", put_in_place)

    restore(backup_of(settings))

    assert held == [True]


def test_a_second_restore_does_not_overwrite_what_the_first_kept(settings, app, restore):
    data = backup_of(settings)
    kept = restore(data)["previous_database"]
    before, first = contents(settings.database_path), contents(kept)

    with pytest.raises(SystemExit, match="already exists"):
        restore(data)  # in the same second

    assert (contents(settings.database_path), contents(kept)) == (before, first)


def test_restore_does_not_wait_for_a_terminal(env, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("sys.stdin", Terminal())

    with pytest.raises(SystemExit, match="restore < backup.db"):
        main(["restore"])


def test_restore_with_no_room_changes_nothing(settings, app, env):
    data = backup_of(settings)
    before, there = contents(settings.database_path), files(settings)
    limit = 100_000
    assert len(data) > limit

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import resource; from jorgex_social.cli import main;"
            f"resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, {limit}));"
            "main(['restore'])",
        ],
        input=data,
        capture_output=True,
        timeout=60,
    )

    assert child.returncode == 1
    assert b"error: " in child.stderr and b"Traceback" not in child.stderr
    assert b"live database was not touched" in child.stderr
    assert contents(settings.database_path) == before
    assert files(settings) == there


def test_a_failure_on_the_last_step_keeps_both(settings, env, monkeypatch, restore):
    """SQLite refuses to copy over a WAL database with another page size: a real failure once
    everything is ready."""
    data = backup_of(settings)
    with closing(sqlite3.connect(settings.database_path)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA page_size=8192")
        db.execute("VACUUM")
        db.execute("PRAGMA journal_mode=WAL")
    before, there = contents(settings.database_path), files(settings)

    with pytest.raises(SystemExit) as failed:
        restore(data)

    [kept] = files(settings) - there
    kept = settings.database_path.with_name(kept)
    assert str(kept) in str(failed.value) and "Run restore again" in str(failed.value)
    assert "free some first" in str(failed.value)
    assert contents(settings.database_path) == contents(kept) == before


def interrupt_copy(monkeypatch, number, *, after):
    """Ctrl-C in the given one of the two copies: before it has written anything, or once it is
    done, when Python only sees the signal."""
    original, calls = in_place._copy, []

    def copy(source, target):
        calls.append(target)
        if len(calls) == number and not after:
            raise KeyboardInterrupt
        original(source, target)
        if len(calls) == number:
            raise KeyboardInterrupt

    monkeypatch.setattr(in_place, "_copy", copy)


def test_an_interruption_once_restored_keeps_the_previous_database(
    settings, sessions, account_id, restore, monkeypatch
):
    data = backup_of(settings)
    add_post(sessions, account_id, "after", "draft")
    lost, there = contents(settings.database_path), files(settings)
    interrupt_copy(monkeypatch, 2, after=True)

    with pytest.raises(SystemExit, match="interrupted") as failed:
        restore(data)

    [kept] = files(settings) - there
    assert (
        contents(settings.database_path.with_name(kept)) == lost != contents(settings.database_path)
    )
    assert kept in str(failed.value) and "not touched" not in str(failed.value)


def test_an_interruption_while_keeping_the_previous_one_leaves_nothing(
    settings, app, restore, monkeypatch
):
    data = backup_of(settings)
    before, there = contents(settings.database_path), files(settings)
    interrupt_copy(monkeypatch, 1, after=False)

    with pytest.raises(KeyboardInterrupt):
        restore(data)

    assert contents(settings.database_path) == before
    assert files(settings) == there


def test_a_failure_once_a_damaged_database_is_aside_says_so(settings, app, restore, monkeypatch):
    data = backup_of(settings)
    settings.database_path.write_bytes(b"\0" * 8192)

    def no_replace(*_):
        raise OSError("the disk is gone")

    with monkeypatch.context() as patched, pytest.raises(SystemExit) as failed:
        patched.setattr("pathlib.Path.replace", no_replace)
        restore(data)

    kept = settings.database_path.with_name("jorgex_social.db.before-restore-20261029-120000")
    assert kept.read_bytes() == b"\0" * 8192
    assert not settings.database_path.exists()
    assert "the disk is gone" in str(failed.value) and str(kept) in str(failed.value)
    assert "not touched" not in str(failed.value)
    assert "before you start the services" in str(failed.value)

    kept.unlink()  # in the same second of the test's clock
    restore(data)
    assert settings.database_path.exists()


# What it does not know


def test_every_account_is_stopped_and_audited(settings, sessions, restore):
    earlier = NOW - timedelta(days=3)
    with sessions() as session, session.begin():
        for number, on in ((1, False), (2, True)):
            session.add(
                Connection(
                    id=f"c{number}",
                    network="instagram",
                    external_account_id=f"1784{number}",
                    username=f"account_{number}",
                    kill_switch=on,
                    kill_switch_updated_at=earlier if on else None,
                )
            )

    report = restore(backup_of(settings))

    with sessions() as session:
        for account in session.scalars(select(Connection)):
            assert (account.kill_switch, account.kill_switch_updated_at) == (True, NOW)
        entries = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "kill_switch.on")
        ).all()
    assert {(e.account_id, e.actor_type, e.detail["cause"]) for e in entries} == {
        ("c1", "operator", "restored"),
        ("c2", "operator", "restored"),
    }
    assert report["accounts"] == [
        {
            "id": "c1",
            "network": "instagram",
            "username": "account_1",
            "kill_switch_was_on": False,
        },
        {"id": "c2", "network": "instagram", "username": "account_2", "kill_switch_was_on": True},
    ]


def test_pending_replies_are_skipped(settings, sessions, account_id, restore):
    with closing(sqlite3.connect(settings.database_path)) as db, db:
        db.execute(
            "INSERT INTO rules (id, account_id, name, channel, priority, active, content,"
            " created_at, updated_at) VALUES ('r', ?, 'r', 'comment', 1, 1, '{}', ?, ?)",
            (account_id, NOW.isoformat(), NOW.isoformat()),
        )
        for name, status in (("waiting", "pending"), ("done", "sent")):
            db.execute(
                "INSERT INTO events (id, account_id, type, external_ref, occurred_at, received_at)"
                " VALUES (?, ?, 'comment', ?, ?, ?)",
                (name, account_id, name, NOW.isoformat(), NOW.isoformat()),
            )
            db.execute(
                "INSERT INTO deliveries (id, account_id, event_id, rule_id, action, status, text,"
                " created_at) VALUES (?, ?, ?, 'r', 'public_reply', ?, 'hello', ?)",
                (name, account_id, name, status, NOW.isoformat()),
            )

    report = restore(backup_of(settings))

    assert report["skipped_deliveries"] == 1
    with sessions() as session:
        waiting, done = session.get(Delivery, "waiting"), session.get(Delivery, "done")
    assert (waiting.status, waiting.reason, waiting.finished_at) == (
        "skipped",
        "kill_switch",
        NOW,
    )
    assert (done.status, done.reason) == ("sent", None)


REPLIES = ["One", "Two", "Three", "Four", "Five"]


@pytest.fixture
def rule_for(client, sessions, account_id, ig):
    """Creates and activates a rule for "price"; gives the headers of its token."""

    def create(channel="comment", **extra):
        with sessions() as session, session.begin():
            account = session.get_one(Connection, account_id)
            account.external_account_id, account.username = ig.account_id, "simulated_account"
            grants = {"rules": "write", "scheduling": "write"}
            _, secret = create_token(session, "agent", grants, account_id)
        auth = {"Authorization": f"Bearer {secret}"}
        kind = "public_replies" if channel == "comment" else "private_replies"
        content = {"keywords": ["price"], kind: REPLIES}
        created = client.post(
            "/v1/rules",
            json={"name": "price", "channel": channel, "content": content, **extra},
            headers=auth,
        )
        assert created.status_code == 201, created.text
        path = f"/v1/rules/{created.json()['id']}/activate"
        assert client.post(path, headers=auth).status_code == 200
        return auth

    return create


@pytest.fixture
def switch_off(sessions, account_id, clock):
    def off():
        with sessions() as session, session.begin():
            account = session.get_one(Connection, account_id)
            account.kill_switch, account.kill_switch_updated_at = False, clock.now()

    return off


def polls(task, sessions, clock, times=5):
    for _ in range(times):
        clock.advance(minutes=2)
        task(sessions)


def test_a_comment_one_poll_could_not_read_is_not_answered_again(
    settings, sessions, account_id, ig, clock, restore, rule_for, switch_off
):
    """One media failing does not stop the poll, which counts as completed: having waited for it
    proves nothing about that media."""
    rule_for()
    data = backup_of(settings)
    clock.advance(minutes=1)
    media = [went_live(ig, clock, minutes_ago=0)[1] for _ in range(2)]
    for number, ref in enumerate(media):
        ig.add_comment(ref, "price", author_id=f"1790000000000000{number}")
    clock.advance(minutes=1)
    ReplyTask(ig, clock, account_id=account_id)(sessions)
    assert len(ig.sent) == 2

    restore(data)
    restored = clock.now()
    task = ReplyTask(ig, clock, account_id=account_id)
    ig.fail_next("list_comments", Unavailable("timeout"))
    clock.advance(minutes=1)
    task(sessions)
    with sessions() as session:
        assert session.get_one(Connection, account_id).replies_polled_at > restored
    switch_off()
    polls(task, sessions, clock)
    assert len(ig.sent) == 2

    written_after = ig.add_comment(media[0], "price", author_id="17900000000000009")
    polls(task, sessions, clock)
    assert [target for _, target, _ in ig.sent[2:]] == [written_after]


def test_a_rule_bound_long_after_the_restore_answers_nothing_from_before(
    settings, client, sessions, account_id, ig, clock, restore, rule_for, switch_off
):
    """The post is settled by hand without its id, and named only once the switch is off: the
    comments of its media are then read as new."""
    add_post(sessions, account_id, "p", "scheduled", NOW + timedelta(minutes=1))
    auth = rule_for(post_id="p")
    data = backup_of(settings)
    clock.advance(minutes=1)
    _, media = went_live(ig, clock, minutes_ago=0)
    with sessions() as session, session.begin():
        post = session.get_one(Post, "p")
        post.status, post.external_ref, post.published_at = "published", media, clock.now()
        bind_to_published(session, post, clock.now())
    ig.add_comment(media, "price")
    clock.advance(minutes=1)
    ReplyTask(ig, clock, account_id=account_id)(sessions)
    assert len(ig.sent) == 1
    # Another photo, published by hand: the listing cannot tell which one the post is.
    clock.advance(hours=1)
    by_hand = ContainerRequest(ContainerKind.IMAGE, url="https://x.test/m", caption="by hand")
    ig._publish(ig.create_container(by_hand))
    clock.advance(hours=1)

    restore(data)
    publish = PublishTask(
        ig, clock, settings.media_dir, "https://social.test", account_id=account_id, sleep=print
    )
    reply = ReplyTask(ig, clock, account_id=account_id)
    for _ in range(3):
        clock.advance(minutes=2)
        publish(sessions)
        reply(sessions)
    assert post_of(sessions, "p").status == "outcome_unknown"
    settled = client.post("/v1/posts/p/resolve", json={"outcome": "published"}, headers=auth)
    assert settled.status_code == 200, settled.text
    switch_off()
    for _ in range(10):
        clock.advance(minutes=2)
        publish(sessions)
        reply(sessions)

    assert post_of(sessions, "p").external_ref == media
    assert len(ig.sent) == 1


def test_a_message_answered_after_the_backup_is_not_answered_again(
    settings, sessions, account_id, ig, clock, restore, rule_for, switch_off
):
    rule_for("message")
    data = backup_of(settings)
    clock.advance(minutes=1)
    ig.add_message("17900000000000001", "price")
    clock.advance(minutes=1)
    ReplyTask(ig, clock, account_id=account_id)(sessions)
    assert len(ig.sent) == 1

    restore(data)
    switch_off()  # at once, without waiting for any poll
    task = ReplyTask(ig, clock, account_id=account_id)
    polls(task, sessions, clock)
    assert len(ig.sent) == 1

    ig.add_message("17900000000000002", "price")
    polls(task, sessions, clock)
    assert [target for _, target, _ in ig.sent[1:]] == ["17900000000000002"]


def test_an_opt_out_from_before_the_restore_still_counts(
    settings, sessions, account_id, ig, clock, restore, rule_for, switch_off
):
    rule_for("message")
    data = backup_of(settings)
    clock.advance(minutes=1)
    ig.add_message("17900000000000001", "stop")
    clock.advance(minutes=1)

    restore(data)
    task = ReplyTask(ig, clock, account_id=account_id)
    polls(task, sessions, clock, times=1)
    switch_off()
    ig.add_message("17900000000000001", "price")
    polls(task, sessions, clock)

    with sessions() as session:
        [person] = session.scalars(select(Conversation)).all()
    assert person.paused_forever is True
    assert ig.sent == []


IN_PROGRESS = {"started_at": NOW - timedelta(minutes=9), "result": "in_progress"}
DIED = {
    "started_at": NOW - timedelta(minutes=9),
    "ended_at": NOW - timedelta(minutes=8),
    "result": "unknown",
}


@pytest.fixture
def in_doubt(settings, clock, ig, sessions, account_id, restore):
    """Restores a backup in which one post was in the given state, 10 minutes after its time, and
    gives the worker's task of a process started after it, with the switch as asked."""

    def run(status, *attempts, switch_on=False, type_="image"):
        add_post(
            sessions,
            account_id,
            "p",
            status,
            NOW - timedelta(minutes=10),
            *attempts,
            type_=type_,
        )
        report = restore(backup_of(settings))
        assert [p["id"] for p in report["posts_in_doubt"]] == ["p"]
        if not switch_on:
            with sessions() as session, session.begin():
                account = session.get_one(Connection, account_id)
                account.kill_switch, account.kill_switch_updated_at = False, clock.now()
        return PublishTask(
            ig,
            clock,
            settings.media_dir,
            "https://social.test",
            account_id=account_id,
            sleep=lambda s: clock.advance(seconds=s),
        )

    return run


def went_live(ig, clock, *, minutes_ago, kind=ContainerKind.IMAGE):
    """The post, published by the service after the backup and before the restore."""
    clock.advance(minutes=-minutes_ago)
    container = ig.create_container(ContainerRequest(kind, url="https://x.test/m", caption=CAPTION))
    media = ig._publish(container)
    clock.advance(minutes=minutes_ago)
    return container, media


STATES = [
    pytest.param("scheduled", [], id="scheduled"),
    pytest.param("publishing", [IN_PROGRESS], id="publishing"),
    pytest.param("publishing", [IN_PROGRESS | {"container_ref": "c"}], id="publishing-container"),
    pytest.param("outcome_unknown", [DIED], id="unknown-without-container"),
]


@pytest.mark.parametrize("switch_on", [True, False])
@pytest.mark.parametrize(("status", "attempts"), STATES)
def test_a_post_that_went_out_after_the_backup_is_recognised(
    in_doubt, sessions, ig, clock, publishes, status, attempts, switch_on
):
    _, media = went_live(ig, clock, minutes_ago=9)
    task = in_doubt(status, *attempts, switch_on=switch_on)
    assert post_of(sessions, "p").status == "outcome_unknown"

    task(sessions)

    post = post_of(sessions, "p")
    assert (post.status, post.external_ref) == ("published", media)
    assert publishes == []


def test_several_posts_that_went_out_since_the_backup_are_each_recognised(
    settings, sessions, account_id, ig, clock, publishes, restore
):
    """Each one also sees the media of the later ones, until those have a post of their own."""
    live = {}
    for days in (3, 2, 1):
        due = NOW - timedelta(days=days)
        add_post(sessions, account_id, f"p{days}", "scheduled", due)
        clock.advance(days=-days)
        _, live[f"p{days}"] = went_live(ig, clock, minutes_ago=0)
        clock.advance(days=days)
    restore(backup_of(settings))
    task = PublishTask(
        ig, clock, settings.media_dir, "https://social.test", account_id=account_id, sleep=print
    )

    for _ in range(10):
        task(sessions)
        clock.advance(minutes=1)

    found = {post_id: post_of(sessions, post_id).external_ref for post_id in live}
    assert found == live
    assert publishes == []


@pytest.mark.parametrize("switch_on", [True, False])
@pytest.mark.parametrize(("status", "attempts"), STATES)
def test_a_post_nothing_shows_stays_in_doubt_and_is_never_sent(
    in_doubt, client, sessions, account_id, clock, publishes, status, attempts, switch_on
):
    task = in_doubt(status, *attempts, switch_on=switch_on)

    for _ in range(180):  # three hours, through the retry, the grace and the two-hour limit
        task(sessions)
        clock.advance(minutes=1)

    post = post_of(sessions, "p")
    assert post.status == "outcome_unknown"
    assert publishes == []
    [open_] = [a for a in post.attempts if a.resolved_at is None]
    assert (open_.result, open_.started_at) == ("unknown", NOW - timedelta(minutes=10))
    assert open_.container_ref.startswith("restored-")

    # A person looked at the account.
    with sessions() as session, session.begin():
        _, secret = create_token(session, "person", {"scheduling": "write"}, account_id)
    answer = client.post(
        "/v1/posts/p/resolve",
        json={"outcome": "not_published"},
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert (answer.status_code, answer.json()["status"]) == (200, "draft")
    task(sessions)
    assert post_of(sessions, "p").status == "draft"


@pytest.mark.parametrize("type_", ["image", "story"])
def test_a_container_the_backup_knew_is_never_published_again(
    in_doubt, sessions, ig, clock, publishes, type_
):
    """Its one retry may have been spent since the backup, and no listing shows a story."""
    kind = ContainerKind.STORIES if type_ == "story" else ContainerKind.IMAGE
    container = ig.create_container(ContainerRequest(kind, url="https://x.test/m"))
    task = in_doubt("outcome_unknown", DIED | {"container_ref": container}, type_=type_)

    for _ in range(180):
        task(sessions)
        clock.advance(minutes=1)

    assert post_of(sessions, "p").status == "outcome_unknown"
    assert publishes == []


def test_a_container_the_backup_knew_still_settles_its_post(in_doubt, sessions, ig, clock):
    container, _ = went_live(ig, clock, minutes_ago=9, kind=ContainerKind.STORIES)
    task = in_doubt("outcome_unknown", DIED | {"container_ref": container}, type_="story")

    task(sessions)

    assert post_of(sessions, "p").status == "published"


def test_a_future_post_stays_scheduled_and_the_switch_holds_it(
    settings, sessions, account_id, ig, clock, publishes, restore
):
    due = NOW + timedelta(minutes=5)
    add_post(sessions, account_id, "p", "scheduled", due)
    add_post(sessions, account_id, "d", "draft")

    report = restore(backup_of(settings))

    assert report["posts_in_doubt"] == []
    assert report["scheduled_posts"] == [
        {"id": "p", "account_id": account_id, "scheduled_for": due.isoformat()}
    ]
    task = PublishTask(
        ig, clock, settings.media_dir, "https://social.test", account_id=account_id, sleep=print
    )
    clock.advance(minutes=6)
    task(sessions)
    assert post_of(sessions, "p").status == "scheduled"
    assert post_of(sessions, "d").status == "draft"
    assert publishes == []


# The report


def test_the_report_names_what_came_back_and_no_secret(
    settings, client, sessions, account_id, restore
):
    with sessions() as session, session.begin():
        _, live = create_token(session, "agent", {"posts": "write"}, account_id)
        create_token(session, "old", {"posts": "read"}, account_id)
        revoke_token(session, "old")
    auth = {"Authorization": f"Bearer {live}", "Content-Type": "image/jpeg"}
    media = [
        client.post("/v1/media", content=b"\xff\xd8\xff\xe0" + bytes([n]) * 64, headers=auth)
        for n in range(2)
    ]
    kept, lost = (response.json()["id"] for response in media)
    post = client.post(
        "/v1/posts",
        json={"type": "carousel", "caption": CAPTION, "items": [kept, lost]},
        headers={"Authorization": f"Bearer {live}"},
    ).json()["id"]
    with closing(sqlite3.connect(settings.database_path)) as db:
        [path] = db.execute("SELECT relative_path FROM media WHERE id = ?", (lost,)).fetchone()
    (settings.media_dir / path).unlink()
    # A public address left from a publication in progress at the time of the backup.
    with sessions() as session, session.begin():
        issue_url(session.get_one(Media, kept), datetime.now(UTC))
        address = session.get_one(Media, kept).url_token
    data = backup_of(settings)
    assert client.get(f"/m/{address}").status_code == 200

    report = restore(data)

    assert client.get(f"/m/{address}").status_code == 404

    assert report["missing_media"] == [{"id": lost, "post_ids": [post]}]
    assert report["active_tokens"] == [{"name": "agent", "account_id": account_id}]
    assert report["active_grants"] == []
    assert report["secret_key"] == {
        "problem": None,
        "unreadable_credentials": [],
        "second_factor": "not_enrolled",
    }
    assert live not in json.dumps(report) and CAPTION not in json.dumps(report)


@pytest.fixture
def with_secrets(settings, sessions):
    key = crypto.load_key(settings.secret_key_file)
    totp = operator.new_totp_secret()
    now = datetime(2026, 10, 1, tzinfo=UTC)
    with sessions() as session, session.begin():
        session.add(
            Connection(
                id="real",
                network="instagram",
                external_account_id="1784",
                username="account",
                credential_encrypted=seal(key, "real", "a-token-not-real"),
            )
        )
        operator.create_operator(session, "a long enough password", now)
        operator.enroll_totp(session, key, totp, pyotp.TOTP(totp).at(now), now)


@pytest.mark.usefixtures("with_secrets")
def test_the_report_says_whether_the_key_opens_the_credentials(settings, restore):
    data = backup_of(settings)

    assert restore(data)["secret_key"] == {
        "problem": None,
        "unreadable_credentials": [],
        "second_factor": "ok",
    }

    settings.secret_key_file.write_bytes(os.urandom(32))
    os.utime(settings.database_path)
    report = restore_later(settings, restore, data)
    assert report["secret_key"]["unreadable_credentials"] == ["real"]
    assert report["secret_key"]["second_factor"] == "unreadable"
    assert "does not open" in report["secret_key"]["problem"]

    settings.secret_key_file.unlink()
    report = restore_later(settings, restore, data)
    assert report["secret_key"]["problem"].endswith("secret.key is missing")
    assert report["secret_key"]["unreadable_credentials"] == ["real"]
    assert not settings.secret_key_file.exists()


@pytest.mark.usefixtures("with_secrets")
def test_browsers_signed_in_at_the_time_of_the_backup_are_signed_out(settings, sessions, restore):
    with sessions() as session, session.begin():
        session.add(
            OperatorSession(
                id_hash=hash_token("cookie"),
                operator_id=operator.get_operator(session).id,
                created_at=NOW,
                expires_at=NOW + timedelta(days=7),
                last_activity_at=NOW,
            )
        )
    with sessions() as session:
        assert operator.find_session(session, "cookie", NOW) is not None

    restore(backup_of(settings))

    with sessions() as session:
        assert operator.find_session(session, "cookie", NOW) is None


@pytest.mark.usefixtures("with_secrets")
def test_a_key_file_that_cannot_be_read_is_reported(settings, restore):
    settings.secret_key_file.chmod(0)

    report = restore(backup_of(settings))["secret_key"]

    assert "Permission denied" in report["problem"]
    assert (report["unreadable_credentials"], report["second_factor"]) == (["real"], "unreadable")


def restore_later(settings, restore, data):
    """Another restore in the same second of the test's clock: the copy's name is taken."""
    for path in settings.database_path.parent.glob("*.before-restore-*"):
        path.unlink()
    return restore(data)
