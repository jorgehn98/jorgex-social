import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, event, func, inspect, select

from jorgex_social.access.models import ApiToken
from jorgex_social.access.tokens import create_token
from jorgex_social.account import crypto, scope
from jorgex_social.account.credential import credential_context, seal
from jorgex_social.account.crypto import load_key
from jorgex_social.account.models import AuditEntry, Connection
from jorgex_social.cli import main, worker_tasks
from jorgex_social.clock import ManualClock
from jorgex_social.config import Settings
from jorgex_social.db import make_engine, make_sessionmaker
from jorgex_social.instagram import Clients, network_for
from jorgex_social.instagram.errors import CredentialUnavailable
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.instagram.types import Renewal
from jorgex_social.oauth.models import OAuthClient, OAuthGrant
from jorgex_social.publishing.models import Post
from jorgex_social.publishing.worker import PublishTask
from jorgex_social.replies.task import ReplyTask

START = datetime(2026, 10, 29, 12, tzinfo=UTC)


def connect_account(settings, monkeypatch) -> None:
    """Connects the simulated account, as an install does before creating its first token."""
    import io

    monkeypatch.setenv("JORGEX_SOCIAL_SECRET_KEY_FILE", str(settings.secret_key_file))
    monkeypatch.setattr("sys.stdin", io.StringIO("pasted-token-not-real\n"))
    main(["connect-instagram"])


def connect_accounts(settings, monkeypatch, *attempts) -> None:
    """Runs `connect-instagram` once per (account id, pasted token): each command gets a fake
    Instagram that answers for that account, as its token would."""
    import io

    answers = iter(attempts)

    class AccountedFake(FakeInstagram):
        def __init__(self, clock):
            account_id, self._pasted = next(answers)
            super().__init__(clock, account_id=account_id)

        def _refresh(self):
            # Meta renews to a new token; here the renewed one is the pasted one, so a test can
            # tell which token the row ended up with.
            self.credential_issued_at = self.clock.now()
            return Renewal(self._pasted, self.credential_lifetime)

    monkeypatch.setattr("jorgex_social.cli.FakeInstagram", AccountedFake)
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    monkeypatch.setenv("JORGEX_SOCIAL_SECRET_KEY_FILE", str(settings.secret_key_file))
    for _, token in attempts:
        monkeypatch.setattr("sys.stdin", io.StringIO(f"{token}\n"))
        main(["connect-instagram"])


def test_create_token_prints_secret_once(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    connect_account(settings, monkeypatch)
    capsys.readouterr()

    main(
        [
            "create-token",
            "--name",
            "agent",
            "--account",
            "simulated_account",
            "--grant",
            "posts=write",
        ]
    )

    out = json.loads(capsys.readouterr().out)
    assert out["token"].startswith("jxs_")
    assert out["permissions"]["posts"] == "write"
    assert out["account"]["username"] == "simulated_account"
    assert out["account"]["network"] == "simulation"


def test_create_token_needs_a_connected_account(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))

    with pytest.raises(SystemExit, match="no account is connected"):
        main(["create-token", "--name", "agent", "--account", "simulated_account"])

    connect_account(settings, monkeypatch)
    capsys.readouterr()

    with pytest.raises(SystemExit, match="no connected account is named"):
        main(["create-token", "--name", "agent", "--account", "somebody_else"])


