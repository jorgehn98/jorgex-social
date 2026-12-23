import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select, text

from jorgex_social.access.tokens import create_token
from jorgex_social.account import kill_switch, scope
from jorgex_social.account.connection import ConnectionTask, watch_posts
from jorgex_social.account.models import AuditEntry, ChannelIncident, Connection
from jorgex_social.api import create_app
from jorgex_social.clock import ManualClock
from jorgex_social.instagram.client import InstagramClient
from jorgex_social.instagram.errors import (
    AccountRestricted,
    AuthError,
    CredentialUnavailable,
    NotSent,
    Refused,
    Unavailable,
)
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.instagram.types import (
    ContainerKind,
    ContainerRequest,
    ContainerStatus,
    ProductType,
)
from jorgex_social.instagram.types import Media as PublishedMedia
from jorgex_social.publishing import worker
from jorgex_social.publishing.models import Media, Post
from jorgex_social.publishing.worker import (
    LONGEST_ATTEMPT,
    STALE_ATTEMPT,
    PublishTask,
    PurgeTask,
)
from jorgex_social.stats.models import PostSnapshot
from jorgex_social.stats.snapshots import SnapshotTask

START = datetime(2026, 10, 29, 12, tzinfo=UTC)
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"v" * 64
BASE_URL = "https://social.test"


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
        _, secret = create_token(
            session, "agent", {"posts": "write", "scheduling": "write"}, account.id
        )
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def requests(ig):
    """The container requests sent to the fake, to check what reaches Instagram."""
    sent = []
    original = ig.create_container

    def create_container(request):
        sent.append(request)
        return original(request)

    ig.create_container = create_container
    return sent


@pytest.fixture
def task(ig, clock, settings, account_id):
    # Polling sleeps move the manual clock, so video processing finishes without real waiting.
    return PublishTask(
        ig,
        clock,
        settings.media_dir,
        BASE_URL,
        account_id=account_id,
        sleep=lambda s: clock.advance(seconds=s),
    )


@pytest.fixture
def restart(ig, clock, settings, account_id):
    """The task of a worker process that starts now."""

    def new_task():
        return PublishTask(
            ig,
            clock,
            settings.media_dir,
            BASE_URL,
            account_id=account_id,
            sleep=lambda s: clock.advance(seconds=s),
        )

    return new_task


@pytest.fixture
def purge_task(settings, clock):
    """The worker's media purge: it looks at every account's posts, so it is not per account."""
    return PurgeTask(settings.media_dir, clock)


