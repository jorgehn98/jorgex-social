"""Meta's webhook: `GET /webhook` answers the subscription check, `POST /webhook` receives
notifications of new comments and direct messages.

One installation has one Meta app, so one signature covers the whole request; the notification
itself says which account each entry is about (`entry[].id`), and each group feeds the intake of
that connection only (replies/intake.py): the same filters, deduplication and rules as polling,
and the worker sends the replies. An entry of an account this installation does not have is
discarded with its id in the log and nothing else. Polling stays on as the reconciler, since Meta
may retry, reorder or drop notifications.

The body carries third-party text and usernames. It is never logged or stored, whatever the
signature: what is logged is counts and outcomes only.

Payload shapes, from Meta's "Instagram webhook notification examples" (Business Login for
Instagram) and "Set up Instagram Webhooks", read on 2026-10-30. What those pages leave open is
marked UNVERIFIED below; the parser ignores anything it does not recognize instead of failing.
"""

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from jorgex_social.account import audit, incidents, scope
from jorgex_social.account.models import IncidentType
from jorgex_social.instagram.types import Comment, Message
from jorgex_social.replies.intake import Intake
from jorgex_social.replies.models import (
    Action,
    Conversation,
    Delivery,
    DeliveryStatus,
    Event,
    Source,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["webhook"], include_in_schema=False)

# Meta batches at most 1,000 updates per request; ours are a handful of small objects each.
MAX_BODY_BYTES = 1024 * 1024
SIGNATURE_HEADER = "x-hub-signature-256"
# An unknown echo this soon after we sent a message to the same person is taken as that send:
# a safety net in case the echo's mid is not the message_id the send returned (unverified).
RECENT_SEND = timedelta(minutes=2)
# Above this a Unix time is in milliseconds. Meta's examples give `entry.time` in seconds for
# Graph notifications and in milliseconds for messaging ones (1569262486134).
_MILLISECONDS_FROM = 10**11


@dataclass(frozen=True)
class Echo:
    """A direct message the account sent, as Meta reports it back (`is_echo`)."""

    message_id: str
    recipient_id: str


@dataclass
class Notification:
    comments: list[tuple[str, Comment]] = field(default_factory=list)  # (media id, comment)
    messages: list[Message] = field(default_factory=list)
    echoes: list[Echo] = field(default_factory=list)
    ignored: int = 0  # changes not used: other fields, odd shapes

    @property
    def useful(self) -> bool:
        """Whether it brought anything to record or to act on. A notification that only carries
        changes this service ignores says nothing about the webhook working for that account."""
        return bool(self.comments or self.messages or self.echoes)


@dataclass
class Parsed:
    """One notification: what each account it names brought, and the entries that name no
    account at all (they cannot be attributed, so nothing is stored for them)."""

    accounts: dict[str, Notification] = field(default_factory=dict)
    unattributed: int = 0


def _str_id(value: Any) -> str | None:
    if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value):
        return str(value)
    return None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    seconds = value / 1000 if value >= _MILLISECONDS_FROM else value
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except OverflowError, OSError, ValueError:
        return None


def _comment(value: Any, sent_at: datetime) -> tuple[str, Comment] | None:
    """A top-level comment on the account's media, or None.

    Instagram Login names the comment `id`; Meta's Unified Login example names it `comment_id`.
    Both are read. UNVERIFIED: whether Instagram Login sends `parent_id` for a reply to a
    comment, as the Unified Login example documents; replies are skipped when it is there, as
    polling only reads top-level comments. The payload has no comment time, so the time Meta
    sent the notification stands in for it.

    On an ad made from a post, `media.id` is the ad's own media and `original_media_id` the post,
    which is what rules name. Meta often leaves the second out, and it is UNVERIFIED that Instagram
    Login sends it."""
    if not isinstance(value, dict) or value.get("parent_id") is not None:
        return None
    comment_id = _str_id(value.get("id")) or _str_id(value.get("comment_id"))
    author = value.get("from")
    media = value.get("media")
    media_id = (
        _str_id(media.get("original_media_id")) or _str_id(media.get("id"))
        if isinstance(media, dict)
        else None
    )
    if comment_id is None or media_id is None:
        return None
    text = value.get("text")
    return media_id, Comment(
        id=comment_id,
        # No author: the intake drops it, as it cannot be told apart from the account's own.
        author_id=_str_id(author.get("id")) if isinstance(author, dict) else None,
        timestamp=sent_at,
        text=text if isinstance(text, str) else "",
    )


