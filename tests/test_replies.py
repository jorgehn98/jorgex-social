import json
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError

from jorgex_social.access.tokens import create_token
from jorgex_social.account import kill_switch, scope
from jorgex_social.account.connection import ConnectionTask
from jorgex_social.account.models import AuditEntry, ChannelIncident, Connection
from jorgex_social.api import create_app
from jorgex_social.clock import ManualClock
from jorgex_social.instagram.client import InstagramClient
from jorgex_social.instagram.errors import (
    AccountRestricted,
    AuthError,
    CredentialUnavailable,
    NotSent,
    RateLimited,
    Refused,
    Unavailable,
)
from jorgex_social.instagram.fake import ACCOUNT_ID, FakeInstagram
from jorgex_social.instagram.types import Comment, ContainerKind, ContainerRequest
from jorgex_social.logs import JsonFormatter
from jorgex_social.replies.intake import KNOWN_BATCH, Intake
from jorgex_social.replies.models import Conversation, Delivery, Event, Rule, Source
from jorgex_social.replies.rules import first_match, matches, opt_out_form, rule_warnings
from jorgex_social.replies.task import ReplyTask, stalled

START = datetime(2026, 10, 29, 12, tzinfo=UTC)
PERSON = "17900000000000042"
OTHER_PERSON = "17900000000000043"
PRIVATE_ONLY = {"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
PUBLIC_VARIANTS = ["One", "Two", "Three", "Four", "Five"]
PRICE_RULE = {
    "keywords": ["precio", "how much"],
    "public_replies": [
        "Sent you a DM!",
        "Check your inbox",
        "Just wrote to you",
        "Look at your DMs",
        "Message on its way",
    ],
    "private_replies": [
        "The price is on the website.",
        "The price is on the website. 2",
        "The price is on the website. 3",
    ],
}


@pytest.fixture
def clock():
    return ManualClock(START)


@pytest.fixture
def ig(clock):
    return FakeInstagram(clock)


@pytest.fixture
def app(settings, clock):
    return create_app(settings, clock)


@pytest.fixture
def sessions(app):
    return app.state.sessionmaker


@pytest.fixture
def headers(app):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "agent", {"rules": "write", "events": "read"}, account.id)
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def task(ig, clock, sessions, account_id):
    # The connection check records the account's id, as it does first in the worker.
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    return ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))


def publish(ig) -> str:
    container = ig.create_container(ContainerRequest(ContainerKind.IMAGE, url="https://x.test/a"))
    return ig.publish(container)


def make_rule(client, headers, channel="comment", content=PRICE_RULE, activate=True, **fields):
    response = client.post(
        "/v1/rules",
        json={"name": "price", "channel": channel, "content": content, **fields},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    rule = response.json()
    if activate:
        rule = client.post(f"/v1/rules/{rule['id']}/activate", headers=headers).json()
    return rule


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def deliveries(sessions):
    with sessions() as session:
        return session.scalars(
            select(Delivery).order_by(Delivery.created_at, Delivery.action)
        ).all()


def by_action(sessions):
    return {d.action: (d.status, d.reason) for d in deliveries(sessions)}


def count(sessions, model):
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(model))


# Matching


@pytest.mark.parametrize(
    ("content", "text", "expected"),
    [
        ({"keywords": ["precio"]}, "¿Cuál es el PRECIO?", True),
        ({"keywords": ["precio"]}, "cual es el précio", True),  # accents are ignored both ways
        ({"keywords": ["précio"]}, "PRECIO", True),
        ({"keywords": ["precio"]}, "los precios", False),  # word: not inside another word
        ({"keywords": ["precio"], "match": "contains"}, "los precios", True),
        ({"keywords": ["how much"]}, "So   HOW\nmuch is it", True),  # whitespace collapses
        ({"keywords": ["info"], "match": "exact"}, " INFO ", True),
        ({"keywords": ["info"], "match": "exact"}, "info please", False),
        ({"keywords": ["precio"], "exclude": ["gratis"]}, "precio gratis?", False),
        ({"keywords": ["precio", "price"]}, "price?", True),
        # A zero-width non-joiner separates the parts of a word, as in Persian.
        ({"keywords": ["قیمت"]}, "قیمت\u200cها", True),
        ({"keywords": ["ها"], "exclude": ["قیمت"]}, "قیمت\u200cها", False),
    ],
)
def test_matching(content, text, expected):
    assert matches(content, text) is expected


def test_first_match_follows_priority_media_and_activation():
    def rule(rule_id, media_ref=None, activated_at=START):
        return Rule(
            id=rule_id,
            media_ref=media_ref,
            activated_at=activated_at,
            content={"keywords": ["precio"]},
        )

    rules = [rule("other-post", media_ref="m2"), rule("later", activated_at=START.replace(hour=13))]
    rules.append(rule("global"))

    assert first_match(rules, "precio", media_ref="m1").id == "later"
    assert first_match(rules, "precio", media_ref="m2").id == "other-post"
    # Written before "later" was activated: only the rule active by then fires.
    assert first_match(rules, "precio", media_ref="m1", occurred_at=START).id == "global"
    assert first_match(rules, "nada", media_ref="m1") is None


# Rules API


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"channel": "comment", "content": {"keywords": ["x"]}}, "at least one"),
        (
            {"channel": "message", "content": {**PRICE_RULE, "private_replies": ["ok"]}},
            "public_replies",
        ),
        (
            {
                "channel": "message",
                "media_ref": "m1",
                "content": {"keywords": ["x"], "private_replies": ["ok"]},
            },
            "media_ref",
        ),
        # The channel is checked first: more variants would not help.
        (
            {"channel": "message", "content": {"keywords": ["x"], "public_replies": ["a"]}},
            "cannot have public_replies",
        ),
        # 501 characters, 1,002 bytes: the message limit is in bytes.
        (
            {"channel": "comment", "content": {"keywords": ["x"], "private_replies": ["é" * 501]}},
            "bytes",
        ),
        (
            {"channel": "comment", "content": {"keywords": ["x"], "public_replies": ["a"] * 21}},
            "20",
        ),
        (
            {"channel": "comment", "content": {"keywords": [" "], "public_replies": ["a"]}},
            "1 character",
        ),
        ({"channel": "comment", "content": {"keywords": ["x"], "public_replies": ["  "]}}, "blank"),
        # Only a combining accent: nothing is left once accents are ignored.
        (
            {"channel": "comment", "content": {"keywords": ["\u0301"], "public_replies": ["a"]}},
            "letters",
        ),
        (
            {
                "channel": "comment",
                "content": {"keywords": ["x"], "exclude": ["\u0301"], "public_replies": ["a"]},
            },
            "letters",
        ),
    ],
)
def test_invalid_rules_are_refused(client, headers, body, message):
    response = client.post("/v1/rules", json={"name": "r", **body}, headers=headers)

    assert response.status_code == 422
    assert message in response.text
    assert client.get("/v1/rules", headers=headers).json() == []


@pytest.mark.parametrize(
    ("variants", "accepted"),
    [
        (["One", "Two"], False),
        (["One", "Two", "Three", "Four"], False),
        (PUBLIC_VARIANTS, True),
        # Copies that differ only in case, accents or spacing are one variant.
        (["Qué tal", "QUE  TAL", "Hello", "Bye", "Ciao"], False),
        (["Qué tal", "QUE  TAL", "Hello", "Bye", "Ciao", "Hola"], True),
        ([], True),
    ],
)
def test_public_replies_need_five_distinct_variants_or_none(client, headers, variants, accepted):
    content = {**PRIVATE_ONLY, "public_replies": variants}
    existing = make_rule(client, headers, activate=False)

    created = client.post(
        "/v1/rules", json={"name": "r", "channel": "comment", "content": content}, headers=headers
    )
    edited = client.patch(f"/v1/rules/{existing['id']}", json={"content": content}, headers=headers)

    assert (created.status_code, edited.status_code) == ((201, 200) if accepted else (422, 422))
    if not accepted:
        assert "public_replies needs at least 5" in created.text
        assert "public_replies needs at least 5" in edited.text


@pytest.mark.parametrize(
    ("channel", "variants", "accepted"),
    [
        ("message", ["Hi", "Hello"], False),
        ("message", ["Hi", "HI", "Hello"], False),
        ("message", ["Hi", "Hello", "Hey"], True),
        ("comment", ["Hi", "Hello"], False),
        ("comment", ["Hi", "Hello", "Hey"], True),
    ],
)
def test_private_replies_need_three_distinct_variants(client, headers, channel, variants, accepted):
    created = client.post(
        "/v1/rules",
        json={
            "name": "r",
            "channel": channel,
            "content": {"keywords": ["precio"], "private_replies": variants},
        },
        headers=headers,
    )

    assert created.status_code == (201 if accepted else 422)
    if not accepted:
        assert "private_replies needs at least 3" in created.text


def test_a_rule_stored_with_two_public_variants_answers_but_is_refused_when_edited(
    app, client, headers, ig, sessions, task, clock
):
    def stored_rule() -> str:
        now = clock.now()
        with sessions() as session, session.begin():
            rule = Rule(
                account_id=scope.current_account(session, app.state.network).id,
                name="old",
                channel="comment",
                priority=1,
                active=True,
                activated_at=now,
                content={"keywords": ["precio"], "public_replies": ["One", "Two"]},
                created_at=now,
                updated_at=now,
            )
            session.add(rule)
            session.flush()
            return rule.id

    rule_id = stored_rule()
    media = publish(ig)
    clock.advance(minutes=1)
    comment = ig.add_comment(media, "precio")

    task(sessions)

    [(op, target, text)] = ig.sent
    assert (op, target) == ("reply_public", comment)
    assert text in ("One", "Two")

    refused = client.patch(f"/v1/rules/{rule_id}", json={"priority": 5}, headers=headers)
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "invalid_rule"
    assert "at least 5" in refused.json()["detail"]["message"]
    assert client.get(f"/v1/rules/{rule_id}", headers=headers).json()["priority"] == 1

    tested = client.post(
        "/v1/rules/test",
        json={"channel": "comment", "text": "precio", "rule_id": rule_id},
        headers=headers,
    )
    assert tested.status_code == 200
    assert tested.json()["public_replies"] == ["One", "Two"]
    for action in ("deactivate", "activate", "archive"):
        answer = client.post(f"/v1/rules/{rule_id}/{action}", headers=headers)
        assert answer.status_code == 200, action

    fixed = client.patch(
        f"/v1/rules/{stored_rule()}",
        json={
            "priority": 5,
            "content": {"keywords": ["precio"], "public_replies": PUBLIC_VARIANTS},
        },
        headers=headers,
    )
    assert fixed.status_code == 200
    assert fixed.json()["priority"] == 5


