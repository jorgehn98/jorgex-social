"""Connecting the account, renewing its credential and checking the connection's health."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from jorgex_social.access.models import ApiToken
from jorgex_social.account import audit, crypto, incidents, scope
from jorgex_social.account.credential import seal, unseal
from jorgex_social.account.models import (
    ActorType,
    Connection,
    ConnectionStatus,
    IncidentType,
    Outcome,
)
from jorgex_social.clock import Clock
from jorgex_social.instagram.errors import (
    AuthError,
    CredentialUnavailable,
    InstagramError,
    Refused,
)
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.instagram.types import Account, Instagram, PublishingLimit
from jorgex_social.oauth.models import OAuthGrant
from jorgex_social.publishing.models import AttemptResult, Post, PostStatus, PublishAttempt

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(hours=1)
EXPIRING_WITHIN = timedelta(days=10)
# A long-lived token lasts 60 days. Renewing below 50 (some ten days after the last renewal)
# leaves weeks to retry before EXPIRING_WITHIN, let alone expiry.
RENEW_BELOW = timedelta(days=50)
# Meta only renews a token at least this old (docs/research/references/instagram.md).
MIN_AGE_TO_RENEW = timedelta(hours=24)
PERSISTENT_ERRORS = 3
UNRESOLVED_AFTER = timedelta(hours=1)
# Expiry assumed for a token Meta would not renew at connect time (younger than 24 hours).
ESTIMATED_LIFETIME = timedelta(days=59)


def status_at(connection: Connection, now: datetime) -> ConnectionStatus:
    """Expiry is known without asking the network, so the status is right between checks."""
    expires_at = connection.credential_expires_at
    if expires_at is not None and expires_at <= now:
        return ConnectionStatus.EXPIRED
    if connection.status in {ConnectionStatus.REVOKED, ConnectionStatus.UNREADABLE}:
        return ConnectionStatus(connection.status)
    if expires_at is not None and expires_at - now < EXPIRING_WITHIN:
        return ConnectionStatus.EXPIRING
    return ConnectionStatus.OK


def should_renew(connection: Connection, now: datetime) -> bool:
    expires_at, refreshed_at = connection.credential_expires_at, connection.credential_refreshed_at
    if connection.credential_encrypted is None or expires_at is None or expires_at <= now:
        return False  # nothing to renew, or expired: Meta does not renew an expired token
    if refreshed_at is not None and now - refreshed_at < MIN_AGE_TO_RENEW:
        return False
    return expires_at - now < RENEW_BELOW


def _limits(limit: PublishingLimit) -> dict:
    return {
        "quota_usage": limit.quota_usage,
        "quota_total": limit.quota_total,
        "quota_duration_seconds": limit.quota_duration_seconds,
    }


@dataclass(frozen=True)
class ConnectResult:
    """What `connect` did: the account's row, whether it was added (a new row, or the draft row
    filled) rather than refreshed in place, and what the draft row already owned, when it was that
    row that got the account. The counts are of rows, not their contents."""

    connection: Connection
    added: bool
    carried: dict[str, int] | None = None


def connect(
    sessions: sessionmaker,
    instagram: Instagram,
    token: str,
    key: bytes,
    now: datetime,
) -> ConnectResult:
    """Stores the credential `instagram` was built with (`token`), after checking which account
    it opens and renewing it once: the renewal is how its expiry becomes known. The account is
    the one Instagram answers for that token: a row already bound to it is refreshed in place, the
    row a first write created is filled, or a new row is added. Another account's row, posts and
    tokens are never touched, and no row is deleted."""
    network = instagram.network
    account = instagram.account()
    try:
        renewal = instagram.refresh_token()
        stored, expires_at, estimated = renewal.access_token, now + renewal.expires_in, False
    except AuthError:
        raise
    except Refused as exc:
        # Meta does not renew a token younger than 24 hours, so a token generated today is
        # refused. Such a token has at most 60 days left; 59 errs on the early side, and the
        # worker renews it once it is old enough.
        stored, expires_at, estimated = token, now + ESTIMATED_LIFETIME, True
        log.warning(
            "Instagram did not renew the token; its expiry is estimated",
            extra={"error": str(exc), "expires_at": expires_at},
        )
    with sessions() as session, session.begin():
        connection = scope.connection_by_external_id(session, network, account.id)
        added = connection is None
        filled = False
        if connection is None:
            connection = scope.draft_account(session, network)
            filled = connection is not None
        if connection is None:
            connection = Connection(
                network=network, external_account_id=account.id, username=account.username
            )
            session.add(connection)
        connection.external_account_id = account.id
        connection.username = account.username
        connection.account_type = account.account_type
        connection.credential_expires_at = expires_at
        connection.credential_refreshed_at = now
        connection.status = ConnectionStatus.OK
        connection.checked_at = now
        # The id a new row needs before anything else records or queries it.
        session.flush()
        # A working credential cures what a broken one caused; the operator's account_restricted
        # is not one of these: it closes only when the operator turns the kill switch off.
        for type_ in (
            IncidentType.CREDENTIAL_EXPIRED,
            IncidentType.CREDENTIAL_UNREADABLE,
            IncidentType.PERMISSION_REVOKED,
        ):
            incidents.sync(session, connection.id, type_, False, now)
        carried = _carried(session, connection.id) if filled else None
        # Sealed for its row: the context needs the id the flush just gave it.
        connection.credential_encrypted = seal(key, connection.id, stored)
        connection.credential_legacy = False
        detail = {"expiry_estimated": True} if estimated else {}
        if carried is not None:
            detail["carried"] = carried
        audit.record(
            session,
            now,
            "connection.added" if added else "connection.refreshed",
            account_id=connection.id,
            actor_type=ActorType.OPERATOR,
            object_type="connection",
            object_id=connection.id,
            detail=detail or None,
        )
    log.info("connected", extra={"network": network, "username": account.username})
    return ConnectResult(connection, added, carried)


def _carried(session, account_id: str) -> dict[str, int]:
    """How much a row that predates the account already owns: the data on a draft row is the
    operator's, and connecting a different account to it would keep it on the wrong one."""
    return {
        "posts": session.scalar(
            select(func.count()).select_from(Post).where(Post.account_id == account_id)
        ),
        "api_tokens": session.scalar(
            select(func.count()).select_from(ApiToken).where(ApiToken.account_id == account_id)
        ),
        "oauth_grants": session.scalar(
            select(func.count()).select_from(OAuthGrant).where(OAuthGrant.account_id == account_id)
        ),
    }