class Api:
    def __init__(self, client, headers):
        self.client = client
        self.headers = headers

    def upload(self, body=JPEG, content_type="image/jpeg"):
        return self.client.post(
            "/v1/media", content=body, headers={**self.headers, "Content-Type": content_type}
        ).json()["id"]

    def post(self, type_="reel", caption="A reel #ai", items=None, **extra):
        if items is None:
            items = [self.upload(MP4, "video/mp4") if type_ == "reel" else self.upload()]
        response = self.client.post(
            "/v1/posts",
            json={"type": type_, "caption": caption, "items": items, **extra},
            headers=self.headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def publish_now(self, post_id):
        response = self.client.post(
            f"/v1/posts/{post_id}/publish-now", json={}, headers=self.headers
        )
        assert response.status_code == 200, response.text

    def get(self, post_id):
        return self.client.get(f"/v1/posts/{post_id}", headers=self.headers).json()


@pytest.fixture
def api(client, headers):
    return Api(client, headers)


def published(ig):
    return [ig.media(m.id) for m in ig.list_media()]


# Happy paths


def test_publishes_a_reel_and_closes_the_attempt(api, task, sessions, ig, clock):
    post_id = api.post(caption="A reel #ai")
    api.publish_now(post_id)

    task(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert post["status"] == "published"
    assert post["external_ref"] == live.id
    assert post["permalink"] == live.permalink
    assert live.caption == "A reel #ai"
    assert [(a["result"], a["container_ref"] is not None) for a in post["attempts"]] == [
        ("ok", True)
    ]
    with sessions() as session:
        [media] = session.scalars(select(Media)).all()
    assert media.url_token is None
    assert media.delete_at == clock.now() + timedelta(days=7)


def test_carousel_creates_children_then_parent(api, task, sessions, ig, requests):
    items = [api.upload(), api.upload(MP4, "video/mp4")]
    post_id = api.post("carousel", "Two slides", items)
    api.publish_now(post_id)

    task(sessions)

    assert [(r.kind, r.is_carousel_item) for r in requests] == [
        (ContainerKind.IMAGE, True),
        (ContainerKind.VIDEO, True),
        (ContainerKind.CAROUSEL, False),
    ]
    assert api.get(post_id)["status"] == "published"
    assert published(ig)[0].media_type == "CAROUSEL_ALBUM"


def test_video_story_goes_out_as_a_story_without_caption(api, task, sessions, ig, requests):
    post_id = api.post("story", "", [api.upload(MP4, "video/mp4")])
    api.publish_now(post_id)

    task(sessions)

    [request] = requests
    assert (request.kind, request.is_video, request.caption) == (
        ContainerKind.STORIES,
        True,
        None,
    )
    ref = api.get(post_id)["external_ref"]
    assert ig.media(ref).product_type == ProductType.STORY


def test_reel_cover_is_sent_with_its_own_url(api, task, sessions, requests):
    cover = api.upload()
    post_id = api.post(cover_media_id=cover, thumb_offset_ms=1500)
    api.publish_now(post_id)

    task(sessions)

    [request] = requests
    assert request.cover_url.startswith(f"{BASE_URL}/m/")
    assert request.url.startswith(f"{BASE_URL}/m/")
    assert request.cover_url != request.url
    assert request.thumb_offset_ms == 1500


@pytest.mark.parametrize("type_", ["image", "reel"])
def test_ai_label_is_sent_with_the_post(api, task, sessions, requests, type_):
    post_id = api.post(type_, ai_generated=True)
    api.publish_now(post_id)

    task(sessions)

    [request] = requests
    assert request.ai_generated is True
    assert api.get(post_id)["status"] == "published"


def test_ai_label_goes_on_the_carousel_parent_only(api, task, sessions, requests):
    post_id = api.post("carousel", "Two slides", [api.upload(), api.upload()], ai_generated=True)
    api.publish_now(post_id)

    task(sessions)

    # Meta refuses is_ai_generated on a carousel item.
    assert [(r.kind, r.ai_generated) for r in requests] == [
        (ContainerKind.IMAGE, False),
        (ContainerKind.IMAGE, False),
        (ContainerKind.CAROUSEL, True),
    ]
    assert api.get(post_id)["status"] == "published"


@pytest.mark.parametrize(
    ("trial", "graduation"), [("manual", "MANUAL"), ("auto", "SS_PERFORMANCE")]
)
def test_trial_reel_is_sent_with_its_graduation(api, task, sessions, requests, trial, graduation):
    post_id = api.post(trial=trial)
    api.publish_now(post_id)

    task(sessions)

    [request] = requests
    assert request.graduation == graduation
    assert api.get(post_id)["status"] == "published"


def test_media_url_is_public_during_the_attempt_and_revoked_after(
    api, client, sessions, ig, clock, settings, requests, account_id
):
    post_id = api.post()
    api.publish_now(post_id)
    seen = []

    def sleep(seconds):
        # While the video container processes, Instagram would be downloading the file.
        seen.append(client.get(requests[0].url))
        clock.advance(seconds=seconds)

    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account_id, sleep=sleep)(
        sessions
    )

    assert seen and all(r.status_code == 200 and r.content == MP4 for r in seen)
    assert client.get(requests[0].url).status_code == 404


def test_permalink_failure_does_not_change_the_outcome(api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("media", Unavailable("lookup failed"))

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["permalink"]) == ("published", None)
    assert post["external_ref"] is not None


# Never twice


def test_server_error_after_going_live_is_resolved_without_publishing_again(
    api, task, sessions, ig
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502 after going live"), after=True)

    task.publish_due(sessions)
    assert api.get(post_id)["status"] == "outcome_unknown"

    task(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert post["status"] == "published"
    assert post["external_ref"] == live.id
    assert post["permalink"] == live.permalink
    assert [(a["result"], a["resolved_as"]) for a in post["attempts"]] == [("unknown", "published")]


def test_the_resolvers_listing_refreshes_the_recent_media(app, client, api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502 after going live"), after=True)
    task.publish_due(sessions)

    task.resolve(sessions)

    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "reader", {"stats": "read"}, account.id)
    recent = client.get("/v1/instagram-media", headers={"Authorization": f"Bearer {secret}"})
    [live] = published(ig)
    assert [m["id"] for m in recent.json()["items"]] == [live.id]
    assert recent.json()["fetched_at"] is not None


@pytest.mark.parametrize("error", [Unavailable("502"), NotSent("connection refused")])
def test_an_unknown_outcome_still_in_progress_waits(
    api, task, sessions, ig, clock, publishes, error
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", error)
    task.publish_due(sessions)
    assert api.get(post_id)["status"] == "outcome_unknown"
    ig.container_status = lambda container_id: ContainerStatus.IN_PROGRESS

    clock.advance(minutes=20)
    task.resolve(sessions)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1


def test_a_failing_store_of_recent_media_does_not_stop_the_resolver(
    api, task, sessions, ig, caplog
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502 after going live"), after=True)
    task.publish_due(sessions)
    with sessions() as session, session.begin():
        session.execute(text("DROP TABLE recent_media"))

    task.resolve(sessions)

    assert api.get(post_id)["status"] == "published"
    assert "could not store the recent media" in caplog.text


def test_finished_container_is_published_again_after_five_minutes(api, task, sessions, ig, clock):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost connection before Meta acted"))

    task(sessions)
    clock.advance(minutes=4, seconds=59)
    task(sessions)
    assert api.get(post_id)["status"] == "outcome_unknown"
    assert published(ig) == []

    clock.advance(minutes=1)
    task(sessions)

    post = api.get(post_id)
    assert post["status"] == "published"
    assert len(published(ig)) == 1
    first, retry = post["attempts"]
    assert (first["result"], first["resolved_as"]) == ("unknown", "not_published")
    assert retry["result"] == "ok"
    assert retry["container_ref"] == first["container_ref"]


def test_refusal_checks_the_container_before_failing(api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Refused("bad request", code=100, subcode=2207001))

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "refused")
    assert (post["attempts"][0]["error_code"], post["attempts"][0]["error_subcode"]) == (
        100,
        2207001,
    )
    # A failed post can be retried, so it is still checked against the catalog.
    assert [w["code"] for w in post["warnings"]] == ["duration_unchecked"]
    assert published(ig) == []


@pytest.mark.parametrize(
    ("operation", "status", "failure"),
    [
        ("create_container", "failed", "refused"),
        # Instagram has published posts it answered with a restriction.
        ("publish", "outcome_unknown", None),
    ],
)
def test_a_restriction_stops_the_next_posts(api, task, sessions, ig, operation, status, failure):
    restricted, waiting = api.post(), api.post()
    api.publish_now(restricted)
    api.publish_now(waiting)
    ig.fail_next(operation, AccountRestricted("restricted", code=613, subcode=2018338))

    task(sessions)
    task(sessions)

    post = api.get(restricted)
    assert (post["status"], post["failure"]) == (status, failure)
    assert (post["attempts"][0]["error_code"], post["attempts"][0]["error_subcode"]) == (
        613,
        2018338,
    )
    assert api.get(waiting)["status"] == "scheduled"
    assert published(ig) == []
    with sessions() as session:
        account = scope.account_of(session, "simulation")
        assert kill_switch.is_on(session, account.id)
        incident = session.scalar(select(ChannelIncident))
        entry = session.scalar(select(AuditEntry).where(AuditEntry.action == "kill_switch.on"))
    assert (incident.type, incident.closed_at) == ("account_restricted", None)
    assert incident.detail == {"code": 613, "subcode": 2018338}
    assert entry.detail == {"code": 613, "subcode": 2018338}


def test_a_refused_publish_whose_container_reads_published_is_settled_at_once(
    api, client, headers, task, sessions, ig, clock
):
    """The proof is not lost, whatever fails afterwards."""
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Refused("odd 4xx after going live", code=100), after=True)
    listing = ig.list_media

    def down(max_items=None):
        raise Unavailable("down")

    ig.list_media = down
    task.publish_due(sessions)
    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == ("published", None)
    task(sessions)
    clock.advance(minutes=1)
    refused = resolve(client, headers, post_id)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "invalid_state")

    ig.list_media = listing
    work(task, sessions, clock, minutes=2)
    [live] = published(ig)
    assert api.get(post_id)["external_ref"] == live.id


@pytest.mark.parametrize("operation", ["list_media", "container_status"])
def test_one_answer_is_enough_to_settle_a_live_post(api, task, sessions, ig, operation):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)
    task.publish_due(sessions)

    ig.fail_next(operation, Unavailable("down"))
    task.resolve(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert post["status"] == "published"
    assert post["external_ref"] == (live.id if operation == "container_status" else None)


@pytest.mark.parametrize(
    "answer",
    [(503, b""), (200, b""), (200, b'{"data": [], "paging": {"next": "n"}}')],
    ids=["down", "empty body", "more pages and no cursor"],
)
def test_nothing_is_published_again_without_a_whole_listing_to_look_at(
    api, task, sessions, ig, clock, publishes, answer
):
    ig.live_reads_finished = True
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)
    listing = ig.list_media

    ig.list_media = InstagramClient("t", "1", transport=lambda *_: answer).list_media
    task(sessions)
    work(task, sessions, clock, minutes=10)
    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1

    ig.list_media = listing
    work(task, sessions, clock, minutes=3)
    assert api.get(post_id)["external_ref"] == published(ig)[0].id


@pytest.mark.parametrize("held_by", ["switch", "busy worker"])
def test_a_delayed_retry_sees_the_piece_published_by_hand(
    api, task, sessions, ig, clock, switch, publishes, held_by
):
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    task(sessions)
    switch(held_by == "switch")
    if held_by == "switch":
        work(task, sessions, clock, minutes=20)
    else:
        clock.advance(minutes=20)
    publish_by_hand(ig, "Same")
    publishes.clear()
    clock.advance(minutes=10)
    switch(False)

    work(task, sessions, clock, minutes=30)

    assert publishes == []
    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (
        "outcome_unknown",
        None,
    )


def change_line_endings(ig, sent="\r\n", listed="\n"):
    """Instagram gives captions back with their line endings changed."""
    listing = ig.list_media
    ig.list_media = lambda max_items=None: [
        replace(m, caption=m.caption.replace(sent, listed)) for m in listing(max_items)
    ]


@pytest.mark.parametrize(("sent", "listed"), [("\r\n", "\n"), ("\n", "\r\n")])
def test_line_endings_do_not_hide_a_live_post(api, task, sessions, ig, publishes, sent, listed):
    ig.live_reads_finished = True
    change_line_endings(ig, sent, listed)
    post_id = api.post(caption=f"One{sent}Two")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)

    task(sessions)

    [live] = published(ig)
    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == ("published", live.id)
    assert len(publishes) == 1


def test_line_endings_do_not_tell_two_posts_apart(api, task, sessions, ig, clock):
    change_line_endings(ig)
    lost, live = api.post(caption="One\nTwo"), api.post(caption="One\r\nTwo")
    api.publish_now(lost)
    clock.advance(seconds=1)
    api.publish_now(live)
    ig.fail_next("publish", Unavailable("never acted"))
    ig.fail_next("publish", Unavailable("live"), after=True)

    task(sessions)

    assert (api.get(lost)["status"], api.get(lost)["external_ref"]) == ("outcome_unknown", None)
    assert (api.get(live)["status"], api.get(live)["external_ref"]) == ("published", None)


def test_a_live_post_whose_caption_comes_back_changed_is_not_published_again(
    api, task, sessions, ig, clock, publishes
):
    ig.live_reads_finished = True
    listing = ig.list_media
    ig.list_media = lambda max_items=None: [
        replace(m, caption=m.caption.replace("  ", " ")) for m in listing(max_items)
    ]
    post_id = api.post(caption="One  two")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)

    task(sessions)
    work(task, sessions, clock, minutes=30)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1


def test_a_media_published_just_before_the_attempt_is_not_the_post(api, task, sessions, ig, clock):
    publish_by_hand(ig, "Same")
    clock.advance(seconds=35)
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))

    task(sessions)
    work(task, sessions, clock, minutes=20)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (
        "outcome_unknown",
        None,
    )


def test_a_media_published_while_the_worker_was_dead_is_not_the_post(
    api, task, restart, sessions, ig, clock
):
    """The attempt is closed when the worker comes back, which says nothing of when it ended."""
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        task(sessions)
    clock.advance(hours=6)
    publish_by_hand(ig, "Same")
    clock.advance(hours=6)

    work(restart(), sessions, clock, minutes=30)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (
        "outcome_unknown",
        None,
    )


def test_a_dead_reel_is_not_given_what_was_published_an_hour_later(
    api, task, restart, sessions, ig, clock
):
    """One container never takes that long, however long a carousel can."""
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        task(sessions)
    clock.advance(hours=1)
    publish_by_hand(ig, "Same")
    clock.advance(minutes=30)

    work(restart(), sessions, clock, minutes=5)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (
        "outcome_unknown",
        None,
    )