def test_create_token_accepts_the_account_id(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    connect_account(settings, monkeypatch)
    capsys.readouterr()

    main(["create-token", "--name", "agent", "--account", "simulated_account"])
    account_id = json.loads(capsys.readouterr().out)["account"]["connection_id"]
    main(["create-token", "--name", "reader", "--account", account_id])

    listed = json.loads(capsys.readouterr().out)
    assert listed["account"]["connection_id"] == account_id
    main(["list-tokens"])
    tokens = {token["name"]: token for token in json.loads(capsys.readouterr().out)}
    assert tokens["reader"]["account"] == "simulated_account"
    assert tokens["reader"]["account_id"] == account_id


def test_create_token_refuses_an_account_of_the_other_mode(settings, monkeypatch):
    """A token works in its account's mode: binding one to the other mode's row would only be
    refused later by the API."""
    env_for(monkeypatch, settings)
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        other = Connection(
            network="instagram", external_account_id="1784real", username="real_account"
        )
        session.add(other)
        session.flush()
        other_id = other.id

    for value in ("real_account", other_id):
        with pytest.raises(SystemExit, match="no account is connected"):
            main(["create-token", "--name", "agent", "--account", value])


def test_migrate_creates_schema_from_scratch(tmp_path, monkeypatch):
    path = tmp_path / "fresh" / "jorgex_social.db"
    key = tmp_path / "keys" / "secret.key"
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(path))
    monkeypatch.setenv("JORGEX_SOCIAL_SECRET_KEY_FILE", str(key))

    main(["migrate"])

    from jorgex_social.config import Settings

    tables = inspect(make_engine(Settings(database_path=path))).get_table_names()
    assert "api_tokens" in tables
    assert len(key.read_bytes()) == 32
    assert key.stat().st_mode & 0o777 == 0o600

    before = key.read_bytes()
    main(["migrate"])
    assert key.read_bytes() == before  # never replaced: it would orphan the stored credential


