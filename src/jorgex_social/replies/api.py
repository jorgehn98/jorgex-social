from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from jorgex_social.access.deps import AccountIdDep, SessionDep, require
from jorgex_social.access.tokens import Group, Level
from jorgex_social.publishing.models import Post, PostStatus, PostType
from jorgex_social.replies import rules
from jorgex_social.replies.models import (
    Action,
    Channel,
    Conversation,
    Delivery,
    DeliveryStatus,
    Event,
    Reason,
    Rule,
)
from jorgex_social.replies.rules import RuleContent

router = APIRouter(prefix="/v1", tags=["replies"])

RulesRead = [Depends(require(Group.RULES, Level.READ))]
RulesWrite = [Depends(require(Group.RULES, Level.WRITE))]
EventsRead = [Depends(require(Group.EVENTS, Level.READ))]

Limit = Annotated[int, Query(ge=1, le=1000)]
Offset = Annotated[int, Query(ge=0)]
MediaRef = Annotated[str | None, Field(None, min_length=1, max_length=64)]
PostId = Annotated[str | None, Field(None, min_length=1, max_length=36)]


def _error(status_code: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code, detail={"code": code, "message": message, **extra})


# The account of the call: the token's or its OAuth grant's. The web interface passes the one
# account of the mode, which it still resolves itself.
Account = AccountIdDep

# A post in one of these goes nowhere on its own. `failed` can still be scheduled again.
NOT_GOING_OUT = {PostStatus.FAILED, PostStatus.CANCELLED}


# Rules


class RuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    channel: Channel
    media_ref: MediaRef = None
    post_id: PostId = None
    priority: int = Field(100, ge=0, le=1_000_000)
    content: RuleContent
    # Past it the rule matches nothing and the worker deactivates it. Must be in the future.
    expires_at: AwareDatetime | None = None


class RulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=100)
    media_ref: MediaRef = None
    post_id: PostId = None
    priority: int | None = Field(None, ge=0, le=1_000_000)
    content: RuleContent | None = None
    # null: no end.
    expires_at: AwareDatetime | None = None


class RuleOut(BaseModel):
    id: str
    network: str
    name: str
    channel: str
    media_ref: str | None
    post_id: str | None
    waiting_for_post: bool
    # Read from the rule's post to work out `warnings`; `GET /v1/posts/{id}` is where they show.
    post_status: str | None = Field(exclude=True)
    post_type: str | None = Field(exclude=True)
    priority: int
    active: bool
    activated_at: datetime | None
    content: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    expires_at: datetime | None

    @computed_field
    @property
    def warnings(self) -> list[dict[str, str]]:
        found = rules.rule_warnings(self.channel, self.media_ref, self.content, self.post_id)
        is_story = self.post_type == PostType.STORY
        if is_story:
            # A draft's type can change after the rule was linked; the link itself is refused.
            found.append(
                {
                    "code": "post_is_a_story",
                    "message": "The post is now a story and Instagram never lists stories: this "
                    "rule answers nothing until the post's type or the rule is changed.",
                }
            )
        if self.waiting_for_post and self.post_status in NOT_GOING_OUT:
            found.append(
                {
                    "code": "post_not_going_out",
                    "message": f"The post is {self.post_status}: this rule answers nothing until "
                    "the post is published or the rule is changed.",
                }
            )
        every_post = self.media_ref is None and self.post_id is None
        if (
            self.channel == Channel.COMMENT
            and every_post
            and self.expires_at is None
            and self.archived_at is None
        ):
            found.append(
                {
                    "code": "every_post_without_expiry",
                    "message": "The rule answers on every post, including those published later, "
                    "until it is deactivated: set expires_at if it belongs to one campaign.",
                }
            )
        # Not for a story: setting media_ref could not help, and post_is_a_story already says so.
        if self.waiting_for_post and self.post_status == PostStatus.PUBLISHED and not is_story:
            found.append(
                {
                    "code": "post_without_media_id",
                    "message": "The post is published but the service does not know its media id: "
                    "this rule answers nothing until you set its media_ref.",
                }
            )
        return found


def _check(
    channel: Channel, media_ref: str | None, content: RuleContent, post_id: str | None = None
) -> None:
    try:
        rules.check(channel, media_ref, content, post_id)
    except ValueError as exc:
        raise _error(422, "invalid_rule", str(exc)) from None