def test_a_long_carousel_cut_short_after_going_live_gets_its_id(api, task, sessions, ig, clock):
    ig.video_processing = timedelta(minutes=9)
    items = [api.upload(MP4 + bytes([i]), "video/mp4") for i in range(5)]
    post_id = api.post("carousel", "Five", items)
    api.publish_now(post_id)
    ig.fail_next("publish", RuntimeError("bug"), after=True)
    with pytest.raises(RuntimeError):
        task(sessions)

    task(sessions)

    [live] = published(ig)
    assert live.timestamp - START > timedelta(minutes=40)
    assert api.get(post_id)["external_ref"] == live.id


def test_a_post_a_person_confirms_after_hours_in_doubt_still_gets_its_id(
    api, client, headers, task, sessions, ig, clock
):
    ig.live_reads_finished = True
    listing = ig.list_media
    ig.list_media = lambda max_items=None: []
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)
    task(sessions)
    work(task, sessions, clock, minutes=240, every=5)
    task(sessions)
    assert resolve(client, headers, post_id, "published").json()["external_ref"] is None

    ig.list_media = listing
    work(task, sessions, clock, minutes=2)

    [live] = published(ig)
    assert api.get(post_id)["external_ref"] == live.id


def test_a_media_published_after_the_confirmation_is_not_the_post(api, task, sessions, ig, clock):
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)
    listing = ig.list_media
    ig.list_media = lambda max_items=None: []
    task(sessions)
    [ours] = listing()
    clock.advance(minutes=1)
    publish_by_hand(ig, "Same")
    ig.list_media = lambda max_items=None: [m for m in listing(max_items) if m.id != ours.id]

    work(task, sessions, clock, minutes=20)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == ("published", None)


def test_a_post_confirmed_hours_later_still_gets_its_id(api, task, sessions, ig, clock):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"), after=True)
    task.publish_due(sessions)
    listing, status = ig.list_media, ig.container_status
    ig.list_media = lambda max_items=None: []
    ig.container_status = lambda container: ContainerStatus.IN_PROGRESS
    work(task, sessions, clock, minutes=240, every=10)
    assert api.get(post_id)["status"] == "outcome_unknown"
    ig.container_status = status
    for _ in range(60):  # it is asked about less often by now
        if api.get(post_id)["status"] == "published":
            break
        work(task, sessions, clock, minutes=1)
    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == ("published", None)
    work(task, sessions, clock, minutes=3)

    ig.list_media = listing
    work(task, sessions, clock, minutes=2)
    [live] = published(ig)
    assert api.get(post_id)["external_ref"] == live.id


def test_a_retry_that_waits_for_the_database_past_the_limit_does_not_publish(
    api, task, sessions, ig, clock, publishes
):
    post_id = api.post("image")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    task(sessions)
    clock.advance(hours=1, minutes=59, seconds=58)
    waits = []
    start_retry = task._start_retry

    def locked(*args):
        waits.append(5)
        return start_retry(*args)

    task._start_retry = locked

    @event.listens_for(sessions.kw["bind"], "begin")
    def wait_for_the_lock(connection):
        if waits:
            clock.advance(seconds=waits.pop())

    task(sessions)

    assert waits == [] and clock.now() - START > timedelta(hours=2)
    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1


def test_a_refused_post_can_be_rescheduled(api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Refused("quota", code=9))
    task(sessions)

    api.publish_now(post_id)
    task(sessions)

    assert api.get(post_id)["status"] == "published"
    assert len(published(ig)) == 1


def test_unavailable_while_resolving_waits_for_a_later_pass(api, task, sessions, ig, clock):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"), after=True)
    task.publish_due(sessions)

    ig.fail_next("list_media", Unavailable("still down"))
    ig.fail_next("container_status", Unavailable("still down"))
    task(sessions)
    assert api.get(post_id)["status"] == "outcome_unknown"

    clock.advance(minutes=1)
    task(sessions)
    assert api.get(post_id)["status"] == "published"


def test_live_story_is_resolved_without_media_ref(api, task, sessions, ig):
    post_id = api.post("story", "", [api.upload()])
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"), after=True)

    task(sessions)
    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["external_ref"]) == ("published", None)


def test_published_post_does_not_change(api, client, headers, task, sessions):
    post_id = api.post()
    api.publish_now(post_id)
    task(sessions)
    before = api.get(post_id)

    responses = [
        client.patch(f"/v1/posts/{post_id}", json={"caption": "x"}, headers=headers),
        client.post(f"/v1/posts/{post_id}/publish-now", json={}, headers=headers),
        client.post(f"/v1/posts/{post_id}/cancel", headers=headers),
        client.post(
            f"/v1/posts/{post_id}/resolve", json={"outcome": "not_published"}, headers=headers
        ),
    ]
    task(sessions)

    assert [r.status_code for r in responses] == [409] * 4
    assert api.get(post_id) == before


# Containers that do not get ready


def test_container_error_fails_the_post(api, sessions, ig, clock, settings, requests, account_id):
    post_id = api.post()
    api.publish_now(post_id)
    containers = []

    def sleep(seconds):
        ig.mark_error(containers[-1])
        clock.advance(seconds=seconds)

    original = ig.create_container
    ig.create_container = lambda r: containers.append(original(r)) or containers[-1]
    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account_id, sleep=sleep)(
        sessions
    )

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "container_error")
    assert post["attempts"][0]["result"] == "rejected"
    assert published(ig) == []


def test_slow_container_times_out(api, sessions, clock, settings, account_id):
    slow = FakeInstagram(clock, video_processing=timedelta(hours=1))
    post_id = api.post()
    api.publish_now(post_id)

    PublishTask(
        slow,
        clock,
        settings.media_dir,
        BASE_URL,
        account_id=account_id,
        sleep=lambda s: clock.advance(seconds=s),
    )(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "container_timeout")
    assert clock.now() - START < timedelta(minutes=11)


def test_a_container_refused_for_good_by_the_server_fails_without_doubt(
    api, task, sessions, ig, clock
):
    post_id = api.post()
    api.publish_now(post_id)
    for _ in range(3):
        ig.fail_next("create_container", Unavailable("503"))

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "unavailable")
    assert [a["result"] for a in post["attempts"]] == ["server_error"]
    assert clock.now() - START == timedelta(minutes=1)


def meta_error(status, code, subcode=None):
    """What the real client raises for that answer."""
    body = json.dumps({"error": {"code": code, "error_subcode": subcode, "message": "x"}}).encode()
    client = InstagramClient("t", "1", transport=lambda *_: (status, body))
    with pytest.raises(Exception) as caught:
        client.publish("1")
    return caught.value


PASSING = [
    Unavailable("timed out"),
    NotSent("refused"),
    meta_error(400, -1, 2207032),
    meta_error(400, 4),
]


@pytest.mark.parametrize(
    "error", PASSING, ids=["timeout", "not sent", "server fault", "rate limit"]
)
@pytest.mark.parametrize("operation", ["create_container", "container_status"])
def test_a_passing_error_before_publishing_does_not_lose_the_post(
    api, task, sessions, ig, operation, error
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next(operation, error)
    ig.fail_next(operation, error)

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], len(post["attempts"])) == ("published", 1)
    assert len(published(ig)) == 1


def test_a_status_that_keeps_failing_ends_with_the_polling_window(api, task, sessions, ig, clock):
    post_id = api.post()
    api.publish_now(post_id)

    def down(container_id):
        raise Unavailable("still down", code=2)

    ig.container_status = down
    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "unavailable")
    assert post["attempts"][0]["error_code"] == 2
    assert clock.now() - START == timedelta(minutes=10)