def test_worker_stops_on_sigterm(settings):
    import select
    import signal

    env = {**os.environ, "JORGEX_SOCIAL_DATABASE_PATH": str(settings.database_path)}
    proc = subprocess.Popen(
        [sys.executable, "-c", "from jorgex_social.cli import main; main(['worker'])"],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        ready, _, _ = select.select([proc.stdout], [], [], 10)
        assert ready and "worker started" in proc.stdout.readline(), "worker did not start"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
    finally:
        proc.kill()


def test_revoked_token_is_listed_without_secret(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    connect_account(settings, monkeypatch)
    capsys.readouterr()
    main(["create-token", "--name", "agent", "--account", "simulated_account"])
    secret = json.loads(capsys.readouterr().out)["token"]

    main(["revoke-token", "--name", "agent"])
    capsys.readouterr()
    main(["list-tokens"])
    listing = capsys.readouterr().out

    assert secret not in listing
    assert json.loads(listing)[0]["revoked_at"] is not None


def test_a_second_worker_on_the_same_database_refuses_to_start(settings, monkeypatch):
    from jorgex_social.cli import acquire_worker_lock

    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    first = acquire_worker_lock(settings)
    try:
        with pytest.raises(SystemExit, match="worker is already running"):
            main(["worker"])
    finally:
        first.close()

    acquire_worker_lock(settings).close()  # free again once the first one is gone


def env_for(monkeypatch, settings, **extra):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    monkeypatch.setenv("JORGEX_SOCIAL_SECRET_KEY_FILE", str(settings.secret_key_file))
    for name, value in extra.items():
        monkeypatch.setenv(f"JORGEX_SOCIAL_{name}", value)


def test_connect_instagram_reads_the_token_from_stdin(settings, monkeypatch, capsys):
    import io

    from sqlalchemy import select

    from jorgex_social.account.models import Connection
    from jorgex_social.db import make_sessionmaker

    env_for(monkeypatch, settings)
    monkeypatch.setattr("sys.stdin", io.StringIO("pasted-token-not-real\n"))

    main(["connect-instagram"])

    out = capsys.readouterr()
    shown = json.loads(out.out)
    assert (shown["network"], shown["username"]) == ("simulation", "simulated_account")
    assert shown["result"] == "added"
    assert shown["credential_expires_at"]
    assert "pasted-token-not-real" not in out.out + out.err
    with make_sessionmaker(make_engine(settings))() as session:
        assert session.scalar(select(Connection)).credential_encrypted


def test_connect_instagram_needs_the_key(settings, monkeypatch):
    import io

    env_for(monkeypatch, settings)
    settings.secret_key_file.unlink()
    monkeypatch.setattr("sys.stdin", io.StringIO("pasted-token-not-real\n"))

    with pytest.raises(SystemExit, match="secret key file .* is missing"):
        main(["connect-instagram"])


def test_connect_instagram_refreshes_the_same_account(settings, monkeypatch, capsys):
    """Connecting the same account again renews its credential in place: no second row, and the
    posts and tokens it already owns stay where they are."""
    env_for(monkeypatch, settings)
    connect_accounts(settings, monkeypatch, ("1784", "first-token"))
    capsys.readouterr()
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        first = session.scalar(select(Connection))
        session.add(Post(account_id=first.id, type="image", content_hash="h"))
        create_token(session, "agent", {"posts": "read"}, first.id)
        first_id, first_credential = first.id, first.credential_encrypted

    connect_accounts(settings, monkeypatch, ("1784", "second-token"))

    refreshed = json.loads(capsys.readouterr().out)
    assert refreshed["result"] == "refreshed"
    assert refreshed["credential_expires_at"]
    with sessions() as session:
        rows = session.scalars(select(Connection)).all()
        assert [row.id for row in rows] == [first_id]
        assert rows[0].credential_encrypted != first_credential  # renewed and re-sealed
        key = load_key(settings.secret_key_file)
        assert (
            crypto.decrypt(key, rows[0].credential_encrypted, credential_context(first_id))
            == "second-token"
        )
        assert session.scalar(select(func.count()).select_from(Post)) == 1
        assert session.scalar(select(func.count()).select_from(ApiToken)) == 1
        actions = session.scalars(select(AuditEntry.action).order_by(AuditEntry.occurred_at)).all()
    assert actions == ["connection.added", "connection.refreshed"]


def test_connect_instagram_adds_a_second_account_and_keeps_the_first(settings, monkeypatch, capsys):
    """The second own account is a second row with its own credential. The first account's row,
    credential, posts and tokens are untouched."""
    env_for(monkeypatch, settings)
    connect_accounts(settings, monkeypatch, ("1784", "first-token"))
    capsys.readouterr()
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        first = session.scalar(select(Connection))
        session.add(Post(account_id=first.id, type="image", content_hash="h"))
        create_token(session, "agent", {"posts": "read"}, first.id)
        first_id, first_credential = first.id, first.credential_encrypted

    connect_accounts(settings, monkeypatch, ("2048", "second-token"))

    added = json.loads(capsys.readouterr().out)
    assert added["result"] == "added"
    assert added["credential_expires_at"]
    with sessions() as session:
        rows = session.scalars(select(Connection).order_by(Connection.id)).all()
        assert [row.external_account_id for row in rows] == ["1784", "2048"]
        untouched = session.get_one(Connection, first_id)
        assert (untouched.external_account_id, untouched.username) == (
            "1784",
            "simulated_account",
        )
        assert untouched.credential_encrypted == first_credential
        assert (
            session.scalar(
                select(func.count()).select_from(Post).where(Post.account_id == first_id)
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count()).select_from(ApiToken).where(ApiToken.account_id == first_id)
            )
            == 1
        )
        actions = session.scalars(select(AuditEntry.action).order_by(AuditEntry.occurred_at)).all()
    assert actions == ["connection.added", "connection.added"]


def test_connect_instagram_fills_the_draft_row(settings, monkeypatch, capsys):
    """A write before connecting already owns the mode's first row: connecting names it instead
    of adding another one, and says how much that row already carried."""
    env_for(monkeypatch, settings)
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        draft_id = scope.current_account(session, network_for(Settings.from_env())).id
        session.add(Post(account_id=draft_id, type="image", content_hash="h"))
        create_token(session, "agent", {"posts": "read"}, draft_id)
        session.add(OAuthClient(id="client", name="agent", info={}, created_at=datetime.now(UTC)))
        session.flush()
        session.add(
            OAuthGrant(
                id="grant",
                client_id="client",
                account_id=draft_id,
                permissions={"posts": "read"},
                resource="http://localhost/mcp",
                created_at=datetime.now(UTC),
            )
        )

    connect_accounts(settings, monkeypatch, ("1784", "first-token"))

    filled = json.loads(capsys.readouterr().out)
    assert filled["result"] == "added"
    assert filled["credential_expires_at"]
    assert filled["carried"] == {"posts": 1, "api_tokens": 1, "oauth_grants": 1}
    with sessions() as session:
        rows = session.scalars(select(Connection)).all()
        assert [row.id for row in rows] == [draft_id]
        assert rows[0].external_account_id == "1784"
        details = session.scalars(
            select(AuditEntry.detail).where(AuditEntry.action == "connection.added")
        ).all()
    assert details == [{"carried": {"posts": 1, "api_tokens": 1, "oauth_grants": 1}}]


def test_connect_instagram_refuses_the_removed_replace_flag(settings, monkeypatch, capsys):
    env_for(monkeypatch, settings)

    with pytest.raises(SystemExit) as exit:
        main(["connect-instagram", "--replace"])

    assert exit.value.code == 2
    message = capsys.readouterr().err
    assert "--replace was removed" in message
    assert "adds it as another account" in message
    with make_sessionmaker(make_engine(settings))() as session:
        assert session.scalar(select(func.count()).select_from(Connection)) == 0


def test_worker_in_real_mode_refuses_to_start_without_the_key(settings, monkeypatch):
    env_for(monkeypatch, settings, SIMULATION="false")
    settings.secret_key_file.unlink()

    with pytest.raises(SystemExit, match="secret key file .* is missing"):
        main(["worker"])


def test_the_worker_hands_the_opt_out_words_to_the_reply_task(settings, monkeypatch):
    """One set of tasks per account, built with the installation's settings."""
    seen = {}

    class Recording(ReplyTask):
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            super().__init__(*args, **kwargs)

    env_for(monkeypatch, settings, OPT_OUT_WORDS="halt,enough")
    monkeypatch.setattr("jorgex_social.cli.ReplyTask", Recording)
    loaded = Settings.from_env()
    sessions = make_sessionmaker(make_engine(loaded))
    with sessions() as session, session.begin():
        scope.current_account(session, network_for(loaded))

    _, accounts = worker_tasks(loaded, ManualClock(START), sessions, None)
    accounts(sessions)

    assert seen["opt_out_words"] == ("halt", "enough")


def test_the_publish_task_knows_since_when_its_account_was_not_worked_on(settings, monkeypatch):
    """The worker's start, however long the pass before it takes; or the previous pass, when the
    account was not connected yet or its client could not be built: its posts were held by that and
    not by a busy worker."""
    started = []

    class Recording(PublishTask):
        def __init__(self, *args, **kwargs):
            started.append(kwargs["started_at"])
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("jorgex_social.cli.PublishTask", Recording)
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        scope.current_account(session, network_for(settings))

    clock = ManualClock(START)
    _, accounts = worker_tasks(settings, clock, sessions, None)
    clock.advance(minutes=40)
    accounts(sessions)
    assert started == [START]

    clock.advance(minutes=1)
    accounts(sessions)
    previous = clock.now()
    with sessions() as session, session.begin():
        session.add(Connection(network="simulation", external_account_id="2", username="late"))
    clock.advance(seconds=10)
    accounts(sessions)
    assert started == [START, previous]
    started.clear()

    _, accounts = worker_tasks(settings, clock, sessions, None)

    def unreadable(self, connection):
        raise CredentialUnavailable("does not decrypt")

    with monkeypatch.context() as broken:
        broken.setattr(Clients, "__call__", unreadable)
        clock.advance(minutes=40)
        accounts(sessions)
        failed_at = clock.now()
    clock.advance(seconds=10)
    accounts(sessions)
    assert started == [failed_at] * 2


def test_the_worker_only_builds_tasks_for_connected_accounts_in_real_mode(settings, monkeypatch):
    """A row a first write created has no account and no credential: the worker would have nothing
    to call for it, so it waits until `connect-instagram` names it."""
    real = Settings(
        database_path=settings.database_path,
        media_dir=settings.media_dir,
        secret_key_file=settings.secret_key_file,
        simulation=False,
    )
    key = load_key(real.secret_key_file)
    sessions = make_sessionmaker(make_engine(real))
    with sessions() as session, session.begin():
        connected = Connection(network="instagram", external_account_id="1784", username="a")
        session.add(connected)
        session.flush()
        connected.credential_encrypted = seal(key, connected.id, "token-not-real")
        session.add(Connection(network="instagram", external_account_id="", username=""))
        connected_id = connected.id
    built = []

    def recording(*args, **kwargs):
        built.append(kwargs["account_id"])
        return lambda sessions: None

    for name in ("PublishTask", "SnapshotTask", "ConnectionTask", "ReplyTask"):
        monkeypatch.setattr(f"jorgex_social.cli.{name}", recording)

    _, accounts = worker_tasks(real, ManualClock(START), sessions, key)
    accounts(sessions)

    assert set(built) == {connected_id}  # the draft row is not worked on


def test_worker_health_fails_while_an_account_goes_unpolled(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    main(["worker-health"])  # nothing connected: nothing to poll
    assert capsys.readouterr().out == "ok\n"

    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        account = scope.current_account(session, network_for(settings))
        account.external_account_id, account.username = "17841400000000000", "simulated_account"

    with pytest.raises(SystemExit, match="simulated_account: replies last polled never"):
        main(["worker-health"])

    with sessions() as session, session.begin():
        scope.current_account(session, network_for(settings)).replies_polled_at = datetime.now(UTC)

    main(["worker-health"])
    assert capsys.readouterr().out == "ok\n"


def _unpolled_account(settings, minutes):
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        account = scope.current_account(session, network_for(settings))
        account.external_account_id, account.username = "17841400000000000", "simulated_account"
        account.replies_polled_at = datetime.now(UTC) - timedelta(minutes=minutes)
        return account.id


def test_worker_health_allows_for_a_long_pass_interval(settings, monkeypatch, capsys):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    _unpolled_account(settings, minutes=40)
    with pytest.raises(SystemExit):
        main(["worker-health"])

    # One pass every ten minutes: polls can only come round that often.
    monkeypatch.setenv("JORGEX_SOCIAL_WORKER_INTERVAL_SECONDS", "600")
    main(["worker-health"])
    assert capsys.readouterr().out == "ok\n"


@pytest.mark.parametrize(
    ("started_minutes_ago", "status", "healthy"),
    [
        (60, "ok", True),
        (24 * 60, "ok", False),  # older than any live attempt: the worker died in it
        (60, "revoked", False),  # publishing is not why this one goes unpolled
    ],
)
def test_worker_health_counts_a_publish_in_progress_as_busy(
    settings, monkeypatch, capsys, started_minutes_ago, status, healthy
):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(settings.database_path))
    account_id = _unpolled_account(settings, minutes=90)
    started = datetime.now(UTC) - timedelta(minutes=started_minutes_ago)
    with sqlite3.connect(settings.database_path) as db:
        db.execute("UPDATE connections SET status = ? WHERE id = ?", (status, account_id))
        db.execute(
            "INSERT INTO posts (id, account_id, type, status, caption, ai_generated,"
            " content_hash, created_at, updated_at)"
            " VALUES ('p', ?, 'carousel', 'publishing', 'c', 0, 'h', 't', 't')",
            (account_id,),
        )
        db.execute(
            "INSERT INTO publish_attempts (id, post_id, number, started_at, result)"
            " VALUES ('a', 'p', 1, ?, 'in_progress')",
            (started.isoformat(),),
        )

    if healthy:
        main(["worker-health"])
        assert capsys.readouterr().out == "ok (publishing)\n"
    else:
        with pytest.raises(SystemExit, match="simulated_account"):
            main(["worker-health"])


# Going back to an earlier version


def revision(settings) -> str:
    with closing(sqlite3.connect(settings.database_path)) as db:
        return db.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def set_revision(settings, value) -> None:
    with closing(sqlite3.connect(settings.database_path)) as db, db:
        db.execute("UPDATE alembic_version SET version_num = ?", (value,))


def test_downgrade_says_where_it_went_and_migrate_comes_back(settings, monkeypatch, capsys):
    env_for(monkeypatch, settings)
    settings.secret_key_file.unlink()
    newest = revision(settings)

    main(["downgrade", "0018"])

    assert json.loads(capsys.readouterr().out) == {"from": newest, "to": "0018"}
    assert revision(settings) == "0018"
    assert not settings.secret_key_file.exists()

    main(["migrate"])
    assert revision(settings) == newest


def test_downgrade_refuses_while_a_worker_runs(settings, monkeypatch):
    from jorgex_social.cli import acquire_worker_lock

    env_for(monkeypatch, settings)
    newest = revision(settings)
    with acquire_worker_lock(settings), pytest.raises(SystemExit, match="worker is already"):
        main(["downgrade", "0019"])

    assert revision(settings) == newest
    main(["downgrade", "0019"])
    assert revision(settings) == "0019"


@pytest.mark.parametrize("value", ["0019", "0020", "9999", "001", "base", "head", "-1", ""])
def test_downgrade_only_takes_an_earlier_revision(settings, monkeypatch, value):
    env_for(monkeypatch, settings)
    main(["downgrade", "0019"])

    with pytest.raises(SystemExit, match="is not a revision earlier than the database's, 0019"):
        main(["downgrade", value])

    assert revision(settings) == "0019"


def test_downgrade_refuses_a_database_nobody_migrated(tmp_path, monkeypatch):
    path = tmp_path / "empty.db"
    path.touch()
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(path))

    with pytest.raises(SystemExit, match="is not a revision earlier than the database's, None"):
        main(["downgrade", "0019"])


