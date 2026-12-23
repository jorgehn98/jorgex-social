"""Puts a backup in the place of the live database (`jorgex-social restore`).

A restored database does not know what was published, answered, revoked or opted out of since the
backup, and publishing a post twice cannot be undone. So nothing in it may act by itself: every
account's kill switch is on, a post that may have gone out is left for the listing or a person to
settle, no rule answers what was written before the restore, and what became valid again is
reported.

Everything is prepared in a copy next to the live database, which is only written at the very end,
in one transaction of SQLite's."""

import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from jorgex_social.access import operator
from jorgex_social.access.models import ApiToken, OperatorSession
from jorgex_social.account import audit, crypto, kill_switch
from jorgex_social.account.credential import unseal
from jorgex_social.account.models import ActorType, Connection, Outcome
from jorgex_social.config import Settings
from jorgex_social.oauth import store as oauth
from jorgex_social.publishing.media import path_of
from jorgex_social.publishing.models import (
    AttemptResult,
    Media,
    Post,
    PostStatus,
    PublishAttempt,
)
from jorgex_social.publishing.worker import ACTIVE
from jorgex_social.replies.models import Delivery, DeliveryStatus, Reason, Rule

CAUSE = {"cause": "restored"}
# What SQLite keeps next to a database.
SIDE_FILES = ("-wal", "-shm", "-journal")


class RestoreError(RuntimeError):
    pass


class NotFinished(RestoreError):
    """It stopped while taking the place of the live database, so that one may have changed. The
    message says where everything is."""


def receive(source: BinaryIO, path: Path) -> str:
    """Writes the backup to `path` and returns the revision it is at."""
    with path.open("wb") as copy:
        shutil.copyfileobj(source, copy)
    if path.stat().st_size == 0:
        raise RestoreError("nothing arrived on standard input: jorgex-social restore < backup.db")
    if _damaged(path):
        raise RestoreError("the backup is not a SQLite database, or it is damaged")
    with closing(sqlite3.connect(path)) as db:
        try:
            versions = db.execute("SELECT version_num FROM alembic_version").fetchall()
        except sqlite3.OperationalError:
            versions = []
    if len(versions) != 1:
        raise RestoreError("the backup is not a database of jorgex-social")
    return versions[0][0]


def _damaged(path: Path) -> bool:
    try:
        with closing(sqlite3.connect(path, timeout=30)) as db:
            return db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
    except sqlite3.DatabaseError as exc:
        # The low byte is the error; the rest only details it. Any other, such as a lock or no
        # room, says nothing about the file.
        if exc.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return True
        raise


def stop_everything(session: Session, settings: Settings, now: datetime) -> dict[str, Any]:
    """Leaves nothing in the restored database that acts by itself, and reports what a person has
    to look at. Identifiers, counts and names only."""
    accounts = []
    for account in session.scalars(select(Connection).order_by(Connection.id)):
        accounts.append(
            {
                "id": account.id,
                "network": account.network,
                "username": account.username,
                "kill_switch_was_on": account.kill_switch,
            }
        )
        kill_switch.set_state(session, account, True, now)
        account.kill_switch_updated_at = now  # also when it was on already
        audit.record(
            session,
            now,
            "kill_switch.on",
            account_id=account.id,
            actor_type=ActorType.OPERATOR,
            detail=CAUSE,
        )
    may_be_live = or_(
        Post.status.in_((PostStatus.PUBLISHING, PostStatus.OUTCOME_UNKNOWN)),
        (Post.status == PostStatus.SCHEDULED) & (Post.scheduled_for <= now),
    )
    for post in session.scalars(select(Post).where(may_be_live)).all():
        _leave_in_doubt(session, post, now)
    # Nothing is being published, so nobody has to download any file.
    session.execute(update(Media).values(url_token=None, url_expires_at=None))
    skipped = session.execute(
        update(Delivery)
        .where(Delivery.status == DeliveryStatus.PENDING)
        .values(status=DeliveryStatus.SKIPPED, reason=Reason.KILL_SWITCH, finished_at=now)
    ).rowcount
    # What was written before may have been answered already. Not left to a poll with the switch on:
    # one can miss a media, and a rule waiting for a post reads its comments again once bound.
    session.execute(update(Rule).where(Rule.active.is_(True)).values(activated_at=now))
    # Those closed since the backup would open again, even after a change of password.
    session.execute(delete(OperatorSession))
    session.flush()
    return {
        "accounts": accounts,
        "posts_in_doubt": _posts(session, PostStatus.OUTCOME_UNKNOWN),
        "scheduled_posts": _posts(session, PostStatus.SCHEDULED),
        "skipped_deliveries": skipped,
        "missing_media": _missing_media(session, settings.media_dir),
        "active_tokens": [
            {"name": token.name, "account_id": token.account_id}
            for token in session.scalars(
                select(ApiToken).where(ApiToken.revoked_at.is_(None)).order_by(ApiToken.name)
            )
        ],
        "active_grants": [
            {name: grant[name] for name in ("id", "client_name", "account_id")}
            for grant in oauth.list_grants(session)
            if grant["revoked_at"] is None and datetime.fromisoformat(grant["expires_at"]) > now
        ],
        "secret_key": _key_check(session, settings.secret_key_file),
    }