@pytest.mark.parametrize("operation", ["create_container", "container_status"])
@pytest.mark.parametrize("error", [AuthError("revoked", code=190), Refused("bad", code=100)])
def test_a_clear_refusal_before_publishing_fails_at_once(
    api, task, sessions, ig, clock, operation, error
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next(operation, error)

    task(sessions)

    assert (api.get(post_id)["status"], api.get(post_id)["failure"]) == ("failed", "refused")
    assert clock.now() == START


# media_publish answers with an error and the post is live


def live_count(ig):
    """Everything live, stories included, which no listing shows."""
    return ig.publishing_limit().quota_usage


def switch_off(sessions):
    with sessions() as session, session.begin():
        for account in session.scalars(select(Connection)):
            account.kill_switch = False


def work(task, sessions, clock, *, minutes, every=1):
    for _ in range(0, minutes, every):
        clock.advance(minutes=every)
        task(sessions)


LOST_ANSWERS = {
    "500": meta_error(500, 2),
    "timeout": Unavailable("timed out"),
    "400 code 2": meta_error(400, 2),
    "400 try again": meta_error(400, 24, 2207008),
    "403 restricted": meta_error(403, 4, 2207051),
}


@pytest.mark.parametrize("error", LOST_ANSWERS.values(), ids=LOST_ANSWERS)
@pytest.mark.parametrize("type_", ["story", "reel"])
def test_a_live_post_nothing_shows_is_never_failed_nor_published_twice(
    api, client, headers, task, sessions, ig, clock, requests, publishes, type_, error
):
    """The container keeps reading FINISHED and the listing does not have the post: a story, or a
    reel Instagram leaves out."""
    ig.live_reads_finished = True
    ig.list_media = lambda max_items=None: []
    items = [api.upload(MP4, "video/mp4")]
    post_id = api.post(type_, "" if type_ == "story" else "A reel", items)
    api.publish_now(post_id)
    ig.fail_next("publish", error, after=True)

    task(sessions)
    switch_off(sessions)  # a restriction turned it on; the operator turns it off
    work(task, sessions, clock, minutes=180, every=5)

    assert api.get(post_id)["status"] == "outcome_unknown"
    again = client.post(f"/v1/posts/{post_id}/publish-now", json={}, headers=headers)
    assert again.status_code == 409
    assert live_count(ig) == 1
    clock.advance(hours=23)  # the container expires, which does not prove it never went live
    task(sessions)
    assert ig.container_status(publishes[0]) == ContainerStatus.EXPIRED
    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(requests) == 1
    assert publishes == [publishes[0]] * 2


def test_a_listed_post_is_found_although_its_container_reads_finished(
    api, task, sessions, ig, publishes
):
    ig.live_reads_finished = True
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", LOST_ANSWERS["500"], after=True)

    task(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert (post["status"], post["external_ref"]) == ("published", live.id)
    assert len(publishes) == 1


@pytest.mark.parametrize(("lands_in", "calls"), [(0.5, 1), (7, 2)])
@pytest.mark.parametrize("reads_finished", [False, True])
def test_a_publish_that_lands_late_is_found_and_not_repeated(
    api, task, sessions, ig, clock, requests, publishes, lands_in, calls, reads_finished
):
    """At seven minutes the one retry has already been refused; the post still belongs to the
    first attempt."""
    ig.live_reads_finished = reads_finished
    post_id = api.post()
    api.publish_now(post_id)
    ig.lose_next_publish(lands_in=timedelta(minutes=lands_in))

    task(sessions)
    work(task, sessions, clock, minutes=20)

    post = api.get(post_id)
    [live] = published(ig)
    assert (post["status"], post["external_ref"]) == ("published", live.id)
    assert (len(requests), len(publishes)) == (1, calls)


def test_a_post_listed_only_after_the_retry_is_found_from_the_first_attempt(
    api, task, sessions, ig, clock, publishes
):
    ig.live_reads_finished = True
    listing = ig.list_media
    ig.list_media = lambda max_items=None: []
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("timed out"), after=True)
    task(sessions)
    work(task, sessions, clock, minutes=8)
    assert (api.get(post_id)["status"], len(publishes)) == ("outcome_unknown", 2)

    ig.list_media = listing
    work(task, sessions, clock, minutes=2)

    post = api.get(post_id)
    [live] = published(ig)
    assert (post["status"], post["external_ref"]) == ("published", live.id)
    assert live.timestamp < START + timedelta(minutes=1)


@pytest.mark.parametrize(
    "error",
    [
        Refused("no such media", code=24, subcode=2207006),
        Unavailable("timed out"),
        CredentialUnavailable("does not decrypt"),
    ],
)
def test_a_failed_retry_is_the_last_one(api, task, sessions, ig, clock, publishes, error):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("timed out"))
    ig.fail_next("publish", error)

    task(sessions)
    work(task, sessions, clock, minutes=110, every=2)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 2


def test_earlier_failed_attempts_do_not_turn_an_unknown_outcome_into_a_failure(
    api, task, sessions, ig, clock
):
    ig.live_reads_finished = True
    ig.list_media = lambda max_items=None: []
    post_id = api.post()
    for _ in range(3):
        api.publish_now(post_id)
        ig.fail_next("publish", Refused("bad", code=100))
        task(sessions)
        assert api.get(post_id)["status"] == "failed"
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("timed out"), after=True)

    work(task, sessions, clock, minutes=30)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert live_count(ig) == 1


def test_a_refusal_that_cannot_be_checked_is_not_a_failure(api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    original = ig.publish

    def publish(container):
        original(container)
        ig.fail_next("container_status", Refused("not now", code=100))
        raise Refused("bad", code=100)

    ig.publish = publish
    task.publish_due(sessions)

    assert api.get(post_id)["status"] == "outcome_unknown"


def resolve(client, headers, post_id, outcome="not_published", **extra):
    return client.post(
        f"/v1/posts/{post_id}/resolve", json={"outcome": outcome, **extra}, headers=headers
    )


def test_a_published_container_is_settled_at_once_and_its_id_looked_for(
    api, client, headers, task, sessions, ig, clock
):
    """Left in doubt until its id shows, a person who does not see it either could settle it as
    not published."""
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"), after=True)
    listing = ig.list_media
    ig.list_media = lambda max_items=None: []

    task(sessions)
    post = api.get(post_id)
    assert (post["status"], post["external_ref"]) == ("published", None)
    assert resolve(client, headers, post_id).status_code == 409

    work(task, sessions, clock, minutes=5)
    ig.list_media = listing
    work(task, sessions, clock, minutes=3)
    post = api.get(post_id)
    [live] = published(ig)
    assert (post["external_ref"], post["permalink"]) == (live.id, live.permalink)


def test_the_id_of_a_published_post_is_looked_for_during_fifteen_minutes(
    api, task, sessions, ig, clock
):
    listed = []
    ig.list_media = lambda max_items=None: listed.append(clock.now()) or []
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"), after=True)
    task(sessions)
    settled = clock.now()

    for _ in range(6 * 30):
        clock.advance(seconds=10)
        task(sessions)

    gaps = [b - a for a, b in zip(listed, listed[1:], strict=False)]
    assert len(listed) > 5
    assert min(gaps) >= timedelta(minutes=1)
    assert timedelta(minutes=12) < listed[-1] - settled < timedelta(minutes=15)


@pytest.mark.parametrize(
    ("reads_finished", "status"), [(False, "published"), (True, "outcome_unknown")]
)
def test_two_unknown_posts_alike_do_not_take_each_other_s_media(
    api, task, sessions, ig, clock, publishes, reads_finished, status
):
    """Variants of one video share their caption. Only the second went live."""
    ig.live_reads_finished = reads_finished
    lost, live = api.post(caption="Same"), api.post(caption="Same")
    api.publish_now(lost)
    clock.advance(seconds=1)
    api.publish_now(live)
    ig.fail_next("publish", Unavailable("never acted"))
    ig.fail_next("publish", Unavailable("live"), after=True)

    task(sessions)
    work(task, sessions, clock, minutes=30)

    assert (api.get(lost)["status"], api.get(lost)["external_ref"]) == ("outcome_unknown", None)
    assert (api.get(live)["status"], api.get(live)["external_ref"]) == (status, None)
    assert len(publishes) == 2
    assert live_count(ig) == 1


@pytest.mark.parametrize(
    ("type_", "product_type", "media_type"),
    [
        ("image", ProductType.FEED, "CAROUSEL_ALBUM"),
        ("reel", ProductType.FEED, "VIDEO"),
    ],
)
def test_another_kind_of_media_with_the_same_caption_is_not_the_post(
    api, task, sessions, ig, clock, type_, product_type, media_type
):
    post_id = api.post(type_, "Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    by_hand = PublishedMedia(
        id="by-hand",
        product_type=product_type,
        media_type=media_type,
        permalink=None,
        timestamp=START + timedelta(minutes=1),
        caption="Same",
    )
    listing = ig.list_media
    ig.list_media = lambda max_items=None: [*listing(max_items), by_hand]

    task(sessions)
    work(task, sessions, clock, minutes=8)

    [live] = listing()
    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == ("published", live.id)


def publish_by_hand(ig, caption, kind=ContainerKind.REELS):
    container = ig.create_container(ContainerRequest(kind, url="https://x.test/a", caption=caption))
    ig._containers[container].ready_at = ig.clock.now()
    return ig.publish(container)


@pytest.mark.parametrize(
    ("reads_finished", "status"), [(False, "published"), (True, "outcome_unknown")]
)
def test_two_media_nothing_tells_apart_prove_nothing(
    api, task, sessions, ig, clock, publishes, reads_finished, status
):
    ig.live_reads_finished = reads_finished
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("live"), after=True)
    task.publish_due(sessions)
    publish_by_hand(ig, "Same")
    publishes.clear()

    task(sessions)
    work(task, sessions, clock, minutes=20)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (status, None)
    assert publishes == []