def _media_of_post(session: Session, account_id: str | None, post_id: str) -> str | None:
    """The media id a rule for this post starts with: none until the post has one, and the rule
    waits. Refuses a post that can never give it comments to answer."""
    post = session.get(Post, post_id)
    if post is None or post.account_id != account_id:
        raise _error(404, "not_found", "No such post.")
    if post.type == PostType.STORY:
        raise _error(
            422, "invalid_rule", "Instagram never lists stories, so a rule cannot use one."
        )
    if post.status == PostStatus.CANCELLED:
        raise _error(409, "invalid_state", "The post is cancelled, so it will never be published.")
    return post.external_ref


def _rule(session: Session, account_id: str | None, rule_id: str) -> Rule:
    rule = session.get(Rule, rule_id)
    if rule is None or rule.account_id != account_id:
        raise _error(404, "not_found", "No such rule.")
    return rule


def _expiry(expires_at: datetime | None, now: datetime) -> datetime | None:
    if expires_at is not None and expires_at <= now:
        raise _error(422, "in_the_past", "expires_at is in the past.")
    return expires_at and expires_at.astimezone(UTC)


def _not_archived(rule: Rule) -> None:
    if rule.archived_at is not None:
        raise _error(409, "invalid_state", "The rule is archived.")


@router.post(
    "/rules", status_code=status.HTTP_201_CREATED, response_model=RuleOut, dependencies=RulesWrite
)
def create_rule(body: RuleIn, request: Request, session: SessionDep, account: Account):
    """Create a rule, inactive. Activate it to make it answer; only what arrives after that
    is answered. `public_replies` needs at least 5 variants, and `private_replies` at least 3, that
    differ in more than case, accents or spacing, or none at all: this service's own floor, not a
    Meta rule. `warnings` lists what
    automation users report as risky; it blocks nothing. A comment rule can name a post of this
    service instead of a `media_ref`: with `post_id` it waits, answering nothing, until the post
    is published, and then answers on it alone. With `expires_at`, a future time, the rule matches
    nothing from then on and the worker deactivates it. A comment on an ad made from the rule's
    post counts only when Meta's notification names the original post, which it often does not."""
    _check(body.channel, body.media_ref, body.content, body.post_id)
    media_ref = body.media_ref
    if body.post_id is not None:
        media_ref = _media_of_post(session, account, body.post_id)
    now = request.app.state.clock.now()
    expires_at = _expiry(body.expires_at, now)
    rule = Rule(
        account_id=account,
        name=body.name,
        channel=body.channel,
        media_ref=media_ref,
        post_id=body.post_id,
        priority=body.priority,
        active=False,
        content=body.content.model_dump(),
        created_at=now,
        updated_at=now,
        expires_at=expires_at,
    )
    session.add(rule)
    session.flush()
    return rule


@router.get("/rules", response_model=list[RuleOut], dependencies=RulesRead)
def list_rules(
    session: SessionDep,
    account: Account,
    channel: Channel | None = None,
    active: bool | None = None,
    archived: bool = False,
    limit: Limit = 100,
    offset: Offset = 0,
):
    """Rules in the order they are tried: lower priority first, then the oldest. Archived ones
    only with `archived=true`, and then only those."""
    query = select(Rule).where(Rule.account_id == account).options(joinedload(Rule.account))
    query = query.where(Rule.archived_at.is_not(None) if archived else Rule.archived_at.is_(None))
    if channel is not None:
        query = query.where(Rule.channel == channel)
    if active is not None:
        query = query.where(Rule.active.is_(active))
    query = query.order_by(Rule.priority, Rule.created_at, Rule.id)
    # `warnings` needs each rule's post; one more query for the page, not one per rule.
    query = query.options(selectinload(Rule.post))
    return session.scalars(query.limit(limit).offset(offset)).all()


@router.get("/rules/{rule_id}", response_model=RuleOut, dependencies=RulesRead)
def get_rule(rule_id: str, session: SessionDep, account: Account):
    return _rule(session, account, rule_id)