def _messaging(item: Any, notification: Notification) -> None:
    """One `messaging` item: a message from someone, an echo of the account's own, or anything
    else (reactions, seen, postbacks, edits), which is ignored."""
    if not isinstance(item, dict) or not isinstance(item.get("message"), dict):
        notification.ignored += 1
        return
    message = item["message"]
    sender, recipient = item.get("sender"), item.get("recipient")
    sender_id = _str_id(sender.get("id")) if isinstance(sender, dict) else None
    recipient_id = _str_id(recipient.get("id")) if isinstance(recipient, dict) else None
    mid = _str_id(message.get("mid"))
    # `timestamp` is documented as "the time the webhook was triggered" (milliseconds in the
    # examples); UNVERIFIED that it equals the message's `created_time` that polling reads.
    created_at = _time(item.get("timestamp"))
    # Deleted messages and the test message sent to the account itself are not new activity.
    if mid is None or created_at is None or message.get("is_deleted") or message.get("is_self"):
        notification.ignored += 1
    elif message.get("is_echo"):
        if recipient_id is None:
            notification.ignored += 1
        else:
            notification.echoes.append(Echo(mid, recipient_id))
    else:
        text = message.get("text")
        notification.messages.append(
            Message(mid, sender_id, created_at, text if isinstance(text, str) else "")
        )


def _entry(entry: Any, notification: Notification, now: datetime) -> None:
    """One `entry` of the notification, already attributed to an account."""
    sent_at = min(_time(entry.get("time")) or now, now)
    # Meta's Instagram Login example puts `field` and `value` on the entry itself; its Unified
    # Login examples, and the generic Graph format, wrap them in `changes`. Both read.
    changes = entry.get("changes")
    changes = changes if isinstance(changes, list) else []
    if "field" in entry:
        changes = [*changes, {"field": entry.get("field"), "value": entry.get("value")}]
    for change in changes:
        found = (
            _comment(change.get("value"), sent_at)
            if isinstance(change, dict) and change.get("field") == "comments"
            else None
        )
        if found is None:
            notification.ignored += 1
        else:
            notification.comments.append(found)
    messaging = entry.get("messaging")
    for item in messaging if isinstance(messaging, list) else []:
        _messaging(item, notification)


def parse(payload: Any, now: datetime) -> Parsed:
    """What a notification says, grouped by the account Meta attributes each entry to
    (`entry[].id`, "the Instagram professional account ID of your app user"). Never raises on an
    unexpected shape.

    An entry without a usable id belongs to no account: it is counted, not guessed, and nothing is
    stored for it."""
    parsed = Parsed()
    if not isinstance(payload, dict) or payload.get("object") != "instagram":
        return parsed
    entries = payload.get("entry")
    for entry in entries if isinstance(entries, list) else []:
        # entry.id is the id the connection stores as its external account id.
        entry_id = _str_id(entry.get("id")) if isinstance(entry, dict) else None
        if entry_id is None:
            parsed.unattributed += 1
            continue
        _entry(entry, parsed.accounts.setdefault(entry_id, Notification()), now)
    return parsed


def signature_valid(secret: str, body: bytes, header: str | None) -> bool:
    if not header:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    # Starlette decodes headers as latin-1, so this encoding gives back the bytes received.
    return hmac.compare_digest(expected.encode(), header.encode("latin-1"))


def _sending(session: Session, account_id: str, conversation: Conversation) -> bool:
    """Meta can echo a reply before the worker has stored its id, so an unknown echo may be a
    send still in flight: a message to this conversation, or any private reply (its comment's
    `author_ref` was seen matching the conversation's id in one test, but Meta does not document
    it, so it cannot be tied to a conversation)."""
    return (
        session.scalar(
            select(Delivery.id)
            .join(Event)
            .where(
                Delivery.account_id == account_id,
                Delivery.status == DeliveryStatus.PENDING,
                Delivery.attempted_at.is_not(None),
                or_(
                    and_(
                        Delivery.action == Action.MESSAGE,
                        Event.conversation_id == conversation.id,
                    ),
                    Delivery.action == Action.PRIVATE_REPLY,
                ),
            )
            .limit(1)
        )
        is not None
    )


def _sent_recently(session: Session, conversation: Conversation, now: datetime) -> bool:
    return (
        session.scalar(
            select(Delivery.id)
            .join(Event)
            .where(
                Event.conversation_id == conversation.id,
                Delivery.status == DeliveryStatus.SENT,
                Delivery.finished_at > now - RECENT_SEND,
            )
            .limit(1)
        )
        is not None
    )


def _pause_for_echoes(
    session: Session, account_id: str, echoes: list[Echo], now: datetime, pause: timedelta
) -> int:
    """An echo that is none of our replies means someone answered by hand: the conversation
    with that person pauses. Returns how many conversations were paused."""
    if not echoes:
        return 0
    ids = [e.message_id for e in echoes]
    ours = set(
        session.scalars(
            select(Delivery.result_ref).where(
                Delivery.account_id == account_id, Delivery.result_ref.in_(ids)
            )
        )
    )
    paused = 0
    for echo in echoes:
        if echo.message_id in ours:
            continue
        conversation = session.scalar(
            select(Conversation).where(
                Conversation.account_id == account_id,
                Conversation.external_id == echo.recipient_id,
            )
        )
        until = now + pause
        if (
            conversation is None  # nobody to pause: the person has not written within retention
            or conversation.paused_forever
            or (conversation.paused_until is not None and conversation.paused_until >= until)
            or _sending(session, account_id, conversation)
            or _sent_recently(session, conversation, now)
        ):
            continue
        conversation.paused_until = until
        conversation.updated_at = now
        audit.record(
            session,
            now,
            "conversation.paused",
            account_id=conversation.account_id,
            object_type="conversation",
            object_id=conversation.id,
            detail={"cause": "human_reply", "until": until.isoformat()},
        )
        paused += 1
    return paused