def test_an_older_media_with_the_same_caption_is_not_the_post(api, task, sessions, ig, clock):
    older = publish_by_hand(ig, "Same")
    clock.advance(minutes=10)
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))

    task(sessions)
    work(task, sessions, clock, minutes=8)

    post = api.get(post_id)
    assert (post["status"], live_count(ig)) == ("published", 2)
    assert post["external_ref"] not in (None, older)


def test_a_media_published_much_later_is_not_the_post(api, task, sessions, ig, clock):
    post_id = api.post(caption="Same")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    ig.fail_next("publish", Unavailable("nor this time"))
    task(sessions)
    work(task, sessions, clock, minutes=40)
    publish_by_hand(ig, "Same")

    work(task, sessions, clock, minutes=60)

    assert (api.get(post_id)["status"], api.get(post_id)["external_ref"]) == (
        "outcome_unknown",
        None,
    )


def assert_too_soon(response, allowed_from):
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "too_soon"
    assert datetime.fromisoformat(response.json()["detail"]["allowed_from"]) == allowed_from


def test_not_published_waits_for_a_post_that_lands_late(
    api, client, headers, task, sessions, ig, clock
):
    post_id = api.post("image")
    api.publish_now(post_id)
    ig.lose_next_publish(lands_in=timedelta(minutes=7))
    task(sessions)  # and then another account keeps the worker busy
    allowed_from = clock.now() + timedelta(minutes=15)

    clock.advance(minutes=5, seconds=1)
    assert live_count(ig) == 0
    assert_too_soon(resolve(client, headers, post_id), allowed_from)
    clock.advance(minutes=9, seconds=58)
    assert_too_soon(resolve(client, headers, post_id), allowed_from)

    clock.advance(seconds=1)
    assert resolve(client, headers, post_id).json()["status"] == "draft"


def test_not_published_waits_again_after_a_retry_nobody_sees(
    api, client, headers, task, sessions, ig, clock
):
    """A person looks before the retry, the retry goes live, and only then they answer."""
    ig.live_reads_finished = True
    ig.list_media = lambda max_items=None: []
    post_id = api.post("image")
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    ig.fail_next("publish", Unavailable("live"), after=True)
    task(sessions)
    clock.advance(minutes=5, seconds=31)
    task(sessions)
    assert live_count(ig) == 1
    allowed_from = clock.now() + timedelta(minutes=15)

    clock.advance(minutes=5)
    assert_too_soon(resolve(client, headers, post_id), allowed_from)
    clock.advance(minutes=9, seconds=59)
    assert_too_soon(resolve(client, headers, post_id), allowed_from)


@pytest.mark.parametrize("operation", ["list_media", "container_status"])
def test_a_restriction_found_while_resolving_turns_the_switch_on(
    api, task, sessions, ig, clock, publishes, operation
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("never acted"))
    task(sessions)
    ig.fail_next(operation, AccountRestricted("restricted", code=368))

    work(task, sessions, clock, minutes=20)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1
    assert_restricted(sessions)


def test_a_restriction_found_while_checking_a_refusal_turns_the_switch_on(api, task, sessions, ig):
    post_id = api.post("image")
    api.publish_now(post_id)
    original = ig.publish

    def publish(container):
        ig.publish = original
        ig.fail_next("container_status", AccountRestricted("restricted", code=368))
        raise Refused("bad", code=100)

    ig.publish = publish
    task.publish_due(sessions)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert_restricted(sessions)


def assert_restricted(sessions):
    with sessions() as session:
        account = scope.account_of(session, "simulation")
        assert kill_switch.is_on(session, account.id)
        incident = session.scalar(
            select(ChannelIncident).where(ChannelIncident.type == "account_restricted")
        )
    assert (incident.closed_at, incident.detail) == (None, {"code": 368, "subcode": None})


def test_a_post_settled_by_hand_during_the_check_is_not_published_again(
    api, client, headers, task, sessions, ig, clock, publishes
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"))
    task(sessions)
    clock.advance(minutes=6)
    original = ig.container_status

    def status(container):
        assert resolve(client, headers, post_id, "published").status_code == 200
        return original(container)

    ig.container_status = status
    task(sessions)

    assert api.get(post_id)["status"] == "published"
    assert len(publishes) == 1


def test_no_retry_more_than_two_hours_late(api, task, sessions, ig, clock, publishes):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost before Meta acted"))
    task(sessions)

    clock.advance(hours=2, minutes=1)
    task(sessions)

    assert api.get(post_id)["status"] == "outcome_unknown"
    assert len(publishes) == 1


def test_an_unresolved_attempt_is_asked_about_less_and_less(api, task, sessions, ig, clock):
    post_id = api.post("story", "", [api.upload()])
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("timed out"))
    task(sessions)
    asked = []
    ig.container_status = lambda c: asked.append(clock.now()) or ContainerStatus.IN_PROGRESS

    for _ in range(6 * 60 * 6):  # six hours of passes
        clock.advance(seconds=10)
        task(sessions)

    gaps = [b - a for a, b in zip(asked, asked[1:], strict=False)]
    assert min(gaps) >= timedelta(minutes=1)
    assert gaps[-1] > timedelta(minutes=20)
    assert api.get(post_id)["status"] == "outcome_unknown"


# Crashes and schedule


