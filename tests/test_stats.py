from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from jorgex_social.access.tokens import create_token
from jorgex_social.account import scope
from jorgex_social.account.models import ChannelIncident, Connection
from jorgex_social.clock import ManualClock
from jorgex_social.instagram.client import InstagramClient
from jorgex_social.instagram.errors import (
    AccountRestricted,
    AuthError,
    RateLimited,
    Refused,
    Unavailable,
)
from jorgex_social.instagram.fake import FakeInstagram
from jorgex_social.instagram.types import ContainerKind, ContainerRequest
from jorgex_social.publishing.models import Post
from jorgex_social.stats.models import AccountSnapshot, PostSnapshot
from jorgex_social.stats.snapshots import (
    BACKFILL_DAYS,
    RECENT_MEDIA_KEPT,
    SnapshotTask,
    closed_days,
)

START = datetime(2026, 10, 29, 12, tzinfo=UTC)
IMAGE = ContainerRequest(ContainerKind.IMAGE, url="https://x.test/a.jpg", caption="c")
REEL = ContainerRequest(ContainerKind.REELS, url="https://x.test/a.mp4", caption="r")


@pytest.fixture
def clock():
    return ManualClock(START)


@pytest.fixture
def ig(clock):
    return FakeInstagram(clock)


@pytest.fixture
def sessions(app):
    return app.state.sessionmaker


def publish(ig, clock, request):
    container = ig.create_container(request)
    clock.advance(minutes=1)
    return ig.publish(container)


def count(sessions, model):
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(model))


def test_closed_days_end_at_least_48_hours_ago():
    days = closed_days(START)

    assert len(days) == BACKFILL_DAYS
    assert days[-1] == (datetime(2026, 10, 26, tzinfo=UTC), datetime(2026, 10, 27, tzinfo=UTC))
    assert all(end - start == timedelta(days=1) for start, end in days)


def test_first_sweep_backfills_account_and_snapshots_every_media(sessions, ig, clock, account_id):
    image = publish(ig, clock, IMAGE)
    reel = publish(ig, clock, REEL)

    SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, AccountSnapshot) == BACKFILL_DAYS
    with sessions() as session:
        rows = {r.media_ref: r for r in session.scalars(select(PostSnapshot))}
    assert set(rows) == {image, reel}
    assert rows[reel].product_type == "REELS"
    assert "ig_reels_avg_watch_time" in rows[reel].metrics