def _account(request: Request, external_id: str, notification: Notification) -> bool:
    """Handles one account's part of a notification in its own transaction: its intake, its
    pauses, its webhook health. False when no connection answers to `external_id`.

    A failure is logged here with the account and the exception's type — never its message, which
    could quote the body — and raised after the transaction is rolled back, for the endpoint to
    answer 500 so Meta retries."""
    state = request.app.state
    settings = state.settings
    account_id: str | None = None
    try:
        with state.sessionmaker() as session, session.begin():
            connection = scope.connection_by_external_id(session, state.network, external_id)
            if connection is None:
                return False
            account_id = connection.id
            # Read here, with the write lock held: the accounts before this one, or the wait for
            # the lock, may have outlasted a rule's expires_at.
            now = state.clock.now()
            # What the account's webhook delivered for real: a notification with nothing usable
            # says nothing about whether the webhook works for it.
            if notification.useful:
                connection.webhook_notified_at = now
                incidents.sync(session, account_id, IncidentType.WEBHOOK_SILENT, False, now)
            # Stateless and cheap: the settings of the installation and the account they act on.
            intake = Intake(
                account_id,
                retention=timedelta(days=settings.retention_days),
                opt_out_words=settings.opt_out_words,
            )
            intake.comments(session, external_id, notification.comments, now, Source.WEBHOOK)
            intake.messages(session, external_id, notification.messages, now, Source.WEBHOOK)
            paused = _pause_for_echoes(
                session, account_id, notification.echoes, now, state.human_pause
            )
    except Exception as exc:
        log.error(
            "webhook notification failed for an account",
            extra={"account_id": account_id, "error_type": type(exc).__name__},
        )
        raise
    log.info(
        "webhook notification",
        extra={
            "account_id": account_id,
            "comments": len(notification.comments),
            "messages": len(notification.messages),
            "echoes": len(notification.echoes),
            "paused": paused,
            "ignored": notification.ignored,
        },
    )
    return True


def _process(request: Request, payload: Any) -> None:
    """Each account Meta names in the notification is handled on its own, in its own transaction:
    nothing else of another account is written, and one failing does not lose the others.

    A failure is raised after every account was tried, so the endpoint answers 500 and Meta retries
    the whole body; the events' unique key absorbs what was already stored."""
    state = request.app.state
    now = state.clock.now()
    parsed = parse(payload, now)
    if parsed.unattributed:
        log.warning(
            "webhook notification with entries that name no account",
            extra={"entries": parsed.unattributed},
        )
    if not parsed.accounts:
        log.info("webhook notification with nothing to attribute to an account")
        return
    unknown: list[str] = []
    failures: list[Exception] = []
    for external_id, notification in parsed.accounts.items():
        try:
            known = _account(request, external_id, notification)
        except Exception as exc:
            failures.append(exc)
            continue
        if not known:
            unknown.append(external_id)
    if unknown:
        # Ids only: an account id, never anything from the body.
        log.warning(
            "webhook notification for an unknown account; ignored",
            extra={"account_ids": sorted(unknown), "network": state.network},
        )
    if failures:
        raise failures[0]


def _settings_or_404(request: Request):
    settings = request.app.state.settings
    if not settings.webhook_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return settings


@router.get("/webhook")
def verify(request: Request) -> PlainTextResponse:
    """Meta's subscription check: echo `hub.challenge` if the verify token is ours."""
    settings = _settings_or_404(request)
    params = request.query_params
    token = params.get("hub.verify_token") or ""
    if params.get("hub.mode") != "subscribe" or not hmac.compare_digest(
        token.encode(), settings.webhook_verify_token.encode()
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    return PlainTextResponse(params.get("hub.challenge") or "")


async def _body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE)
    return bytes(body)


@router.post("/webhook")
async def notify(request: Request) -> PlainTextResponse:
    settings = _settings_or_404(request)
    body = await _body(request)
    if not signature_valid(settings.meta_app_secret, body, request.headers.get(SIGNATURE_HEADER)):
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    try:
        payload = json.loads(body)
    except ValueError:
        # Signed by Meta yet unreadable: retrying would not change it.
        log.warning("webhook notification is not JSON; ignored")
        return PlainTextResponse("ok")
    try:
        await run_in_threadpool(_process, request, payload)
    except Exception as exc:
        # Only the type: a message could quote the payload. 500 makes Meta retry, and the
        # events' unique key absorbs whatever part was already stored.
        log.error("webhook notification failed", extra={"error_type": type(exc).__name__})
        return PlainTextResponse("error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    return PlainTextResponse("ok")