def test_downgrade_needs_a_database(tmp_path, monkeypatch):
    monkeypatch.setenv("JORGEX_SOCIAL_DATABASE_PATH", str(tmp_path / "none" / "none.db"))

    with pytest.raises(SystemExit, match="there is no database at"):
        main(["downgrade", "0019"])

    assert list(tmp_path.iterdir()) == []


def test_downgrade_stops_at_the_floor(settings, monkeypatch):
    """Further back it would drop who opted out and which comments were answered."""
    env_for(monkeypatch, settings)
    newest = revision(settings)
    for below in ("0013", "0001"):
        with pytest.raises(SystemExit, match="does not go below 0014.*opted out"):
            main(["downgrade", below])
    assert revision(settings) == newest

    main(["downgrade", "0014"])
    assert revision(settings) == "0014"


def add_post(db, post_id, status="draft", account="instagram", key=None) -> None:
    db.execute(
        "INSERT OR IGNORE INTO connections (id, network, external_account_id, username, status)"
        " VALUES (?, ?, '1784', 'account', 'ok')",
        (account, account),
    )
    db.execute(
        "INSERT INTO posts (id, account_id, type, status, caption, idempotency_key,"
        " content_hash, created_at, updated_at)"
        " VALUES (?, ?, 'image', ?, 'c', ?, 'h', 't', 't')",
        (post_id, account, status, key),
    )


