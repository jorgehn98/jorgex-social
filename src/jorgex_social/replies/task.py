"""Worker task for automatic replies: polls one account's comments and direct messages and hands
them to its intake (replies/intake.py, shared with the webhook), sends its replies and purges what
is past retention.

One task per account: its client, its intake, its conversations and its caps (decision 10).

Polling runs every `poll_every`; sending runs on every worker pass, so a reply to something the
webhook recorded goes out within one pass instead of waiting for the next poll.

Sending follows the publishing worker: one short transaction before the call to Instagram and
one after, none during it. A reply whose outcome is unknown is never sent again; a duplicate
reply to a person is worse than a missing one.
"""

import logging
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from jorgex_social.account import incidents, kill_switch, scope
from jorgex_social.account.connection import status_at
from jorgex_social.account.models import Connection, ConnectionStatus, IncidentType
from jorgex_social.clock import Clock
from jorgex_social.config import Settings
from jorgex_social.instagram.errors import (
    AccountRestricted,
    AuthError,
    CredentialUnavailable,
    InstagramError,
    NotSent,
    RateLimited,
    Refused,
)
from jorgex_social.instagram.types import Instagram
from jorgex_social.replies.intake import MESSAGING_WINDOW, Intake
from jorgex_social.replies.models import (
    Action,
    Channel,
    Conversation,
    Delivery,
    DeliveryStatus,
    Event,
    Reason,
    Source,
)
from jorgex_social.replies.rules import active_rules, expire_rules

log = logging.getLogger(__name__)

# instagram.md, «Mensajería»: one private reply per comment within 7 days.
PRIVATE_REPLY_WINDOW = timedelta(days=7)
# Our own limit, not Meta's, counted from the comment.
PUBLIC_REPLY_MAX_AGE = timedelta(hours=24)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
# Comments are polled on media up to this old (newest first, at most this many), plus any media
# an active rule names. The 7-day window for a private reply counts from the comment, not the post.
RECENT_MEDIA = timedelta(days=30)
RECENT_MEDIA_TO_POLL = 50
# webhook_silent: the webhook has delivered nothing for this long while polling found activity
# from the same period.
WEBHOOK_SILENCE = timedelta(hours=24)
# Polling can read something moments before its notification arrives, so only activity at least
# this old counts as missed by the webhook.
WEBHOOK_MARGIN = timedelta(minutes=10)
# worker-health: how long an account may go without a completed poll, or this many intervals (the
# longer of the poll's and the worker's pass) when that is longer.
POLL_STALE_AFTER = timedelta(minutes=30)
POLL_STALE_INTERVALS = 5

# Nothing was sent and the cause affects every send: stop and try again on the next poll. A rate
# limit is not here: it holds only its own kind of reply.
_RETRY_LATER = (CredentialUnavailable, AuthError, NotSent)
# A poll goes through many media and conversations; on these, the rest would only fail the same way.
_STOP_POLL = (CredentialUnavailable, AuthError, RateLimited, AccountRestricted)
# Meta's codes for a permission that is not granted or was removed.
_PERMISSION_CODES = {10, *range(200, 300)}


def _log_failure(what: str, exc: Exception, **extra) -> None:
    """Only an InstagramError's message is logged (it never quotes a comment or a message); for
    anything else, only its type, since a parsing or database error could quote the third-party
    text being handled."""
    if isinstance(exc, InstagramError):
        log.warning(f"{what} failed", extra={**extra, "error": str(exc)})
    else:
        log.error(f"{what} failed", extra={**extra, "error_type": type(exc).__name__})


def _isolated(what: str, step: Callable[..., None], *args) -> bool:
    """Runs one step of the cycle so that its failure stops none of the others. True if it
    completed."""
    try:
        step(*args)
    except Exception as exc:
        _log_failure(what, exc)
        return False
    return True


class PollFailed(Exception):
    """A poll read no media, or no conversation, and not only because they are gone, even though
    each failure on its own was only logged."""


