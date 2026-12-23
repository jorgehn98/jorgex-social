"""Worker task that publishes due posts and settles attempts whose outcome is unknown.

Every step commits in its own short transaction and no transaction is open during a call to
Instagram, so a crash at any point leaves rows the next pass can resolve.

One task per account: it publishes and resolves that account's posts with that account's
credential, kill switch and quota (worker.AccountTasks builds one per connection).
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session, sessionmaker

from jorgex_social.account import audit, incidents, kill_switch
from jorgex_social.account.models import Connection, IncidentType, Outcome
from jorgex_social.clock import Clock
from jorgex_social.instagram.client import TIMEOUT_SECONDS
from jorgex_social.instagram.errors import (
    AccountRestricted,
    CredentialUnavailable,
    InstagramError,
    Refused,
    Unavailable,
)
from jorgex_social.instagram.types import (
    ContainerKind,
    ContainerRequest,
    ContainerStatus,
    Instagram,
    ProductType,
)
from jorgex_social.instagram.types import Media as PublishedMedia
from jorgex_social.publishing.catalog import MAX_CAROUSEL_ITEMS
from jorgex_social.publishing.media import (
    KEEP_AFTER_PUBLISH,
    issue_url,
    path_of,
    public_url,
    revoke_url,
)
from jorgex_social.publishing.models import (
    LISTING_WAIT,
    AttemptResult,
    Media,
    MediaType,
    Post,
    PostItem,
    PostStatus,
    PostType,
    PublishAttempt,
    Resolution,
    TrialMode,
)
from jorgex_social.replies.rules import bind_to_published
from jorgex_social.stats.snapshots import store_recent_media

log = logging.getLogger(__name__)

# Like the helper this replaces: Meta suggests polling once a minute for five minutes, but a
# video can take longer.
POLL_INTERVAL = timedelta(seconds=15)
POLL_TIMEOUT = timedelta(minutes=10)
# Creating a container publishes nothing, so a passing error is worth trying again.
CREATE_RETRIES = 2
CREATE_RETRY_WAIT = timedelta(seconds=30)
# The longest an attempt can legitimately take: every carousel child and the parent each create a
# container, with its retries, and wait for it (calls that can each hang until the HTTP timeout,
# plus the polling window and one interval of overshoot), then media_publish and the status check
# after a refusal.
_CALL = timedelta(seconds=TIMEOUT_SECONDS)
_PER_CONTAINER = (
    (1 + CREATE_RETRIES) * _CALL
    + CREATE_RETRIES * CREATE_RETRY_WAIT
    + _CALL
    + POLL_TIMEOUT
    + POLL_INTERVAL
)
LONGEST_ATTEMPT = (MAX_CAROUSEL_ITEMS + 1) * _PER_CONTAINER + 2 * _CALL
LONGEST_SINGLE_ATTEMPT = _PER_CONTAINER + 2 * _CALL  # anything but a carousel
# An attempt still in progress after this long belongs to a worker that died mid-way. It must
# exceed LONGEST_ATTEMPT, or a live attempt could be taken for dead and published twice.
STALE_ATTEMPT = LONGEST_ATTEMPT + timedelta(minutes=15)
# Attempts that did not publish after which a post whose attempt died before its container was saved
# is no longer scheduled again on its own: an exception that kills every one must not loop forever.
MAX_ATTEMPTS = 3
# The most a post goes out after its time, because the worker was busy or an attempt died (never
# less than the grace window). Later than this it fails instead.
MAX_LATE = timedelta(hours=2)
# media_publish can answer with an error and the post go live anyway, even moments later and with
# the container still reading FINISHED. So an unproven one is looked for in the listing for this
# long before its container is published again, once and never more.
PUBLISH_RETRY_AFTER = timedelta(minutes=5)
# What the listing calls each type of post. Stories are not listed.
LISTED_AS = {
    PostType.IMAGE: (ProductType.FEED, "IMAGE"),
    PostType.CAROUSEL: (ProductType.FEED, "CAROUSEL_ALBUM"),
    PostType.REEL: (ProductType.REELS, "VIDEO"),
}
# An unresolved attempt is asked about again after a tenth of its age, within these limits.
MIN_CHECK_GAP = timedelta(minutes=1)
MAX_CHECK_GAP = timedelta(hours=1)
# Our own ceiling on posts published in any 24 hours; Meta's page gives both 50 and 100. Counted
# from our database, so posts published by hand are not in it and Meta's count is the real limit.
MAX_POSTS_PER_DAY = 50
# How much older than its attempt a listed media can look and still raise a doubt, which only stops
# the retry, or be taken for the post, which needs proof: timestamps have whole seconds.
DOUBT_SLACK = timedelta(minutes=1)
PROOF_SLACK = timedelta(seconds=5)
RECENT_MEDIA_TO_SEARCH = 50
# trial_params.graduation_strategy for each trial mode.
GRADUATION = {TrialMode.MANUAL: "MANUAL", TrialMode.AUTO: "SS_PERFORMANCE"}
# The fake never downloads anything, so simulation needs no real public URL.
SIMULATED_PUBLIC_URL = "https://simulation.invalid"

# Posts whose media must stay on disk. Failed posts can be rescheduled.
ACTIVE = (
    PostStatus.DRAFT,
    PostStatus.SCHEDULED,
    PostStatus.PUBLISHING,
    PostStatus.OUTCOME_UNKNOWN,
    PostStatus.FAILED,
)


def _audit_post(
    session: Session,
    now: datetime,
    action: str,
    post: Post,
    outcome: Outcome = Outcome.OK,
    detail: dict | None = None,
) -> None:
    audit.record(
        session,
        now,
        action,
        outcome,
        account_id=post.account_id,
        object_type="post",
        object_id=post.id,
        detail=detail,
    )


def _mark_failed(session: Session, post: Post, failure: str | None) -> None:
    """The connection task opens and closes the incident; a new failure is news even to whoever had
    already seen the open one."""
    post.status = PostStatus.FAILED
    post.failure = failure
    incidents.unacknowledge(session, post.account_id, IncidentType.PUBLISH_FAILED)


def _fail_unattempted(session: Session, now: datetime, post: Post, failure: str) -> None:
    """Fails a post that never reached Instagram; it can be scheduled again."""
    _mark_failed(session, post, failure)
    _audit_post(session, now, "post.failed", post, Outcome.ERROR, {"failure": failure})
    log.warning("post failed unattempted", extra={"post_id": post.id, "failure": failure})


def _passing(exc: InstagramError) -> bool:
    """Whether the same call may work in a while."""
    return isinstance(exc, Unavailable) or (isinstance(exc, Refused) and exc.transient)


def _caption(text: str | None) -> str:
    """A caption as it is compared: Instagram can give it back with other line endings."""
    return (text or "").replace("\r\n", "\n").strip()


class ContainerFailed(Exception):
    def __init__(self, failure: str) -> None:
        super().__init__(failure)
        self.failure = failure


@dataclass(frozen=True)
class _Plan:
    """What one attempt sends to Instagram, read in the transaction that starts it."""

    attempt_id: str
    account_id: str
    type: PostType
    caption: str
    items: list[tuple[bool, str]]  # (is_video, url) in order
    cover_url: str | None
    thumb_offset_ms: int | None
    trial: TrialMode | None
    ai_generated: bool


@dataclass(frozen=True)
class _Window:
    """When a post not known to be live, or published without its id, can have gone live."""

    start: datetime
    end: datetime

    def __contains__(self, moment: datetime) -> bool:
        return self.start - PROOF_SLACK <= moment <= self.end

    @classmethod
    def of(cls, post: Post) -> _Window | None:
        """Since the first attempt with its last container. None if no attempt got to have one."""
        tried = [a for a in post.attempts if a.container_ref is not None]
        if not tried:
            return None
        first = next(a for a in tried if a.container_ref == tried[-1].container_ref)
        # A dead attempt is closed when it is found, which can be long after it ended.
        longest = LONGEST_ATTEMPT if post.type == PostType.CAROUSEL else LONGEST_SINGLE_ATTEMPT
        ended_at = min(tried[-1].ended_at, tried[-1].started_at + longest)
        end = ended_at + LISTING_WAIT
        if post.published_at is not None:
            end = min(end, post.published_at + PROOF_SLACK)
        return cls(first.started_at, end)


@dataclass(frozen=True)
class _Pending:
    """An attempt whose outcome is unknown, or the last one of a post published without its id."""

    attempt_id: str
    post_id: str
    published: bool
    container_ref: str | None
    window: _Window | None
    since: datetime  # when the attempt ended, or when the post was confirmed without its id
    type: PostType
    caption: str

    @property
    def key(self) -> tuple[str, bool]:
        return self.attempt_id, self.published

    @classmethod
    def of(cls, post: Post, attempt: PublishAttempt) -> _Pending:
        return cls(
            attempt_id=attempt.id,
            post_id=post.id,
            published=post.status == PostStatus.PUBLISHED,
            container_ref=attempt.container_ref,
            window=_Window.of(post),
            since=post.published_at or attempt.ended_at,
            type=PostType(post.type),
            caption=_caption(post.caption),
        )


class PublishTask:
    __name__ = "publish"

    def __init__(
        self,
        instagram: Instagram,
        clock: Clock,
        media_dir: Path,
        public_base_url: str | None,
        *,
        account_id: str,
        grace: timedelta = timedelta(minutes=30),
        started_at: datetime | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """`started_at` is when this worker started or, for an account it did not work on from the
        start, its previous pass (now, if not given): no attempt of the account from before then is
        this process's."""
        self.instagram = instagram
        self.clock = clock
        self.account_id = account_id
        self.media_dir = media_dir
        self.public_base_url = public_base_url
        self.grace = grace
        self.max_late = max(MAX_LATE, grace)
        self.sleep = sleep
        # The worker runs under an exclusive lock (cli.acquire_worker_lock), so an attempt in
        # progress that started before then belongs to a dead process.
        self._started_at = started_at or clock.now()
        # When due posts were last looked at. The time since then the worker was busy, not down.
        self._looked_at = self._started_at
        # Attempts this task started. Any still in progress when it resolves was cut short by an
        # unexpected exception.
        self._own: set[str] = set()
        # When to ask again about each unresolved attempt, and apart, once its post is confirmed
        # without an id, when to look for it.
        self._next_check: dict[tuple[str, bool], datetime] = {}

    def __call__(self, sessions: sessionmaker) -> None:
        if not self.public_base_url:
            raise RuntimeError(
                "cannot publish: set JORGEX_SOCIAL_PUBLIC_URL, Instagram downloads media from it"
            )
        self.publish_due(sessions)
        self.resolve(sessions)

    # Due posts

    def publish_due(self, sessions: sessionmaker) -> None:
        now, looked_at = self.clock.now(), self._looked_at
        self._looked_at = now
        while (
            self._fail_missed(sessions, looked_at)
            and self._credential_readable()
            and (plan := self._start(sessions, now)) is not None
        ):
            self._attempt(sessions, plan)

    def _fail_missed(self, sessions: sessionmaker, looked_at: datetime) -> bool:
        """Fails the posts already past the grace window when last looked at, or when the kill
        switch last changed (the worker was down, or the switch or the credential held them), and
        those past `max_late` whatever the cause. False when the account cannot publish."""
        now = self.clock.now()
        with sessions() as session, session.begin():
            account = session.get(Connection, self.account_id)
            if account is None or account.kill_switch:
                # Posts stay scheduled; once it is off, those past the grace window fail here.
                return False
            held_until = max(looked_at, account.kill_switch_updated_at or looked_at)
            # An attempt since its time: it was not held, that attempt died and it is due again.
            recovered = (
                select(PublishAttempt.id)
                .where(
                    PublishAttempt.post_id == Post.id,
                    PublishAttempt.started_at >= Post.scheduled_for,
                )
                .exists()
            )
            missed = session.scalars(
                select(Post).where(
                    Post.account_id == account.id,
                    Post.status == PostStatus.SCHEDULED,
                    or_(
                        Post.scheduled_for < now - self.max_late,
                        (Post.scheduled_for < held_until - self.grace) & ~recovered,
                    ),
                )
            )
            for post in missed:
                _fail_unattempted(session, now, post, "missed_schedule")
        return True

    def _credential_readable(self) -> bool:
        """Checked before an attempt is committed: with a credential that cannot be read (wrong
        secret key, no connection) posts stay scheduled instead of starting attempts that cannot
        reach Instagram. The connection task reports it as an incident."""
        try:
            self.instagram.check_credential()
        except CredentialUnavailable as exc:
            log.error("credential unavailable; not publishing", extra={"error": str(exc)})
            return False
        return True

    def _start(self, sessions: sessionmaker, now: datetime) -> _Plan | None:
        """Marks the next due post publishing, with an attempt and public URLs, in one commit."""
        with sessions() as session, session.begin():
            account = session.get(Connection, self.account_id)
            if account is None or account.kill_switch:
                return None
            post = session.scalar(
                select(Post)
                .where(
                    Post.account_id == account.id,
                    Post.status == PostStatus.SCHEDULED,
                    Post.scheduled_for <= now,
                )
                .order_by(Post.scheduled_for)
                .limit(1)
            )
            if post is None:
                return None
            if (
                self._published_since(session, account.id, now - timedelta(hours=24))
                >= MAX_POSTS_PER_DAY
            ):
                # Any other post due now fails the same way on a later pass.
                _fail_unattempted(session, now, post, "daily_limit")
                return None
            attempt = self._new_attempt(session, post)
            media = {m.id: m for m in self._media_of(session, post)}
            for item in media.values():
                issue_url(item, attempt.started_at)

            def url(media_id: str) -> str:
                return public_url(self.public_base_url, media[media_id])

            return _Plan(
                attempt_id=attempt.id,
                account_id=post.account_id,
                type=PostType(post.type),
                caption=post.caption,
                items=[
                    (MediaType(media[i.media_id].type).is_video, url(i.media_id))
                    for i in post.items
                ],
                cover_url=url(post.cover_media_id) if post.cover_media_id else None,
                thumb_offset_ms=post.thumb_offset_ms,
                trial=TrialMode(post.trial) if post.trial else None,
                ai_generated=post.ai_generated,
            )

    def _published_since(self, session: Session, account_id: str, since: datetime) -> int:
        return session.scalar(
            select(func.count()).where(
                Post.account_id == account_id,
                Post.status == PostStatus.PUBLISHED,
                Post.published_at > since,
            )
        )

    def _new_attempt(
        self, session: Session, post: Post, container_ref: str | None = None
    ) -> PublishAttempt:
        last = session.scalar(
            select(func.max(PublishAttempt.number)).where(PublishAttempt.post_id == post.id)
        )
        attempt = PublishAttempt(
            post_id=post.id,
            number=(last or 0) + 1,
            started_at=self.clock.now(),
            result=AttemptResult.IN_PROGRESS,
            container_ref=container_ref,
        )
        session.add(attempt)
        # Written before any call to Meta, so a crash never leaves an attempt without a trace.
        post.status = PostStatus.PUBLISHING
        session.flush()
        self._own.add(attempt.id)
        return attempt

    def _attempt(self, sessions: sessionmaker, plan: _Plan) -> None:
        try:
            container = self._create_containers(sessions, plan)
        except ContainerFailed as exc:
            self._end(sessions, plan.attempt_id, AttemptResult.REJECTED, failure=exc.failure)
            return
        except CredentialUnavailable:
            self._end(
                sessions, plan.attempt_id, AttemptResult.REJECTED, failure="credential_unavailable"
            )
            return
        except Refused as exc:
            self._end(
                sessions, plan.attempt_id, AttemptResult.REJECTED, failure="refused", error=exc
            )
            return
        except InstagramError as exc:
            # media_publish was never called, so nothing can be live.
            self._end(
                sessions,
                plan.attempt_id,
                AttemptResult.SERVER_ERROR,
                failure="unavailable",
                error=exc,
            )
            return
        with sessions() as session, session.begin():
            attempt = session.get_one(PublishAttempt, plan.attempt_id)
            if attempt.result != AttemptResult.IN_PROGRESS:
                log.error(
                    "attempt was closed by someone else; not publishing",
                    extra={"attempt_id": attempt.id, "result": attempt.result},
                )
                return
            attempt.container_ref = container
            post = session.get_one(Post, attempt.post_id)
            # What changed while the containers were being made: media_publish is the step that
            # cannot be undone, so it is not called. Nothing went live.
            stopped = None
            if kill_switch.is_on(session, plan.account_id):
                stopped = "kill_switch"
            elif self.clock.now() - post.scheduled_for > self.max_late:
                stopped = "missed_schedule"
        if stopped:
            self._end(sessions, plan.attempt_id, AttemptResult.REJECTED, failure=stopped)
            return
        self._publish(sessions, plan.attempt_id, container)

    def _create_containers(self, sessions: sessionmaker, plan: _Plan) -> str:
        caption = plan.caption or None
        is_video, url = plan.items[0]
        match plan.type:
            case PostType.CAROUSEL:
                children = []
                for item_is_video, item_url in plan.items:
                    kind = ContainerKind.VIDEO if item_is_video else ContainerKind.IMAGE
                    child = self._create(
                        sessions, ContainerRequest(kind, url=item_url, is_carousel_item=True)
                    )
                    self._wait(child)
                    children.append(child)
                request = ContainerRequest(
                    ContainerKind.CAROUSEL,
                    caption=caption,
                    children=tuple(children),
                    ai_generated=plan.ai_generated,
                )
            case PostType.REEL:
                request = ContainerRequest(
                    ContainerKind.REELS,
                    url=url,
                    caption=caption,
                    cover_url=plan.cover_url,
                    thumb_offset_ms=plan.thumb_offset_ms,
                    graduation=GRADUATION[plan.trial] if plan.trial else None,
                    ai_generated=plan.ai_generated,
                )
            case PostType.STORY:
                # Stories take no caption; the catalog warned when one was set.
                request = ContainerRequest(ContainerKind.STORIES, url=url, is_video=is_video)
            case PostType.IMAGE:
                request = ContainerRequest(
                    ContainerKind.IMAGE, url=url, caption=caption, ai_generated=plan.ai_generated
                )
        container = self._create(sessions, request)
        self._wait(container)
        return container

    def _create(self, sessions: sessionmaker, request: ContainerRequest) -> str:
        retries = CREATE_RETRIES
        while True:
            with sessions() as session:
                if kill_switch.is_on(session, self.account_id):
                    raise ContainerFailed("kill_switch")
            try:
                return self.instagram.create_container(request)
            except InstagramError as exc:
                if not _passing(exc) or not retries:
                    raise
                log.warning("container not created; trying again", extra={"error": str(exc)})
            retries -= 1
            self.sleep(CREATE_RETRY_WAIT.total_seconds())

    def _wait(self, container: str) -> None:
        deadline = self.clock.now() + POLL_TIMEOUT
        while True:
            try:
                status = self.instagram.container_status(container)
            except InstagramError as exc:
                if not _passing(exc) or self.clock.now() >= deadline:
                    raise
                log.warning("container status unknown; asking again", extra={"error": str(exc)})
            else:
                if status == ContainerStatus.FINISHED:
                    return
                if status in {ContainerStatus.ERROR, ContainerStatus.EXPIRED}:
                    raise ContainerFailed(f"container_{status.lower()}")
                if self.clock.now() >= deadline:
                    raise ContainerFailed("container_timeout")
            self.sleep(POLL_INTERVAL.total_seconds())

    def _publish(
        self, sessions: sessionmaker, attempt_id: str, container: str, *, retry: bool = False
    ) -> None:
        try:
            media_ref = self.instagram.publish(container)
        except InstagramError as exc:
            # A retry never proves that the first media_publish did not work.
            result = AttemptResult.UNKNOWN if retry else self._outcome(sessions, exc, container)
            unread = isinstance(exc, CredentialUnavailable)
            failure = "credential_unavailable" if unread else "refused"
            self._end(sessions, attempt_id, result, failure=failure, error=exc)
            return
        post_id = self._end(sessions, attempt_id, AttemptResult.OK, media_ref=media_ref)
        if post_id is None:
            return
        try:
            permalink = self.instagram.media(media_ref).permalink
        except InstagramError as exc:
            log.warning("published, permalink lookup failed", extra={"error": str(exc)})
            return
        with sessions() as session, session.begin():
            session.get_one(Post, post_id).permalink = permalink

    def _outcome(
        self, sessions: sessionmaker, exc: InstagramError, container: str
    ) -> AttemptResult:
        """What a first media_publish that failed did. Only a clear refusal with the container not
        published rejects it: failing a post invites scheduling it again, with a new container."""
        if isinstance(exc, CredentialUnavailable):
            return AttemptResult.REJECTED  # raised before the request is sent
        if _passing(exc) or isinstance(exc, AccountRestricted):
            return AttemptResult.UNKNOWN
        status = self._ask(sessions, self.instagram.container_status, container)
        if status is None:
            return AttemptResult.UNKNOWN
        published = status == ContainerStatus.PUBLISHED
        return AttemptResult.OK if published else AttemptResult.REJECTED

    def _ask[T](self, sessions: sessionmaker, read: Callable[..., T], *args) -> T | None:
        """What Instagram answers, or None when it does not. A restriction turns the switch on."""
        try:
            return read(*args)
        except AccountRestricted as exc:
            with sessions() as session, session.begin():
                kill_switch.trip(session, self.account_id, exc, self.clock.now())
        except InstagramError as exc:
            log.warning("no answer about an attempt", extra={"error": str(exc)})
        return None

    def _end(
        self,
        sessions: sessionmaker,
        attempt_id: str,
        result: AttemptResult,
        *,
        failure: str | None = None,
        error: InstagramError | None = None,
        media_ref: str | None = None,
    ) -> str | None:
        """Closes an attempt in progress; returns its post id, or None if it was not in progress
        any more (another worker took it for dead), in which case nothing changes."""
        now = self.clock.now()
        with sessions() as session, session.begin():
            attempt = session.get_one(PublishAttempt, attempt_id)
            if isinstance(error, AccountRestricted):
                # The attempt ends as it would without this (rejected, or unknown if it may be
                # live); the switch keeps the next posts from starting.
                kill_switch.trip(
                    session, session.get_one(Post, attempt.post_id).account_id, error, now
                )
            if attempt.result != AttemptResult.IN_PROGRESS:
                log.error(
                    "attempt already closed; outcome not recorded",
                    extra={
                        "attempt_id": attempt.id,
                        "result": attempt.result,
                        "outcome": str(result),
                        "media_ref": media_ref,
                    },
                )
                return None
            post = session.get_one(Post, attempt.post_id)
            attempt.result = result
            attempt.ended_at = now
            if error is not None:
                attempt.error_code, attempt.error_subcode = error.code, error.subcode
            self._revoke_urls(session, post)
            match result:
                case AttemptResult.OK:
                    self._mark_published(session, post, media_ref, now)
                    _audit_post(session, now, "post.published", post)
                case AttemptResult.UNKNOWN:
                    post.status = PostStatus.OUTCOME_UNKNOWN
                    _audit_post(session, now, "post.outcome_unknown", post, Outcome.ERROR)
                case _:
                    _mark_failed(session, post, failure)
                    _audit_post(
                        session, now, "post.failed", post, Outcome.ERROR, {"failure": failure}
                    )
        log.info(
            "publish attempt ended",
            extra={"post_id": post.id, "result": str(result), "failure": post.failure},
        )
        return post.id

    # Unknown outcomes

    def resolve(self, sessions: sessionmaker) -> None:
        now = self.clock.now()
        # Dead: started before this worker did, left open by this very task, or older than any live
        # attempt can be (the safety net if the lock is ever bypassed).
        cutoff = max(now - STALE_ATTEMPT, self._started_at)
        with sessions() as session, session.begin():
            stale = session.scalars(
                select(PublishAttempt)
                .join(Post)
                .where(
                    Post.account_id == self.account_id,
                    PublishAttempt.result == AttemptResult.IN_PROGRESS,
                    or_(PublishAttempt.started_at < cutoff, PublishAttempt.id.in_(self._own)),
                )
            ).all()
            for attempt in stale:
                # It died midway: from here on it is an unknown outcome like any other.
                attempt.result = AttemptResult.UNKNOWN
                attempt.ended_at = now
                post = session.get_one(Post, attempt.post_id)
                post.status = PostStatus.OUTCOME_UNKNOWN
                self._revoke_urls(session, post)
                _audit_post(session, now, "post.outcome_unknown", post, Outcome.ERROR)
            session.flush()
            pending = [
                _Pending.of(p, a)
                for a, p in session.execute(
                    select(PublishAttempt, Post)
                    .join(Post)
                    .where(
                        Post.account_id == self.account_id,
                        Post.status == PostStatus.OUTCOME_UNKNOWN,
                        PublishAttempt.result == AttemptResult.UNKNOWN,
                        PublishAttempt.resolved_at.is_(None),
                    )
                ).all()
            ]
            unnamed = session.scalars(
                select(Post).where(
                    Post.account_id == self.account_id,
                    Post.status == PostStatus.PUBLISHED,
                    Post.external_ref.is_(None),
                    Post.type.in_(LISTED_AS),
                    Post.published_at > now - LISTING_WAIT,
                )
            )
            pending += [_Pending.of(p, p.attempts[-1]) for p in unnamed if _Window.of(p)]
        self._own.clear()  # none is in progress any more
        self._next_check = {
            item.key: self._next_check.get(
                item.key, item.since + MIN_CHECK_GAP if item.published else now
            )
            for item in pending
        }
        for item in pending:
            now = self.clock.now()
            if now < self._next_check[item.key]:
                continue
            gap = min(max(MIN_CHECK_GAP, (now - item.since) / 10), MAX_CHECK_GAP)
            self._next_check[item.key] = now + gap
            self._resolve_one(sessions, item)

    def _resolve_one(self, sessions: sessionmaker, pending: _Pending) -> None:
        """Settles an attempt only on proof. Without it the post stays outcome_unknown, never
        failed: a failed post invites publishing it again, and a person can check the account."""
        if pending.container_ref is None and not pending.published:
            # It died before media_publish could be called: publish it again.
            self._settle(
                sessions, pending.attempt_id, Resolution.NOT_PUBLISHED, PostStatus.SCHEDULED
            )
            return
        # Either answer can prove it, so one failing does not waste the other.
        found, in_doubt = self._look_for(sessions, pending)
        if pending.published:
            if found:
                self._name(sessions, pending.post_id, found)
            return
        status = self._ask(sessions, self.instagram.container_status, pending.container_ref)
        if found or status == ContainerStatus.PUBLISHED:
            # At once even without its id: while in doubt, someone who does not see the post yet
            # could settle it as not published. The id is looked for from now on.
            self._settle(
                sessions, pending.attempt_id, Resolution.PUBLISHED, PostStatus.PUBLISHED, found
            )
        elif in_doubt:
            return
        elif status == ContainerStatus.ERROR:
            self._settle(
                sessions,
                pending.attempt_id,
                Resolution.NOT_PUBLISHED,
                PostStatus.FAILED,
                failure="container_error",
            )
        elif (
            status == ContainerStatus.FINISHED
            and self.clock.now() - pending.since >= PUBLISH_RETRY_AFTER
        ):
            retry = self._start_retry(sessions, pending)
            if retry is not None:
                self._publish(sessions, retry, pending.container_ref, retry=True)
        # EXPIRED proves nothing: a live post can have left its container unmarked.

    def _start_retry(self, sessions: sessionmaker, pending: _Pending) -> str | None:
        """The new attempt that publishes the same container again, or None when it must not be: it
        already was, the kill switch is on, it is too late, there is no room under the daily
        ceiling, or someone settled the post by hand."""
        with sessions() as session, session.begin():
            attempt = session.get_one(PublishAttempt, pending.attempt_id)
            post = session.get_one(Post, attempt.post_id)
            now = self.clock.now()  # after the first query, which can wait for the database lock
            tries = sum(a.container_ref == pending.container_ref for a in post.attempts)
            if (
                attempt.resolved_at is not None
                or post.status != PostStatus.OUTCOME_UNKNOWN
                or tries > 1
                or kill_switch.is_on(session, post.account_id)
                or now - post.scheduled_for > self.max_late
                or self._published_since(session, post.account_id, now - timedelta(hours=24))
                >= MAX_POSTS_PER_DAY
            ):
                return None
            retry = self._new_attempt(session, post, pending.container_ref)
            # Not proof that the first one did not go live: only that it was tried again.
            self._resolved(session, now, attempt, post, Resolution.NOT_PUBLISHED)
            return retry.id

    def _name(self, sessions: sessionmaker, post_id: str, found: PublishedMedia) -> None:
        """Gives a post published without its id the one it turns out to have."""
        with sessions() as session, session.begin():
            post = session.get_one(Post, post_id)
            post.external_ref, post.permalink = found.id, found.permalink
            bind_to_published(session, post, self.clock.now())

    def _look_for(
        self, sessions: sessionmaker, pending: _Pending
    ) -> tuple[PublishedMedia | None, bool]:
        """The media that is proven to be the post, which no call gives from its container, and
        whether it may be live at all. Any free media of its kind since the first attempt puts it in
        doubt, whatever its caption: Instagram can change it, and the operator may have published
        the piece by hand. It is the post only when it is the only one, with the same caption, at
        the right time and with no other post alike that could claim it."""
        if pending.type not in LISTED_AS:
            return None, False  # a story: no listing has it
        listed = self._ask(sessions, self.instagram.list_media, RECENT_MEDIA_TO_SEARCH)
        if listed is None:
            return None, True
        # Already paid for: it also refreshes what agents see of the account.
        store_recent_media(sessions, self.account_id, listed, self.clock.now())
        with sessions() as session:
            taken = set(
                session.scalars(
                    select(Post.external_ref).where(
                        Post.account_id == self.account_id, Post.external_ref.is_not(None)
                    )
                )
            )
            alike = session.scalars(
                select(Post).where(
                    Post.account_id == self.account_id,
                    Post.id != pending.post_id,
                    Post.type == pending.type,
                    or_(
                        Post.status == PostStatus.OUTCOME_UNKNOWN,
                        (Post.status == PostStatus.PUBLISHED) & Post.external_ref.is_(None),
                    ),
                )
            )
            rivals = [
                window
                for p in alike
                if _caption(p.caption) == pending.caption and (window := _Window.of(p))
            ]
        doubts = [
            m
            for m in listed
            if m.id not in taken
            and (m.product_type, m.media_type) == LISTED_AS[pending.type]
            and m.timestamp >= pending.window.start - DOUBT_SLACK
            # Once confirmed, what came later cannot be it. Until then, it may be the same piece.
            and not (pending.published and m.timestamp > pending.window.end)
        ]
        proven = (
            len(doubts) == 1
            and _caption(doubts[0].caption) == pending.caption
            and doubts[0].timestamp in pending.window
            and not any(doubts[0].timestamp in window for window in rivals)
        )
        return doubts[0] if proven else None, bool(doubts)

    def _settle(
        self,
        sessions: sessionmaker,
        attempt_id: str,
        resolution: Resolution,
        post_status: PostStatus,
        found: PublishedMedia | None = None,
        *,
        failure: str | None = None,
    ) -> None:
        now = self.clock.now()
        with sessions() as session, session.begin():
            attempt = session.get_one(PublishAttempt, attempt_id)
            post = session.get_one(Post, attempt.post_id)
            if attempt.resolved_at is not None or post.status != PostStatus.OUTCOME_UNKNOWN:
                return  # settled by hand in the meantime
            if post_status == PostStatus.SCHEDULED:
                if self._failed_attempts(session, post) >= MAX_ATTEMPTS:
                    post_status, failure = PostStatus.FAILED, "too_many_attempts"
                elif now - post.scheduled_for > self.max_late:
                    post_status, failure = PostStatus.FAILED, "missed_schedule"
            match post_status:
                case PostStatus.FAILED:
                    _mark_failed(session, post, failure)
                case PostStatus.SCHEDULED:
                    # Due again at once: its time stays, since it is what `max_late` counts from.
                    post.status = post_status
                case PostStatus.PUBLISHED:
                    self._mark_published(
                        session, post, found and found.id, found.timestamp if found else now
                    )
                    post.permalink = found and found.permalink
            self._revoke_urls(session, post)
            self._resolved(session, now, attempt, post, resolution)

    def _resolved(
        self,
        session: Session,
        now: datetime,
        attempt: PublishAttempt,
        post: Post,
        resolution: Resolution,
    ) -> None:
        attempt.resolved_at = now
        attempt.resolved_as = resolution
        _audit_post(
            session,
            now,
            "post.resolved",
            post,
            detail={
                "resolved_as": str(resolution),
                "status": str(post.status),
                "failure": post.failure,
            },
        )
        log.info(
            "publish attempt resolved",
            extra={"post_id": post.id, "resolved_as": str(resolution)},
        )

    # Shared

    def _failed_attempts(self, session: Session, post: Post) -> int:
        return session.scalar(
            select(func.count()).where(
                PublishAttempt.post_id == post.id, PublishAttempt.result != AttemptResult.OK
            )
        )

    def _media_of(self, session: Session, post: Post) -> list[Media]:
        return list(session.scalars(select(Media).where(Media.id.in_(post.media_ids))))

    def _revoke_urls(self, session: Session, post: Post) -> None:
        for media in self._media_of(session, post):
            revoke_url(media)

    def _mark_published(
        self, session: Session, post: Post, media_ref: str | None, published_at: datetime
    ) -> None:
        post.status = PostStatus.PUBLISHED
        post.external_ref = media_ref
        post.published_at = published_at
        for media in self._media_of(session, post):
            media.delete_at = self.clock.now() + KEEP_AFTER_PUBLISH
        bind_to_published(session, post, self.clock.now())