def test_rule_lifecycle(client, headers, clock):
    rule = make_rule(client, headers, activate=False)
    assert (rule["active"], rule["activated_at"]) == (False, None)

    clock.advance(minutes=5)
    active = client.post(f"/v1/rules/{rule['id']}/activate", headers=headers).json()
    edited = client.patch(
        f"/v1/rules/{rule['id']}", json={"priority": 5, "media_ref": "m1"}, headers=headers
    ).json()
    clock.advance(minutes=5)
    again = client.post(f"/v1/rules/{rule['id']}/activate", headers=headers).json()
    archived = client.post(f"/v1/rules/{rule['id']}/archive", headers=headers).json()
    refused = client.patch(f"/v1/rules/{rule['id']}", json={"name": "x"}, headers=headers)

    assert active["active"] and at(active["activated_at"]) == START + timedelta(minutes=5)
    assert (edited["priority"], edited["media_ref"], edited["active"]) == (5, "m1", True)
    assert again["activated_at"] == active["activated_at"]  # already active: unchanged
    assert (archived["active"], archived["archived_at"] is not None) == (False, True)
    assert refused.status_code == 409
    assert client.get("/v1/rules", headers=headers).json() == []
    assert [r["id"] for r in client.get("/v1/rules?archived=true", headers=headers).json()] == [
        rule["id"]
    ]


def test_rule_test_endpoint_stores_nothing(client, headers, settings):
    inactive = make_rule(client, headers, activate=False)
    make_rule(
        client,
        headers,
        content={"keywords": ["hola"], "private_replies": ["Hi!", "Hi! 2", "Hi! 3"]},
    )

    by_active = client.post(
        "/v1/rules/test", json={"channel": "comment", "text": "hola y precio"}, headers=headers
    ).json()
    by_id = client.post(
        "/v1/rules/test",
        json={"channel": "comment", "text": "precio", "rule_id": inactive["id"]},
        headers=headers,
    ).json()
    none = client.post(
        "/v1/rules/test", json={"channel": "message", "text": "hola"}, headers=headers
    ).json()

    assert (by_active["rule"]["name"], by_active["private_replies"]) == (
        "price",
        ["Hi!", "Hi! 2", "Hi! 3"],
    )
    assert by_id["rule"]["id"] == inactive["id"]
    assert by_id["public_replies"] == PRICE_RULE["public_replies"]
    assert none == {"rule": None, "public_replies": [], "private_replies": [], "note": None}
    assert "hola y precio" not in dump(settings)
    assert count_rows(settings, "events") == count_rows(settings, "deliveries") == 0


def test_permissions(app, client, headers):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "reader", {"rules": "read", "events": "read"}, account.id)
    reader = {"Authorization": f"Bearer {secret}"}

    assert client.get("/v1/rules", headers=reader).status_code == 200
    assert client.get("/v1/deliveries", headers=reader).status_code == 200
    assert client.post("/v1/rules", json={}, headers=reader).status_code == 403
    assert client.post("/v1/conversations/x/pause", json={}, headers=reader).status_code == 403


# The cycle


def test_a_matching_comment_gets_both_replies_from_the_operator_variants(
    client, headers, ig, sessions, task
):
    make_rule(client, headers)
    media = publish(ig)
    comment = ig.add_comment(media, "Hola, ¿qué PRECIO tiene?")
    ig.add_comment(media, "Nice photo")

    task(sessions)

    sent = {(op, target) for op, target, _ in ig.sent}
    assert sent == {("reply_public", comment), ("reply_private", comment)}
    variants = PRICE_RULE["public_replies"] + PRICE_RULE["private_replies"]
    assert all(text in variants for _, _, text in ig.sent)
    assert by_action(sessions) == {"public_reply": ("sent", None), "private_reply": ("sent", None)}
    events = client.get("/v1/events", headers=headers).json()
    assert sorted(e["rule_id"] is not None for e in events) == [False, True]
    assert client.get("/v1/deliveries?status=sent", headers=headers).json()[0]["result_ref"]


def test_a_matching_message_is_answered_and_its_window_recorded(
    client, headers, ig, sessions, task, clock
):
    make_rule(
        client,
        headers,
        channel="message",
        content={
            "keywords": ["info"],
            "private_replies": ["Here it is", "Here it is 2", "Here it is 3"],
        },
    )
    ig.add_message(PERSON, "info please")

    task(sessions)

    [(op, target, text)] = ig.sent
    assert (op, target) == ("send_message", PERSON)
    assert text.startswith("Here it is")
    [conversation] = client.get("/v1/conversations", headers=headers).json()
    assert conversation["external_id"] == PERSON
    assert at(conversation["window_until"]) == START + timedelta(hours=24)
    [delivery] = deliveries(sessions)
    assert delivery.window_until_at_send == START + timedelta(hours=24)

    clock.advance(hours=3)
    ig.add_message(PERSON, "thanks")
    task(sessions)
    [conversation] = client.get("/v1/conversations", headers=headers).json()
    assert at(conversation["window_until"]) == START + timedelta(hours=27)


# Invariants


MARKERS = ["QZX-comment-text-7731", "QZX-message-text-5523", "qzx_author_username_9917"]


def dump(settings) -> str:
    """Every row of every table, plus the raw bytes of the database files (WAL included)."""
    with sqlite3.connect(settings.database_path) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        rows = [repr(row) for t in tables for row in con.execute(f'SELECT * FROM "{t}"')]
    raw = b"".join(
        p.read_bytes()
        for p in settings.database_path.parent.glob(settings.database_path.name + "*")
    )
    return "\n".join(rows) + raw.decode("latin-1")


def count_rows(settings, table) -> int:
    with sqlite3.connect(settings.database_path) as con:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def logged(caplog) -> str:
    formatter = JsonFormatter()
    return "\n".join(formatter.format(record) for record in caplog.records)


def test_third_party_text_never_reaches_the_database_or_the_logs(
    client, headers, ig, sessions, task, settings, caplog, clock
):
    caplog.set_level(logging.DEBUG)
    make_rule(client, headers)
    make_rule(
        client,
        headers,
        channel="message",
        content={
            "keywords": ["precio"],
            "private_replies": ["DM answer", "DM answer 2", "DM answer 3"],
        },
    )
    media = publish(ig)
    ig.add_comment(media, f"precio {MARKERS[0]}")
    ig.add_comment(media, f"no keyword {MARKERS[0]}")
    ig.add_message(PERSON, f"precio {MARKERS[1]}")
    ig.fail_next("reply_public", Refused("Instagram API 400: refused"), after=False)

    task(sessions)
    clock.advance(hours=1)
    task(sessions)

    assert len(ig.sent) == 2  # the private reply and the message; the public one was refused
    stored, logs = dump(settings), logged(caplog)
    for marker in MARKERS[:2]:
        assert marker not in stored
        assert marker not in logs
    assert count_rows(settings, "events") == 3


def test_third_party_text_and_usernames_from_the_real_client_are_not_kept(
    sessions, settings, caplog, clock
):
    """The same, through the real client's parsing of payloads shaped like Meta's, which carry
    the author's username."""
    caplog.set_level(logging.DEBUG)
    now = clock.now()
    meta = FakeMeta(now)
    ig = InstagramClient("token-not-real", "1784", transport=meta)
    with sessions() as session, session.begin():
        account = scope.current_account(session, "instagram")
        account.external_account_id = "1784"
        account.username = "own"
        account_id = account.id
        for channel, content in (
            ("comment", PRICE_RULE),
            (
                "message",
                {
                    "keywords": ["precio"],
                    "private_replies": ["DM answer", "DM answer 2", "DM answer 3"],
                },
            ),
        ):
            session.add(
                Rule(
                    account_id=account.id,
                    name=channel,
                    channel=channel,
                    priority=1,
                    active=True,
                    activated_at=now - timedelta(days=1),
                    content=content,
                    created_at=now,
                    updated_at=now,
                )
            )

    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))(sessions)

    posted = [parse_qs(body.decode()) for method, _, body in meta.calls if method == "POST"]
    assert len(posted) == 3  # public reply, private reply, message
    sent_texts = [
        json.loads(p["message"][0])["text"] if "recipient" in p else p["message"][0] for p in posted
    ]
    assert set(sent_texts) <= set(
        PRICE_RULE["public_replies"]
        + PRICE_RULE["private_replies"]
        + ["DM answer", "DM answer 2", "DM answer 3"]
    )
    stored, logs = dump(settings), logged(caplog)
    for marker in MARKERS:
        assert marker not in stored
        assert marker not in logs
        assert all(marker not in text for text in sent_texts)
    assert count_rows(settings, "events") == 2  # the account's own comment is not an event


class FakeMeta:
    """Answers the reply endpoints like graph.instagram.com, with synthetic third-party data."""

    def __init__(self, now):
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S+0000")
        self.calls = []
        self.pages = {
            "/1784/media": {
                "data": [
                    {
                        "id": "m1",
                        "media_product_type": "FEED",
                        "media_type": "IMAGE",
                        "timestamp": stamp,
                    }
                ]
            },
            "/m1/comments": {
                "data": [
                    {
                        "id": "c1",
                        "text": f"precio {MARKERS[0]}",
                        "timestamp": stamp,
                        "from": {"id": "u1", "username": MARKERS[2]},
                    },
                    {
                        "id": "c2",
                        "text": "precio, says the account itself",
                        "timestamp": stamp,
                        "from": {"id": "1784", "username": "own"},
                    },
                ]
            },
            "/1784/conversations": {"data": [{"id": "t1", "updated_time": stamp}]},
            "/t1": {
                "messages": {
                    "data": [
                        {
                            "id": "msg1",
                            "created_time": stamp,
                            "from": {"id": "u2", "username": MARKERS[2]},
                            "message": f"precio {MARKERS[1]}",
                        }
                    ]
                }
            },
        }

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        path = urlsplit(url).path.removeprefix("/v26.0")
        if method == "POST":
            reply = {"id": "r1"} if path.endswith("/replies") else {"message_id": "mid1"}
            return 200, json.dumps(reply).encode()
        return 200, json.dumps(self.pages[path]).encode()


def test_one_private_reply_per_comment_even_across_restarts(
    client, headers, ig, sessions, task, clock, account_id
):
    make_rule(client, headers)
    media = publish(ig)
    ig.add_comment(media, "precio")

    task(sessions)
    restarted = ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))
    restarted(sessions)
    clock.advance(minutes=5)
    restarted(sessions)

    assert [op for op, _, _ in ig.sent].count("reply_private") == 1
    assert count(sessions, Event) == 1
    # And the database refuses a second one, whichever rule it would come from.
    [private] = [d for d in deliveries(sessions) if d.action == "private_reply"]
    other = make_rule(
        client, headers, content={"keywords": ["x"], "private_replies": ["y", "y 2", "y 3"]}
    )
    with pytest.raises(IntegrityError), sessions() as session, session.begin():
        session.add(
            Delivery(
                account_id=private.account_id,
                event_id=private.event_id,
                rule_id=other["id"],
                action="private_reply",
                text="y",
                created_at=clock.now(),
            )
        )


def test_a_send_interrupted_by_a_crash_is_never_repeated(
    client, headers, ig, sessions, task, clock, account_id
):
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    media = publish(ig)
    ig.add_comment(media, "precio")
    original = ig.reply_private

    def crash_after_sending(comment_id, text):
        original(comment_id, text)
        raise RuntimeError("the worker died")

    ig.reply_private = crash_after_sending
    task(sessions)  # the failure is contained: the cycle goes on
    ig.reply_private = original
    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))(sessions)

    assert len(ig.sent) == 1
    assert by_action(sessions) == {"private_reply": ("failed", "unknown")}