def _poll_broken(exc: Exception) -> bool:
    """Whether a failure on one media or conversation says the poll itself is not working. One
    that Instagram refuses for good (deleted, say, while a rule still names it) is that object's
    problem, not the poll's, unless what is missing is the permission to read them."""
    if isinstance(exc, Refused) and not exc.transient:
        return exc.code in _PERMISSION_CODES
    return True


def stalled(accounts: Iterable[Connection], now: datetime, interval: timedelta) -> list[Connection]:
    """The accounts the worker should be polling and has not completed a poll of for too long:
    a hung worker, or polls that keep failing. `interval` is how often a poll can come round,
    the longer of the poll interval and the worker's pass interval. Left out are the accounts not
    connected yet, the ones whose credential no longer works and the ones with the kill switch on
    (which a restricted account turns on by itself): each of those has its own status or
    incident."""
    limit = max(POLL_STALE_AFTER, POLL_STALE_INTERVALS * interval)
    return [
        account
        for account in accounts
        if scope.connected(account)
        and not account.kill_switch
        and status_at(account, now) in {ConnectionStatus.OK, ConnectionStatus.EXPIRING}
        and (account.replies_polled_at is None or now - account.replies_polled_at > limit)
    ]


@dataclass(frozen=True)
class _Send:
    delivery_id: str
    action: Action
    target: str  # the comment id, or the recipient's id for a message
    text: str