def test_an_unexpected_exception_before_any_container_is_retried_on_the_next_passes(
    api, task, sessions, ig
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", RuntimeError("bug"))

    with pytest.raises(RuntimeError):
        task(sessions)
    assert api.get(post_id)["status"] == "publishing"

    task(sessions)
    task(sessions)

    post = api.get(post_id)
    assert post["status"] == "published"
    assert [(a["result"], a["resolved_as"]) for a in post["attempts"]] == [
        ("unknown", "not_published"),
        ("ok", None),
    ]


def test_another_process_s_attempt_is_only_dead_once_stale(api, restart, sessions, ig, clock):
    watching = restart()
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        restart()(sessions)

    clock.advance(seconds=STALE_ATTEMPT.total_seconds() - 60)
    watching(sessions)
    assert api.get(post_id)["status"] == "publishing"

    clock.advance(minutes=2)
    watching(sessions)
    assert api.get(post_id)["attempts"][0]["result"] == "unknown"


def test_a_failing_bind_does_not_publish_twice_and_the_post_ends_published(
    api, task, sessions, ig, monkeypatch
):
    post_id = api.post()
    api.publish_now(post_id)
    publishes = []
    original_publish = ig.publish
    ig.publish = lambda container: publishes.append(container) or original_publish(container)
    original_bind = worker.bind_to_published
    failures = [RuntimeError("bind failed")]

    def bind_failing_once(session, post, now):
        if failures:
            raise failures.pop()
        original_bind(session, post, now)

    monkeypatch.setattr(worker, "bind_to_published", bind_failing_once)

    with pytest.raises(RuntimeError, match="bind failed"):
        task(sessions)
    assert failures == []
    assert api.get(post_id)["status"] == "publishing"

    task(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert len(publishes) == 1
    assert (post["status"], post["external_ref"]) == ("published", live.id)


def test_settling_a_post_refuses_an_empty_media_id(api, task, client, headers, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"))
    task.publish_due(sessions)

    response = client.post(
        f"/v1/posts/{post_id}/resolve",
        json={"outcome": "published", "media_ref": ""},
        headers=headers,
    )

    assert response.status_code == 422, response.text
    assert api.get(post_id)["status"] == "outcome_unknown"


def test_an_unexpected_exception_after_going_live_is_resolved_as_published(api, task, sessions, ig):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", RuntimeError("bug"), after=True)

    with pytest.raises(RuntimeError):
        task(sessions)
    task(sessions)

    post = api.get(post_id)
    [live] = published(ig)
    assert (post["status"], post["external_ref"]) == ("published", live.id)


def schedule(client, headers, post_id, when):
    response = client.post(
        f"/v1/posts/{post_id}/schedule", json={"scheduled_for": when.isoformat()}, headers=headers
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("late", "status", "failure"),
    [
        (timedelta(hours=2), "published", None),
        (timedelta(hours=2, seconds=1), "failed", "missed_schedule"),
    ],
)
def test_a_busy_worker_publishes_up_to_two_hours_late(
    api, client, headers, task, sessions, clock, late, status, failure
):
    task(sessions)
    post_id = api.post("image")
    schedule(client, headers, post_id, START + timedelta(minutes=1))

    clock.advance(minutes=1)
    clock.advance(seconds=late.total_seconds())
    task(sessions)

    assert (api.get(post_id)["status"], api.get(post_id)["failure"]) == (status, failure)


def test_nothing_goes_out_when_preparing_it_takes_past_the_two_hours(
    api, task, sessions, ig, clock, publishes
):
    """Nor does the post that waited behind it in the same pass."""
    slow, waiting = api.post("image"), api.post("image", "Another")
    api.publish_now(slow)
    clock.advance(seconds=1)
    api.publish_now(waiting)
    original = ig.create_container

    def create_container(request):
        clock.advance(hours=2, minutes=1)
        return original(request)

    ig.create_container = create_container
    task(sessions)

    for post_id in (slow, waiting):
        post = api.get(post_id)
        assert (post["status"], post["failure"]) == ("failed", "missed_schedule")
    assert api.get(slow)["attempts"][0]["result"] == "rejected"
    assert publishes == []


def test_chained_crashes_do_not_extend_the_two_hours(api, task, restart, sessions, ig, clock):
    post_id = api.post("image")
    api.publish_now(post_id)
    for minutes in (50, 65):
        ig.fail_next("create_container", RuntimeError("worker killed"))
        crashing = restart()
        with pytest.raises(RuntimeError):
            crashing(sessions)
            crashing(sessions)
        clock.advance(minutes=minutes)
    assert len(api.get(post_id)["attempts"]) == 2
    clock.advance(minutes=6)  # 2 h 01 after its time

    restarted = restart()
    restarted(sessions)
    restarted(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "missed_schedule")
    assert datetime.fromisoformat(post["scheduled_for"]) == START


def test_a_grace_longer_than_two_hours_is_the_limit(api, sessions, ig, clock, settings, account_id):
    task = PublishTask(
        ig,
        clock,
        settings.media_dir,
        BASE_URL,
        account_id=account_id,
        grace=timedelta(hours=5),
    )
    post_id = api.post("image")
    api.publish_now(post_id)
    clock.advance(hours=4)

    task(sessions)

    assert api.get(post_id)["status"] == "published"


def test_a_credential_unreadable_beyond_the_grace_fails_the_post(api, task, sessions, ig, clock):
    post_id = api.post("image")
    api.publish_now(post_id)
    for _ in range(4):
        ig.fail_next("check_credential", CredentialUnavailable("does not decrypt"))
        task(sessions)
        clock.advance(minutes=11)

    task(sessions)

    assert (api.get(post_id)["status"], api.get(post_id)["failure"]) == (
        "failed",
        "missed_schedule",
    )


def test_missed_schedule_beyond_grace_fails(api, client, headers, restart, sessions, ig, clock):
    late = api.post()
    on_time = api.post()
    for post_id in (late, on_time):
        client.post(
            f"/v1/posts/{post_id}/schedule",
            json={"scheduled_for": "2026-10-29T13:00:00Z"},
            headers=headers,
        )
    client.patch(f"/v1/posts/{on_time}", json={}, headers=headers)
    client.post(
        f"/v1/posts/{on_time}/schedule",
        json={"scheduled_for": "2026-10-29T13:20:00Z"},
        headers=headers,
    )

    clock.advance(hours=1, minutes=31)  # the worker comes back at 13:31
    restart()(sessions)

    assert (api.get(late)["status"], api.get(late)["failure"]) == ("failed", "missed_schedule")
    assert api.get(on_time)["status"] == "published"
    assert len(published(ig)) == 1


def test_manual_resolution(api, client, headers, task, sessions, ig, clock):
    published_id, lost_id = api.post(), api.post()
    for post_id in (published_id, lost_id):
        api.publish_now(post_id)
        ig.fail_next("publish", Unavailable("502"))
    task.publish_due(sessions)
    for _ in range(2):
        ig.fail_next("container_status", Unavailable("down"))
    task.resolve(sessions)  # the resolver could not check either, so both stay unknown
    clock.advance(minutes=15)
    yes = client.post(
        f"/v1/posts/{published_id}/resolve",
        json={"outcome": "published", "media_ref": "17999"},
        headers=headers,
    )
    no = client.post(
        f"/v1/posts/{lost_id}/resolve", json={"outcome": "not_published"}, headers=headers
    )
    task(sessions)

    assert yes.status_code == 200, yes.text
    assert (yes.json()["status"], yes.json()["external_ref"]) == ("published", "17999")
    assert yes.json()["attempts"][0]["resolved_as"] == "manual"
    assert no.json()["status"] == "draft"
    assert published(ig) == []  # the worker did not touch what was settled by hand


def test_task_refuses_to_run_without_public_url(api, sessions, ig, clock, settings, account_id):
    post_id = api.post()
    api.publish_now(post_id)

    with pytest.raises(RuntimeError, match="PUBLIC_URL"):
        PublishTask(ig, clock, settings.media_dir, None, account_id=account_id)(sessions)

    assert api.get(post_id)["status"] == "scheduled"


# Files and stories


def test_files_are_purged_seven_days_after_publishing_unless_still_in_use(
    api, task, purge_task, sessions, clock, settings
):
    shared = api.upload()
    post_id = api.post("image", "One", [shared])
    only_published = api.upload(JPEG + b"x")
    other_id = api.post("image", "Two", [only_published])
    api.post("image", "Draft reusing the file", [shared])
    api.publish_now(post_id)
    api.publish_now(other_id)
    task(sessions)
    purge_task(sessions)

    clock.advance(days=6)
    task(sessions)
    purge_task(sessions)
    assert len(list(settings.media_dir.iterdir())) == 2

    clock.advance(days=1, minutes=1)
    task(sessions)
    purge_task(sessions)

    assert [p.stem for p in settings.media_dir.iterdir()] == [shared]
    with sessions() as session:
        assert session.get(Media, only_published).deleted_at is not None
        assert session.get(Media, shared).deleted_at is None
    # A published post is no longer checked against the catalog: its purged file is not an error.
    assert api.get(other_id)["status"] == "published"
    assert api.get(other_id)["errors"] == []


def test_published_stories_get_snapshots_during_their_first_day(
    api, task, sessions, ig, clock, account_id
):
    post_id = api.post("story", "", [api.upload()])
    api.publish_now(post_id)
    task(sessions)
    ref = api.get(post_id)["external_ref"]
    snapshots = SnapshotTask(ig, clock, account_id=account_id)

    def taken():
        with sessions() as session:
            return session.scalars(
                select(PostSnapshot.product_type).where(PostSnapshot.media_ref == ref)
            ).all()

    snapshots(sessions)
    clock.advance(hours=2)
    snapshots(sessions)
    assert taken() == ["STORY"]

    clock.advance(hours=4)
    snapshots(sessions)
    assert len(taken()) == 2

    for _ in range(4):
        clock.advance(hours=6)
        snapshots(sessions)
    assert len(taken()) == 4  # at 0, 6, 12 and 18 hours; nothing once the story is gone


@pytest.mark.parametrize(
    ("down", "status", "failure"),
    [
        (timedelta(minutes=90), "published", None),
        (timedelta(days=3), "failed", "missed_schedule"),
    ],
)
def test_a_crash_without_container_is_published_up_to_two_hours_late(
    api, task, restart, sessions, ig, clock, down, status, failure
):
    """Nothing went out, so past the grace window it is still due, but not days later."""
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        task(sessions)

    clock.advance(seconds=down.total_seconds())
    restarted = restart()
    restarted(sessions)
    restarted(sessions)

    assert (api.get(post_id)["status"], api.get(post_id)["failure"]) == (status, failure)


def test_a_post_that_keeps_crashing_the_worker_stops_after_three_attempts(
    api, task, sessions, ig, clock
):
    post_id = api.post()
    api.publish_now(post_id)
    for _ in range(3):
        ig.fail_next("create_container", RuntimeError("worker killed"))
        with pytest.raises(RuntimeError):
            task(sessions)
        clock.advance(minutes=1)
        task.resolve(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "too_many_attempts")
    assert len(post["attempts"]) == 3
    task(sessions)
    assert published(ig) == []


def test_stale_threshold_outlasts_the_longest_legitimate_attempt():
    assert STALE_ATTEMPT > LONGEST_ATTEMPT > timedelta(minutes=11 * 10)


def test_a_second_worker_does_not_republish_a_long_carousel_in_progress(
    api, sessions, ig, clock, settings, account_id
):
    """Slow carousel children keep worker A busy far beyond the old 15-minute threshold while
    worker B runs on the same database: B must not take A's attempt for dead."""
    slow = timedelta(minutes=9)
    ig.video_processing = slow
    items = [api.upload(MP4 + bytes([i]), "video/mp4") for i in range(4)]
    post_id = api.post("carousel", "Long carousel", items)
    api.publish_now(post_id)
    second = PublishTask(
        ig,
        clock,
        settings.media_dir,
        BASE_URL,
        account_id=account_id,
        sleep=lambda s: clock.advance(seconds=s),
    )

    # B was already running before A's attempt started (the lock prevents this in production;
    # the long threshold is the safety net), so only the threshold can protect A's attempt.
    second(sessions)

    def sleep(seconds):
        clock.advance(seconds=seconds)
        second(sessions)  # B runs on every pass while A waits on Instagram

    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account_id, sleep=sleep)(
        sessions
    )

    post = api.get(post_id)
    assert clock.now() - START > timedelta(minutes=30)  # A really ran that long
    assert post["status"] == "published"
    assert [a["result"] for a in post["attempts"]] == ["ok"]
    assert len(published(ig)) == 1


def test_an_attempt_closed_by_someone_else_is_left_alone(api, task, sessions, ig, clock):
    from jorgex_social.publishing.models import AttemptResult, PublishAttempt

    post_id = api.post()
    api.publish_now(post_id)
    original = ig.publish

    def publish_after_takeover(container):
        # Another process declared this attempt dead while the call was in flight.
        with sessions() as session, session.begin():
            session.scalar(select(PublishAttempt)).result = AttemptResult.UNKNOWN
        return original(container)

    ig.publish = publish_after_takeover
    task.publish_due(sessions)

    post = api.get(post_id)
    assert post["status"] == "publishing"  # untouched by the late answer
    assert post["attempts"][0]["result"] == "unknown"


def test_purge_keeps_failed_posts_and_drops_unused_files_after_a_week(
    api, client, headers, task, purge_task, sessions, ig, clock, settings
):
    unused = api.upload(JPEG + b"unused")
    cancelled = api.upload(JPEG + b"cancelled")
    failed = api.upload(JPEG + b"failed")
    cancelled_post = api.post("image", "Cancelled", [cancelled])
    client.post(f"/v1/posts/{cancelled_post}/cancel", headers=headers)
    failed_post = api.post("image", "Refused", [failed])
    api.publish_now(failed_post)
    ig.fail_next("publish", Refused("bad", code=100))
    task(sessions)
    assert api.get(failed_post)["status"] == "failed"

    clock.advance(days=6, hours=23)
    purge_task(sessions)
    assert len(list(settings.media_dir.iterdir())) == 3

    clock.advance(hours=2)
    purge_task(sessions)

    assert [p.stem for p in settings.media_dir.iterdir()] == [failed]
    with sessions() as session:
        assert session.get(Media, unused).deleted_at is not None
        assert session.get(Media, cancelled).deleted_at is not None


def test_stale_attempt_and_manual_resolution_revoke_public_urls(
    api, client, headers, task, sessions, ig, clock
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        task(sessions)
    with sessions() as session:
        assert session.scalar(select(Media)).url_token is not None

    task.resolve(sessions)
    with sessions() as session:
        assert session.scalar(select(Media)).url_token is None

    task(sessions)  # the first post goes out again and is done
    assert api.get(post_id)["status"] == "published"

    # Manual resolution of an attempt whose URL is still live.
    other = api.post(caption="Second")
    api.publish_now(other)
    ig.fail_next("publish", Unavailable("502"))
    task.publish_due(sessions)
    with sessions() as session, session.begin():
        from jorgex_social.publishing.media import issue_url

        for media in session.scalars(select(Media)):
            issue_url(media, clock.now())
    clock.advance(minutes=15)
    resolved = client.post(
        f"/v1/posts/{other}/resolve", json={"outcome": "not_published"}, headers=headers
    )
    assert resolved.status_code == 200, resolved.text

    item = api.get(other)["items"][0]
    with sessions() as session:
        assert session.get(Media, item).url_token is None


def test_a_restarted_worker_resolves_the_dead_attempt_at_once(
    api, task, restart, sessions, ig, clock
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", RuntimeError("worker killed"))
    with pytest.raises(RuntimeError):
        task(sessions)

    clock.advance(minutes=1)  # the process restarts with a fresh task
    restarted = restart()
    restarted(sessions)
    restarted(sessions)

    post = api.get(post_id)
    assert post["status"] == "published"
    assert [(a["result"], a["resolved_as"]) for a in post["attempts"]] == [
        ("unknown", "not_published"),
        ("ok", None),
    ]


# Kill switch, incidents and audit (build step 5)


@pytest.fixture
def switch(app, client):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "operator", {"account": "write"}, account.id)
    account_headers = {"Authorization": f"Bearer {secret}"}

    def set_switch(enabled):
        response = client.put(
            "/v1/account/kill-switch", json={"enabled": enabled}, headers=account_headers
        )
        assert response.status_code == 200, response.text

    return set_switch


@pytest.fixture
def publishes(ig):
    calls = []
    original = ig.publish

    def publish(container):
        calls.append(container)
        return original(container)

    ig.publish = publish
    return calls


def test_kill_switch_stops_containers_and_publishing(
    api, client, headers, task, sessions, clock, switch, requests, publishes
):
    late, on_time = api.post(), api.post()
    switch(True)
    for post_id, at in ((late, "2026-10-29T12:10:00Z"), (on_time, "2026-10-29T12:50:00Z")):
        client.post(f"/v1/posts/{post_id}/schedule", json={"scheduled_for": at}, headers=headers)

    clock.advance(hours=1)  # both due, the first beyond the 30-minute grace
    task(sessions)
    assert (requests, publishes) == ([], [])
    assert {api.get(late)["status"], api.get(on_time)["status"]} == {"scheduled"}

    switch(False)
    task(sessions)

    assert (api.get(late)["status"], api.get(late)["failure"]) == ("failed", "missed_schedule")
    assert api.get(on_time)["status"] == "published"


def test_kill_switch_turned_on_mid_attempt_stops_before_media_publish(
    api, sessions, ig, clock, settings, switch, publishes, account_id
):
    post_id, next_id = api.post(), api.post()
    api.publish_now(post_id)
    api.publish_now(next_id)

    def sleep(seconds):
        switch(True)  # while the video container processes
        clock.advance(seconds=seconds)

    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account_id, sleep=sleep)(
        sessions
    )

    post = api.get(post_id)
    assert publishes == []
    assert (post["status"], post["failure"]) == ("failed", "kill_switch")
    assert post["attempts"][0]["result"] == "rejected"
    assert api.get(next_id)["status"] == "scheduled"  # the next due post is not even started


def test_kill_switch_stops_the_next_container(api, sessions, ig, clock, settings, switch, requests):
    """Turned on while waiting to try again, and while a carousel is half made."""
    account = scope_id(sessions)

    def turn_on(seconds):
        switch(True)
        clock.advance(seconds=seconds)

    retried = api.post("image")
    api.publish_now(retried)
    ig.fail_next("create_container", Unavailable("503"))
    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account, sleep=turn_on)(
        sessions
    )
    assert (api.get(retried)["status"], api.get(retried)["failure"]) == ("failed", "kill_switch")
    assert len(requests) == 1

    switch(False)
    requests.clear()
    items = [api.upload(MP4 + bytes([i]), "video/mp4") for i in range(3)]
    carousel = api.post("carousel", "Three", items)
    api.publish_now(carousel)
    PublishTask(ig, clock, settings.media_dir, BASE_URL, account_id=account, sleep=turn_on)(
        sessions
    )
    assert api.get(carousel)["failure"] == "kill_switch"
    assert len(requests) == 1


def scope_id(sessions):
    with sessions() as session:
        return scope.account_of(session, "simulation").id


def test_kill_switch_holds_the_resolvers_retry(api, task, sessions, ig, clock, switch, publishes):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost before Meta acted"))
    task.publish_due(sessions)
    publishes.clear()

    switch(True)
    clock.advance(minutes=6)
    task(sessions)
    assert publishes == []
    assert api.get(post_id)["status"] == "outcome_unknown"

    switch(False)
    clock.advance(minutes=1)
    task(sessions)
    assert api.get(post_id)["status"] == "published"
    assert len(published(ig)) == 1


def test_unresolved_outcome_opens_an_incident_after_an_hour_and_closes(
    api, task, sessions, ig, clock, settings, account_id
):
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("502"), after=True)
    task.publish_due(sessions)

    def incidents():
        with sessions() as session:
            return [
                (i.type, i.closed_at is None, i.detail)
                for i in session.scalars(
                    select(ChannelIncident).where(ChannelIncident.type == "publish_unresolved")
                )
            ]

    clock.advance(minutes=59)
    watch_posts(sessions, account_id, clock.now())
    assert incidents() == []

    clock.advance(minutes=2)
    watch_posts(sessions, account_id, clock.now())
    watch_posts(sessions, account_id, clock.now())
    assert incidents() == [("publish_unresolved", True, {"post_ids": [post_id]})]

    task(sessions)  # the resolver settles it
    watch_posts(sessions, account_id, clock.now())
    assert api.get(post_id)["status"] == "published"
    assert incidents() == [("publish_unresolved", False, {"post_ids": [post_id]})]