@router.patch("/rules/{rule_id}", response_model=RuleOut, dependencies=RulesWrite)
def update_rule(
    rule_id: str, body: RulePatch, request: Request, session: SessionDep, account: Account
):
    """Edit a rule; only the fields given change, and `media_ref: null` makes it apply to every
    post, ending any link to a post as well. `post_id` ties it to a post, replacing any
    `media_ref`; a value in `media_ref` ends that link. An active rule stays active and answers
    with the new content from now on. Moving an active rule to another post, or to every post, sets
    `activated_at` to now, so comments written before the change are not answered; sending the post
    it already has does not. `public_replies` needs at least 5 variants, and
    `private_replies` at least 3, that differ in more than case, accents or spacing, or none at
    all: this service's own floor, not a Meta rule.
    A rule stored with fewer keeps answering, but any edit, even of its name alone, gets that same
    refusal until `content` fixes it. `warnings` lists what automation users report as risky; it
    blocks nothing. `expires_at` sets a future end and null removes it; a rule deactivated on
    expiry stays inactive until activated again."""
    rule = _rule(session, account, rule_id)
    _not_archived(rule)
    now = request.app.state.clock.now()
    # Before the edit, as the worker would on its next poll: a new end must not bring back to life
    # a rule that had already expired.
    rules.expire_rules(session, rule.account_id, now)
    fields = body.model_fields_set
    for required in ("name", "priority", "content", "post_id"):
        if required in fields and getattr(body, required) is None:
            raise _error(422, "invalid_value", f"{required} cannot be null.")
    # Either field replaces the rule's whole scope, so a rule never keeps a post it left.
    rescoped = bool(fields & {"media_ref", "post_id"})
    media_ref = body.media_ref if rescoped else rule.media_ref
    content = body.content if "content" in fields else RuleContent.model_validate(rule.content)
    _check(Channel(rule.channel), media_ref, content, body.post_id)
    if body.post_id is not None:
        media_ref = _media_of_post(session, account, body.post_id)
    if "name" in fields:
        rule.name = body.name
    if "priority" in fields:
        rule.priority = body.priority
    if rescoped:
        # Compared by the post they lead to, so naming the same one another way changes nothing.
        moved = (media_ref or body.post_id) != (rule.media_ref or rule.post_id)
        if rule.active and moved:
            rule.activated_at = now
        rule.media_ref, rule.post_id = media_ref, body.post_id
    if "expires_at" in fields:
        rule.expires_at = _expiry(body.expires_at, now)
    rule.content = content.model_dump()
    rule.updated_at = now
    return rule


@router.post("/rules/{rule_id}/activate", response_model=RuleOut, dependencies=RulesWrite)
def activate_rule(rule_id: str, request: Request, session: SessionDep, account: Account):
    """Start answering. Only comments and messages written from now on fire the rule. A rule
    with `warnings` activates all the same, and so does one waiting for its post, which starts
    answering once the post is published. A rule past its `expires_at` is refused: set a later
    one, or none, first."""
    rule = _rule(session, account, rule_id)
    _not_archived(rule)
    now = request.app.state.clock.now()
    if rule.expires_at is not None and rule.expires_at <= now:
        raise _error(409, "invalid_state", "The rule has expired; set a later expires_at first.")
    if not rule.active:
        rule.active, rule.activated_at, rule.updated_at = True, now, now
    return rule


@router.post("/rules/{rule_id}/deactivate", response_model=RuleOut, dependencies=RulesWrite)
def deactivate_rule(rule_id: str, request: Request, session: SessionDep, account: Account):
    """Stop answering. Replies already queued are still sent."""
    rule = _rule(session, account, rule_id)
    if rule.active:
        rule.active, rule.updated_at = False, request.app.state.clock.now()
    return rule


@router.post("/rules/{rule_id}/archive", response_model=RuleOut, dependencies=RulesWrite)
def archive_rule(rule_id: str, request: Request, session: SessionDep, account: Account):
    """Deactivate and archive: the rule can no longer be edited or activated."""
    rule = _rule(session, account, rule_id)
    if rule.archived_at is None:
        now = request.app.state.clock.now()
        rule.active, rule.archived_at, rule.updated_at = False, now, now
    return rule


class RuleTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: Channel
    text: str = Field(min_length=1, max_length=10_000)
    media_ref: MediaRef = None
    # Test this rule, active or not; without it, the active rules as the worker would.
    rule_id: str | None = None


class RuleTestOut(BaseModel):
    rule: RuleOut | None
    public_replies: list[str]
    private_replies: list[str]
    # Why the given rule did not match although the text might, e.g. a media_ref it needs.
    note: str | None = None