def contents(settings) -> list[str]:
    with closing(sqlite3.connect(settings.database_path)) as db:
        return list(db.iterdump())


def files(settings) -> set[str]:
    """What the command leaves next to the database, but for its locks and SQLite's own files."""
    return {
        path.name
        for path in settings.database_path.parent.iterdir()
        if not path.name.endswith((".lock", ".db-wal", ".db-shm"))
    }


@pytest.mark.parametrize("status", ["publishing", "outcome_unknown"])
def test_downgrade_refuses_while_a_post_is_in_doubt(settings, monkeypatch, status):
    """An earlier version can publish it again, with a label or without."""
    env_for(monkeypatch, settings)
    with closing(sqlite3.connect(settings.database_path)) as db, db:
        add_post(db, "in-doubt", status)
        add_post(db, "settled", "published")
    before = contents(settings)

    with pytest.raises(SystemExit, match="error: 1 post.*publish.*again.*: in-doubt$"):
        main(["downgrade", "0019"])

    assert contents(settings) == before


@pytest.fixture
def shared_key(settings):
    """Two accounts with one idempotency key: only the undoing of 0016, four steps down, finds
    that the earlier schema cannot hold them."""
    with closing(sqlite3.connect(settings.database_path)) as db, db:
        add_post(db, "one", account="instagram", key="same")
        add_post(db, "two", account="simulation", key="same")