def mark_unreadable(sessions: sessionmaker, account_id: str, now: datetime) -> None:
    """Records that an account's stored credential cannot be read, as the connection check does
    when it finds that: the status the API reports and the incident for the operator. Used when
    the client cannot even be built (a key that does not decrypt, no credential in the row), where
    no check can run; the next check that can run closes the incident again."""
    with sessions() as session, session.begin():
        connection = session.get(Connection, account_id)
        if connection is None:
            return
        connection.status = ConnectionStatus.UNREADABLE
        incidents.sync(session, account_id, IncidentType.CREDENTIAL_UNREADABLE, True, now)


class ConnectionTask:
    """Worker task: checks one account's connection at most once an hour (renewing the credential
    when due) and keeps that account's incidents in step with what it finds. Watching for failed
    posts and publish outcomes left unresolved needs no network, so it runs on every pass.

    One task per account: the error counter and the time of the last check are the account's, and
    a failure here reaches neither another account nor the loop (worker.AccountTasks)."""

    __name__ = "connection"

    def __init__(
        self,
        instagram: Instagram,
        clock: Clock,
        key: bytes | None,
        *,
        account_id: str,
    ) -> None:
        """`key` is the one the worker's client decrypts with: renewing with any other would
        store a credential the client cannot read. None only in simulation without a key."""
        self.instagram = instagram
        self.clock = clock
        self.key = key
        self.account_id = account_id
        self._last_check: datetime | None = None
        self._consecutive_errors = 0

    def __call__(self, sessions: sessionmaker) -> None:
        now = self.clock.now()
        self.watch_unresolved(sessions, now)
        self.watch_failed(sessions, now)
        if self._last_check and now - self._last_check < CHECK_EVERY:
            return
        self._last_check = now
        self.check(sessions, now)

    def check(self, sessions: sessionmaker, now: datetime) -> None:
        network = self.instagram.network
        with sessions() as session:
            connection = session.get(Connection, self.account_id)
        if connection is None:
            return  # the account is gone; the worker stops running its tasks on the next pass
        if not scope.connected(connection) and network != FakeInstagram.network:
            return  # nothing connected; the API reports it as missing
        unreadable = False
        if should_renew(connection, now):
            unreadable = not self._renew(sessions, connection, now)

        account: Account | None = None
        limits: dict | None = None
        auth_failed = False
        try:
            answered = self.instagram.account()
            limits = _limits(self.instagram.publishing_limit())
            account = answered
        except CredentialUnavailable as exc:
            unreadable = True
            log.error("stored credential unreadable", extra={"error": str(exc)})
        except AuthError:
            auth_failed = True
        except InstagramError as exc:
            log.warning("connection check failed", extra={"error": str(exc)})

        if account is not None:
            self._consecutive_errors = 0
        elif not (auth_failed or unreadable):
            self._consecutive_errors += 1
        with sessions() as session, session.begin():
            connection = session.get_one(Connection, self.account_id)
            if unreadable:
                connection.status = ConnectionStatus.UNREADABLE
            elif account is not None:
                # Simulation: the fake needs no credential, so its account appears on its own.
                connection.external_account_id = connection.external_account_id or account.id
                connection.username = account.username
                connection.account_type = account.account_type
                connection.limits = limits
                connection.status = ConnectionStatus.OK  # a revoked credential works again
            elif auth_failed:
                connection.status = ConnectionStatus.REVOKED  # EXPIRED below if expired
            connection.status = status_at(connection, now)
            connection.checked_at = now
            status = connection.status
            for type_, active in (
                (IncidentType.CREDENTIAL_EXPIRING, status == ConnectionStatus.EXPIRING),
                (IncidentType.CREDENTIAL_EXPIRED, status == ConnectionStatus.EXPIRED),
                (IncidentType.PERMISSION_REVOKED, status == ConnectionStatus.REVOKED),
                (IncidentType.CREDENTIAL_UNREADABLE, status == ConnectionStatus.UNREADABLE),
            ):
                incidents.sync(session, connection.id, type_, active, now)
            incidents.sync(
                session,
                connection.id,
                IncidentType.PERSISTENT_API_ERROR,
                self._consecutive_errors >= PERSISTENT_ERRORS,
                now,
                {"consecutive_failures": self._consecutive_errors},
            )

    def _renew(self, sessions: sessionmaker, before: Connection, now: datetime) -> bool:
        """Returns False when the stored credential does not decrypt with the worker's key; then
        Meta is not asked, since a renewed token could not be stored readably."""
        if self.key is None:
            log.error("no secret key: the credential cannot be renewed")
            return False
        try:
            unseal(self.key, before)
        except crypto.SecretKeyError:
            return False
        try:
            renewal = self.instagram.refresh_token()
        except InstagramError as exc:
            # The check that follows records an invalid credential; anything else is retried
            # on the next check, weeks before the credential expires.
            log.warning("credential renewal failed", extra={"error": str(exc)})
            with sessions() as session, session.begin():
                audit.record(
                    session,
                    now,
                    "credential.renewed",
                    Outcome.ERROR,
                    account_id=before.id,
                    object_type="connection",
                    object_id=before.id,
                    detail={"error_code": exc.code},
                )
            return True
        with sessions() as session, session.begin():
            connection = session.get(Connection, before.id)
            if connection is None or connection.credential_encrypted != before.credential_encrypted:
                # Reconnected while Meta answered: the stored credential is newer than the one
                # renewed, so the renewal is dropped.
                log.warning("connection changed during renewal; renewal discarded")
                audit.record(
                    session,
                    now,
                    "credential.renewed",
                    Outcome.ERROR,
                    account_id=before.id,
                    object_type="connection",
                    object_id=before.id,
                    detail={"discarded": "connection_changed"},
                )
                return True
            connection.credential_encrypted = seal(self.key, connection.id, renewal.access_token)
            connection.credential_legacy = False
            connection.credential_expires_at = now + renewal.expires_in
            connection.credential_refreshed_at = now
            audit.record(
                session,
                now,
                "credential.renewed",
                account_id=connection.id,
                object_type="connection",
                object_id=connection.id,
            )
        log.info("credential renewed", extra={"expires_at": now + renewal.expires_in})
        return True

    def watch_unresolved(self, sessions: sessionmaker, now: datetime) -> None:
        """Posts whose outcome the resolver has not settled for over an hour need a human."""
        with sessions() as session, session.begin():
            if session.get(Connection, self.account_id) is None:
                return  # the account is gone: there is no account's incident to open
            post_ids = session.scalars(
                select(Post.id)
                .join(PublishAttempt)
                .where(
                    Post.account_id == self.account_id,
                    Post.status == PostStatus.OUTCOME_UNKNOWN,
                    PublishAttempt.result == AttemptResult.UNKNOWN,
                    PublishAttempt.resolved_at.is_(None),
                    PublishAttempt.ended_at <= now - UNRESOLVED_AFTER,
                )
                .distinct()
                .order_by(Post.id)
            ).all()
            incidents.sync(
                session,
                self.account_id,
                IncidentType.PUBLISH_UNRESOLVED,
                bool(post_ids),
                now,
                {"post_ids": list(post_ids)},
            )

    def watch_failed(self, sessions: sessionmaker, now: datetime) -> None:
        """Failed posts do not go out until someone schedules them again."""
        with sessions() as session, session.begin():
            if session.get(Connection, self.account_id) is None:
                return
            post_ids = session.scalars(
                select(Post.id)
                .where(Post.account_id == self.account_id, Post.status == PostStatus.FAILED)
                .order_by(Post.id)
            ).all()
            incidents.sync(
                session,
                self.account_id,
                IncidentType.PUBLISH_FAILED,
                bool(post_ids),
                now,
                {"post_ids": list(post_ids)},
            )
