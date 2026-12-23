import json
import logging
import re
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError

import pytest
from mcp import Client

from jorgex_social.access.tokens import create_token, revoke_token
from jorgex_social.account import appearance, scope
from jorgex_social.publishing import media as storage
from jorgex_social.publishing.models import Post
from jorgex_social_mcp import client as http_client
from jorgex_social_mcp.client import Api, ApiError, check_url, urllib_transport
from jorgex_social_mcp.server import build_server, main

pytestmark = pytest.mark.anyio

BASE = "http://api.test"
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"v" * 64
ALL_WRITE = {g: "write" for g in ("posts", "scheduling", "stats", "account", "rules", "events")}

READ_POSTS = {"get_catalog", "list_posts", "get_post"}
WRITE_POSTS = {"upload_media", "create_post", "update_post", "delete_post"}
SCHEDULING = {"schedule_post", "publish_now", "cancel_post", "resolve_post"}
STATS = {"account_stats", "media_stats", "media_history", "list_instagram_media"}
READ_ACCOUNT = {"get_account", "list_incidents", "audit_log", "get_appearance"}
WRITE_ACCOUNT = {"acknowledge_incident", "set_kill_switch", "set_appearance"}
READ_RULES = {"list_rules", "get_rule", "test_rules"}
WRITE_RULES = {
    "create_rule",
    "update_rule",
    "activate_rule",
    "deactivate_rule",
    "archive_rule",
    "pause_conversation",
    "resume_conversation",
}
EVENTS = {"list_events", "list_deliveries", "list_conversations"}
# In the server instructions, a backticked identifier is always a tool name.
TOOL_REFERENCE = re.compile(r"`([a-z_]+)`")
# Where Claude Code cuts server instructions, and the description of a tool that loads upfront:
# https://code.claude.com/docs/en/mcp
DESCRIPTION_LIMIT = 4096


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Recorder:
    """Sends each request to the real app in process and remembers what went out."""

    def __init__(self, client):
        self.client = client
        self.calls = []

    def __call__(self, method, url, headers, body):
        assert url.startswith(BASE)
        content = body.read() if hasattr(body, "read") else body
        self.calls.append((method, url.removeprefix(BASE), headers, content))
        response = self.client.request(
            method, url.removeprefix(BASE), headers=headers, content=content
        )
        return response.status_code, response.content


@pytest.fixture
def transport(client):
    return Recorder(client)


def make_secret(app, name="agent", **grants):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, name, grants, account.id)
    return secret


def server_for(app, transport, **grants):
    return build_server(Api(BASE, make_secret(app, **grants), transport))


async def tool_names(server):
    async with Client(server) as client:
        return {tool.name for tool in (await client.list_tools()).tools}


async def call(client, name, /, **arguments):
    result = await client.call_tool(name, arguments)
    text = result.content[0].text if result.content else "null"
    if result.is_error:
        # The SDK prefixes "Error executing tool <name>: " to the API's error.
        prefix = f"Error executing tool {name}: "
        assert text.startswith(prefix), text
        return "error", json.loads(text.removeprefix(prefix))
    return "ok", json.loads(text)


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        ({}, set()),
        ({"posts": "read"}, READ_POSTS),
        ({"posts": "write"}, READ_POSTS | WRITE_POSTS),
        # scheduling has no read tools, so read exposes nothing.
        ({"scheduling": "read"}, set()),
        ({"scheduling": "write", "stats": "read"}, SCHEDULING | STATS),
        ({"account": "read", "stats": "write"}, READ_ACCOUNT | STATS),
        ({"account": "write"}, READ_ACCOUNT | WRITE_ACCOUNT),
        ({"rules": "read", "events": "read"}, READ_RULES | EVENTS),
        ({"rules": "write"}, READ_RULES | WRITE_RULES),
        (
            ALL_WRITE,
            READ_POSTS
            | WRITE_POSTS
            | SCHEDULING
            | STATS
            | READ_ACCOUNT
            | WRITE_ACCOUNT
            | READ_RULES
            | WRITE_RULES
            | EVENTS,
        ),
    ],
)
async def test_tools_follow_the_token_permissions(app, transport, grants, expected):
    # get_token needs no group: every valid token may ask what it may do.
    assert await tool_names(server_for(app, transport, **grants)) == expected | {"get_token"}