def test_sweeps_at_most_hourly_and_only_what_is_due(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    task = SnapshotTask(ig, clock, account_id=account_id)
    task(sessions)

    clock.advance(minutes=30)
    task(sessions)
    assert count(sessions, PostSnapshot) == 1

    clock.advance(hours=2)
    task(sessions)
    assert count(sessions, PostSnapshot) == 1  # recent media: daily

    clock.advance(days=1)
    task(sessions)
    assert count(sessions, PostSnapshot) == 2
    assert count(sessions, AccountSnapshot) == BACKFILL_DAYS + 1  # one more closed day


def test_old_media_are_sampled_weekly(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    clock.advance(days=40)
    task = SnapshotTask(ig, clock, account_id=account_id)
    task(sessions)

    clock.advance(days=2)
    task(sessions)
    assert count(sessions, PostSnapshot) == 1

    clock.advance(days=5)
    task(sessions)
    assert count(sessions, PostSnapshot) == 2


def test_one_failing_media_does_not_stop_the_others(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    publish(ig, clock, IMAGE)
    ig.fail_next("media_insights", Refused("deleted", code=100))

    SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, PostSnapshot) == 1


def test_invalid_credential_stops_the_sweep(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    ig.fail_next("account", AuthError("expired", code=190))

    with pytest.raises(AuthError):
        SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, PostSnapshot) == 0


def auth(app, **grants):
    with app.state.sessionmaker() as session, session.begin():
        account = scope.current_account(session, app.state.network)
        _, secret = create_token(session, "agent", grants, account.id)
    return {"Authorization": f"Bearer {secret}"}


def test_api_requires_stats_read(app, client):
    headers = auth(app, posts="write")
    assert client.get("/v1/stats/media", headers=headers).status_code == 403
    assert client.get("/v1/instagram-media", headers=headers).status_code == 403


def test_api_returns_history(app, client, sessions, ig, clock, account_id):
    media_id = publish(ig, clock, IMAGE)
    task = SnapshotTask(ig, clock, account_id=account_id)
    task(sessions)
    clock.advance(days=1, hours=1)
    task(sessions)
    headers = auth(app, stats="read")

    latest = client.get("/v1/stats/media", headers=headers).json()
    history = client.get(f"/v1/stats/media/{media_id}", headers=headers).json()
    account = client.get(
        "/v1/stats/account",
        params={"since": "2026-10-25T00:00:00Z"},
        headers=headers,
    ).json()

    assert [m["media_ref"] for m in latest] == [media_id]
    assert len(history) == 2
    assert history[0]["taken_at"] > history[1]["taken_at"]
    assert [a["period_start"][:10] for a in account] == ["2026-10-27", "2026-10-26", "2026-10-25"]


def test_recent_media_is_empty_until_the_worker_lists_it(app, client):
    response = client.get("/v1/instagram-media", headers=auth(app, stats="read"))

    assert response.json() == {"fetched_at": None, "items": []}


def test_each_sweep_replaces_the_recent_media(app, client, sessions, ig, clock, account_id):
    oldest = publish(ig, clock, IMAGE)
    task = SnapshotTask(ig, clock, account_id=account_id)
    task(sessions)
    headers = auth(app, stats="read")
    first = client.get("/v1/instagram-media", headers=headers).json()

    newer = [publish(ig, clock, REEL) for _ in range(RECENT_MEDIA_KEPT)]
    clock.advance(hours=1)
    task(sessions)
    second = client.get("/v1/instagram-media", headers=headers).json()

    assert first["fetched_at"] == "2026-10-29T12:01:00Z"
    assert [m["id"] for m in first["items"]] == [oldest]
    assert first["items"][0]["product_type"] == "FEED"
    assert set(first["items"][0]) == {"id", "product_type", "media_type", "permalink", "timestamp"}
    # Only the newest are kept, newest first: the oldest one is gone, not accumulated.
    assert [m["id"] for m in second["items"]] == newer[::-1]
    assert second["fetched_at"] > first["fetched_at"]


def test_a_failing_store_of_recent_media_does_not_stop_the_sweep(
    sessions, ig, clock, caplog, account_id
):
    publish(ig, clock, IMAGE)
    with sessions() as session, session.begin():
        session.execute(text("DROP TABLE recent_media"))

    SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, PostSnapshot) == 1
    assert "could not store the recent media" in caplog.text


def test_api_rejects_dates_without_timezone(app, client):
    response = client.get(
        "/v1/stats/account",
        params={"since": "2026-10-25T00:00:00"},
        headers=auth(app, stats="read"),
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    "stop", [RateLimited("slow down", code=4), AccountRestricted("no", code=4, subcode=2207051)]
)
def test_rate_limit_or_restriction_stops_the_sweep_and_keeps_what_was_saved(
    sessions, ig, clock, stop, account_id
):
    for _ in range(3):
        publish(ig, clock, IMAGE)
    ig.fail_next("media_insights", Refused("first fails", code=100))
    ig.fail_next("media_insights", stop)

    with pytest.raises(type(stop)):
        SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, AccountSnapshot) == BACKFILL_DAYS
    assert count(sessions, PostSnapshot) == 0


def test_a_gap_is_filled_without_duplicates(sessions, ig, clock, account_id):
    task = SnapshotTask(ig, clock, account_id=account_id)
    task(sessions)

    clock.advance(days=10)
    task(sessions)

    with sessions() as session:
        starts = session.scalars(select(AccountSnapshot.period_start)).all()
    assert len(starts) == len(set(starts)) == BACKFILL_DAYS + 10