def test_the_accounts_own_comments_and_messages_never_fire_a_rule(
    client, headers, ig, sessions, task
):
    make_rule(client, headers)
    # The private reply below lands in the person's conversation as the account's message, and
    # contains the message rule's keyword: answering it would be a loop.
    make_rule(
        client,
        headers,
        channel="message",
        content={
            "keywords": ["price"],
            "private_replies": ["Our price list", "Our price list 2", "Our price list 3"],
        },
    )
    media = publish(ig)
    ig.add_comment(media, "precio, says the account", author_id=ACCOUNT_ID)
    ig.add_comment(media, "how much?", author_id=PERSON)

    task(sessions)
    task(sessions)

    assert [op for op, _, _ in ig.sent] == ["reply_public", "reply_private"]
    with sessions() as session:
        assert session.scalars(select(Event.type)).all() == ["comment"]


def test_a_rule_does_not_answer_what_came_before_its_activation(
    client, headers, ig, sessions, task, clock
):
    rule = make_rule(client, headers, activate=False)
    media = publish(ig)
    ig.add_comment(media, "precio")
    clock.advance(minutes=1)
    client.post(f"/v1/rules/{rule['id']}/activate", headers=headers)

    task(sessions)
    clock.advance(minutes=1)
    later = ig.add_comment(media, "precio")
    task(sessions)

    assert {target for _, target, _ in ig.sent} == {later}
    assert len(client.get("/v1/events?matched=false", headers=headers).json()) == 1


def test_kill_switch_skips_with_its_reason(client, headers, ig, sessions, task, clock):
    make_rule(client, headers)
    ig.add_comment(publish(ig), "precio")
    with sessions() as session, session.begin():
        kill_switch.set_state(
            session, scope.current_account(session, "simulation"), True, clock.now()
        )

    task(sessions)

    assert ig.sent == []
    assert by_action(sessions) == {
        "public_reply": ("skipped", "kill_switch"),
        "private_reply": ("skipped", "kill_switch"),
    }


def test_a_paused_conversation_is_skipped(client, headers, ig, sessions, task, clock):
    make_rule(
        client,
        headers,
        channel="message",
        content={"keywords": ["info"], "private_replies": ["Hi", "Hi 2", "Hi 3"]},
    )
    ig.add_message(PERSON, "info")
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())
    [conversation] = client.get("/v1/conversations", headers=headers).json()

    paused = client.post(
        f"/v1/conversations/{conversation['id']}/pause", json={"forever": True}, headers=headers
    )
    task.deliver(sessions)
    resumed = client.post(f"/v1/conversations/{conversation['id']}/resume", headers=headers)

    assert paused.json()["paused_forever"] is True
    assert resumed.json()["paused_forever"] is False
    assert ig.sent == []
    assert by_action(sessions) == {"message": ("skipped", "paused")}
    assert client.get("/v1/conversations?paused=true", headers=headers).json() == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, "invalid_value"),
        ({"forever": True, "until": "2027-01-01T00:00:00Z"}, "invalid_value"),
        ({"until": "2020-01-01T00:00:00Z"}, "in_the_past"),
    ],
)
def test_pause_needs_until_or_forever(client, headers, body, code):
    response = client.post("/v1/conversations/nope/pause", json=body, headers=headers)

    assert (response.status_code, response.json()["detail"]["code"]) == (422, code)


def test_windows_close(client, headers, ig, sessions, task, clock):
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    make_rule(
        client,
        headers,
        channel="message",
        content={"keywords": ["info"], "private_replies": ["Hi", "Hi 2", "Hi 3"]},
    )
    ig.add_comment(publish(ig), "precio")
    ig.add_message(PERSON, "info")
    task.poll_comments(sessions, ACCOUNT_ID, clock.now())
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())

    clock.advance(days=7, seconds=1)
    task.deliver(sessions)

    assert ig.sent == []
    assert by_action(sessions) == {
        "private_reply": ("skipped", "window_closed"),
        "message": ("skipped", "window_closed"),
    }


def test_the_hourly_cap_holds_the_excess_until_the_hour_passes(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    capped = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), hourly_private_cap=1
    )
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.add_comment(media, "precio", author_id=OTHER_PERSON)

    capped(sessions)

    assert len(ig.sent) == 1
    assert sorted(by_status(sessions)) == [("pending", None), ("sent", None)]

    clock.advance(minutes=59)
    capped(sessions)
    assert len(ig.sent) == 1

    clock.advance(minutes=1, seconds=1)
    capped(sessions)

    assert len(ig.sent) == 2
    assert sorted(by_status(sessions)) == [("sent", None), ("sent", None)]


def test_the_private_cap_does_not_hold_the_answer_to_a_message(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    capped = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), hourly_private_cap=1
    )
    make_rule(client, headers, content=PRIVATE_ONLY)
    make_rule(client, headers, channel="message", content={**PRIVATE_ONLY, "keywords": ["info"]})
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.add_comment(media, "precio", author_id=OTHER_PERSON)
    ig.add_message("17900000000000044", "info")

    capped(sessions)

    assert sorted(op for op, _, _ in ig.sent) == ["reply_private", "send_message"]


def by_status(sessions):
    return [(d.status, d.reason) for d in deliveries(sessions)]


def test_an_unavailable_send_is_never_retried(client, headers, ig, sessions, task, clock):
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    ig.add_comment(publish(ig), "precio")
    # Instagram took it and then the connection broke: it did go out.
    ig.fail_next("reply_private", Unavailable("Instagram API 502"), after=True)

    task(sessions)
    clock.advance(minutes=5)
    task(sessions)

    assert len(ig.sent) == 1
    assert by_action(sessions) == {"private_reply": ("failed", "unknown")}


def test_a_refused_send_records_metas_code(client, headers, ig, sessions, task):
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    ig.add_comment(publish(ig), "precio")
    ig.fail_next("reply_private", Refused("Instagram API 400", code=10, subcode=2534022))

    task(sessions)

    [delivery] = deliveries(sessions)
    assert (delivery.status, delivery.reason, delivery.error_code) == ("failed", "refused", 10)
    assert delivery.error_subcode == 2534022


def test_a_rate_limited_send_waits_for_the_next_poll(client, headers, ig, sessions, task):
    make_rule(
        client, headers, content={"keywords": ["precio"], "private_replies": ["DM", "DM 2", "DM 3"]}
    )
    ig.add_comment(publish(ig), "precio")
    ig.fail_next("reply_private", RateLimited("Instagram API 429", code=4))

    task(sessions)
    assert by_action(sessions) == {"private_reply": ("pending", None)}
    task(sessions)

    assert by_action(sessions) == {"private_reply": ("sent", None)}
    assert len(ig.sent) == 1


def test_sends_on_every_pass_but_waits_for_the_next_poll_after_a_rate_limit(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(ig, clock, account_id=account_id)  # polls every 120 seconds
    make_rule(client, headers)
    media = publish(ig)
    task(sessions)
    ig.add_comment(media, "precio")
    clock.advance(seconds=120)
    ig.fail_next("reply_public", RateLimited("Instagram API 429", code=4))
    task(sessions)  # polls, the first send is rate limited
    calls = []
    original = ig.reply_public
    ig.reply_public = lambda *args: calls.append(clock.now()) or original(*args)

    clock.advance(seconds=10)
    task(sessions)  # a pass without a poll: still holding
    assert calls == []
    clock.advance(seconds=110)
    task(sessions)

    assert calls == [START + timedelta(seconds=240)]
    assert by_action(sessions) == {"public_reply": ("sent", None), "private_reply": ("sent", None)}


def test_polls_at_most_once_per_interval(ig, sessions, clock, account_id):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(ig, clock, account_id=account_id)  # every 120 seconds
    polls = []
    original = ig.list_media
    ig.list_media = lambda max_items=None: polls.append(clock.now()) or original(max_items)

    task(sessions)
    clock.advance(seconds=119)
    task(sessions)
    clock.advance(seconds=1)
    task(sessions)

    assert polls == [START, START + timedelta(seconds=120)]


def test_without_a_connected_account_nothing_is_polled(ig, sessions, clock, account_id):
    ig.list_media = lambda max_items=None: pytest.fail("polled without knowing the account")

    ReplyTask(ig, clock, account_id=account_id)(sessions)


def test_retention_purges_events_deliveries_and_conversations(
    client, headers, ig, sessions, task, clock
):
    make_rule(client, headers)
    make_rule(
        client,
        headers,
        channel="message",
        content={"keywords": ["info"], "private_replies": ["Hi", "Hi 2", "Hi 3"]},
    )
    ig.add_comment(publish(ig), "precio")
    ig.add_message(PERSON, "info")
    ig.add_message("17900000000000077", "hello")
    task(sessions)
    kept = client.get("/v1/conversations", headers=headers).json()[1]
    client.post(f"/v1/conversations/{kept['id']}/pause", json={"forever": True}, headers=headers)

    clock.advance(days=89)
    task(sessions)
    assert (count(sessions, Event), count(sessions, Conversation)) == (3, 2)
    clock.advance(days=1, seconds=1)
    task(sessions)

    assert (count(sessions, Event), count(sessions, Delivery)) == (0, 0)
    # The paused one stays while paused: purging it would lift the pause.
    with sessions() as session:
        assert session.scalars(select(Conversation.id)).all() == [kept["id"]]


def test_comment_and_message_text_stay_out_of_repr(ig):
    media = publish(ig)
    ig.add_comment(media, MARKERS[0])
    ig.add_message(PERSON, MARKERS[1])

    [comment] = ig.list_comments(media)
    [conversation] = ig.list_conversations()
    [message] = ig.list_messages(conversation.id)

    assert comment.text == MARKERS[0] and message.text == MARKERS[1]
    assert MARKERS[0] not in repr(comment) and MARKERS[1] not in repr(message)


def test_a_message_rule_answers_a_person_once_per_cooldown(
    client, headers, ig, sessions, task, clock
):
    make_rule(
        client,
        headers,
        channel="message",
        content={
            "keywords": ["info"],
            "private_replies": ["Here it is", "Here it is 2", "Here it is 3"],
        },
    )
    ig.add_message(PERSON, "info")
    ig.add_message(PERSON, "info?")
    ig.add_message("17900000000000077", "info")  # someone else is not held back

    task(sessions)
    clock.advance(minutes=59)
    ig.add_message(PERSON, "info!!")
    task(sessions)
    clock.advance(minutes=2)
    ig.add_message(PERSON, "info again")
    task(sessions)

    assert [target for _, target, _ in ig.sent] == [PERSON, "17900000000000077", PERSON]
    skipped = client.get("/v1/deliveries?reason=cooldown", headers=headers).json()
    assert len(skipped) == 2


def test_a_rule_test_says_when_the_rule_needs_another_media(client, headers):
    rule = make_rule(client, headers, media_ref="m1", activate=False)

    def tried(**extra):
        body = {"channel": "comment", "text": "precio", "rule_id": rule["id"], **extra}
        return client.post("/v1/rules/test", json=body, headers=headers).json()

    assert tried()["rule"] is None and "m1" in tried()["note"]
    assert "m1" in tried(media_ref="m2")["note"]
    assert (tried(media_ref="m1")["rule"]["id"], tried(media_ref="m1")["note"]) == (
        rule["id"],
        None,
    )


# Retention and polling scope


def test_activity_near_the_retention_limit_is_never_evaluated(
    client, headers, ig, sessions, clock, account_id
):
    """With retention of 8 days, a purged event is not seen as new and answered again."""
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), retention=timedelta(days=8)
    )
    make_rule(client, headers)
    media = publish(ig)
    clock.advance(minutes=1)
    ig.add_comment(media, "precio")
    task(sessions)
    assert len(ig.sent) == 2

    clock.advance(days=8, minutes=1)
    task(sessions)  # purges the event and its deliveries
    assert (count(sessions, Event), count(sessions, Delivery)) == (0, 0)
    clock.advance(minutes=5)
    task(sessions)

    assert len(ig.sent) == 2
    assert count(sessions, Event) == 0