async def test_update_post_can_remove_the_ai_label(app, transport, tmp_path):
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(JPEG)
    async with Client(server_for(app, transport, posts="write")) as client:
        _, media = await call(client, "upload_media", path=str(photo))
        _, post = await call(
            client, "create_post", type="image", items=[media["id"]], caption="x", ai_generated=True
        )
        # false is a value to send, not a field left out.
        _, edited = await call(client, "update_post", post_id=post["id"], ai_generated=False)

    assert (post["ai_generated"], edited["ai_generated"]) == (True, False)
    assert json.loads(transport.calls[-1][3]) == {"ai_generated": False}


async def test_delete_post_asks_for_confirmation_but_stays_off_instagram(app, transport):
    async with Client(server_for(app, transport, posts="write")) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    hints = tools["delete_post"].annotations
    assert (hints.destructive_hint, hints.open_world_hint) == (True, False)


async def test_get_token_shows_the_token_permissions(app, transport):
    async with Client(server_for(app, transport, stats="read")) as client:
        result = await call(client, "get_token")

    assert result[0] == "ok"
    assert result[1]["permissions"] == {
        "posts": "deny",
        "scheduling": "deny",
        "stats": "read",
        "account": "deny",
        "rules": "deny",
        "events": "deny",
    }


async def test_list_instagram_media_reads_the_workers_snapshot(app, transport):
    async with Client(server_for(app, transport, stats="read")) as client:
        result = await call(client, "list_instagram_media")

    assert result == ("ok", {"fetched_at": None, "items": []})
    assert transport.calls[-1][:2] == ("GET", "/v1/instagram-media")