def test_a_retry_does_not_close_the_unresolved_incident(
    api, task, sessions, ig, clock, switch, account_id
):
    ig.list_media = lambda max_items=None: []
    watcher = ConnectionTask(ig, clock, None, account_id=account_id)
    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("publish", Unavailable("lost"))
    ig.fail_next("publish", Unavailable("lost again"))
    task(sessions)
    switch(True)
    for _ in range(70):
        clock.advance(minutes=1)
        task(sessions)
        watcher(sessions)

    def unresolved():
        with sessions() as session:
            return [
                (i.closed_at, i.detail)
                for i in session.scalars(
                    select(ChannelIncident).where(ChannelIncident.type == "publish_unresolved")
                )
            ]

    assert unresolved() == [(None, {"post_ids": [post_id]})]
    switch(False)
    for _ in range(10):
        clock.advance(minutes=1)
        task(sessions)
        watcher(sessions)

    assert len(api.get(post_id)["attempts"]) == 2
    assert unresolved() == [(None, {"post_ids": [post_id]})]


def test_failed_posts_keep_an_incident_open_until_scheduled_again_or_deleted(
    app, api, client, headers, task, sessions, ig, clock, account_id
):
    watcher = ConnectionTask(ig, clock, None, account_id=account_id)
    with sessions() as session, session.begin():
        _, secret = create_token(session, "operator", {"account": "write"}, account_id)
    operator = {"Authorization": f"Bearer {secret}"}

    def incidents():
        found = client.get("/v1/account/incidents", headers=operator).json()
        return [i for i in found if i["type"] == "publish_failed"]

    def fail(post_id):
        api.publish_now(post_id)
        ig.fail_next("publish", Refused("bad", code=100))
        task(sessions)
        watcher(sessions)

    def acknowledge():
        [incident] = incidents()
        seen = client.post(f"/v1/account/incidents/{incident['id']}/acknowledge", headers=operator)
        assert seen.json()["acknowledged_at"] is not None

    first, second = api.post("image", "One"), api.post("image", "Two")
    watcher(sessions)
    assert incidents() == []

    fail(first)
    [incident] = incidents()
    assert (incident["closed_at"], incident["detail"]) == (None, {"post_ids": [first]})

    acknowledge()
    watcher(sessions)
    assert incidents()[0]["acknowledged_at"] is not None  # nothing new

    fail(second)
    [incident] = incidents()
    assert incident["acknowledged_at"] is None
    assert incident["detail"] == {"post_ids": sorted([first, second])}

    acknowledge()
    fail(second)  # the same post again: the list is the same and it is news all the same
    assert incidents()[0]["acknowledged_at"] is None

    schedule(client, headers, first, clock.now() + timedelta(days=1))
    watcher(sessions)
    assert incidents()[0]["detail"] == {"post_ids": [second]}

    assert client.delete(f"/v1/posts/{second}", headers=headers).status_code == 200
    watcher(sessions)
    assert incidents()[0]["closed_at"] is not None