def test_a_comment_older_than_the_horizon_records_nothing(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), retention=timedelta(days=8)
    )
    make_rule(client, headers)
    media = publish(ig)
    ig.add_comment(media, "precio", at=clock.now())
    clock.advance(days=9)

    task(sessions)

    assert ig.sent == []
    assert count(sessions, Event) == 0


def test_comments_are_polled_on_recent_media_and_on_media_a_rule_names(
    client, headers, ig, sessions, task, clock
):
    old, unnamed = publish(ig), publish(ig)
    clock.advance(days=15)
    recent = publish(ig)
    clock.advance(days=20)  # old and unnamed are 35 days old, recent 20
    make_rule(client, headers, content={"keywords": ["precio"], "public_replies": PUBLIC_VARIANTS})
    make_rule(
        client,
        headers,
        media_ref=old,
        content={"keywords": ["info"], "public_replies": PUBLIC_VARIANTS},
    )
    on_old, on_recent = ig.add_comment(old, "precio"), ig.add_comment(recent, "precio")
    ig.add_comment(unnamed, "precio")

    task(sessions)

    assert {target for _, target, _ in ig.sent} == {on_old, on_recent}
    with sessions() as session:
        assert set(session.scalars(select(Event.media_ref))) == {old, recent}


# Robustness


def test_one_failing_media_or_conversation_stops_nothing_else(
    client, headers, ig, sessions, task, caplog
):
    make_rule(client, headers, content={"keywords": ["precio"], "public_replies": PUBLIC_VARIANTS})
    make_rule(
        client,
        headers,
        channel="message",
        content={"keywords": ["info"], "private_replies": ["B", "B 2", "B 3"]},
    )
    broken, fine = publish(ig), publish(ig)
    ig.add_comment(broken, f"precio {MARKERS[0]}")
    on_fine = ig.add_comment(fine, "precio")
    ig.add_message(PERSON, f"info {MARKERS[1]}")
    ig.add_message("17900000000000077", "info")
    list_comments, list_messages = ig.list_comments, ig.list_messages
    first_conversation = ig.list_conversations()[0].id

    def odd_comments(media_id):
        if media_id == broken:
            raise ValueError(f"could not parse {MARKERS[0]}")
        return list_comments(media_id)

    def odd_messages(conversation_id):
        if conversation_id == first_conversation:
            raise ValueError(f"could not parse {MARKERS[1]}")
        return list_messages(conversation_id)

    ig.list_comments, ig.list_messages = odd_comments, odd_messages
    task(sessions)

    assert ("reply_public", on_fine) in {(op, target) for op, target, _ in ig.sent}
    assert [op for op, _, _ in ig.sent].count("send_message") == 1
    assert all(marker not in logged(caplog) for marker in MARKERS)


def test_malformed_and_repeated_comments_from_meta_are_handled(sessions, clock):
    now = clock.now()
    meta = FakeMeta(now)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S+0000")
    good = {"id": "c1", "text": "precio", "timestamp": stamp, "from": {"id": "u1"}}
    meta.pages["/m1/comments"] = {
        "data": [{"id": "c0", "text": "precio", "from": {"id": "u1"}}, good],
        "paging": {"cursors": {"after": "A"}, "next": "https://graph.instagram.com/next"},
    }
    second_page = {"data": [good]}  # the same comment again on the next page
    original = meta.__call__

    def transport(method, url, headers, body):
        if "after=A" in url:
            return 200, json.dumps(second_page).encode()
        return original(method, url, headers, body)

    ig = InstagramClient("token-not-real", "1784", transport=transport)
    with sessions() as session, session.begin():
        account = scope.current_account(session, "instagram")
        account.external_account_id = "1784"
        account.username = "own"
        account_id = account.id
        session.add(
            Rule(
                account_id=account.id,
                name="price",
                channel="comment",
                priority=1,
                active=True,
                activated_at=now - timedelta(days=1),
                content={"keywords": ["precio"], "public_replies": ["A"]},
                created_at=now,
                updated_at=now,
            )
        )

    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))(sessions)

    with sessions() as session:
        assert session.scalars(select(Event.external_ref).where(Event.type == "comment")).all() == [
            "c1"
        ]
    assert [url for method, url, _ in meta.calls if method == "POST"][0].endswith("/c1/replies")


def test_a_message_that_is_one_of_our_sends_never_fires_a_rule(client, headers, ig, sessions, task):
    """Even when Instagram names its sender with an id the connection does not hold."""
    make_rule(
        client,
        headers,
        content={
            "keywords": ["precio"],
            "private_replies": ["precio: 10", "precio: 10 2", "precio: 10 3"],
        },
    )
    make_rule(
        client,
        headers,
        channel="message",
        content={"keywords": ["precio"], "private_replies": ["B", "B 2", "B 3"]},
    )
    ig.add_comment(publish(ig), "precio", author_id=PERSON)
    task(sessions)
    [thread] = ig._threads.values()
    thread.messages = [replace(m, sender_id="another-id-for-us") for m in thread.messages]

    task(sessions)

    assert [op for op, _, _ in ig.sent] == ["reply_private"]
    with sessions() as session:
        assert session.scalars(select(Event.type)).all() == ["comment"]


# Protecting the account

RESTRICTED = AccountRestricted("restricted", code=10, subcode=1893063)


def refuse_every_send(ig, error):
    """The fake refuses every write from now on; returns the calls that reached it."""
    calls = []

    def refuse(target, text):
        calls.append(target)
        raise error

    ig.reply_public = ig.reply_private = ig.send_message = refuse
    return calls


def restriction_incidents(sessions):
    with sessions() as session:
        return session.scalars(
            select(ChannelIncident)
            .where(ChannelIncident.type == "account_restricted")
            .order_by(ChannelIncident.opened_at)
        ).all()


def kill_switch_is_on(sessions):
    with sessions() as session:
        account = scope.current_account(session, "simulation")
        return kill_switch.is_on(session, account.id)


@pytest.fixture
def operator(app):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "operator", {"account": "write"}, account.id)
    return {"Authorization": f"Bearer {secret}"}


def test_a_restriction_stops_everything_after_one_call(client, headers, ig, sessions, task):
    make_rule(client, headers)
    media = publish(ig)
    for number in range(20):
        ig.add_comment(media, "precio", author_id=f"179000000000001{number:02}")
    calls = refuse_every_send(ig, RESTRICTED)

    task(sessions)

    assert len(calls) == 1
    [failed] = [d for d in deliveries(sessions) if d.status != "pending"]
    assert (failed.status, failed.reason) == ("failed", "refused")
    assert (failed.error_code, failed.error_subcode) == (10, 1893063)
    assert len(deliveries(sessions)) == 40
    assert kill_switch_is_on(sessions)
    [incident] = restriction_incidents(sessions)
    assert incident.closed_at is None
    assert incident.detail == {"code": 10, "subcode": 1893063}
    with sessions() as session:
        entry = session.scalar(select(AuditEntry).where(AuditEntry.action == "kill_switch.on"))
    assert (entry.actor_type, entry.detail) == ("system", {"code": 10, "subcode": 1893063})

    task(sessions)

    assert len(calls) == 1
    rest = [d for d in deliveries(sessions) if d.id != failed.id]
    assert {(d.status, d.reason) for d in rest} == {("skipped", "kill_switch")}


def test_only_turning_the_switch_off_closes_the_incident_and_a_new_refusal_reopens_it(
    client, headers, operator, ig, sessions, task, clock
):
    make_rule(client, headers)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    refuse_every_send(ig, RESTRICTED)
    task(sessions)

    task(sessions)
    client.put("/v1/account/kill-switch", json={"enabled": True}, headers=operator)
    assert restriction_incidents(sessions)[0].closed_at is None

    client.put("/v1/account/kill-switch", json={"enabled": False}, headers=operator)
    assert restriction_incidents(sessions)[0].closed_at is not None
    assert not kill_switch_is_on(sessions)

    clock.advance(seconds=1)
    ig.add_comment(media, "precio", author_id=OTHER_PERSON)
    task(sessions)

    first, second = restriction_incidents(sessions)
    assert first.closed_at is not None
    assert second.closed_at is None
    assert kill_switch_is_on(sessions)


def test_turning_the_switch_off_drops_the_replies_it_was_holding(
    client, headers, operator, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    capped = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), hourly_private_cap=1
    )
    make_rule(client, headers, content=PRIVATE_ONLY)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.add_comment(media, "precio", author_id=OTHER_PERSON)
    capped(sessions)

    # Off already: what waits for the cap keeps waiting.
    client.put("/v1/account/kill-switch", json={"enabled": False}, headers=operator)
    assert sorted(by_status(sessions)) == [("pending", None), ("sent", None)]

    # On and off again with no pass of the worker in between.
    client.put("/v1/account/kill-switch", json={"enabled": True}, headers=operator)
    clock.advance(seconds=5)
    client.put("/v1/account/kill-switch", json={"enabled": False}, headers=operator)
    [dropped] = [d for d in deliveries(sessions) if d.status != "sent"]
    assert (dropped.status, dropped.reason) == ("skipped", "kill_switch")
    assert dropped.finished_at == clock.now()

    clock.advance(minutes=61)
    capped(sessions)
    assert len(ig.sent) == 1


def test_a_reply_in_flight_while_the_switch_goes_on_and_off_keeps_its_outcome(
    client, headers, operator, ig, sessions, task
):
    make_rule(client, headers)
    ig.add_comment(publish(ig), "precio")
    original = ig.reply_public

    def toggled_meanwhile(comment_id, text):
        for enabled in (True, False):
            client.put("/v1/account/kill-switch", json={"enabled": enabled}, headers=operator)
        assert by_action(sessions) == {
            "public_reply": ("pending", None),
            "private_reply": ("skipped", "kill_switch"),
        }
        return original(comment_id, text)

    ig.reply_public = toggled_meanwhile
    task(sessions)

    assert by_action(sessions) == {
        "public_reply": ("sent", None),
        "private_reply": ("skipped", "kill_switch"),
    }


def test_a_restriction_found_while_polling_stops_the_poll_and_the_writes(
    client, headers, ig, sessions, task
):
    make_rule(client, headers)
    publish(ig)
    publish(ig)
    calls = []
    original = ig.list_comments

    def list_comments(media_id):
        calls.append(media_id)
        ig.fail_next("list_comments", RESTRICTED)
        return original(media_id)

    ig.list_comments = list_comments

    task(sessions)

    assert len(calls) == 1
    assert kill_switch_is_on(sessions)
    assert len(restriction_incidents(sessions)) == 1


