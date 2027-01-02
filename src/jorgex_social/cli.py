import argparse
import fcntl
import getpass
import json
import logging
import signal
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from importlib import resources
from pathlib import Path

import uvicorn
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from jorgex_social import logs, restore, worker
from jorgex_social.access import operator
from jorgex_social.access.models import ApiToken
from jorgex_social.access.tokens import Group, Level, TokenError, create_token, revoke_token
from jorgex_social.account import appearance, scope
from jorgex_social.account.connection import ConnectionTask, connect, status_at
from jorgex_social.account.credential import NotConnected
from jorgex_social.account.crypto import SecretKeyError, ensure_key, load_key
from jorgex_social.account.models import Connection, ConnectionStatus
from jorgex_social.clock import Clock, SystemClock
from jorgex_social.config import Settings
from jorgex_social.db import make_engine, make_sessionmaker
from jorgex_social.instagram import Clients, network_for
from jorgex_social.instagram.client import InstagramClient
from jorgex_social.instagram.errors import InstagramError
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.oauth import store as oauth
from jorgex_social.publishing.models import AttemptResult, Post, PostStatus, PublishAttempt
from jorgex_social.publishing.worker import (
    SIMULATED_PUBLIC_URL,
    STALE_ATTEMPT,
    PublishTask,
    PurgeTask,
)
from jorgex_social.replies.task import ReplyTask, stalled
from jorgex_social.stats.snapshots import SnapshotTask

log = logging.getLogger(__name__)


def alembic_config(settings: Settings) -> Config:
    config = Config()
    config.set_main_option("script_location", str(resources.files("jorgex_social") / "migrations"))
    config.set_main_option("sqlalchemy.url", settings.database_url)
    return config


def known_revisions(settings: Settings) -> set[str]:
    script = ScriptDirectory.from_config(alembic_config(settings))
    return {r.revision for r in script.walk_revisions()}


def current_revision(settings: Settings) -> str | None:
    """The revision the database is at, None before its first migration. Exits when this version
    does not have it: a newer one migrated the database, and only that one can take it back."""
    engine = make_engine(settings, write=False)
    try:
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()
    if current is not None and current not in known_revisions(settings):
        raise SystemExit(
            f"error: the database is at revision {current}, from a newer version of jorgex-social "
            'than this one: see "Rolling back" in INSTALL.md'
        )
    return current


def migrate(settings: Settings) -> None:
    with acquire_migration_lock(settings):
        current_revision(settings)  # exits if a newer version migrated the database
        command.upgrade(alembic_config(settings), "head")
        if ensure_key(settings.secret_key_file):
            log.warning(
                "created the secret key that encrypts the stored credential; back it up "
                "separately from the database backups",
                extra={"path": str(settings.secret_key_file)},
            )


def parse_grants(values: list[str]) -> dict[str, str]:
    grants = {}
    for value in values:
        group, sep, level = value.partition("=")
        if not sep:
            raise TokenError(f"expected GROUP=LEVEL, got {value!r}")
        grants[group] = level
    return grants


def token_account(session, value: str, network: str) -> Connection:
    """The connected account of `network` that `value` names: its username, or its `account_id` as
    list-tokens shows it. A token works on one account and cannot be moved, so an install connects
    the account first."""
    accounts = scope.accounts_of(session, network, connected_only=True)
    if not accounts:
        raise TokenError(
            "no account is connected: connect one first with `jorgex-social connect-instagram`"
        )
    for account in accounts:
        if account.username == value:
            return account
    for account in accounts:
        if account.id == value:
            return account
    raise TokenError(f"no connected account is named or identified by {value!r}")


def cmd_create_token(args: argparse.Namespace, settings: Settings) -> None:
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        account = token_account(session, args.account, network_for(settings))
        token, secret = create_token(session, args.name, parse_grants(args.grant), account.id)
        result = {
            "name": token.name,
            "account": {
                "id": account.external_account_id or None,
                "network": account.network,
                "username": account.username,
                "connection_id": account.id,
            },
            "permissions": token.permissions,
            "token": secret,
        }
    print(json.dumps(result, indent=2))
    print("Store the token now; it cannot be shown again.", file=sys.stderr)


def cmd_revoke_token(args: argparse.Namespace, settings: Settings) -> None:
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        token = revoke_token(session, args.name)
        print(json.dumps({"name": token.name, "revoked_at": token.revoked_at.isoformat()}))