def test_media_older_than_two_years_are_skipped(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    clock.advance(days=731)

    SnapshotTask(ig, clock, account_id=account_id)(sessions)

    assert count(sessions, PostSnapshot) == 0


def test_a_failing_media_waits_a_day_before_retrying(sessions, ig, clock, account_id):
    publish(ig, clock, IMAGE)
    task = SnapshotTask(ig, clock, account_id=account_id)
    ig.fail_next("media_insights", Refused("temporary", code=100))
    task(sessions)

    clock.advance(hours=2)
    ig.fail_next("media_insights", Refused("would fail again", code=100))
    task(sessions)  # skipped: still backing off, so the queued failure is not consumed

    clock.advance(days=1)
    task(sessions)
    assert count(sessions, PostSnapshot) == 0  # consumed the queued failure now
    clock.advance(days=1, hours=1)
    task(sessions)
    assert count(sessions, PostSnapshot) == 1


def test_simulated_rows_never_show_as_real(settings, sessions, ig, clock, account_id):
    from fastapi.testclient import TestClient

    from jorgex_social.api import create_app
    from jorgex_social.config import Settings

    publish(ig, clock, IMAGE)
    SnapshotTask(ig, clock, account_id=account_id)(sessions)
    real = create_app(Settings(database_path=settings.database_path, simulation=False))

    response = TestClient(real).get("/v1/stats/media", headers=auth(real, stats="read"))

    assert response.json() == []


def test_media_list_pages_with_offset(app, client, sessions, ig, clock, account_id):
    ids = [publish(ig, clock, IMAGE) for _ in range(3)]
    SnapshotTask(ig, clock, account_id=account_id)(sessions)
    headers = auth(app, stats="read")

    page = client.get("/v1/stats/media", params={"limit": 2, "offset": 2}, headers=headers)

    assert [m["media_ref"] for m in page.json()] == [ids[0]]


# Posts Instagram published without the caption that was sent


def add_post(sessions, account_id, media_ref, *, caption="Our caption", type_="image"):
    with sessions() as session, session.begin():
        post = Post(
            account_id=account_id,
            type=type_,
            status="published",
            caption=caption,
            external_ref=media_ref,
            published_at=START,
            content_hash="h",
        )
        session.add(post)
        session.flush()
        return post.id


@pytest.fixture
def bare_post(sessions, ig, clock, account_id):
    """Publishes a post that ends up live without its caption; returns its id and its media's."""

    def publish_bare(**fields):
        media_ref = publish(ig, clock, IMAGE)
        ig.set_caption(media_ref, None)
        return add_post(sessions, account_id, media_ref, **fields), media_ref

    return publish_bare


@pytest.fixture
def sweep(sessions, ig, clock, account_id):
    """One hourly sweep, an hour after the previous one."""
    task = SnapshotTask(ig, clock, account_id=account_id)

    def run():
        clock.advance(hours=1)
        task(sessions)

    return run


def caption_incidents(sessions):
    """(account, open, detail) of each one, oldest first."""
    with sessions() as session:
        found = session.scalars(
            select(ChannelIncident)
            .where(ChannelIncident.type == "caption_missing")
            .order_by(ChannelIncident.id)
        )
        return [(i.account_id, i.closed_at is None, i.detail) for i in found]


def acknowledge(sessions, now):
    with sessions() as session, session.begin():
        session.scalars(select(ChannelIncident)).one().acknowledged_at = now


def acknowledged(sessions):
    with sessions() as session:
        return session.scalars(select(ChannelIncident)).one().acknowledged_at is not None


@pytest.mark.parametrize("live", [None, "", " \n"])
def test_a_post_live_without_its_caption_opens_an_incident_until_it_is_back(
    sessions, ig, bare_post, sweep, account_id, live
):
    post_id, media_ref = bare_post()
    ig.set_caption(media_ref, live)

    sweep()
    sweep()  # no metrics are due this time: the listing alone is enough
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]

    ig.set_caption(media_ref, "Typed again in the app")
    sweep()
    assert caption_incidents(sessions) == [(account_id, False, {"post_ids": [post_id]})]


def test_a_caption_lost_after_the_metrics_were_taken_is_still_noticed(
    sessions, ig, clock, sweep, account_id
):
    media_ref = publish(ig, clock, IMAGE)
    post_id = add_post(sessions, account_id, media_ref)
    sweep()
    assert caption_incidents(sessions) == []

    ig.set_caption(media_ref, None)
    sweep()

    assert count(sessions, PostSnapshot) == 1  # nothing was due
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]