def test_a_person_is_answered_once_per_rule_and_post(client, headers, ig, sessions, task):
    make_rule(client, headers)
    media, other_media = publish(ig), publish(ig)
    first = ig.add_comment(media, "precio", author_id=PERSON)
    for _ in range(4):
        ig.add_comment(media, "precio", author_id=PERSON)

    task(sessions)

    assert {target for _, target, _ in ig.sent} == {first}
    assert len(ig.sent) == 2
    reasons = [d.reason for d in deliveries(sessions) if d.status == "skipped"]
    assert reasons == ["already_answered"] * 8

    on_another_post = ig.add_comment(other_media, "precio", author_id=PERSON)
    from_someone_else = ig.add_comment(media, "precio", author_id=OTHER_PERSON)
    task(sessions)

    assert {target for _, target, _ in ig.sent} == {first, on_another_post, from_someone_else}
    assert len(ig.sent) == 6
    assert all("author_ref" not in e for e in client.get("/v1/events", headers=headers).json())


def test_a_refused_reply_does_not_count_as_answered(client, headers, ig, sessions, task):
    make_rule(client, headers, content=PRIVATE_ONLY)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.fail_next("reply_private", Refused("comment is gone", code=100))
    task(sessions)
    assert ig.sent == []

    again = ig.add_comment(media, "precio", author_id=PERSON)
    task(sessions)

    assert [target for _, target, _ in ig.sent] == [again]


def test_a_reply_that_may_have_gone_out_counts_as_answered(client, headers, ig, sessions, task):
    make_rule(client, headers, content=PRIVATE_ONLY)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.fail_next("reply_private", Unavailable("lost connection"))
    task(sessions)

    ig.add_comment(media, "precio", author_id=PERSON)
    task(sessions)

    assert ig.sent == []
    assert sorted((d.status, d.reason) for d in deliveries(sessions)) == [
        ("failed", "unknown"),
        ("skipped", "already_answered"),
    ]


@pytest.mark.parametrize("code", [-1, 1, 2])
def test_a_server_fault_with_a_4xx_status_counts_as_answered(
    client, headers, ig, sessions, task, code
):
    """Instagram may have delivered the reply, so the person does not get a second one."""
    body = json.dumps({"error": {"message": "try again", "code": code}}).encode()
    real = InstagramClient("t", ACCOUNT_ID, transport=lambda *_: (400, body))
    make_rule(client, headers, content=PRIVATE_ONLY)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    original, ig.reply_private = ig.reply_private, real.reply_private
    task(sessions)
    ig.reply_private = original

    ig.add_comment(media, "precio", author_id=PERSON)
    task(sessions)

    assert ig.sent == []
    assert sorted((d.status, d.reason) for d in deliveries(sessions)) == [
        ("failed", "unknown"),
        ("skipped", "already_answered"),
    ]


def test_a_second_rule_still_answers_the_same_person_on_the_same_post(
    client, headers, ig, sessions, task
):
    make_rule(client, headers, content=PRIVATE_ONLY)
    make_rule(
        client,
        headers,
        content={"keywords": ["info"], "private_replies": ["Info", "Info 2", "Info 3"]},
    )
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.add_comment(media, "info", author_id=PERSON)

    task(sessions)

    assert sorted(text.split(" ")[0] for _, _, text in ig.sent) == ["DM", "Info"]


def test_a_pause_reaches_the_comments_of_the_same_id(client, headers, ig, sessions, task, clock):
    make_rule(client, headers)
    ig.add_message(PERSON, "hola")
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())
    [conversation] = client.get("/v1/conversations", headers=headers).json()
    client.post(
        f"/v1/conversations/{conversation['id']}/pause", json={"forever": True}, headers=headers
    )
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    other = ig.add_comment(media, "precio", author_id=OTHER_PERSON)

    task(sessions)

    assert {target for _, target, _ in ig.sent} == {other}
    skipped = [(d.action, d.reason) for d in deliveries(sessions) if d.status == "skipped"]
    assert sorted(skipped) == [("private_reply", "paused"), ("public_reply", "paused")]


def test_pacing_leaves_the_rest_pending_and_the_next_passes_continue(
    client, headers, ig, sessions, task, clock
):
    make_rule(client, headers, content=PRIVATE_ONLY)
    media = publish(ig)
    comments = [
        ig.add_comment(media, "precio", author_id=f"179000000000001{number:02}")
        for number in range(13)
    ]

    task(sessions)

    assert [target for _, target, _ in ig.sent] == comments[:12]
    last = deliveries(sessions)[-1]
    assert (last.status, last.reason, last.attempted_at) == ("pending", None, None)

    task(sessions)
    assert len(ig.sent) == 12

    clock.advance(seconds=61)
    task(sessions)

    assert [target for _, target, _ in ig.sent] == comments
    assert {d.status for d in deliveries(sessions)} == {"sent"}


def test_a_public_reply_expires_after_a_day_and_the_private_one_does_not(
    client, headers, ig, sessions, task, clock
):
    make_rule(client, headers)
    ig.add_comment(publish(ig), "precio")
    task.poll_comments(sessions, ACCOUNT_ID, clock.now())

    clock.advance(hours=24, seconds=1)
    task.deliver(sessions)

    assert by_action(sessions) == {
        "public_reply": ("skipped", "window_closed"),
        "private_reply": ("sent", None),
    }


def test_the_public_cap_lets_the_private_reply_through(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    capped = ReplyTask(
        ig, clock, account_id=account_id, poll_every=timedelta(0), hourly_public_cap=1
    )
    make_rule(client, headers)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    second = ig.add_comment(media, "precio", author_id=OTHER_PERSON)

    capped(sessions)

    assert sorted(op for op, _, _ in ig.sent) == ["reply_private", "reply_private", "reply_public"]
    assert ("reply_private", second) in {(op, target) for op, target, _ in ig.sent}
    waiting = [d.action for d in deliveries(sessions) if d.status == "pending"]
    assert waiting == ["public_reply"]

    clock.advance(hours=1, seconds=1)
    capped(sessions)

    assert sorted(op for op, _, _ in ig.sent) == ["reply_private"] * 2 + ["reply_public"] * 2


# Opt-out

INFO_RULE = {"keywords": ["info", "stop"], "private_replies": ["Hi", "Hi 2", "Hi 3"]}


def conversations(client, headers):
    return client.get("/v1/conversations", headers=headers).json()


@pytest.mark.parametrize(
    "text",
    [
        "stop",
        "STOP",
        "  Stop ",
        "unsubscribe",
        "baja",
        "BÁJA",
        "stop.",
        "Stop!",
        "¡Baja!",
        "stop !",
        "stop ❤\ufe0f",
        "baja \U0001f926\u200d♀\ufe0f",
        "stop\u200e",
        "stop #\ufe0f\u20e3",
    ],
)
def test_an_opt_out_word_pauses_for_good_and_sends_nothing(
    client, headers, ig, sessions, task, text
):
    # The rule's keyword is the opt-out word too: the opt-out wins and nothing goes out.
    make_rule(client, headers, channel="message", content={**INFO_RULE, "keywords": [text]})

    ig.add_message(PERSON, text)
    task(sessions)

    [conversation] = conversations(client, headers)
    assert (conversation["paused_forever"], conversation["paused_until"]) == (True, None)
    assert ig.sent == []
    assert deliveries(sessions) == []
    with sessions() as session:
        [event] = session.scalars(select(Event)).all()
    assert event.rule_id is None


def test_a_sentence_with_the_word_is_no_opt_out_and_rules_still_fire(
    client, headers, ig, sessions, task
):
    make_rule(client, headers, channel="message", content=INFO_RULE)

    ig.add_message(PERSON, "please stop by the store")
    task(sessions)

    [conversation] = conversations(client, headers)
    assert conversation["paused_forever"] is False
    assert [text.split(" ")[0] for _, _, text in ig.sent] == ["Hi"]


@pytest.mark.parametrize(
    ("error", "sent"),
    [
        (Refused("Instagram API 400", code=100), 1),  # nothing went out: the next one is tried
        (Unavailable("lost connection"), 0),  # it may have gone out
    ],
)
def test_only_a_reply_that_may_have_gone_out_starts_the_cooldown(
    client, headers, ig, sessions, task, clock, error, sent
):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    ig.add_message(PERSON, "info")
    ig.fail_next("send_message", error)
    task(sessions)
    assert ig.sent == []

    clock.advance(minutes=5)
    ig.add_message(PERSON, "info")
    task(sessions)

    assert len(ig.sent) == sent


def test_conversations_are_listed_by_whether_they_are_paused(
    client, headers, ig, sessions, task, clock
):
    people = {name: f"1790000000000020{n}" for n, name in enumerate(("never", "ended", "timed"))}
    people["forever"] = PERSON
    for person in people.values():
        ig.add_message(person, "hello")
    task(sessions)
    ids = {c["external_id"]: c["id"] for c in conversations(client, headers)}
    for name, body in (
        ("ended", {"until": (START + timedelta(minutes=10)).isoformat()}),
        ("timed", {"until": (START + timedelta(hours=2)).isoformat()}),
        ("forever", {"forever": True}),
    ):
        path = f"/v1/conversations/{ids[people[name]]}/pause"
        assert client.post(path, json=body, headers=headers).status_code == 200
    clock.advance(hours=1)

    def listed(paused):
        found = client.get(f"/v1/conversations?paused={paused}", headers=headers).json()
        return {
            name for name, person in people.items() if person in {c["external_id"] for c in found}
        }

    assert listed("false") == {"never", "ended"}
    assert listed("true") == {"timed", "forever"}


def test_an_opt_out_skips_what_is_pending_for_that_person(
    client, headers, ig, sessions, task, clock
):
    make_rule(client, headers)
    make_rule(client, headers, channel="message", content=INFO_RULE)
    media = publish(ig)
    ig.add_comment(media, "precio", author_id=PERSON)
    ig.add_message(PERSON, "info")
    task.poll_comments(sessions, ACCOUNT_ID, clock.now())
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())

    clock.advance(seconds=1)
    ig.add_message(PERSON, "stop")
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())
    task.deliver(sessions)

    assert ig.sent == []
    assert by_action(sessions) == {
        "message": ("skipped", "paused"),
        "private_reply": ("skipped", "paused"),
        "public_reply": ("skipped", "paused"),
    }


def test_an_empty_list_turns_opt_out_off(client, headers, ig, sessions, clock, account_id):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    make_rule(client, headers, channel="message", content=INFO_RULE)
    task = ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0), opt_out_words=())

    ig.add_message(PERSON, "stop")
    task(sessions)

    [conversation] = conversations(client, headers)
    assert conversation["paused_forever"] is False
    assert [text.split(" ")[0] for _, _, text in ig.sent] == ["Hi"]


def test_resume_lifts_an_opt_out_and_seeing_the_message_again_does_not_undo_it(
    client, headers, ig, sessions, task, clock, account_id
):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    ig.add_message(PERSON, "stop")
    task(sessions)
    [conversation] = conversations(client, headers)

    resumed = client.post(f"/v1/conversations/{conversation['id']}/resume", headers=headers)
    # A new task reads every recent conversation again, as after a restart.
    clock.advance(seconds=1)
    ig.add_message(PERSON, "info")
    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0))(sessions)

    assert resumed.json()["paused_forever"] is False
    assert conversations(client, headers)[0]["paused_forever"] is False
    assert [text.split(" ")[0] for _, _, text in ig.sent] == ["Hi"]