async def test_the_instructions_name_only_tools_this_server_has(app, transport):
    async with Client(server_for(app, transport, **ALL_WRITE)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        referenced = set(TOOL_REFERENCE.findall(client.instructions or ""))

    assert referenced <= names, referenced - names
    # The steps an agent cannot guess: uploading, publishing safely, unknown outcomes, rules.
    assert {
        "get_token",
        "upload_media",
        "create_post",
        "publish_now",
        "resolve_post",
        "list_instagram_media",
        "test_rules",
    } <= referenced


async def test_tools_reach_their_endpoints_end_to_end(app, transport, tmp_path):
    server = server_for(app, transport, **ALL_WRITE)
    photo = tmp_path / "photo.JPG"
    photo.write_bytes(JPEG)
    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()

    async with Client(server) as client:
        transport.calls.clear()
        _, media = await call(client, "upload_media", path=str(photo))
        _, post = await call(
            client, "create_post", type="image", items=[media["id"]], caption="Hello #ai"
        )
        pid = post["id"]
        r = {
            "catalog": await call(client, "get_catalog"),
            "listed": await call(client, "list_posts", status="draft", limit=5),
            "detail": await call(client, "get_post", post_id=pid),
            "edited": await call(
                client, "update_post", post_id=pid, caption="Bye", clear=["source_ref"]
            ),
            "scheduled": await call(client, "schedule_post", post_id=pid, scheduled_for=when),
            "cancelled": await call(client, "cancel_post", post_id=pid),
            "deleted": await call(client, "delete_post", post_id=pid),
            "account_stats": await call(client, "account_stats", limit=7),
            "media_stats": await call(client, "media_stats"),
            "history": await call(client, "media_history", media_ref="m1"),
            "account": await call(client, "get_account"),
            "incidents": await call(client, "list_incidents", open=True),
            "kill_switch": await call(client, "set_kill_switch", enabled=True),
            "audit": await call(client, "audit_log", object_type="post", object_id=pid),
        }
        _, draft = await call(client, "create_post", type="image", items=[media["id"]], caption="x")
        r["now"] = await call(client, "publish_now", post_id=draft["id"])
        r["resolve"] = await call(client, "resolve_post", post_id=draft["id"], outcome="published")
        r["ack"] = await call(client, "acknowledge_incident", incident_id="nope")

    sent = [(method, path) for method, path, _, _ in transport.calls]
    assert sent == [
        ("GET", "/v1/catalog"),  # the upload limit, read once
        ("POST", "/v1/media"),
        ("POST", "/v1/posts"),
        ("GET", "/v1/catalog"),
        ("GET", "/v1/posts?status=draft&limit=5"),
        ("GET", f"/v1/posts/{pid}"),
        ("PATCH", f"/v1/posts/{pid}"),
        ("POST", f"/v1/posts/{pid}/schedule"),
        ("POST", f"/v1/posts/{pid}/cancel"),
        ("DELETE", f"/v1/posts/{pid}"),
        ("GET", "/v1/stats/account?limit=7"),
        ("GET", "/v1/stats/media"),
        ("GET", "/v1/stats/media/m1"),
        ("GET", "/v1/account"),
        ("GET", "/v1/account/incidents?open=true"),
        ("PUT", "/v1/account/kill-switch"),
        ("GET", f"/v1/account/audit?object_type=post&object_id={pid}"),
        ("POST", "/v1/posts"),
        ("POST", f"/v1/posts/{draft['id']}/publish-now"),
        ("POST", f"/v1/posts/{draft['id']}/resolve"),
        ("POST", "/v1/account/incidents/nope/acknowledge"),
    ]
    bodies = {path: json.loads(body) for _, path, _, body in transport.calls[2:] if body}
    assert bodies[f"/v1/posts/{pid}"] == {"source_ref": None, "caption": "Bye"}
    assert bodies[f"/v1/posts/{pid}/schedule"] == {"scheduled_for": when}
    assert bodies["/v1/account/kill-switch"] == {"enabled": True}

    assert r["catalog"][1]["upload"]["max_bytes"] > 0
    assert [p["id"] for p in r["listed"][1]] == [pid]
    assert r["detail"][1]["attempts"] == []
    assert r["edited"][1]["caption"] == "Bye"
    assert r["scheduled"][1]["status"] == "scheduled"
    assert r["cancelled"][1]["status"] == "cancelled"
    assert r["deleted"] == ("ok", {"id": pid, "archived_rule_ids": []})
    assert r["account_stats"] == r["media_stats"] == r["history"] == ("ok", [])
    assert r["account"][1]["kill_switch"] is False
    assert r["incidents"] == ("ok", [])
    assert r["kill_switch"][1]["enabled"] is True
    assert r["audit"][1] and {e["object_id"] for e in r["audit"][1]} == {pid}
    assert r["now"][1]["status"] == "scheduled"
    assert (r["resolve"][0], r["resolve"][1]["code"]) == ("error", "invalid_state")
    assert r["ack"] == (
        "error",
        {"status": 404, "code": "not_found", "message": "No such incident."},
    )


async def test_reply_tools_reach_their_endpoints_end_to_end(app, transport):
    server = server_for(app, transport, rules="write", events="read")
    content = {
        "keywords": ["price"],
        "private_replies": ["See the website.", "See the website. 2", "See the website. 3"],
    }

    async with Client(server) as client:
        transport.calls.clear()
        _, rule = await call(
            client, "create_rule", name="price", channel="comment", content=content
        )
        rid = rule["id"]
        r = {
            "listed": await call(client, "list_rules", channel="comment", active=False),
            "detail": await call(client, "get_rule", rule_id=rid),
            "edited": await call(
                client, "update_rule", rule_id=rid, priority=5, clear=["media_ref"]
            ),
            "tested": await call(
                client, "test_rules", channel="comment", text="the PRICE?", rule_id=rid
            ),
            "active": await call(client, "activate_rule", rule_id=rid),
            "inactive": await call(client, "deactivate_rule", rule_id=rid),
            "archived": await call(client, "archive_rule", rule_id=rid),
            "events": await call(client, "list_events", matched=True, limit=5),
            "deliveries": await call(client, "list_deliveries", status="sent", reason="paused"),
            "conversations": await call(client, "list_conversations", paused=True),
            "pause": await call(client, "pause_conversation", conversation_id="c1", forever=True),
            "resume": await call(client, "resume_conversation", conversation_id="c1"),
        }

    sent = [(method, path) for method, path, _, _ in transport.calls]
    assert sent == [
        ("POST", "/v1/rules"),
        ("GET", "/v1/rules?channel=comment&active=false"),
        ("GET", f"/v1/rules/{rid}"),
        ("PATCH", f"/v1/rules/{rid}"),
        ("POST", "/v1/rules/test"),
        ("POST", f"/v1/rules/{rid}/activate"),
        ("POST", f"/v1/rules/{rid}/deactivate"),
        ("POST", f"/v1/rules/{rid}/archive"),
        ("GET", "/v1/events?matched=true&limit=5"),
        ("GET", "/v1/deliveries?status=sent&reason=paused"),
        ("GET", "/v1/conversations?paused=true"),
        ("POST", "/v1/conversations/c1/pause"),
        ("POST", "/v1/conversations/c1/resume"),
    ]
    bodies = {(m, path): json.loads(body) for m, path, _, body in transport.calls if body}
    assert bodies[("PATCH", f"/v1/rules/{rid}")] == {"media_ref": None, "priority": 5}
    assert bodies[("POST", "/v1/conversations/c1/pause")] == {"forever": True}

    assert [x["id"] for x in r["listed"][1]] == [rid]
    assert r["detail"][1]["content"]["keywords"] == ["price"]
    assert r["edited"][1]["priority"] == 5
    assert r["tested"][1]["private_replies"] == [
        "See the website.",
        "See the website. 2",
        "See the website. 3",
    ]
    assert (r["active"][1]["active"], r["inactive"][1]["active"]) == (True, False)
    assert r["archived"][1]["archived_at"] is not None
    assert r["events"] == r["deliveries"] == r["conversations"] == ("ok", [])
    assert r["pause"][1]["code"] == r["resume"][1]["code"] == "not_found"


async def test_rule_tools_tie_a_rule_to_a_post(app, transport):
    with app.state.sessionmaker() as session, session.begin():
        post = Post(
            account_id=scope.current_account(session, app.state.network).id,
            type="image",
            content_hash="hash",
        )
        session.add(post)
        session.flush()
        post_id = post.id
    server = server_for(app, transport, rules="write")
    content = {
        "keywords": ["price"],
        "private_replies": ["See the website.", "See the website. 2", "See the website. 3"],
    }

    async with Client(server) as client:
        _, rule = await call(
            client, "create_rule", name="p", channel="comment", content=content, post_id=post_id
        )
        rid = rule["id"]
        assert (rule["post_id"], rule["waiting_for_post"]) == (post_id, True)
        _, cleared = await call(client, "update_rule", rule_id=rid, clear=["media_ref"])
        assert (cleared["post_id"], cleared["media_ref"]) == (None, None)
        _, linked = await call(client, "update_rule", rule_id=rid, post_id=post_id)
        assert linked["waiting_for_post"] is True
        _, named = await call(client, "update_rule", rule_id=rid, media_ref="m1")
        assert (named["post_id"], named["media_ref"]) == (None, "m1")


async def test_a_rule_can_be_given_an_end_and_lose_it(app, transport):
    server = server_for(app, transport, rules="write")
    content = {"keywords": ["price"], "private_replies": ["A", "B", "C"]}

    async with Client(server) as client:
        _, rule = await call(
            client,
            "create_rule",
            name="p",
            channel="comment",
            content=content,
            expires_at="2999-01-01T00:00:00+02:00",
        )
        assert rule["expires_at"].startswith("2998-12-31T22:00:00")
        _, moved = await call(
            client, "update_rule", rule_id=rule["id"], expires_at="2999-06-01T00:00:00Z"
        )
        assert moved["expires_at"].startswith("2999-06-01T00:00:00")
        _, endless = await call(client, "update_rule", rule_id=rule["id"], clear=["expires_at"])
        assert endless["expires_at"] is None


async def test_api_errors_come_back_as_they_are(app, transport):
    server = server_for(app, transport, posts="read")

    async with Client(server) as client:
        outcome, error = await call(client, "get_post", post_id="nope")
        _, invalid = await call(client, "list_posts", limit=0)

    assert outcome == "error"
    assert error == {"status": 404, "code": "not_found", "message": "No such post."}
    assert invalid["status"] == 422 and invalid["code"] == "http_error"


async def test_ids_cannot_reach_another_endpoint(app, transport):
    server = server_for(app, transport, posts="read")

    async with Client(server) as client:
        outcome, error = await call(client, "get_post", post_id="../catalog")

    assert transport.calls[-1][1] == "/v1/posts/..%2Fcatalog"
    assert (outcome, error["status"]) == ("error", 404)


@pytest.mark.parametrize(
    ("name", "body", "content_type"),
    [
        ("a.jpeg", JPEG, "image/jpeg"),
        ("a.mp4", MP4, "video/mp4"),
        ("a.MOV", b"\x00\x00\x00\x14ftypqt  " + b"q" * 64, "video/quicktime"),
    ],
)
async def test_upload_sends_the_file_raw_with_its_type(
    app, transport, tmp_path, name, body, content_type
):
    (tmp_path / name).write_bytes(body)
    (tmp_path / "other.jpg").write_bytes(JPEG + b"other")
    server = server_for(app, transport, posts="write")

    async with Client(server) as client:
        outcome, media = await call(client, "upload_media", path=str(tmp_path / name))

    method, path, headers, sent = transport.calls[-1]
    assert (outcome, method, path) == ("ok", "POST", "/v1/media")
    assert headers["Content-Type"] == content_type
    assert headers["Content-Length"] == str(len(body))
    assert sent == body
    assert media["bytes"] == len(body)


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("relative/photo.jpg", "invalid_path"),
        ("{tmp}/photo.png", "unsupported_media_type"),
        ("{tmp}/folder.jpg", "not_a_file"),
        ("{tmp}/missing.jpg", "not_a_file"),
    ],
)
async def test_upload_refuses_what_it_should_not_read(app, transport, tmp_path, path, code):
    (tmp_path / "photo.png").write_bytes(b"\x89PNG")
    (tmp_path / "folder.jpg").mkdir()
    server = server_for(app, transport, posts="write")
    calls_before = len(transport.calls)

    async with Client(server) as client:
        outcome, error = await call(client, "upload_media", path=path.format(tmp=tmp_path))

    assert (outcome, error["code"]) == ("error", code)
    assert len(transport.calls) == calls_before