def _leave_in_doubt(session: Session, post: Post, now: datetime) -> None:
    """Closes what the post had open and adds an attempt that may have published it, which the
    worker settles from the account's listing, and never by publishing.

    Without a container the worker would take an open attempt for one that died before
    media_publish and publish the post, so this one has a value that is no container: Instagram
    gives no answer about it. It starts at the post's time, which is when a listed media can be
    taken for it. A post already in doubt with a container keeps that container, which can still
    prove it is live; having two attempts with it, it is not tried again: the backup cannot know
    whether it already was."""
    number = post.attempts[-1].number + 1 if post.attempts else 1
    container, started_at = f"restored-{number}", post.scheduled_for
    for attempt in post.attempts:
        if attempt.resolved_at is None and attempt.result in (
            AttemptResult.IN_PROGRESS,
            AttemptResult.UNKNOWN,
        ):
            if post.status == PostStatus.OUTCOME_UNKNOWN and attempt.container_ref:
                container, started_at = attempt.container_ref, attempt.started_at
            attempt.result = AttemptResult.UNKNOWN
            attempt.ended_at = attempt.ended_at or now
            attempt.resolved_at = now  # `resolved_as` stays empty: nothing was found out
    session.add(
        PublishAttempt(
            post_id=post.id,
            number=number,
            started_at=started_at,
            ended_at=now,
            result=AttemptResult.UNKNOWN,
            container_ref=container,
        )
    )
    if post.status != PostStatus.OUTCOME_UNKNOWN:
        post.status = PostStatus.OUTCOME_UNKNOWN
        audit.record(
            session,
            now,
            "post.outcome_unknown",
            Outcome.ERROR,
            account_id=post.account_id,
            actor_type=ActorType.OPERATOR,
            object_type="post",
            object_id=post.id,
            detail=CAUSE,
        )


def _posts(session: Session, status: PostStatus) -> list[dict[str, Any]]:
    return [
        {
            "id": post.id,
            "account_id": post.account_id,
            "scheduled_for": post.scheduled_for.isoformat(),
        }
        for post in session.scalars(
            select(Post).where(Post.status == status).order_by(Post.scheduled_for, Post.id)
        )
    ]


def _missing_media(session: Session, media_dir: Path) -> list[dict[str, Any]]:
    """The files that posts still to go out need and are not on disk: they are not in the backup."""
    used: dict[str, list[str]] = {}
    for post in session.scalars(select(Post).where(Post.status.in_(ACTIVE)).order_by(Post.id)):
        for media_id in dict.fromkeys(post.media_ids):
            used.setdefault(media_id, []).append(post.id)
    return [
        {"id": media_id, "post_ids": posts}
        for media_id, posts in used.items()
        if not path_of(media_dir, session.get_one(Media, media_id)).exists()
    ]