@router.post("/rules/test", response_model=RuleTestOut, dependencies=RulesRead)
def test_rules(body: RuleTestIn, request: Request, session: SessionDep, account: Account):
    """Which rule a sample text would fire and what it could answer. Stores nothing and calls
    nothing on Instagram. Opt-out words are not applied: a direct message that is exactly one of
    them fires no rule, whatever this says. A rule named by `rule_id` that is waiting for its post
    shows what it would match once bound, with a `note` saying it is waiting; without `rule_id`,
    waiting rules fire nothing, as in the worker. Neither do expired ones; named by `rule_id`, an
    expired rule shows what it would match, with a `note` saying it has expired."""
    now = request.app.state.clock.now()
    if body.rule_id is not None:
        candidates = [_rule(session, account, body.rule_id)]
        if candidates[0].channel != body.channel:
            raise _error(422, "invalid_value", "The rule is for another channel.")
    else:
        candidates = rules.active_rules(session, account, body.channel, now)
    note = None
    if body.rule_id is not None and candidates[0].waiting_for_post:
        waiting = candidates[0]
        rule = waiting if rules.matches(waiting.content, body.text) else None
        note = (
            f"The rule is waiting for post {waiting.post_id} and answers nothing yet; this is "
            "what it would match once that post is published."
        )
    else:
        rule = rules.first_match(candidates, body.text, media_ref=body.media_ref)
    content = rule.content if rule else {}
    if body.rule_id is not None and rule is None and note is None:
        needed = candidates[0].media_ref
        if needed is not None and needed != body.media_ref:
            note = f"The rule only applies to comments on media {needed}; pass that media_ref."
    expired_at = body.rule_id is not None and candidates[0].expires_at
    if expired_at and expired_at <= now:
        expired = f"The rule expired at {expired_at.isoformat()} and answers nothing."
        note = f"{expired} {note}" if note else expired
    return RuleTestOut(
        rule=RuleOut.model_validate(rule, from_attributes=True) if rule else None,
        public_replies=content.get("public_replies", []),
        private_replies=content.get("private_replies", []),
        note=note,
    )


# Events, deliveries and conversations


class EventOut(BaseModel):
    id: str
    network: str
    type: str
    external_ref: str
    media_ref: str | None
    conversation_id: str | None
    occurred_at: datetime
    received_at: datetime
    rule_id: str | None


class DeliveryOut(BaseModel):
    id: str
    event_id: str
    rule_id: str
    action: str
    status: str
    reason: str | None
    text: str
    window_until_at_send: datetime | None
    result_ref: str | None
    error_code: int | None
    error_subcode: int | None
    created_at: datetime
    attempted_at: datetime | None
    finished_at: datetime | None


class ConversationOut(BaseModel):
    id: str
    network: str
    external_id: str
    last_user_message_at: datetime
    window_until: datetime
    paused_until: datetime | None
    paused_forever: bool
    purge_at: datetime


@router.get("/events", response_model=list[EventOut], dependencies=EventsRead)
def list_events(
    session: SessionDep,
    account: Account,
    type: Channel | None = None,
    rule_id: str | None = None,
    matched: bool | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
):
    """Comments and messages seen, newest first: identifiers and the rule they fired. Their text
    and usernames are never stored; a comment's author id is kept, but not returned here."""
    query = select(Event).where(Event.account_id == account).options(joinedload(Event.account))
    if type is not None:
        query = query.where(Event.type == type)
    if rule_id is not None:
        query = query.where(Event.rule_id == rule_id)
    if matched is not None:
        query = query.where(Event.rule_id.is_not(None) if matched else Event.rule_id.is_(None))
    query = query.order_by(Event.received_at.desc(), Event.id.desc())
    return session.scalars(query.limit(limit).offset(offset)).all()