async def test_the_token_never_shows(app, transport, caplog):
    caplog.set_level(logging.DEBUG)
    secret = make_secret(app, **ALL_WRITE)
    offline = False

    def flaky(method, url, headers, body):
        if offline:
            raise URLError("connection refused")
        return transport(method, url, headers, body)

    server = build_server(Api(BASE, secret, flaky))
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
        _, denied = await call(client, "get_post", post_id="nope")
        offline = True
        _, unreachable = await call(client, "get_account")
    with app.state.sessionmaker() as session, session.begin():
        revoke_token(session, "agent")
    with pytest.raises(ApiError) as revoked:
        build_server(Api(BASE, secret, transport))

    assert denied["code"] == "not_found"
    assert unreachable["code"] == "unreachable"
    assert revoked.value.payload["code"] == "invalid_token"
    surfaces = [
        json.dumps([t.model_dump(mode="json") for t in tools]),
        json.dumps([denied, unreachable]),
        str(revoked.value),
        caplog.text,
    ]
    for surface in surfaces:
        assert secret not in surface


@pytest.mark.parametrize(
    "url",
    [
        "https://social.example.com",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://127.8.9.10",
        "http://[::1]:8000/",
    ],
)
def test_url_is_https_or_loopback(url):
    check_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://social.example.com",
        "http://192.168.1.10:8000",
        "http://localhost.example.com",
        "http://127.0.0.1.example.com",
        "ftp://localhost",
        "social.example.com",
        "https://",
    ],
)
def test_main_refuses_a_url_that_would_send_the_token_in_the_clear(monkeypatch, url):
    secret = "jxs_secret_value"
    monkeypatch.setenv("JORGEX_SOCIAL_URL", url)
    monkeypatch.setenv("JORGEX_SOCIAL_TOKEN", secret)

    def no_network(_api):
        raise AssertionError("main must stop before any request")

    monkeypatch.setattr("jorgex_social_mcp.server.build_server", no_network)

    with pytest.raises(SystemExit) as exit_:
        main()

    assert "https" in str(exit_.value.code)
    assert secret not in str(exit_.value.code)