def _key_check(session: Session, path: Path) -> dict[str, Any]:
    """Whether the secret key opens what is sealed in the database. A missing key is reported, not
    created: a new one would open nothing."""
    problem, key = None, None
    try:
        key = crypto.load_key(path)
    except (crypto.SecretKeyError, OSError) as exc:
        # Not load_key's advice to run `migrate`, whose new key would open nothing here.
        problem = str(exc) if path.exists() else f"the secret key file {path} is missing"

    def opens(read) -> bool:
        try:
            read()
        except crypto.SecretKeyError:
            return False
        return True

    sealed = session.scalars(
        select(Connection)
        .where(Connection.credential_encrypted.is_not(None))
        .order_by(Connection.id)
    )
    unreadable = [
        account.id
        for account in sealed
        if key is None or not opens(lambda account=account: unseal(key, account))
    ]
    person = operator.get_operator(session)
    if person is None or person.totp_secret_encrypted is None:
        second_factor = "not_enrolled"
    elif key is not None and opens(lambda: operator.totp_secret(key, person)):
        second_factor = "ok"
    else:
        second_factor = "unreadable"
    if problem is None and (unreadable or second_factor == "unreadable"):
        problem = f"the secret key {path} does not open everything the backup has sealed"
    return {
        "problem": problem,
        "unreadable_credentials": unreadable,
        "second_factor": second_factor,
    }


def put_in_place(prepared: Path, live: Path, now: datetime) -> dict[str, Any]:
    """Makes `prepared` the live database and keeps the one there was next to it. Copied over with
    SQLite's online backup, the live file changes in one transaction and stays the same file, so
    no WAL is left from before and its owner does not change. A live database that is missing or
    damaged cannot take that: what is left of it is moved aside and `prepared` takes its place."""
    kept = live.with_name(f"{live.name}.before-restore-{now:%Y%m%d-%H%M%S}")
    if kept.exists():
        raise RestoreError(f"{kept} already exists")
    exists = live.exists()
    damaged = exists and _damaged(live)
    if exists and not damaged:
        kept.touch(0o600, exist_ok=False)
        try:
            _copy(live, kept)
        except BaseException:
            kept.unlink()  # half written
            raise
        # From here on it is never deleted: an interruption can arrive with the copy already done,
        # and this is then all that is left of the previous database.
        try:
            _copy(prepared, live)
        except (sqlite3.Error, OSError, KeyboardInterrupt) as exc:
            raise NotFinished(
                f"{str(exc) or 'interrupted'}\nThe live database is either as it was or already "
                f"restored, never in between, and the previous one is in {kept}. Run restore again "
                "before you start the services. If the disk ran out of room, free some first: each "
                "try keeps another copy."
            ) from None
    else:
        # One file, with nothing pending in a WAL.
        with closing(sqlite3.connect(prepared)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
        try:
            for suffix in (*SIDE_FILES, ""):
                left = live.with_name(live.name + suffix)
                if left.exists():
                    left.rename(kept.with_name(kept.name + suffix)).chmod(0o600)
            prepared.replace(live)
        except (OSError, KeyboardInterrupt) as exc:
            raise NotFinished(
                f"{str(exc) or 'interrupted'}\nThe live database was missing or damaged, what was "
                f"left of it may be in {kept} by now, and the backup may not be in its place. Run "
                "restore again before you start the services, which would create an empty one."
            ) from None
    return {
        "previous_database": str(kept) if exists else None,
        "previous_database_damaged": damaged,
    }


def _copy(source: Path, target: Path) -> None:
    with (
        closing(sqlite3.connect(source, timeout=30)) as read,
        closing(sqlite3.connect(target, timeout=30)) as written,
    ):
        read.backup(written)