def test_an_opt_out_is_audited_without_its_text(client, headers, ig, sessions, clock, account_id):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    marker = "QZX-opt-out-5521"
    ig.add_message(PERSON, marker)

    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0), opt_out_words=[marker])(
        sessions
    )

    [conversation] = conversations(client, headers)
    with sessions() as session:
        [entry] = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "conversation.opted_out")
        ).all()
    assert (entry.object_type, entry.object_id) == ("conversation", conversation["id"])
    assert entry.detail is None


# Rule warnings


@pytest.mark.parametrize(
    ("channel", "media_ref", "content", "codes"),
    [
        (
            "comment",
            "m1",
            {"public_replies": PUBLIC_VARIANTS, "private_replies": ["DM", "DM 2", "DM 3"]},
            [],
        ),
        ("comment", None, {"private_replies": ["DM", "DM 2", "DM 3"]}, []),
        (
            "message",
            None,
            {
                "private_replies": [
                    "See https://x.test",
                    "See https://x.test 2",
                    "See https://x.test 3",
                ]
            },
            [],
        ),
        # A rule stored before the floor on public variants: no warning, it simply keeps working.
        ("comment", "m1", {"public_replies": ["One", "Two"]}, []),
        ("comment", None, {"public_replies": PUBLIC_VARIANTS}, ["public_on_every_post"]),
        (
            "comment",
            "m1",
            {
                "private_replies": [
                    "See http://x.test",
                    "See http://x.test 2",
                    "See http://x.test 3",
                ]
            },
            ["link_in_first_message"],
        ),
        (
            "comment",
            "m1",
            {
                "private_replies": [
                    "See HTTPS://x.test",
                    "See HTTPS://x.test 2",
                    "See HTTPS://x.test 3",
                ]
            },
            ["link_in_first_message"],
        ),
        (
            "comment",
            "m1",
            {"private_replies": ["See Www.x.test", "See Www.x.test 2", "See Www.x.test 3"]},
            ["link_in_first_message"],
        ),
        ("comment", "m1", {"private_replies": ["See x.test", "See x.test 2", "See x.test 3"]}, []),
        ("comment", "m1", {"private_replies": ["\U0001f525\U0001f525"]}, ["no_words"]),
        ("message", None, {"private_replies": ["ok", "!!!"]}, ["no_words"]),
        ("comment", "m1", {"public_replies": [*PUBLIC_VARIANTS, "..."]}, ["no_words"]),
        ("comment", "m1", {"private_replies": ["Thanks \U0001f525"]}, []),
        ("comment", "m1", {"private_replies": ["1 \U0001f525"]}, []),
    ],
)
def test_rule_warnings(channel, media_ref, content, codes):
    assert [w["code"] for w in rule_warnings(channel, media_ref, content)] == codes


def test_warnings_come_with_every_answer_and_block_nothing(client, headers):
    created = make_rule(client, headers, activate=False)
    rule_id = created["id"]
    codes = ["public_on_every_post", "every_post_without_expiry"]

    def answers():
        yield created
        yield client.get(f"/v1/rules/{rule_id}", headers=headers).json()
        yield client.get("/v1/rules", headers=headers).json()[0]
        yield client.patch(f"/v1/rules/{rule_id}", json={"priority": 5}, headers=headers).json()
        activated = client.post(f"/v1/rules/{rule_id}/activate", headers=headers).json()
        assert activated["active"] is True
        yield activated
        yield client.post(f"/v1/rules/{rule_id}/deactivate", headers=headers).json()

    for answer in answers():
        assert [w["code"] for w in answer["warnings"]] == codes
    assert "not a published Meta rule" in created["warnings"][0]["message"]

    fixed = client.patch(f"/v1/rules/{rule_id}", json={"media_ref": "m1"}, headers=headers).json()
    assert fixed["warnings"] == []


@pytest.mark.parametrize(
    ("text", "form"),
    [
        ("stop.", "stop"),
        ("¡BÁJA!!", "baja"),
        ("...stop...", "stop"),
        ("stop \U0001f6d1", "stop"),  # a symbol, as emoji are
        ("stop ❤\ufe0f", "stop"),
        ("❤\ufe0f baja", "baja"),
        ("stop \U0001f926\u200d♀\ufe0f", "stop"),
        ("\u200estop\u200b", "stop"),
        ("stop #\ufe0f\u20e3", "stop"),
        ("1\ufe0f\u20e3 stop 2\u20e3", "stop"),
        ("stop ℹ\ufe0f", "stop"),
        ("stop ™\ufe0f", "stop"),
        ("stop!\u0301", "stop"),
        ("stop 1", "stop 1"),
        ("stop it ❤\ufe0f", "stop it"),
        ("stop it", "stop it"),
        ("stop it.", "stop it"),
        ("stop.it", "stop.it"),  # only the ends
        ("...", ""),
        ("", ""),
    ],
)
def test_opt_out_form(text, form):
    assert opt_out_form(text) == form


@pytest.mark.parametrize("text", ["stop it", "stop it.", "please stop by the store", "...", ""])
def test_other_text_is_no_opt_out(client, headers, ig, sessions, task, text):
    ig.add_message(PERSON, text)

    task(sessions)

    [conversation] = conversations(client, headers)
    assert conversation["paused_forever"] is False


def test_a_configured_word_is_compared_without_its_end_marks(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    ig.add_message(PERSON, "halt")

    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0), opt_out_words=["¡Hált!"])(
        sessions
    )

    [conversation] = conversations(client, headers)
    assert conversation["paused_forever"] is True


def test_a_word_of_only_marks_never_opts_out(client, headers, ig, sessions, clock, account_id):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    ig.add_message(PERSON, "!!!")
    ig.add_message(OTHER_PERSON, "")

    ReplyTask(ig, clock, account_id=account_id, poll_every=timedelta(0), opt_out_words=["!!!"])(
        sessions
    )

    assert [c["paused_forever"] for c in conversations(client, headers)] == [False, False]


def test_a_timed_pause_cannot_lift_an_opt_out(client, headers, ig, sessions, task, clock):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    ig.add_message(PERSON, "info")
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())
    clock.advance(seconds=1)
    ig.add_message(PERSON, "stop")
    task.poll_messages(sessions, ACCOUNT_ID, clock.now())
    [conversation] = conversations(client, headers)
    pause = f"/v1/conversations/{conversation['id']}/pause"

    until = (clock.now() + timedelta(hours=1)).isoformat()
    refused = client.post(pause, json={"until": until}, headers=headers)
    forever = client.post(pause, json={"forever": True}, headers=headers)
    clock.advance(hours=2)
    task.deliver(sessions)

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "invalid_state"
    assert forever.status_code == 200
    [conversation] = conversations(client, headers)
    assert (conversation["paused_forever"], conversation["paused_until"]) == (True, None)
    assert ig.sent == []
    assert by_action(sessions) == {"message": ("skipped", "paused")}

    client.post(f"/v1/conversations/{conversation['id']}/resume", headers=headers)
    until = (clock.now() + timedelta(hours=1)).isoformat()
    assert client.post(pause, json={"until": until}, headers=headers).status_code == 200


def test_each_account_sees_only_its_own_events_deliveries_and_conversations(app, client, headers):
    """Two accounts of the installation have one event, a delivery and a conversation each, and no
    credential lists the other's: the account, not the installation, decides what a call sees."""
    with app.state.sessionmaker() as session, session.begin():
        mine = scope.current_account(session, app.state.network)
        other = Connection(
            network=app.state.network, external_account_id="1784other", username="other_account"
        )
        session.add(other)
        session.flush()
        for account, name in ((mine, "mine"), (other, "other")):
            conversation = Conversation(
                account_id=account.id,
                external_id=f"person-{name}",
                last_user_message_at=START,
                window_until=START,
                paused_forever=False,
                created_at=START,
                updated_at=START,
                purge_at=START,
            )
            rule = Rule(
                account_id=account.id,
                name=name,
                channel="message",
                priority=1,
                active=True,
                content={"keywords": ["info"], "private_replies": ["Hi"]},
                created_at=START,
                updated_at=START,
            )
            session.add_all([conversation, rule])
            session.flush()
            event = Event(
                account_id=account.id,
                type="message",
                external_ref=f"message-{name}",
                conversation_id=conversation.id,
                occurred_at=START,
                received_at=START,
                rule_id=rule.id,
            )
            session.add(event)
            session.flush()
            session.add(
                Delivery(
                    account_id=account.id,
                    event_id=event.id,
                    rule_id=rule.id,
                    action="message",
                    status="sent",
                    text="Hi",
                    created_at=START,
                )
            )
        _, other_secret = create_token(
            session, "other-agent", {"rules": "read", "events": "read"}, other.id
        )
    theirs = {"Authorization": f"Bearer {other_secret}"}

    for token in (headers, theirs):
        for resource in ("events", "deliveries", "conversations"):
            assert len(client.get(f"/v1/{resource}", headers=token).json()) == 1, resource
    assert [e["external_ref"] for e in client.get("/v1/events", headers=headers).json()] == [
        "message-mine"
    ]
    assert [e["external_ref"] for e in client.get("/v1/events", headers=theirs).json()] == [
        "message-other"
    ]
    assert [c["external_id"] for c in client.get("/v1/conversations", headers=headers).json()] == [
        "person-mine"
    ]
    assert [c["external_id"] for c in client.get("/v1/conversations", headers=theirs).json()] == [
        "person-other"
    ]


# Outages, rate limits and the order of the queue


def queue_comments(client, headers, ig, sessions, task, clock, number, content=PRIVATE_ONLY):
    """`number` people's comments, recorded one second apart and not answered yet."""
    make_rule(client, headers, content=content)
    media = publish(ig)
    ids = []
    for n in range(number):
        clock.advance(seconds=1)
        ids.append(ig.add_comment(media, "precio", author_id=f"179000000000003{n:02}"))
        task.poll_comments(sessions, ACCOUNT_ID, clock.now())
    return ids


@pytest.fixture
def two_minute_task(ig, clock, sessions, account_id):
    """Polls every 120 seconds, as in production, so a pass in between only sends."""
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    return ReplyTask(ig, clock, account_id=account_id)


def test_an_outage_costs_one_reply_and_the_rest_wait_for_the_next_poll(
    client, headers, ig, sessions, clock, two_minute_task
):
    task = two_minute_task
    comments = queue_comments(client, headers, ig, sessions, task, clock, 3)
    original = ig.reply_private
    calls = refuse_every_send(ig, Unavailable("Instagram API 503"))

    task(sessions)
    clock.advance(seconds=10)
    task(sessions)  # a pass without a poll
    assert calls == comments[:1]
    assert by_status(sessions) == [("failed", "unknown"), ("pending", None), ("pending", None)]

    ig.reply_private = original
    clock.advance(seconds=110)
    task(sessions)
    assert [target for _, target, _ in ig.sent] == comments[1:]