def cmd_list_tokens(_: argparse.Namespace, settings: Settings) -> None:
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        # The account each token works on: with two accounts, a token's name alone no longer says.
        # `account_id` is the value `create-token --account` takes; the username is easier to read.
        accounts = {c.id: c for c in session.scalars(select(Connection))}
        tokens = [
            {
                "name": t.name,
                "account": accounts[t.account_id].username if t.account_id in accounts else None,
                "account_id": t.account_id,
                "prefix": t.prefix,
                "permissions": t.permissions,
                "created_at": t.created_at.isoformat(),
                "last_used_at": t.last_used_at and t.last_used_at.isoformat(),
                "revoked_at": t.revoked_at and t.revoked_at.isoformat(),
            }
            for t in session.scalars(select(ApiToken).order_by(ApiToken.created_at))
        ]
    print(json.dumps(tokens, indent=2))


def cmd_list_grants(_: argparse.Namespace, settings: Settings) -> None:
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        print(json.dumps(oauth.list_grants(session), indent=2))


def cmd_revoke_grant(args: argparse.Namespace, settings: Settings) -> None:
    """Ends grants and their tokens. Clients stay registered: a client that still holds its id
    would otherwise be stuck until it is logged out by hand (`claude mcp logout <name>`)."""
    sessions = make_sessionmaker(make_engine(settings))
    now = SystemClock().now()
    with sessions() as session, session.begin():
        if args.all:
            print(json.dumps({"revoked": oauth.revoke_all(session, now, "operator")}))
        else:
            grant = oauth.revoke_grant(session, args.id, now)
            print(json.dumps({"id": grant.id, "revoked_at": grant.revoked_at.isoformat()}))


def read_secret(prompt: str) -> str:
    """From the terminal without echo, or from a pipe. Never from an argument, which would stay
    in the shell history and in the process list."""
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return sys.stdin.readline()


def read_new_password() -> str:
    password = read_secret("New operator password (not shown): ").rstrip("\r\n")
    if sys.stdin.isatty() and read_secret("Repeat it: ").rstrip("\r\n") != password:
        raise SystemExit("error: the passwords do not match")
    return password


def cmd_create_operator(_: argparse.Namespace, settings: Settings) -> None:
    password = read_new_password()
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        operator.create_operator(session, password, SystemClock().now())
    print("Operator created. Run enroll-totp next: signing in needs the second factor.")


def cmd_set_password(_: argparse.Namespace, settings: Settings) -> None:
    password = read_new_password()
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        operator.set_password(session, password, SystemClock().now())
    print("Password changed; every browser was signed out and every OAuth grant revoked.")


def cmd_enroll_totp(_: argparse.Namespace, settings: Settings) -> None:
    key = load_key(settings.secret_key_file)
    secret = operator.new_totp_secret()
    # The URI holds the secret: it goes to this terminal only, never to a log.
    print("Add this to your authenticator app (most can import the URI as text):")
    print(operator.provisioning_uri(secret))
    print(f"Or type the key by hand: {secret}")
    code = input("Code shown by the app: ") if sys.stdin.isatty() else sys.stdin.readline()
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        operator.enroll_totp(session, key, secret, code, SystemClock().now())
    print("Second factor enrolled; every browser was signed out and every OAuth grant revoked.")


def cmd_reset_appearance(_: argparse.Namespace, settings: Settings) -> None:
    """The way back when the operator's own CSS hides the page that could undo it."""
    sessions = make_sessionmaker(make_engine(settings))
    with sessions() as session, session.begin():
        changed = appearance.update_by_operator(session, SystemClock().now(), reset=True)
    print(json.dumps({"reset": changed}))


def cmd_connect_instagram(args: argparse.Namespace, settings: Settings) -> None:
    key = load_key(settings.secret_key_file)
    token = read_secret("Instagram access token (not shown): ").strip()
    if not token:
        raise SystemExit("error: no token given on standard input")
    clock = SystemClock()
    # "me" until the account is known: connecting only reads /me and renews the token.
    instagram = FakeInstagram(clock) if settings.simulation else InstagramClient(token, "me")
    result = connect(
        make_sessionmaker(make_engine(settings)),
        instagram,
        token,
        key,
        clock.now(),
    )
    connection = result.connection
    shown = {
        "result": "added" if result.added else "refreshed",
        "network": connection.network,
        "username": connection.username,
        "account_type": connection.account_type,
        "credential_expires_at": connection.credential_expires_at.isoformat(),
    }
    if result.carried is not None:
        # What the pre-existing row already owned: connecting the wrong account would keep it.
        shown["carried"] = result.carried
    print(json.dumps(shown, indent=2))