def test_a_downgrade_that_cannot_reach_the_end_changes_nothing(settings, monkeypatch, shared_key):
    env_for(monkeypatch, settings)
    before, there = contents(settings), files(settings)

    with pytest.raises(SystemExit) as refused:
        main(["downgrade", "0015"])

    assert str(refused.value).startswith("error: UNIQUE constraint failed")
    assert "the database was not touched" in str(refused.value)
    assert contents(settings) == before
    assert files(settings) == there


def test_the_copy_is_private_whatever_the_umask(settings):
    """It holds the whole database: credentials, tokens and who wrote."""
    from jorgex_social.cli import acquire_migration_lock, temporary_database

    previous = os.umask(0)
    try:
        with (
            acquire_migration_lock(settings),
            temporary_database(settings) as scratch,
            closing(sqlite3.connect(settings.database_path)) as live,
            closing(sqlite3.connect(scratch.database_path)) as copy,
        ):
            live.backup(copy)
            copy.execute("CREATE TABLE probe (id)")  # SQLite's own files are there now
            modes = {
                path.name: path.stat().st_mode & 0o777
                for path in settings.database_path.parent.glob("*.tmp*")
            }
    finally:
        os.umask(previous)

    assert len(modes) >= 2
    assert set(modes.values()) == {0o600}