@contextmanager
def loopback_server(status=200, body=b"{}", headers=()):
    """A real HTTP server on 127.0.0.1 that answers every GET the same way and counts them."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("token", ["jxs_abc\r", "jxs_abc\n", "jxs abc", "jxs_ñ"])
def test_a_malformed_token_never_leaks_from_the_real_transport(token):
    # urllib refuses the header before connecting, quoting it whole; nothing listens on port 9.
    with pytest.raises(ApiError) as error:
        Api("http://127.0.0.1:9", token, urllib_transport).request("GET", "/v1/token")

    assert error.value.payload["code"] in {"client_error", "unreachable"}
    assert token.strip() not in str(error.value)


def test_main_refuses_a_malformed_token(monkeypatch):
    token = "jxs_from_a_crlf_file\r"
    monkeypatch.setenv("JORGEX_SOCIAL_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("JORGEX_SOCIAL_TOKEN", token)

    with pytest.raises(SystemExit) as exit_:
        main()

    assert "JORGEX_SOCIAL_TOKEN must be visible ASCII" in str(exit_.value.code)
    assert token.strip() not in str(exit_.value.code)


def test_the_token_never_goes_to_an_environment_proxy(monkeypatch):
    with (
        loopback_server(body=b'{"permissions": {}}') as (target, target_hits),
        loopback_server() as (proxy, proxy_hits),
    ):
        monkeypatch.setenv("http_proxy", proxy)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        # The opener reads the environment when built, so build it with the proxy set.
        monkeypatch.setattr(http_client, "_opener", http_client._make_opener())

        answer = Api(target, "jxs_token", urllib_transport).request("GET", "/v1/token")

    assert answer == {"permissions": {}}
    assert (target_hits, proxy_hits) == (["/v1/token"], [])


def test_a_redirect_is_an_error_not_an_answer():
    location = [("Location", "https://elsewhere.example.com/v1/token")]
    with loopback_server(302, b"", location) as (url, hits), pytest.raises(ApiError) as error:
        build_server(Api(url, "jxs_token", urllib_transport))

    assert hits == ["/v1/token"]
    assert error.value.payload["status"] == 302
    assert error.value.payload["code"] == "redirect"


@pytest.mark.parametrize("body", [b"[]", b'{"name": "x"}', b'{"permissions": ["posts"]}'])
def test_startup_needs_the_token_permissions(body):
    with loopback_server(body=body) as (url, _), pytest.raises(ApiError) as error:
        build_server(Api(url, "jxs_token", urllib_transport))

    assert error.value.payload["code"] == "invalid_response"


@pytest.mark.parametrize("post_id", ["", ".", ".."])
async def test_ids_that_walk_the_path_are_refused(app, transport, post_id):
    server = server_for(app, transport, posts="read")
    calls_before = len(transport.calls)

    async with Client(server) as client:
        outcome, error = await call(client, "get_post", post_id=post_id)

    assert (outcome, error["code"]) == ("error", "invalid_id")
    assert len(transport.calls) == calls_before


async def test_upload_over_the_server_limit_is_not_sent(app, transport, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MAX_UPLOAD_BYTES", len(JPEG))
    (tmp_path / "fits.jpg").write_bytes(JPEG)
    (tmp_path / "big.jpg").write_bytes(JPEG + b"x")
    server = server_for(app, transport, posts="write")

    async with Client(server) as client:
        fits = await call(client, "upload_media", path=str(tmp_path / "fits.jpg"))
        big = await call(client, "upload_media", path=str(tmp_path / "big.jpg"))

    assert fits[0] == "ok"
    assert big == (
        "error",
        {
            "status": None,
            "code": "too_large",
            "message": f"Uploads are limited to {len(JPEG)} bytes.",
        },
    )
    assert [m for m, path, _, _ in transport.calls if path == "/v1/media"] == ["POST"]


async def test_update_refuses_a_field_both_given_and_cleared(app, transport):
    server = server_for(app, transport, posts="write")
    calls_before = len(transport.calls)

    async with Client(server) as client:
        outcome, error = await call(
            client, "update_post", post_id="p1", source_ref="mine", clear=["source_ref"]
        )

    assert (outcome, error["code"]) == ("error", "invalid_value")
    assert "source_ref" in error["message"]
    assert len(transport.calls) == calls_before


async def test_appearance_tools(app, transport):
    async with Client(server_for(app, transport, account="write")) as client:
        before = await call(client, "get_appearance")
        saved = await call(
            client,
            "set_appearance",
            name="Acme One",
            name_highlight="One",
        )
        refused = await call(client, "set_appearance", name="Other")

    assert before[0] == "ok"
    assert (before[1]["name"], before[1]["icon"]) == ("Social", None)
    assert before[1]["variables"]["--accent"] == "#22d3ee"
    assert saved[0] == "ok"
    assert (saved[1]["name"], saved[1]["name_highlight"]) == ("Acme One", "One")
    assert refused[0] == "error"
    assert (refused[1]["status"], refused[1]["code"]) == (422, "invalid_appearance")


async def test_set_appearance_cannot_write_css(app, transport):
    with app.state.sessionmaker() as session, session.begin():
        appearance.update_by_operator(session, datetime.now(UTC), css="kept {}")

    async with Client(server_for(app, transport, account="write")) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        refused = await call(client, "set_appearance", name="Acme", css="a { display: none; }")
        after = await call(client, "get_appearance")

    assert "css" not in tools["set_appearance"].input_schema["properties"]
    description = " ".join(tools["set_appearance"].description.split())
    assert "only editable by the operator in Settings" in description
    assert "belongs to the installation" in description
    assert refused[0] == "error"
    assert refused[1]["code"] == "invalid_appearance"
    assert "ask them to paste it" in refused[1]["message"]
    assert (after[1]["css"], after[1]["name"]) == ("kept {}", "Social")


async def test_the_guide_says_what_belongs_to_the_installation(app, transport):
    """Several own accounts, one token each; the appearance and the catalog are not an account's."""
    async with Client(server_for(app, transport, **ALL_WRITE)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        guide = client.instructions

    def description(name):
        return " ".join(tools[name].description.split())

    assert "The installation may serve several of the operator's own accounts" in guide
    assert "belongs to the installation" in description("set_appearance")
    assert "belongs to the installation" in description("get_appearance")
    assert "belongs to the installation" in description("get_catalog")


def assert_fits_and_keeps_the_safety_rules(guide, tools):
    """Claude Code cuts longer texts, and the agent never sees what comes after the cut."""
    assert len(guide) < DESCRIPTION_LIMIT
    too_long = {
        t.name: len(t.description) for t in tools if len(t.description) >= DESCRIPTION_LIMIT
    }
    assert too_long == {}

    # What cannot be undone comes before anything else the guide explains.
    rules = guide[: guide.index("Start with `get_token`")]
    for sentence in (
        "Never schedule it again to retry: it could publish twice.",
        "Never resolve not_published without a human checking the account in Instagram",
        "Always pass expected_hash",
        "Never retry `publish_now` or `schedule_post` blindly",
        "Never turn it off with `set_kill_switch` on your own",
        "Never turn it off after a restored backup either (`audit_log`: kill_switch.on, cause "
        "restored) unless a human asks",
        "Never `resume_conversation` a paused_forever conversation unless a human asks",
    ):
        assert sentence in rules

    resolve = next(t for t in tools if t.name == "resolve_post")
    description = " ".join(resolve.description.split())
    for sentence in (
        "not_published: never without a human checking the account in Instagram first.",
        "Absence from list_instagram_media proves nothing: stories are never listed, trial reels "
        "may not be",
        "you may settle it yourself only when all of this is true",
        "fetched_at later than the attempt's started_at",
        "With several attempts, take the first one that has the last one's container_ref",
        "exactly one media with a timestamp after that started_at and the post's product_type and "
        "media_type (image: FEED and IMAGE; carousel: FEED and CAROUSEL_ALBUM; reel: REELS and "
        "VIDEO)",
        "The operator did not publish by hand in that window",
        "No other post of the same type is in outcome_unknown, or published with external_ref "
        "null, and could have gone live in that window",
        "If any of this fails, a human decides.",
    ):
        assert sentence in description
    switch = next(t for t in tools if t.name == "set_kill_switch")
    assert "Nor after a restored backup" in " ".join(switch.description.split())
    hints = resolve.annotations
    assert (hints.destructive_hint, hints.open_world_hint) == (True, True)


async def test_the_guide_and_descriptions_fit_and_keep_the_safety_rules(app, transport):
    async with Client(server_for(app, transport, **ALL_WRITE)) as client:
        tools = (await client.list_tools()).tools
        assert_fits_and_keeps_the_safety_rules(client.instructions, tools)


@pytest.mark.parametrize(
    ("name", "arguments", "unknown", "accepted"),
    [
        ("publish_now", {"post_id": "p1", "content_hash": "h"}, "content_hash", "expected_hash"),
        (
            "create_rule",
            {
                "name": "p",
                "channel": "comment",
                "content": {"keywords": ["price"], "private_replies": ["A", "B", "C"]},
                "media_id": "m1",
            },
            "media_id",
            "media_ref",
        ),
        ("get_account", {"account": "other"}, "account", "none"),
    ],
)
async def test_an_argument_the_tool_does_not_declare_is_refused(
    app, transport, name, arguments, unknown, accepted
):
    async with Client(server_for(app, transport, **ALL_WRITE)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        calls_before = len(transport.calls)
        outcome, error = await call(client, name, **arguments)

    assert (outcome, error["code"]) == ("error", "invalid_value")
    refused, _, accepts = error["message"].partition(f"{name} accepts: ")
    assert unknown in refused and accepted in accepts
    assert len(transport.calls) == calls_before
    assert tools[name].input_schema["additionalProperties"] is False


async def test_an_unknown_tool_gets_the_sdks_own_error(app, transport):
    async with Client(server_for(app, transport, posts="read")) as client:
        result = await client.call_tool("publish_everything", {"post_id": "p1"})

    assert result.is_error
    assert result.content[0].text == "Unknown tool: publish_everything"