def cmd_serve(args: argparse.Namespace, settings: Settings) -> None:
    logs.configure()
    uvicorn.run(
        "jorgex_social.api:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        log_config=None,
        # The client address behind the proxy: sign-in limits are per address, and without this
        # every request would share the proxy's.
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )


def acquire_worker_lock(settings: Settings):
    """Only one worker per database: two would both publish what is due, and a live attempt of
    one could look dead to the other. The lock is released when the process exits, even on a
    crash; keep the returned file open while the worker runs."""
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    path = settings.database_path.with_name(settings.database_path.name + ".worker.lock")
    lock = path.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise SystemExit(
            f"error: a worker is already running on this database ({path}); stop it first"
        ) from None
    return lock


def _temporary_path(settings: Settings) -> Path:
    return settings.database_path.with_name(settings.database_path.name + ".tmp")


def _remove_temporary(settings: Settings) -> None:
    path = _temporary_path(settings)
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def acquire_migration_lock(settings: Settings):
    """One command at a time changes the schema: this waits for the other to end. Alembic works
    out its steps once, so a `migrate` in the middle of a downgrade would cross it. Keep the
    returned file open while it lasts. It removes the temporary database a killed command left:
    whoever holds the lock is the only one that could be using it."""
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    lock = settings.database_path.with_name(settings.database_path.name + ".migrate.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    _remove_temporary(settings)
    return lock


@contextmanager
def temporary_database(settings: Settings) -> Iterator[Settings]:
    """The settings of an empty database next to the real one, removed at the end with whatever
    SQLite left by it. Hold the migration lock: the name is always the same."""
    path = _temporary_path(settings)
    try:
        # It will hold everything the real one does. SQLite gives its own files the same mode.
        path.touch()
        path.chmod(0o600)
        yield replace(settings, database_path=path)
    finally:
        _remove_temporary(settings)


# The earliest revision `downgrade` goes back to.
FLOOR = "0014"
# A migration that refuses, rows the earlier schema cannot hold, or no room on the disk.
DATABASE_ERRORS = (RuntimeError, DBAPIError, sqlite3.Error)


def _reason(exc: Exception) -> object:
    """SQLite's own message, without the statement or its values."""
    return exc.orig if isinstance(exc, DBAPIError) else exc


def posts_in_doubt(settings: Settings) -> list[str]:
    """The posts that may be live already, of every account."""
    sessions = make_sessionmaker(make_engine(settings, write=False))
    in_doubt = Post.status.in_((PostStatus.PUBLISHING, PostStatus.OUTCOME_UNKNOWN))
    with sessions() as session:
        return list(session.scalars(select(Post.id).where(in_doubt).order_by(Post.id)))


def check_downgrade(settings: Settings, revision: str) -> str:
    """The revision the database leaves, when it can go back to `revision`. Exits when it cannot."""
    current = current_revision(settings)
    script = ScriptDirectory.from_config(alembic_config(settings))

    def before(upper: str | None) -> set[str]:
        return {r.revision for r in script.iterate_revisions(upper or "base", "base")} - {upper}

    if revision not in before(current):
        raise SystemExit(
            f"error: {revision!r} is not a revision earlier than the database's, {current}"
        )
    if revision in before(FLOOR):
        raise SystemExit(
            f"error: downgrade does not go below {FLOOR}: further back it would drop who opted out "
            "and which comments were already answered"
        )
    if in_doubt := posts_in_doubt(settings):
        raise SystemExit(
            f"error: {len(in_doubt)} post(s) are publishing or outcome_unknown, and an earlier "
            "version can publish them again. Start this version, let them finish or resolve them, "
            f"and downgrade again: {', '.join(in_doubt)}"
        )
    return current


def rehearse_downgrade(settings: Settings, revision: str) -> None:
    """The whole way down on a copy: a step can refuse after others are done, and what those
    dropped would not come back."""
    with temporary_database(settings) as scratch:
        with (
            closing(sqlite3.connect(settings.database_path, timeout=30)) as live,
            closing(sqlite3.connect(scratch.database_path)) as copy,
        ):
            live.backup(copy)
        command.downgrade(alembic_config(scratch), revision)


def cmd_downgrade(args: argparse.Namespace, settings: Settings) -> None:
    """Takes the database back to what an earlier version needs. It runs from the newer version,
    the only one that has the migrations to undo."""
    if not settings.database_path.exists():
        raise SystemExit(f"error: there is no database at {settings.database_path}")
    with acquire_worker_lock(settings), acquire_migration_lock(settings):
        try:
            current = check_downgrade(settings, args.revision)
            rehearse_downgrade(settings, args.revision)
        except DATABASE_ERRORS as exc:
            raise SystemExit(
                f"error: {_reason(exc)}\nEverything is tried first on a temporary copy next to the "
                "database, which needs room for it: the database was not touched."
            ) from None
        try:
            command.downgrade(alembic_config(settings), args.revision)
        except DATABASE_ERRORS as exc:
            raise SystemExit(
                f"error: {_reason(exc)}\nIt worked on a copy, so check that both services are "
                "stopped and the disk has room. Nothing is half done: the database is at revision "
                f"{current_revision(settings)}."
            ) from None
    print(json.dumps({"from": current, "to": args.revision}))


def cmd_restore(_: argparse.Namespace, settings: Settings) -> None:
    """Everything happens in a copy next to the database, which only changes at the very end."""
    if sys.stdin.isatty():
        raise SystemExit(
            "error: the backup is read from standard input: jorgex-social restore < backup.db"
        )
    print("Reading the backup from standard input.", file=sys.stderr)
    with acquire_worker_lock(settings), acquire_migration_lock(settings):
        try:
            with temporary_database(settings) as scratch:
                revision = restore.receive(sys.stdin.buffer, scratch.database_path)
                if revision not in known_revisions(scratch):
                    raise restore.RestoreError(
                        f"the backup is at revision {revision}, from a newer version of "
                        "jorgex-social than this one: install that version, or a later one"
                    )
                command.upgrade(alembic_config(scratch), "head")
                now = SystemClock().now()
                engine = make_engine(scratch)
                try:
                    with make_sessionmaker(engine)() as session, session.begin():
                        report = restore.stop_everything(session, settings, now)
                finally:
                    engine.dispose()
                kept = restore.put_in_place(scratch.database_path, settings.database_path, now)
        except restore.NotFinished as exc:
            raise SystemExit(f"error: {exc}") from None
        except (*DATABASE_ERRORS, OSError) as exc:
            raise SystemExit(
                f"error: {_reason(exc)}\nThe backup is prepared next to the database, which needs "
                "room for a few copies of it: the live database was not touched."
            ) from None
    print(json.dumps({"backup_revision": revision, **kept, **report}, indent=2))
    if report["secret_key"]["problem"]:
        print(
            f"The secret key needs attention: {report['secret_key']['problem']}. Put back the key "
            "the backup was made with before you start the services. Without it, run enroll-totp "
            "and connect-instagram again.",
            file=sys.stderr,
        )
    print(
        "Every account has its kill switch on, so nothing is published or answered. Before you "
        'start the services, follow "Restore" in INSTALL.md with this report: what happened since '
        "the backup is not in the database, and what you revoked works again.",
        file=sys.stderr,
    )


def worker_tasks(
    settings: Settings, clock: Clock, sessions: sessionmaker, key: bytes | None
) -> list[worker.Task]:
    """What the worker runs each pass: the media purge, then the tasks of every account of the
    mode. Each connection gets its own client and its own set of tasks, built the first pass the
    account is seen; building one account's client can fail and then only that account stops."""
    network = network_for(settings)
    public_url = settings.public_url or (SIMULATED_PUBLIC_URL if settings.simulation else None)
    clients = Clients(settings, clock, key)
    # When the previous pass and this one started, or the worker before the first. An account that
    # joins later, or whose client could not be built, was not waiting for a busy worker until then.
    previous_pass = this_pass = clock.now()

    def accounts(sessions: sessionmaker) -> list[Connection]:
        """In simulation every row of the network is a fake account, connected or not yet; in real
        mode only the connections that have an account, so the row a first write created before
        `connect-instagram` is not worked on. Called once, at the start of each pass."""
        nonlocal previous_pass, this_pass
        previous_pass, this_pass = this_pass, clock.now()
        with sessions() as session:
            return scope.accounts_of(session, network, connected_only=not settings.simulation)

    def tasks_for(account: Connection) -> list[worker.Task]:
        instagram = clients(account)
        return [
            PublishTask(
                instagram,
                clock,
                settings.media_dir,
                public_url,
                account_id=account.id,
                grace=timedelta(minutes=settings.publish_grace_minutes),
                started_at=previous_pass,
            ),
            SnapshotTask(instagram, clock, account_id=account.id),
            ConnectionTask(instagram, clock, key, account_id=account.id),
            # After the connection check, which in simulation is what records the account's id.
            ReplyTask(
                instagram,
                clock,
                account_id=account.id,
                poll_every=timedelta(seconds=settings.reply_poll_seconds),
                hourly_private_cap=settings.hourly_private_reply_cap,
                hourly_public_cap=settings.hourly_public_reply_cap,
                per_minute=settings.replies_per_minute,
                retention=timedelta(days=settings.retention_days),
                cooldown=timedelta(minutes=settings.reply_cooldown_minutes),
                webhook=settings.webhook_enabled,
                opt_out_words=settings.opt_out_words,
            ),
        ]

    return [
        PurgeTask(settings.media_dir, clock),
        worker.AccountTasks(accounts, tasks_for, clock, forget=clients.forget),
    ]


def cmd_worker(_: argparse.Namespace, settings: Settings) -> None:
    lock = acquire_worker_lock(settings)  # noqa: F841  (held until the process exits)
    logs.configure()
    stop = threading.Event()
    sessions = make_sessionmaker(make_engine(settings))
    clock = SystemClock()
    # One key for the clients and the renewals, so a renewed credential is always readable.
    key = (
        None
        if settings.simulation and not settings.secret_key_file.exists()
        else load_key(settings.secret_key_file)
    )
    if settings.simulation:
        # The one fake account: created now, as the first write does, so a fresh simulation has an
        # account to work on. Its id and username are filled by the connection check.
        with sessions() as session, session.begin():
            scope.current_account(session, network_for(settings))
    tasks = worker_tasks(settings, clock, sessions, key)
    # Setting the Event from a signal handler can deadlock with the loop waiting on it, so the
    # loop runs in a thread (which inherits the blocked mask) and the main thread waits for the
    # signal synchronously. `docker stop` sends SIGTERM.
    signals = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    loop = threading.Thread(
        target=worker.run,
        args=(sessions, settings.worker_interval_seconds, stop, tasks),
        name="worker",
    )
    loop.start()
    signal.sigwait(signals)
    stop.set()
    loop.join()


def cmd_worker_health(_: argparse.Namespace, settings: Settings) -> None:
    """The worker's healthcheck: fails when an account the worker should be polling has gone too
    long without a completed poll of its comments and messages, which is what a hung worker or a
    poll that keeps failing look like from outside. Only reads the database."""
    sessions = make_sessionmaker(make_engine(settings, write=False))
    now = SystemClock().now()
    with sessions() as session:
        # Publishing holds the whole pass, every account's polls included, and a carousel of
        # videos can take longer than the limit: busy, not hung, until the attempt could only
        # belong to a dead worker. That excuses no account whose credential is known to be dead:
        # its polls would not complete anyway, and one good check is a recovery to Docker.
        publishing = session.scalar(
            select(PublishAttempt.id).where(
                PublishAttempt.result == AttemptResult.IN_PROGRESS,
                PublishAttempt.started_at > now - STALE_ATTEMPT,
            )
        )
        interval = max(settings.reply_poll_seconds, settings.worker_interval_seconds)
        late = stalled(
            scope.accounts_of(session, network_for(settings)), now, timedelta(seconds=interval)
        )
        if publishing:
            working = {ConnectionStatus.OK, ConnectionStatus.EXPIRING}
            late = [account for account in late if status_at(account, now) not in working]
        # The connection's own state too: a credential revoked since its last check, or a long rate
        # limit, also stops the polls before the hourly check can say so. A missing permission to
        # read comments or messages stops them with the connection still `ok`.
        lines = [
            f"{account.username or account.id}: replies last polled "
            f"{account.replies_polled_at.isoformat() if account.replies_polled_at else 'never'}"
            f" (status {account.status}, connection checked "
            f"{account.checked_at.isoformat() if account.checked_at else 'never'})"
            for account in late
        ]
    if lines:
        raise SystemExit("\n".join(lines))
    print("ok (publishing)" if publishing else "ok")


class RemovedOption(argparse.Action):
    """A flag that existed and does not any more: the operator gets the reason, not argparse's
    "unrecognized arguments"."""

    def __init__(self, option_strings, dest, reason, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)
        self.reason = reason

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"{option_string} was removed: {self.reason}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jorgex-social")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply database migrations")
    downgrade = sub.add_parser(
        "downgrade",
        help=(
            "undo database migrations, to go back to an earlier version; run it from the newer "
            "one with both services stopped"
        ),
    )
    downgrade.add_argument("revision", help="the last migration the earlier version has")

    sub.add_parser(
        "restore",
        help=(
            "replace the database with a backup read from standard input, with both services "
            "stopped; every account's kill switch is left on"
        ),
    )

    token = sub.add_parser(
        "create-token", help="create an API token for one account and print it once"
    )
    token.add_argument("--name", required=True)
    token.add_argument(
        "--account",
        required=True,
        metavar="USERNAME|ACCOUNT_ID",
        help=(
            "the connected account the token works on: its username, or its account_id (the "
            "connection's id), exactly as list-tokens shows them; a token can reach that account "
            "only"
        ),
    )
    token.add_argument(
        "--grant",
        action="append",
        default=[],
        metavar="GROUP=LEVEL",
        help=(
            f"groups: {', '.join(g.value for g in Group)}; "
            f"levels: {', '.join(lv.value for lv in Level)}; ungranted groups are denied"
        ),
    )

    revoke = sub.add_parser("revoke-token", help="revoke an API token by name")
    revoke.add_argument("--name", required=True)

    sub.add_parser("list-tokens", help="list API tokens without their secrets")

    sub.add_parser("list-grants", help="list what OAuth clients were allowed, without tokens")
    revoke_grant = sub.add_parser(
        "revoke-grant", help="end an OAuth grant and its tokens; the client stays registered"
    )
    which = revoke_grant.add_mutually_exclusive_group(required=True)
    which.add_argument("--id", help="the grant's id, as list-grants shows it")
    which.add_argument("--all", action="store_true", help="every grant still in force")

    connect_ig = sub.add_parser(
        "connect-instagram",
        help=(
            "add one of your own Instagram accounts, or refresh its credential, with a token read "
            "from standard input"
        ),
    )
    connect_ig.add_argument(
        "--replace",
        action=RemovedOption,
        reason=(
            "connecting a different Instagram account now adds it as another account of the "
            "installation; no account, post or token is replaced"
        ),
        help=argparse.SUPPRESS,
    )

    sub.add_parser(
        "create-operator",
        help="create the web interface's operator, reading the password from standard input",
    )
    sub.add_parser("set-password", help="change the operator's password, read from standard input")
    sub.add_parser(
        "enroll-totp", help="set up the operator's second factor (TOTP), confirming one code"
    )

    sub.add_parser(
        "reset-appearance",
        help="put the web interface's name, CSS and icon back to the defaults",
    )

    serve = sub.add_parser("serve", help="run the API server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    sub.add_parser("worker", help="run the background worker")
    sub.add_parser(
        "worker-health",
        help=(
            "exit with an error when the worker has stopped polling an account's comments and "
            "messages (the worker container's healthcheck)"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    try:
        match args.command:
            case "migrate":
                logs.configure()
                migrate(settings)
            case "downgrade":
                cmd_downgrade(args, settings)
            case "restore":
                cmd_restore(args, settings)
            case "create-token":
                cmd_create_token(args, settings)
            case "revoke-token":
                cmd_revoke_token(args, settings)
            case "list-tokens":
                cmd_list_tokens(args, settings)
            case "list-grants":
                cmd_list_grants(args, settings)
            case "revoke-grant":
                cmd_revoke_grant(args, settings)
            case "connect-instagram":
                cmd_connect_instagram(args, settings)
            case "create-operator":
                cmd_create_operator(args, settings)
            case "set-password":
                cmd_set_password(args, settings)
            case "enroll-totp":
                cmd_enroll_totp(args, settings)
            case "reset-appearance":
                cmd_reset_appearance(args, settings)
            case "serve":
                cmd_serve(args, settings)
            case "worker":
                cmd_worker(args, settings)
            case "worker-health":
                cmd_worker_health(args, settings)
    # Messages of these errors never carry the token (instagram/client.py, account/crypto.py).
    except (
        TokenError,
        oauth.OAuthError,
        operator.OperatorError,
        SecretKeyError,
        NotConnected,
        InstagramError,
    ) as exc:
        raise SystemExit(f"error: {exc}") from None