def test_an_outage_holds_the_rest_even_if_its_outcome_cannot_be_recorded(
    client, headers, ig, sessions, clock, two_minute_task
):
    queue_comments(client, headers, ig, sessions, two_minute_task, clock, 2)
    calls = refuse_every_send(ig, Unavailable("Instagram API 503"))

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    two_minute_task._end = locked
    two_minute_task(sessions)

    assert len(calls) == 1


def test_an_answer_that_is_no_object_spends_one_reply(
    client, headers, ig, sessions, clock, two_minute_task
):
    queue_comments(client, headers, ig, sessions, two_minute_task, clock, 2)
    ig.reply_private = InstagramClient(
        "t", ACCOUNT_ID, transport=lambda *_: (200, b"null")
    ).reply_private

    two_minute_task(sessions)

    assert by_status(sessions) == [("failed", "unknown"), ("pending", None)]


def test_a_database_failure_does_not_release_what_an_outage_held(
    client, headers, ig, sessions, clock, two_minute_task
):
    queue_comments(client, headers, ig, sessions, two_minute_task, clock, 2)
    calls = refuse_every_send(ig, Unavailable("Instagram API 503"))
    two_minute_task(sessions)
    assert len(calls) == 1

    def locked():
        raise sqlite3.OperationalError("database is locked")

    clock.advance(seconds=120)
    with pytest.raises(sqlite3.OperationalError):
        two_minute_task(locked)
    polls = []

    def down(*args, **kwargs):
        polls.append(clock.now())
        raise Unavailable("Instagram API 503")

    ig.list_media = ig.list_conversations = down
    clock.advance(seconds=10)
    two_minute_task(sessions)

    assert len(polls) == 2  # both, without waiting another two minutes
    assert len(calls) == 1


def test_a_reply_that_never_left_is_sent_after_the_next_poll(
    client, headers, ig, sessions, clock, two_minute_task
):
    comments = queue_comments(client, headers, ig, sessions, two_minute_task, clock, 2)
    ig.fail_next("reply_private", NotSent("connection refused"))

    two_minute_task(sessions)
    assert ig.sent == []
    assert by_status(sessions) == [("pending", None)] * 2

    clock.advance(seconds=120)
    two_minute_task(sessions)
    assert [target for _, target, _ in ig.sent] == comments


@pytest.mark.parametrize("broken", [["list_media"], ["list_conversations"]])
def test_one_poll_that_works_is_enough_to_send(
    client, headers, ig, sessions, clock, two_minute_task, broken
):
    comments = queue_comments(client, headers, ig, sessions, two_minute_task, clock, 1)
    for operation in broken:
        ig.fail_next(operation, Unavailable("Instagram API 503"))

    two_minute_task(sessions)

    assert [target for _, target, _ in ig.sent] == comments


def test_nothing_is_sent_until_a_poll_works_when_neither_did(
    client, headers, ig, sessions, clock, two_minute_task
):
    comments = queue_comments(client, headers, ig, sessions, two_minute_task, clock, 1)
    for operation in ("list_media", "list_conversations"):
        ig.fail_next(operation, Unavailable("Instagram API 503"))

    two_minute_task(sessions)
    clock.advance(seconds=10)
    two_minute_task(sessions)
    assert ig.sent == []
    assert by_status(sessions) == [("pending", None)]

    clock.advance(seconds=110)
    two_minute_task(sessions)
    assert [target for _, target, _ in ig.sent] == comments


@pytest.mark.parametrize("limited", ["reply_public", "reply_private", "send_message"])
def test_a_rate_limit_holds_only_that_kind_of_reply(
    client, headers, ig, sessions, clock, two_minute_task, limited
):
    task = two_minute_task
    make_rule(client, headers, channel="message", content=INFO_RULE)
    queue_comments(client, headers, ig, sessions, task, clock, 2, content=PRICE_RULE)
    ig.add_message(PERSON, "info")
    calls = []

    def refuse(target, text):
        calls.append(clock.now())
        raise RateLimited("Instagram API 429", code=4)

    setattr(ig, limited, refuse)
    others = {"reply_public": 2, "reply_private": 2, "send_message": 1}
    kept = others.pop(limited)

    task(sessions)
    started = clock.now()
    clock.advance(seconds=10)
    task(sessions)  # a pass without a poll

    operations = [operation for operation, _, _ in ig.sent]
    assert {name: operations.count(name) for name in others} == others
    assert by_status(sessions).count(("pending", None)) == kept
    assert calls == [started]

    clock.advance(seconds=110)
    task(sessions)
    assert calls == [started, started + timedelta(seconds=120)]


@pytest.mark.parametrize(
    "error", [AuthError("expired", code=190), CredentialUnavailable("does not decrypt")]
)
def test_a_credential_failure_holds_every_reply_and_loses_none(
    client, headers, ig, sessions, clock, two_minute_task, error
):
    task = two_minute_task
    queue_comments(client, headers, ig, sessions, task, clock, 2, content=PRICE_RULE)
    ig.fail_next("reply_public", error)

    task(sessions)
    clock.advance(seconds=10)
    task(sessions)  # a pass without a poll
    assert ig.sent == []
    assert by_status(sessions) == [("pending", None)] * 4

    clock.advance(seconds=110)
    task(sessions)
    assert by_status(sessions) == [("sent", None)] * 4


def test_messages_are_answered_before_comments_and_each_from_the_oldest(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(ig, clock, account_id=account_id, per_minute=3)
    make_rule(client, headers, channel="message", content=INFO_RULE)
    comments = queue_comments(client, headers, ig, sessions, task, clock, 3)
    for person in (PERSON, OTHER_PERSON):
        clock.advance(seconds=1)
        ig.add_message(person, "info")
        task.poll_messages(sessions, ACCOUNT_ID, clock.now())

    task.deliver(sessions)
    assert [target for _, target, _ in ig.sent] == [PERSON, OTHER_PERSON, comments[0]]

    clock.advance(seconds=61)
    task.deliver(sessions)
    assert [target for _, target, _ in ig.sent][3:] == comments[1:]


def test_a_kind_at_its_cap_is_looked_at_once_per_pass(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    task = ReplyTask(ig, clock, account_id=account_id, hourly_private_cap=1)
    queue_comments(client, headers, ig, sessions, task, clock, 30)
    task.deliver(sessions)
    assert len(ig.sent) == 1
    transactions = []
    engine = sessions.kw["bind"]
    listener = transactions.append
    event.listen(engine, "begin", listener)

    task.deliver(sessions)

    event.remove(engine, "begin", listener)
    assert len(ig.sent) == 1
    assert len(transactions) == 3  # the queue, the pace and the cap, however long the queue is


def test_more_comments_than_sqlite_takes_variables_are_recorded_once(sessions, clock, account_id):
    comments = [
        ("m1", Comment(str(n), PERSON, clock.now(), "hola")) for n in range(KNOWN_BATCH + 50)
    ]
    intake = Intake(account_id)

    for _ in range(2):
        with sessions() as session, session.begin():
            connection = session.connection().connection.driver_connection
            before = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, KNOWN_BATCH + 10)
            try:
                intake.comments(session, ACCOUNT_ID, comments, clock.now(), Source.POLL)
            finally:
                connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)

    assert count(sessions, Event) == len(comments)


def test_a_pause_that_ended_does_not_hold_the_next_answer(
    client, headers, ig, sessions, task, clock
):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    ig.add_message(PERSON, "hello")
    task(sessions)
    [conversation] = conversations(client, headers)
    until = (clock.now() + timedelta(minutes=30)).isoformat()
    client.post(
        f"/v1/conversations/{conversation['id']}/pause", json={"until": until}, headers=headers
    )
    clock.advance(minutes=29)
    ig.add_message(PERSON, "info")
    task(sessions)
    assert by_status(sessions) == [("skipped", "paused")]

    clock.advance(minutes=1)
    ig.add_message(PERSON, "info")
    task(sessions)
    assert [target for _, target, _ in ig.sent] == [PERSON]


def test_a_conversation_whose_read_failed_is_read_again(client, headers, ig, sessions, task, clock):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    ig.add_message(PERSON, "info")
    ig.fail_next("list_messages", Unavailable("Instagram API 503"))
    task(sessions)
    assert deliveries(sessions) == []

    clock.advance(minutes=2)
    task(sessions)
    assert [target for _, target, _ in ig.sent] == [PERSON]


def test_the_cooldown_is_of_each_rule(client, headers, ig, sessions, task, clock):
    make_rule(client, headers, channel="message", content=INFO_RULE)
    make_rule(client, headers, channel="message", content=PRIVATE_ONLY)
    ig.add_message(PERSON, "info")
    task(sessions)
    clock.advance(minutes=1)
    ig.add_message(PERSON, "precio")
    task(sessions)

    assert [text.split(" ")[0] for _, _, text in ig.sent] == ["Hi", "DM"]


def test_public_replies_do_not_count_against_the_private_cap(
    client, headers, ig, sessions, clock, account_id
):
    ConnectionTask(ig, clock, None, account_id=account_id)(sessions)
    capped = ReplyTask(ig, clock, account_id=account_id, hourly_private_cap=1)
    make_rule(client, headers)
    ig.add_comment(publish(ig), "precio")

    capped(sessions)

    assert sorted(op for op, _, _ in ig.sent) == ["reply_private", "reply_public"]


# Polling health


def polled_at(sessions, account_id):
    with sessions() as session:
        return session.get(Connection, account_id).replies_polled_at


def test_a_completed_poll_is_recorded_on_the_account(ig, sessions, task, clock, account_id):
    task(sessions)
    clock.advance(minutes=5)
    task(sessions)

    assert polled_at(sessions, account_id) == START + timedelta(minutes=5)


def test_a_poll_where_one_media_failed_still_counts(ig, sessions, task, account_id):
    broken, _ = publish(ig), publish(ig)
    list_comments = ig.list_comments

    def odd(media_id):
        if media_id == broken:
            raise ValueError("could not parse")
        return list_comments(media_id)

    ig.list_comments = odd
    task(sessions)

    assert polled_at(sessions, account_id) == START


def test_one_conversation_that_keeps_failing_does_not_fail_the_poll(
    ig, sessions, task, clock, account_id
):
    ig.add_message(PERSON, "hola")
    ig.add_message(OTHER_PERSON, "hola")
    broken = ig.list_conversations()[0].id
    list_messages = ig.list_messages

    def odd(conversation_id):
        if conversation_id == broken:
            raise ValueError("could not parse")
        return list_messages(conversation_id)

    ig.list_messages = odd
    task(sessions)
    clock.advance(minutes=5)
    task(sessions)  # the other conversation is skipped as read; only the broken one is tried

    assert polled_at(sessions, account_id) == clock.now()


def _all_comments_fail(ig):
    publish(ig)
    publish(ig)
    ig.list_comments = lambda media_id: (_ for _ in ()).throw(ValueError("could not parse"))


def _all_messages_fail(ig):
    ig.add_message(PERSON, "hola")
    ig.add_message(OTHER_PERSON, "hola")
    ig.list_messages = lambda conversation_id: (_ for _ in ()).throw(ValueError("bad"))


def _instagram_down(ig):
    def down(max_items=None):
        raise Unavailable("503")

    ig.list_media = down