@pytest.mark.parametrize("argv", [["downgrade", "0019"], ["migrate"]])
def test_a_copy_left_by_a_killed_command_is_removed(settings, monkeypatch, argv):
    """With a journal that belongs to nothing."""
    from jorgex_social.cli import temporary_database

    env_for(monkeypatch, settings)
    there = files(settings)
    with temporary_database(settings) as scratch:
        left = scratch.database_path
    assert left.parent == settings.database_path.parent
    for suffix in ("", "-wal", "-shm", "-journal"):
        left.with_name(left.name + suffix).write_bytes(b"left behind")

    main(argv)

    assert files(settings) == there


def test_a_downgrade_that_fails_on_the_real_database_says_where_it_is(
    settings, monkeypatch, shared_key
):
    """Something wrote after the rehearsal: the API, left running."""
    env_for(monkeypatch, settings)
    monkeypatch.setattr("jorgex_social.cli.rehearse_downgrade", lambda *_: None)

    with pytest.raises(SystemExit) as refused:
        main(["downgrade", "0015"])

    assert str(refused.value).startswith("error: UNIQUE constraint failed")
    assert "the database is at revision 0016" in str(refused.value)
    assert revision(settings) == "0016"


def test_a_downgrade_with_no_room_for_the_copy_changes_nothing(settings, monkeypatch):
    env_for(monkeypatch, settings)
    before, there = contents(settings), files(settings)
    limit = 100_000  # room for SQLite's shared memory file, not for the copy
    assert settings.database_path.stat().st_size > limit

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import resource; from jorgex_social.cli import main;"
            f"resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, {limit}));"
            "main(['downgrade', '0019'])",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert child.returncode == 1
    assert child.stderr.startswith("error: ") and "Traceback" not in child.stderr
    assert "the database was not touched" in child.stderr
    assert contents(settings) == before
    assert files(settings) == there


def test_migrate_waits_for_a_downgrade(settings, monkeypatch):
    from jorgex_social.cli import acquire_migration_lock

    env_for(monkeypatch, settings)
    main(["downgrade", "0019"])

    with acquire_migration_lock(settings):
        child = subprocess.Popen(
            [sys.executable, "-c", "from jorgex_social.cli import main; main(['migrate'])"],
            stdout=subprocess.DEVNULL,
        )
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=4)
            assert revision(settings) == "0019"
        except BaseException:
            child.kill()
            raise

    assert child.wait(timeout=30) == 0
    assert revision(settings) != "0019"


@pytest.mark.parametrize("argv", [["downgrade", "0018"], ["migrate"]])
def test_both_hold_the_migration_lock_until_the_end(settings, monkeypatch, argv):
    env_for(monkeypatch, settings)
    if argv == ["migrate"]:
        main(["downgrade", "0018"])
    path = settings.database_path.with_name(settings.database_path.name + ".migrate.lock")
    held = []

    def note(_connection):
        with path.open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)

    event.listen(Engine, "commit", note)
    try:
        main(argv)
    finally:
        event.remove(Engine, "commit", note)

    assert len(held) >= 2 and all(held)


@pytest.mark.parametrize("argv", [["migrate"], ["downgrade", "0019"]])
def test_a_database_of_a_newer_version_is_named_as_such(settings, monkeypatch, argv):
    env_for(monkeypatch, settings)
    settings.secret_key_file.unlink()
    set_revision(settings, "9999")

    with pytest.raises(SystemExit, match='9999.*newer version.*"Rolling back" in INSTALL.md'):
        main(argv)

    assert revision(settings) == "9999"
    assert not settings.secret_key_file.exists()