@router.get("/deliveries", response_model=list[DeliveryOut], dependencies=EventsRead)
def list_deliveries(
    session: SessionDep,
    account: Account,
    status: DeliveryStatus | None = None,
    rule_id: str | None = None,
    reason: Reason | None = None,
    action: Action | None = None,
    event_id: str | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
):
    """Replies, newest first, with what was sent or why not. A reply stays `pending` while the
    per-minute pace or an hourly cap holds it back, and until a later poll when Instagram limits
    the rate of its kind of reply, cannot be reached, rejects the credential or gave no usable
    answer to another reply. Answers to direct messages go out before replies to comments, each
    from the oldest. `reason` is one of: `kill_switch`, `paused`, `window_closed` (past the private
    reply's 7 days, the message's 24 hours or the public reply's 24 hours),
    `cooldown` (this rule answered this person's messages a moment ago), `already_answered` (this
    rule already answered this person on this post; neither counts a `refused` reply, and both
    count an `unknown` one),
    `hourly_cap` (only on older replies: a reply over a cap now waits as `pending`), `refused` or
    `unknown`."""
    query = select(Delivery).where(Delivery.account_id == account)
    for column, value in (
        (Delivery.status, status),
        (Delivery.rule_id, rule_id),
        (Delivery.reason, reason),
        (Delivery.action, action),
        (Delivery.event_id, event_id),
    ):
        if value is not None:
            query = query.where(column == value)
    query = query.order_by(Delivery.created_at.desc(), Delivery.id.desc())
    return session.scalars(query.limit(limit).offset(offset)).all()


@router.get("/conversations", response_model=list[ConversationOut], dependencies=EventsRead)
def list_conversations(
    request: Request,
    session: SessionDep,
    account: Account,
    paused: bool | None = None,
    limit: Limit = 100,
    offset: Offset = 0,
):
    """People who wrote by direct message, most recent first, with their window and pause.
    `paused=true` lists those paused now and `paused=false` everyone else. A person who sent an
    opt-out word shows as `paused_forever`; the audit log has `conversation.opted_out` for them."""
    query = (
        select(Conversation)
        .where(Conversation.account_id == account)
        .options(joinedload(Conversation.account))
    )
    if paused is not None:
        now = request.app.state.clock.now()
        # Without the null check, "not paused" would leave out everyone with no `paused_until`.
        is_paused = Conversation.paused_forever.is_(True) | (
            Conversation.paused_until.is_not(None) & (Conversation.paused_until > now)
        )
        query = query.where(is_paused if paused else ~is_paused)
    query = query.order_by(Conversation.last_user_message_at.desc(), Conversation.id.desc())
    return session.scalars(query.limit(limit).offset(offset)).all()


class PauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    until: AwareDatetime | None = None
    forever: bool = False


def _conversation(session: Session, account_id: str | None, conversation_id: str) -> Conversation:
    conversation = session.get(Conversation, conversation_id)
    if conversation is None or conversation.account_id != account_id:
        raise _error(404, "not_found", "No such conversation.")
    return conversation


@router.post(
    "/conversations/{conversation_id}/pause",
    response_model=ConversationOut,
    dependencies=RulesWrite,
)
def pause_conversation(
    conversation_id: str, body: PauseIn, request: Request, session: SessionDep, account: Account
):
    """Stop automatic messages to this person, until a time or for good, for example while a
    human answers. Messages already queued are skipped as `paused`. Replies to this person's
    comments are too, but only if Instagram uses the same id for a comment's author and a
    message's sender: seen matching in one test, not documented by Meta. A conversation paused
    for good, as an opt-out is, refuses `until` with `invalid_state`, so it cannot lift by itself:
    only resume ends it."""
    if body.forever == (body.until is not None):
        raise _error(422, "invalid_value", "Give either until or forever=true.")
    now = request.app.state.clock.now()
    if body.until is not None and body.until <= now:
        raise _error(422, "in_the_past", "until is in the past.")
    conversation = _conversation(session, account, conversation_id)
    if conversation.paused_forever and body.until is not None:
        raise _error(409, "invalid_state", "Paused for good; resume it first.")
    conversation.paused_forever = body.forever
    conversation.paused_until = body.until
    conversation.updated_at = now
    return conversation


@router.post(
    "/conversations/{conversation_id}/resume",
    response_model=ConversationOut,
    dependencies=RulesWrite,
)
def resume_conversation(
    conversation_id: str, request: Request, session: SessionDep, account: Account
):
    """Lift a pause, or an opt-out, which is a pause for good. Messages skipped while paused are
    not sent afterwards."""
    conversation = _conversation(session, account, conversation_id)
    conversation.paused_forever = False
    conversation.paused_until = None
    conversation.updated_at = request.app.state.clock.now()
    return conversation