def test_a_post_live_without_its_caption_stays_published_and_is_not_sent_again(
    api, task, sessions, ig, clock, account_id
):
    post_id = api.post(caption="A reel #ai")
    api.publish_now(post_id)
    task(sessions)
    ig.set_caption(api.get(post_id)["external_ref"], None)
    before = api.get(post_id)

    SnapshotTask(ig, clock, account_id=account_id)(sessions)
    clock.advance(hours=1)
    task(sessions)

    with sessions() as session:
        [incident] = session.scalars(select(ChannelIncident)).all()
    assert (incident.type, incident.detail) == ("caption_missing", {"post_ids": [post_id]})
    assert api.get(post_id) == before
    assert before["status"] == "published"
    assert len(published(ig)) == 1


def test_worker_transitions_are_audited_as_system(api, task, sessions, ig):
    from jorgex_social.account.models import AuditEntry

    published_id, refused_id = api.post(), api.post()
    api.publish_now(published_id)
    task(sessions)
    api.publish_now(refused_id)
    ig.fail_next("publish", Refused("bad", code=100))
    task(sessions)

    with sessions() as session:
        entries = session.scalars(
            select(AuditEntry).where(AuditEntry.actor_type == "system").order_by(AuditEntry.id)
        ).all()
    assert [(e.action, e.object_id, e.outcome, e.detail) for e in entries] == [
        ("post.published", published_id, "ok", None),
        ("post.failed", refused_id, "error", {"failure": "refused"}),
    ]


def test_unreadable_credential_starts_no_attempt(api, task, sessions, ig, requests):
    from jorgex_social.instagram.errors import CredentialUnavailable

    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("check_credential", CredentialUnavailable("does not decrypt"))

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["attempts"], requests) == ("scheduled", [], [])

    task(sessions)  # the right key is back
    assert api.get(post_id)["status"] == "published"


def test_credential_lost_mid_attempt_fails_the_post_without_leaving_it_stuck(
    api, task, sessions, ig, publishes
):
    from jorgex_social.instagram.errors import CredentialUnavailable

    post_id = api.post()
    api.publish_now(post_id)
    ig.fail_next("create_container", CredentialUnavailable("does not decrypt"))

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "credential_unavailable")
    assert post["attempts"][0]["result"] == "rejected"
    assert publishes == []


# Publishing ceiling


def seed_published(sessions, count, published_at, network="simulation"):
    with sessions() as session, session.begin():
        account = scope.current_account(session, network)
        session.add_all(
            Post(
                account_id=account.id,
                type="image",
                status="published",
                published_at=published_at,
                external_ref=f"seed-{i}",
                content_hash="seed",
            )
            for i in range(count)
        )


def test_at_the_ceiling_the_post_fails_without_calling_instagram(
    api, task, sessions, ig, clock, requests
):
    seed_published(sessions, 50, clock.now() - timedelta(hours=23))
    post_id = api.post()
    api.publish_now(post_id)

    task(sessions)

    post = api.get(post_id)
    assert (post["status"], post["failure"]) == ("failed", "daily_limit")
    assert post["attempts"] == []
    assert requests == []
    assert published(ig) == []


@pytest.mark.parametrize(
    ("count", "age", "network"),
    [
        (49, timedelta(hours=1), "simulation"),
        (50, timedelta(hours=24, seconds=1), "simulation"),
        (50, timedelta(hours=1), "another-network"),
    ],
)
def test_under_the_ceiling_the_post_publishes(api, task, sessions, ig, clock, count, age, network):
    seed_published(sessions, count, clock.now() - age, network)
    post_id = api.post()
    api.publish_now(post_id)

    task(sessions)

    assert api.get(post_id)["status"] == "published"
    assert len(published(ig)) == 1


def test_the_retry_waits_for_room_under_the_ceiling(api, task, sessions, ig, clock, publishes):
    seed_published(sessions, 49, clock.now() - timedelta(hours=23, minutes=10))
    waiting = api.post(caption="Waiting")
    api.publish_now(waiting)
    ig.fail_next("publish", Unavailable("never acted"))
    task(sessions)
    fiftieth = api.post(caption="Fiftieth")
    api.publish_now(fiftieth)
    task(sessions)
    assert api.get(fiftieth)["status"] == "published"

    work(task, sessions, clock, minutes=40)
    assert api.get(waiting)["status"] == "outcome_unknown"
    assert len(publishes) == 2

    work(task, sessions, clock, minutes=20)  # the others leave the 24 hours
    assert api.get(waiting)["status"] == "published"


def test_the_post_that_reaches_the_ceiling_counts_for_the_next_one(api, task, sessions, ig, clock):
    seed_published(sessions, 49, clock.now() - timedelta(hours=1))
    first, second = api.post(), api.post()
    api.publish_now(first)
    api.publish_now(second)

    task(sessions)

    assert sorted(api.get(p)["status"] for p in (first, second)) == ["failed", "published"]
    assert len(published(ig)) == 1


def test_a_post_failed_at_the_ceiling_can_be_scheduled_again(
    api, client, headers, task, sessions, ig, clock
):
    seed_published(sessions, 50, clock.now() - timedelta(hours=1))
    post_id = api.post()
    api.publish_now(post_id)
    task(sessions)

    response = client.post(
        f"/v1/posts/{post_id}/schedule",
        json={"scheduled_for": (clock.now() + timedelta(hours=24)).isoformat()},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["failure"] is None
    clock.advance(hours=24)
    task(sessions)

    assert api.get(post_id)["status"] == "published"
    assert len(published(ig)) == 1