def test_only_a_listed_post_that_had_a_caption_to_lose_opens_the_incident(
    sessions, ig, clock, bare_post, sweep, account_id
):
    add_post(sessions, account_id, publish(ig, clock, IMAGE), caption="Not the live one")
    bare_post(caption=" \n")
    story = ContainerRequest(ContainerKind.STORIES, url="https://x.test/s.jpg")
    add_post(sessions, account_id, publish(ig, clock, story), type_="story")
    ig.set_caption(publish(ig, clock, IMAGE), None)  # published by hand: no post of ours
    add_post(sessions, account_id, "17000000000009999")  # deleted, or a trial reel not listed
    add_post(sessions, account_id, None)  # confirmed without its id

    sweep()

    assert caption_incidents(sessions) == []


def test_the_missing_caption_incident_closes_after_30_days(
    sessions, clock, bare_post, sweep, account_id
):
    post_id, _ = bare_post()
    clock.advance(days=29, hours=22)
    sweep()
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]

    sweep()

    assert caption_incidents(sessions) == [(account_id, False, {"post_ids": [post_id]})]


def test_another_post_without_caption_clears_the_acknowledgement(
    sessions, ig, clock, bare_post, sweep, account_id
):
    first, first_ref = bare_post()
    sweep()
    acknowledge(sessions, clock.now())
    sweep()
    assert acknowledged(sessions)  # the same post again is not news

    second, _ = bare_post()
    sweep()
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [first, second]})]
    assert not acknowledged(sessions)

    acknowledge(sessions, clock.now())
    ig.set_caption(first_ref, "Back")
    sweep()
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [second]})]
    assert acknowledged(sessions)  # one fewer is not news either


def test_a_failed_listing_neither_opens_nor_closes_the_missing_caption_incident(
    sessions, ig, bare_post, sweep, account_id
):
    post_id, media_ref = bare_post()
    ig.fail_next("list_media", Unavailable("502"))
    sweep()
    assert caption_incidents(sessions) == []

    sweep()
    ig.set_caption(media_ref, "Back")
    ig.fail_next("list_media", Unavailable("502"))
    sweep()

    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]


def test_a_sweep_that_stops_later_keeps_the_missing_caption_incident(
    sessions, ig, bare_post, sweep, account_id
):
    post_id, _ = bare_post()
    ig.fail_next("media_insights", RateLimited("slow down", code=4))

    with pytest.raises(RateLimited):
        sweep()

    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]


def test_a_failing_caption_check_does_not_stop_the_sweep(sessions, bare_post, sweep, caplog):
    bare_post()
    with sessions() as session, session.begin():
        session.execute(text("DROP TABLE channel_incidents"))

    sweep()

    assert count(sessions, PostSnapshot) == 1
    assert "could not check the live captions" in caplog.text
    assert "Our caption" not in caplog.text


def test_a_missing_caption_is_only_its_own_accounts(
    sessions, ig, clock, bare_post, sweep, account_id
):
    with sessions() as session, session.begin():
        other = Connection(network="simulation", external_account_id="2", username="other")
        session.add(other)
        session.flush()
        other_id = other.id
    post_id, media_ref = bare_post()
    other_post = add_post(sessions, other_id, media_ref)

    sweep()
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]

    other_ig = FakeInstagram(clock, account_id="2")
    other_ig.list_media = ig.list_media
    SnapshotTask(other_ig, clock, account_id=other_id)(sessions)
    ig.set_caption(media_ref, "Back")
    sweep()

    assert caption_incidents(sessions) == [
        (account_id, False, {"post_ids": [post_id]}),
        (other_id, True, {"post_ids": [other_post]}),
    ]


@pytest.mark.parametrize("answer", [b"", b'{"data": [], "paging": {"next": "n"}}'])
def test_an_incomplete_listing_keeps_the_missing_caption_incident_and_its_acknowledgement(
    sessions, ig, clock, bare_post, sweep, account_id, answer
):
    post_id, _ = bare_post()
    sweep()
    acknowledge(sessions, clock.now())
    listing = ig.list_media

    ig.list_media = InstagramClient("t", "1", transport=lambda *_: (200, answer)).list_media
    sweep()
    ig.list_media = listing
    sweep()

    # The same incident all along: closing it would have opened a second one, not acknowledged.
    assert caption_incidents(sessions) == [(account_id, True, {"post_ids": [post_id]})]
    assert acknowledged(sessions)