class ReplyTask:
    """One account's replies: it polls that account's comments and messages, sends its deliveries
    and counts its caps. The hourly caps are per account (decision 10), so one account at its cap
    never holds another's replies back."""

    __name__ = "replies"

    def __init__(
        self,
        instagram: Instagram,
        clock: Clock,
        *,
        account_id: str,
        poll_every: timedelta = timedelta(seconds=120),
        hourly_private_cap: int = 500,
        hourly_public_cap: int = 300,
        per_minute: int = 12,
        retention: timedelta = timedelta(days=90),
        cooldown: timedelta = timedelta(minutes=60),
        choose: Callable[[Sequence[str]], str] = random.choice,
        webhook: bool = False,
        opt_out_words: Iterable[str] = Settings.opt_out_words,
    ) -> None:
        self.instagram = instagram
        self.clock = clock
        self.account_id = account_id
        self.poll_every = poll_every
        # Messages have none: Meta allows 100 a second, and the pace limit already holds them.
        self._hourly_caps = {
            Action.PRIVATE_REPLY: hourly_private_cap,
            Action.PUBLIC_REPLY: hourly_public_cap,
        }
        self.per_minute = per_minute
        self.retention = retention
        self.cooldown = cooldown
        self.webhook = webhook
        self.intake = Intake(
            account_id, retention=retention, choose=choose, opt_out_words=opt_out_words
        )
        self._started = clock.now()
        self._last_poll: datetime | None = None
        # Set when sends cannot work or would be wasted (credential, restriction, no usable answer,
        # a poll that read nothing): sending waits for the next poll instead of hitting Instagram,
        # or spending a reply, on every pass.
        self._hold_sends = False
        # The kinds of reply Instagram has rate limited, which wait for the next poll too. Meta
        # counts them apart, so the others go on.
        self._held_kinds: set[Action] = set()
        # Conversation id -> the activity already read. In memory: after a restart every recent
        # conversation is read once more, and the events' unique key drops what was seen.
        self._read: dict[str, datetime] = {}

    def __call__(self, sessions: sessionmaker) -> None:
        now = self.clock.now()
        polling = self._last_poll is None or now - self._last_poll >= self.poll_every
        if polling:
            # First: if the database fails here, what is held stays held and the next pass polls.
            own = self._own_account(sessions)
            self._last_poll = now
            self._hold_sends = False
            self._held_kinds.clear()
            if own is None:
                log.warning("no connected account yet; not polling comments or messages")
            else:
                completed = [
                    _isolated(f"{name} poll", self._poll, step, sessions, own, now)
                    for name, step in (
                        ("comments", self.poll_comments),
                        ("messages", self.poll_messages),
                    )
                ]
                if all(completed):
                    _isolated("poll record", self._record_poll, sessions, now)
                elif not any(completed):
                    self._hold_sends = True
        if not self._hold_sends:
            _isolated("delivery", self.deliver, sessions)
        if polling:
            _isolated("rule expiry", self.expire_rules, sessions)
            _isolated("purge", self.purge, sessions, now)
            _isolated("webhook health", self.watch_webhook, sessions, now)

    def _own_account(self, sessions: sessionmaker) -> str | None:
        with sessions() as session:
            account = session.get(Connection, self.account_id)
        return account.external_account_id if scope.connected(account) else None

    # Polling

    def _poll(
        self,
        step: Callable[[sessionmaker, str, datetime], None],
        sessions: sessionmaker,
        own: str,
        now: datetime,
    ) -> None:
        try:
            step(sessions, own, now)
        except AccountRestricted as exc:
            with sessions() as session, session.begin():
                kill_switch.trip(session, self.account_id, exc, self.clock.now())
            raise

    def poll_comments(self, sessions: sessionmaker, own: str, now: datetime) -> None:
        recent = [
            m.id
            for m in self.instagram.list_media(max_items=RECENT_MEDIA_TO_POLL)
            if now - m.timestamp < RECENT_MEDIA
        ]
        with sessions() as session:
            named = {
                r.media_ref for r in active_rules(session, self.account_id, Channel.COMMENT, now)
            }
        # One odd media never stops the others; a failure that affects every call stops the poll.
        media_refs = recent + sorted(named - {None} - set(recent))
        broken = read = 0
        for media_ref in media_refs:
            try:
                self._poll_media(sessions, own, media_ref)
            except _STOP_POLL:
                raise
            except Exception as exc:
                broken += _poll_broken(exc)
                _log_failure("comments poll", exc, media_ref=media_ref)
            else:
                read += 1
        if broken and not read:
            raise PollFailed(f"none of {len(media_refs)} media could be read")

    def _poll_media(self, sessions: sessionmaker, own: str, media_ref: str) -> None:
        comments = self.instagram.list_comments(media_ref)
        # Not the poll's start: calls to Instagram can take minutes, and a rule that expired
        # meanwhile must not answer.
        now = self.clock.now()
        with sessions() as session, session.begin():
            self.intake.comments(session, own, [(media_ref, c) for c in comments], now, Source.POLL)

    def poll_messages(self, sessions: sessionmaker, own: str, now: datetime) -> None:
        # A conversation already read counts as fine: otherwise one that keeps failing, once the
        # others are skipped as read, would look like the whole poll failing.
        conversations = self.instagram.list_conversations(since=now - MESSAGING_WINDOW)
        broken = read = 0
        for conversation in conversations:
            if self._read.get(conversation.id) == conversation.updated_at:
                read += 1
                continue
            try:
                self._poll_conversation(sessions, own, conversation.id)
            except _STOP_POLL:
                raise
            except Exception as exc:
                broken += _poll_broken(exc)
                _log_failure("messages poll", exc)
            else:
                self._read[conversation.id] = conversation.updated_at
                read += 1
        if broken and not read:
            raise PollFailed(f"none of {len(conversations)} conversations could be read")

    def expire_rules(self, sessions: sessionmaker) -> None:
        with sessions() as session, session.begin():
            expire_rules(session, self.account_id, self.clock.now())

    def _record_poll(self, sessions: sessionmaker, now: datetime) -> None:
        with sessions() as session, session.begin():
            account = session.get(Connection, self.account_id)
            if account is not None:
                account.replies_polled_at = now

    def _poll_conversation(self, sessions: sessionmaker, own: str, conversation_id: str) -> None:
        messages = self.instagram.list_messages(conversation_id)
        now = self.clock.now()  # as in _poll_media
        with sessions() as session, session.begin():
            self.intake.messages(session, own, messages, now, Source.POLL)

    # Sending

    def deliver(self, sessions: sessionmaker) -> None:
        """Answers to direct messages first, since someone is waiting in a conversation, and then
        the replies to comments; within each, the oldest first."""
        with sessions() as session:
            pending = session.execute(
                select(Delivery.id, Delivery.action)
                .where(
                    Delivery.account_id == self.account_id,
                    Delivery.status == DeliveryStatus.PENDING,
                )
                .order_by(Delivery.action != Action.MESSAGE, Delivery.created_at, Delivery.id)
            ).all()
        capped: set[str] = set()
        for delivery_id, action in pending:
            # Each kind waits for its own cap or rate limit; the others go on. Before anything that
            # opens a transaction: thousands can be waiting.
            if action in capped or action in self._held_kinds:
                continue
            # At the pace or the hourly limit the rest stay pending, untouched, for a later pass:
            # they go out once enough of the last hour has passed.
            if self._hold_sends or self._at_pace_limit(sessions):
                return
            if self._at_hourly_cap(sessions, Action(action)):
                capped.add(action)
                continue
            try:
                send = self._prepare(sessions, delivery_id)
                if send is not None:
                    self._send(sessions, send)
            except Exception as exc:
                # Left as it was: if attempted_at was written, the next pass fails it as unknown.
                _log_failure("delivery", exc, delivery_id=delivery_id)

    def _at_pace_limit(self, sessions: sessionmaker) -> bool:
        with sessions() as session:
            return self._attempted_since(session, self.clock.now() - MINUTE) >= self.per_minute

    def _at_hourly_cap(self, sessions: sessionmaker, action: Action) -> bool:
        cap = self._hourly_caps.get(action)
        if cap is None:
            return False
        with sessions() as session:
            return self._attempted_since(session, self.clock.now() - HOUR, action) >= cap

    def _attempted_since(
        self, session: Session, since: datetime, action: Action | None = None
    ) -> int:
        query = (
            select(func.count())
            .select_from(Delivery)
            .where(
                Delivery.account_id == self.account_id,
                Delivery.attempted_at > since,
            )
        )
        return session.scalar(query if action is None else query.where(Delivery.action == action))

    def _prepare(self, sessions: sessionmaker, delivery_id: str) -> _Send | None:
        """Checks, right before the call, everything that can forbid it, and marks the delivery
        attempted in the same commit. None when it must not be sent."""
        now = self.clock.now()
        with sessions() as session, session.begin():
            delivery = session.get_one(Delivery, delivery_id)
            if delivery.status != DeliveryStatus.PENDING:
                return None
            if delivery.attempted_at is not None:
                # A previous run died during the call: it may have gone out.
                self._finish(delivery, DeliveryStatus.FAILED, now, Reason.UNKNOWN)
                return None
            event = session.get_one(Event, delivery.event_id)
            conversation = (
                session.get_one(Conversation, event.conversation_id)
                if event.conversation_id
                else None
            )
            reason = self._blocked(session, delivery, event, conversation, now)
            if reason is not None:
                self._finish(delivery, DeliveryStatus.SKIPPED, now, reason)
                return None
            delivery.attempted_at = now
            action = Action(delivery.action)
            target = conversation.external_id if action == Action.MESSAGE else event.external_ref
            return _Send(delivery.id, action, target, delivery.text)

    def _blocked(
        self,
        session: Session,
        delivery: Delivery,
        event: Event,
        conversation: Conversation | None,
        now: datetime,
    ) -> Reason | None:
        if kill_switch.is_on(session, delivery.account_id):
            return Reason.KILL_SWITCH
        person = conversation
        if event.author_ref is not None:
            # Finds the pause only if Instagram names a comment's author and a message's sender
            # with the same id: seen matching in one test, not documented by Meta. If it does not
            # match, this finds nobody.
            person = session.scalar(
                select(Conversation).where(
                    Conversation.account_id == event.account_id,
                    Conversation.external_id == event.author_ref,
                )
            )
        if person is not None and (
            person.paused_forever or (person.paused_until is not None and person.paused_until > now)
        ):
            return Reason.PAUSED
        match delivery.action:
            case Action.PUBLIC_REPLY:
                delivery.window_until_at_send = event.occurred_at + PUBLIC_REPLY_MAX_AGE
            case Action.PRIVATE_REPLY:
                delivery.window_until_at_send = event.occurred_at + PRIVATE_REPLY_WINDOW
            case Action.MESSAGE:
                delivery.window_until_at_send = conversation.window_until
        if delivery.window_until_at_send is not None and delivery.window_until_at_send <= now:
            return Reason.WINDOW_CLOSED
        if conversation is not None:
            # Several matching messages in a row get one answer, not one each. As below, a refused
            # one does not count.
            recent = session.scalar(
                select(Delivery.id)
                .join(Event)
                .where(
                    Event.conversation_id == conversation.id,
                    Delivery.rule_id == delivery.rule_id,
                    Delivery.id != delivery.id,
                    Delivery.attempted_at > now - self.cooldown,
                    Delivery.reason.is_distinct_from(Reason.REFUSED),
                )
            )
            if recent is not None:
                return Reason.COOLDOWN
        if event.author_ref is not None:
            # One person repeating the keyword on a post is answered once by each rule. Lasts as
            # long as the rows are retained. A refused reply proves nothing went out, so it does
            # not count; an unknown one may have.
            answered = session.scalar(
                select(Delivery.id)
                .join(Event)
                .where(
                    Event.account_id == event.account_id,
                    Event.media_ref == event.media_ref,
                    Event.author_ref == event.author_ref,
                    Delivery.rule_id == delivery.rule_id,
                    Delivery.action == delivery.action,
                    Delivery.id != delivery.id,
                    Delivery.attempted_at.is_not(None),
                    # Not `!=`: a reply sent or in flight has no reason, and NULL would not match.
                    Delivery.reason.is_distinct_from(Reason.REFUSED),
                )
            )
            if answered is not None:
                return Reason.ALREADY_ANSWERED
        # No duplicate check here: one rule per event, so a second delivery of the same action
        # cannot be created. The unique indexes on deliveries are the safety net.
        return None

    def _send(self, sessions: sessionmaker, send: _Send) -> None:
        try:
            match send.action:
                case Action.PUBLIC_REPLY:
                    result = self.instagram.reply_public(send.target, send.text)
                case Action.PRIVATE_REPLY:
                    result = self.instagram.reply_private(send.target, send.text)
                case Action.MESSAGE:
                    result = self.instagram.send_message(send.target, send.text)
        except (*_RETRY_LATER, RateLimited) as exc:
            # Nothing went out: back to pending, and it is checked again before the next try. Held
            # first, here and below: if the commit fails, the next delivery must still not be sent.
            if isinstance(exc, RateLimited):
                self._held_kinds.add(send.action)
            else:
                self._hold_sends = True
            log.warning(
                "reply not sent; retrying on the next poll",
                extra={"delivery_id": send.delivery_id, "error": str(exc)},
            )
            with sessions() as session, session.begin():
                session.get_one(Delivery, send.delivery_id).attempted_at = None
        except AccountRestricted as exc:
            self._hold_sends = True
            self._end(sessions, send, DeliveryStatus.FAILED, Reason.REFUSED, error=exc)
        except Refused as exc:
            self._end(sessions, send, DeliveryStatus.FAILED, Reason.REFUSED, error=exc)
        except InstagramError as exc:
            # It may have gone out, so it is spent. The rest are not spent on the same outage.
            self._hold_sends = True
            self._end(sessions, send, DeliveryStatus.FAILED, Reason.UNKNOWN, error=exc)
        else:
            self._end(sessions, send, DeliveryStatus.SENT, result_ref=result)

    def _end(
        self,
        sessions: sessionmaker,
        send: _Send,
        status: DeliveryStatus,
        reason: Reason | None = None,
        *,
        error: InstagramError | None = None,
        result_ref: str | None = None,
    ) -> None:
        with sessions() as session, session.begin():
            delivery = session.get_one(Delivery, send.delivery_id)
            delivery.result_ref = result_ref
            if error is not None:
                delivery.error_code, delivery.error_subcode = error.code, error.subcode
            self._finish(delivery, status, self.clock.now(), reason)
            if isinstance(error, AccountRestricted):
                kill_switch.trip(session, delivery.account_id, error, self.clock.now())

    def _finish(
        self, delivery: Delivery, status: DeliveryStatus, now: datetime, reason: Reason | None
    ) -> None:
        delivery.status = status
        delivery.reason = reason
        delivery.finished_at = now
        log.info(
            "reply delivery finished",
            extra={
                "delivery_id": delivery.id,
                "action": delivery.action,
                "status": str(status),
                "reason": reason and str(reason),
            },
        )

    # Retention

    def purge(self, sessions: sessionmaker, now: datetime) -> None:
        """Events and deliveries of this account older than the retention period, and its
        conversations past their `purge_at` that nothing refers to any more. A paused conversation
        is kept while paused: dropping it would quietly lift the pause. Each account purges its
        own rows, so a failure here never reaches another account's retention."""
        cutoff = now - self.retention
        with sessions() as session, session.begin():
            session.execute(
                delete(Delivery).where(
                    Delivery.account_id == self.account_id, Delivery.created_at < cutoff
                )
            )
            session.execute(
                delete(Event).where(
                    Event.account_id == self.account_id,
                    Event.received_at < cutoff,
                    Event.id.not_in(
                        select(Delivery.event_id).where(Delivery.account_id == self.account_id)
                    ),
                )
            )
            session.execute(
                delete(Conversation).where(
                    Conversation.account_id == self.account_id,
                    Conversation.purge_at <= now,
                    Conversation.paused_forever.is_(False),
                    or_(Conversation.paused_until.is_(None), Conversation.paused_until <= now),
                    Conversation.id.not_in(
                        select(Event.conversation_id).where(
                            Event.account_id == self.account_id,
                            Event.conversation_id.is_not(None),
                        )
                    ),
                )
            )

    # Webhook health

    def watch_webhook(self, sessions: sessionmaker, now: datetime) -> None:
        """Opens webhook_silent when the webhook is configured, has delivered nothing for a day
        (counting from this worker's start if it never has), and polling found a comment or a
        message from that day first, more than WEBHOOK_MARGIN old. A valid notification closes it
        (replies/webhook.py); so does turning the webhook off."""
        with sessions() as session, session.begin():
            account = session.get(Connection, self.account_id)
            if account is None:
                return  # the account is gone: there is no account's incident to open
            account_id = account.id
            if not self.webhook:
                incidents.sync(session, account_id, IncidentType.WEBHOOK_SILENT, False, now)
                return
            silent_since = account.webhook_notified_at or self._started
            if now - silent_since < WEBHOOK_SILENCE:
                return
            missed = session.scalar(
                select(func.count())
                .select_from(Event)
                .where(
                    Event.account_id == account_id,
                    Event.source == Source.POLL,
                    Event.occurred_at > now - WEBHOOK_SILENCE,
                    Event.occurred_at < now - WEBHOOK_MARGIN,
                )
            )
            if missed:
                incidents.sync(
                    session,
                    account_id,
                    IncidentType.WEBHOOK_SILENT,
                    True,
                    now,
                    {"polled_events": missed},
                )