def test_a_media_instagram_refuses_does_not_fail_the_poll(
    client, headers, ig, sessions, task, clock, account_id
):
    gone = publish(ig)
    clock.advance(days=40)  # no recent media: the rule's media is the only one polled
    make_rule(client, headers, media_ref=gone)

    def deleted(media_id):
        raise Refused("does not exist", code=100, subcode=33)

    ig.list_comments = deleted
    task(sessions)

    assert polled_at(sessions, account_id) == clock.now()


@pytest.mark.parametrize("breakage", [_all_comments_fail, _all_messages_fail, _instagram_down])
def test_a_poll_that_read_nothing_is_not_recorded(ig, sessions, task, account_id, breakage):
    breakage(ig)

    task(sessions)

    assert polled_at(sessions, account_id) is None


@pytest.mark.parametrize(
    ("code", "counts"), [(10, False), (200, False), (299, False), (100, True), (300, True)]
)
@pytest.mark.parametrize("operation", ["list_comments", "list_messages"])
def test_a_poll_refused_for_lack_of_permission_is_not_recorded(
    ig, sessions, task, account_id, operation, code, counts
):
    publish(ig)
    ig.add_message(PERSON, "hola")
    ig.fail_next(operation, Refused("Instagram API 403", code=code))

    task(sessions)

    assert (polled_at(sessions, account_id) is not None) is counts


@pytest.mark.parametrize(
    ("codes", "counts"),
    [
        ([100, 10], False),  # nothing could be read, and not only because it is gone
        ([10, 100], False),
        ([100, 100], True),  # both are gone: there was nothing to read
        ([None, 10], True),  # one was read
    ],
)
@pytest.mark.parametrize("operation", ["list_comments", "list_messages"])
def test_what_is_gone_does_not_hide_a_missing_permission(
    ig, sessions, task, account_id, operation, codes, counts
):
    for person in (PERSON, OTHER_PERSON):
        publish(ig)
        ig.add_message(person, "hola")
    original, left = getattr(ig, operation), list(codes)

    def answer(target):
        code = left.pop(0)
        if code is None:
            return original(target)
        raise Refused("Instagram API 400", code=code)

    setattr(ig, operation, answer)
    task(sessions)

    assert left == []
    assert (polled_at(sessions, account_id) is not None) is counts


def _account(**fields):
    defaults = {
        "network": "instagram",
        "external_account_id": "17841400000000001",
        "username": "someone",
        "status": "ok",
        "kill_switch": False,
        "credential_expires_at": None,
        "replies_polled_at": START - timedelta(minutes=29),
    }
    return Connection(**{**defaults, **fields})


@pytest.mark.parametrize(
    ("fields", "is_stalled"),
    [
        ({}, False),
        ({"replies_polled_at": START - timedelta(minutes=31)}, True),
        ({"replies_polled_at": None}, True),  # connected and never polled
        # The credential expires soon but still works: still polled.
        ({"replies_polled_at": None, "credential_expires_at": START + timedelta(days=2)}, True),
        # A dead credential completes no poll, so it fails for as long as it stays dead...
        ({"replies_polled_at": None, "status": "revoked"}, True),
        ({"replies_polled_at": None, "status": "unreadable"}, True),
        ({"replies_polled_at": None, "credential_expires_at": START}, True),
        # ...unless the kill switch says the operator has stopped the account.
        ({"replies_polled_at": None, "status": "revoked", "kill_switch": True}, False),
        ({"replies_polled_at": None, "kill_switch": True}, False),
        ({"replies_polled_at": None, "external_account_id": ""}, False),  # not connected yet
    ],
)
def test_an_account_is_stalled_when_its_polls_stop(fields, is_stalled):
    account = _account(**fields)

    assert (stalled([account], START, timedelta(seconds=120)) == [account]) is is_stalled


@pytest.mark.parametrize("revoked_at", [5, 20, 35, 55])
def test_a_revoked_account_stays_stalled_until_it_works_again(
    ig, sessions, clock, account_id, monkeypatch, revoked_at
):
    """Whatever the minute of the hourly connection check, which marks it as revoked."""
    tasks = (
        ConnectionTask(ig, clock, None, account_id=account_id),
        ReplyTask(ig, clock, account_id=account_id),
    )

    def stalled_after(minutes):
        """Minute by minute, whether the account was stalled."""
        seen = []
        for _ in range(minutes):
            clock.advance(minutes=1)
            for task in tasks:
                task(sessions)
            with sessions() as session:
                account = session.get(Connection, account_id)
                seen.append(stalled([account], clock.now(), timedelta(seconds=120)) == [account])
        return seen

    def revoked(*args, **kwargs):
        raise AuthError("revoked", code=190)

    assert not any(stalled_after(revoked_at))
    with monkeypatch.context() as patch:
        for call in ("account", "list_media", "list_conversations"):
            patch.setattr(ig, call, revoked)
        after = stalled_after(180)
    assert after.index(True) <= 31
    assert all(after[31:])

    assert not any(stalled_after(70)[2:])


def test_a_long_interval_widens_the_limit():
    account = _account(replies_polled_at=START - timedelta(minutes=45))

    assert stalled([account], START, timedelta(minutes=10)) == []
    assert stalled([account], START, timedelta(minutes=5)) == [account]


# Expiry


def _patch(client, headers, rule_id, **fields):
    return client.patch(f"/v1/rules/{rule_id}", json=fields, headers=headers)


def _rule_now(client, headers, rule_id):
    return client.get(f"/v1/rules/{rule_id}", headers=headers).json()


@pytest.mark.parametrize("channel", ["comment", "message"])
def test_an_expired_rule_stops_answering_and_is_deactivated(
    client, headers, ig, sessions, task, clock, channel
):
    content = {"keywords": ["precio"], "private_replies": ["A", "B", "C"]}
    end = START + timedelta(hours=1)
    rule = make_rule(client, headers, channel, content, expires_at=end.isoformat())
    media = publish(ig)

    def write(person):
        if channel == "comment":
            ig.add_comment(media, "precio", author_id=person)
        else:
            ig.add_message(person, "precio")

    write(PERSON)
    task(sessions)
    assert len(ig.sent) == 1

    clock.advance(hours=1)  # exactly the end: the rule is still active when this poll reads
    write(OTHER_PERSON)
    task(sessions)

    assert len(ig.sent) == 1
    assert _rule_now(client, headers, rule["id"])["active"] is False
    with sessions() as session:
        entries = session.scalars(select(AuditEntry).where(AuditEntry.action == "rule.expired"))
        assert [(e.object_id, e.account_id) for e in entries] == [
            (rule["id"], session.get(Rule, rule["id"]).account_id)
        ]


@pytest.mark.parametrize("channel", ["comment", "message"])
def test_a_rule_that_expires_while_instagram_answers_does_not_reply(
    client, headers, ig, sessions, task, clock, channel
):
    content = {"keywords": ["precio"], "private_replies": ["A", "B", "C"]}
    end = START + timedelta(minutes=1)
    rule = make_rule(client, headers, channel, content, expires_at=end.isoformat())
    if channel == "comment":
        ig.add_comment(publish(ig), "precio", author_id=PERSON)
        call = "list_comments"
    else:
        ig.add_message(PERSON, "precio")
        call = "list_messages"
    original = getattr(ig, call)

    def slow(ref):
        found = original(ref)
        clock.advance(minutes=2)
        return found

    setattr(ig, call, slow)
    task(sessions)

    assert count(sessions, Event) == 1
    assert ig.sent == []
    assert _rule_now(client, headers, rule["id"])["active"] is False


def test_the_post_of_an_expired_rule_leaves_the_poll(client, headers, ig, sessions, task, clock):
    old = publish(ig)
    clock.advance(days=40)
    end = clock.now() + timedelta(hours=1)
    make_rule(client, headers, media_ref=old, expires_at=end.isoformat())
    polled = []
    list_comments = ig.list_comments
    ig.list_comments = lambda media_id: polled.append(media_id) or list_comments(media_id)

    task(sessions)
    assert polled == [old]

    clock.advance(hours=1)
    task(sessions)
    assert polled == [old]


def test_an_expired_rule_answers_again_only_with_a_new_end_and_activated(client, headers, clock):
    end = START + timedelta(hours=1)
    rule_id = make_rule(client, headers, activate=False, expires_at=end.isoformat())["id"]
    clock.advance(hours=2)

    refused = client.post(f"/v1/rules/{rule_id}/activate", headers=headers)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "invalid_state")

    # Any other edit leaves the end alone, even when it has passed.
    assert _patch(client, headers, rule_id, priority=5).json()["expires_at"] is not None
    later = _patch(
        client, headers, rule_id, expires_at=(clock.now() + timedelta(days=1)).isoformat()
    ).json()
    assert later["active"] is False
    assert client.post(f"/v1/rules/{rule_id}/activate", headers=headers).json()["active"] is True
    assert _patch(client, headers, rule_id, expires_at=None).json()["expires_at"] is None


def test_a_new_end_does_not_revive_a_rule_the_worker_has_not_deactivated_yet(
    client, headers, clock
):
    end = START + timedelta(hours=1)
    rule_id = make_rule(client, headers, expires_at=end.isoformat())["id"]
    clock.advance(hours=2)
    assert _rule_now(client, headers, rule_id)["active"] is True

    assert _patch(client, headers, rule_id, expires_at=None).json()["active"] is False


def test_an_end_must_be_in_the_future_and_have_an_offset(client, headers):
    rule_id = make_rule(client, headers, activate=False)["id"]
    body = {"name": "price", "channel": "comment", "content": PRICE_RULE}

    for past in (START, START - timedelta(days=1)):
        for response in (
            client.post(
                "/v1/rules", json={**body, "expires_at": past.isoformat()}, headers=headers
            ),
            _patch(client, headers, rule_id, expires_at=past.isoformat()),
        ):
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "in_the_past"
    assert _patch(client, headers, rule_id, expires_at="2027-01-01T00:00:00").status_code == 422


def test_a_rule_test_says_when_the_rule_has_expired(client, headers, clock):
    end = START + timedelta(hours=1)
    rule = make_rule(client, headers, expires_at=end.isoformat())
    clock.advance(hours=2)  # not deactivated yet: the worker has not passed

    def run(**fields):
        body = {"channel": "comment", "text": "precio", **fields}
        return client.post("/v1/rules/test", json=body, headers=headers).json()

    assert run()["rule"] is None
    assert "expired" in run(rule_id=rule["id"])["note"]

    # Neither note hides the other: which media the rule needs, and that it has expired.
    tied = make_rule(
        client,
        headers,
        media_ref="m1",
        expires_at=(clock.now() + timedelta(hours=1)).isoformat(),
    )
    clock.advance(hours=2)
    note = run(rule_id=tied["id"])["note"]
    assert "expired" in note
    assert "pass that media_ref" in note


def test_only_a_comment_rule_on_every_post_is_warned_for_having_no_end(client, headers):
    def codes(**fields):
        rule = make_rule(client, headers, content=PRIVATE_ONLY, activate=False, **fields)
        return [w["code"] for w in rule["warnings"]]

    assert codes() == ["every_post_without_expiry"]
    assert codes(expires_at=(START + timedelta(days=1)).isoformat()) == []
    assert codes(media_ref="m1") == []
    assert codes(channel="message") == []