def purge(sessions: sessionmaker, media_dir: Path, now: datetime) -> None:
    """Deletes files no post still in play uses: seven days after publishing, or seven days after
    upload when never published (unused, or only in cancelled posts). A media belongs to the post
    that uses it, and a post to one account: this looks at every account's posts, so it runs once
    per pass, not once per account."""
    in_use = union(
        select(PostItem.media_id).join(Post).where(Post.status.in_(ACTIVE)),
        select(Post.cover_media_id).where(
            Post.status.in_(ACTIVE), Post.cover_media_id.is_not(None)
        ),
    )
    with sessions() as session, session.begin():
        expired = session.scalars(
            select(Media).where(
                or_(
                    Media.delete_at <= now,
                    Media.delete_at.is_(None) & (Media.created_at <= now - KEEP_AFTER_PUBLISH),
                ),
                Media.deleted_at.is_(None),
                Media.id.not_in(in_use),
            )
        )
        for media in expired:
            path_of(media_dir, media).unlink(missing_ok=True)
            media.deleted_at = now
            revoke_url(media)


class PurgeTask:
    """Worker task: removes the media files nothing uses any more. It is not per account."""

    __name__ = "purge"

    def __init__(self, media_dir: Path, clock: Clock) -> None:
        self.media_dir = media_dir
        self.clock = clock

    def __call__(self, sessions: sessionmaker) -> None:
        purge(sessions, self.media_dir, self.clock.now())
