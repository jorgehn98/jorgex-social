from datetime import timedelta

import pytest

from jorgex_social.clock import ManualClock
from jorgex_social.instagram.errors import Refused, Unavailable
from jorgex_social.instagram.fake import ACCOUNT_ID, FakeInstagram
from jorgex_social.instagram.types import (
    ContainerKind,
    ContainerRequest,
    ContainerStatus,
    ProductType,
)

IMAGE = ContainerRequest(ContainerKind.IMAGE, url="https://x.test/a.jpg", caption="hello")
REEL = ContainerRequest(ContainerKind.REELS, url="https://x.test/a.mp4", caption="reel")
STORY = ContainerRequest(ContainerKind.STORIES, url="https://x.test/s.jpg")


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def ig(clock):
    return FakeInstagram(clock)


def publish(ig, request):
    return ig.publish(ig.create_container(request))


def test_image_is_ready_at_once_and_publishes(ig):
    container = ig.create_container(IMAGE)
    assert ig.container_status(container) == ContainerStatus.FINISHED

    media_id = ig.publish(container)

    assert ig.container_status(container) == ContainerStatus.PUBLISHED
    assert ig.media(media_id).caption == "hello"
    assert ig.media(media_id).product_type == ProductType.FEED


def test_video_processes_before_it_can_be_published(ig, clock):
    container = ig.create_container(REEL)

    assert ig.container_status(container) == ContainerStatus.IN_PROGRESS
    with pytest.raises(Refused):
        ig.publish(container)

    clock.advance(seconds=31)
    assert ig.container_status(container) == ContainerStatus.FINISHED
    assert ig.media(ig.publish(container)).product_type == ProductType.REELS


def test_container_expires_after_24_hours(ig, clock):
    container = ig.create_container(IMAGE)
    clock.advance(hours=24, seconds=1)

    assert ig.container_status(container) == ContainerStatus.EXPIRED
    with pytest.raises(Refused):
        ig.publish(container)


def test_processing_error(ig):
    container = ig.create_container(REEL)
    ig.mark_error(container)

    assert ig.container_status(container) == ContainerStatus.ERROR


def test_a_container_publishes_only_once(ig):
    container = ig.create_container(IMAGE)
    ig.publish(container)

    with pytest.raises(Refused):
        ig.publish(container)


def test_server_error_after_going_live_leaves_the_post_published(ig):
    """The 'outcome unknown' case: the caller sees a 5xx, but the post exists."""
    container = ig.create_container(IMAGE)
    ig.fail_next("publish", Unavailable("Instagram API 502"), after=True)

    with pytest.raises(Unavailable):
        ig.publish(container)

    assert ig.container_status(container) == ContainerStatus.PUBLISHED
    assert [m.caption for m in ig.list_media()] == ["hello"]


def test_a_live_container_can_keep_reading_finished(ig):
    ig.live_reads_finished = True
    container = ig.create_container(IMAGE)
    ig.publish(container)

    assert ig.container_status(container) == ContainerStatus.FINISHED
    with pytest.raises(Refused):
        ig.publish(container)
    assert len(ig.list_media()) == 1


def test_a_lost_publish_goes_live_later(ig, clock):
    container = ig.create_container(IMAGE)
    ig.lose_next_publish(lands_in=timedelta(seconds=30))
    lands_at = clock.now() + timedelta(seconds=30)
    with pytest.raises(Unavailable):
        ig.publish(container)

    assert ig.container_status(container) == ContainerStatus.FINISHED
    with pytest.raises(Refused):
        ig.publish(container)
    assert ig.list_media() == []

    clock.advance(minutes=1)
    assert [m.timestamp for m in ig.list_media()] == [lands_at]
    assert ig.container_status(container) == ContainerStatus.PUBLISHED


def test_a_live_media_can_lose_its_caption_and_get_it_back(ig):
    media_id = publish(
        ig, ContainerRequest(ContainerKind.IMAGE, url="https://x.test/a", caption="c")
    )

    ig.set_caption(media_id, None)
    assert [m.caption for m in ig.list_media()] == [None]

    ig.set_caption(media_id, "back")
    assert ig.media(media_id).caption == "back"


def test_error_before_the_call_changes_nothing(ig):
    container = ig.create_container(IMAGE)
    ig.fail_next("publish", Unavailable("connection reset"))

    with pytest.raises(Unavailable):
        ig.publish(container)

    assert ig.container_status(container) == ContainerStatus.FINISHED


def test_carousel_needs_ready_carousel_items(ig, clock):
    image = ig.create_container(
        ContainerRequest(ContainerKind.IMAGE, url="i", is_carousel_item=True)
    )
    video = ig.create_container(
        ContainerRequest(ContainerKind.VIDEO, url="v", is_carousel_item=True)
    )
    carousel = ContainerRequest(ContainerKind.CAROUSEL, children=(image, video), caption="c")

    with pytest.raises(Refused):
        ig.create_container(carousel)  # the video is still processing
    clock.advance(minutes=1)
    media = ig.media(publish(ig, carousel))

    assert media.media_type == "CAROUSEL_ALBUM"
    with pytest.raises(Refused):
        ig.publish(image)  # a carousel item is never published on its own


@pytest.mark.parametrize("children", [("1",), tuple(str(i) for i in range(21))])
def test_carousel_size(ig, children):
    with pytest.raises(Refused):
        ig.create_container(ContainerRequest(ContainerKind.CAROUSEL, children=children))


def test_stories_are_not_listed_and_their_insights_expire(ig, clock):
    story = publish(ig, STORY)
    publish(ig, IMAGE)

    assert [m.product_type for m in ig.list_media()] == [ProductType.FEED]
    assert ig.media_insights(story, ProductType.STORY)["reach"] > 0
    clock.advance(hours=25)
    with pytest.raises(Refused):
        ig.media_insights(story, ProductType.STORY)


def test_list_media_is_newest_first(ig, clock):
    first = publish(ig, IMAGE)
    clock.advance(minutes=1)
    second = publish(ig, IMAGE)

    assert [m.id for m in ig.list_media()] == [second, first]
    assert [m.id for m in ig.list_media(max_items=1)] == [second]


def test_publishing_quota(clock):
    ig = FakeInstagram(clock, quota_total=2)
    publish(ig, IMAGE)
    publish(ig, IMAGE)

    assert ig.publishing_limit().quota_usage == 2
    with pytest.raises(Refused):
        publish(ig, IMAGE)
    clock.advance(hours=24, seconds=1)
    publish(ig, IMAGE)


def test_account_insights_window(ig, clock):
    now = clock.now()

    assert ig.account_insights(now - timedelta(days=7), now)["reach"] > 0
    with pytest.raises(ValueError):
        ig.account_insights(now - timedelta(days=31), now)


def test_video_container_outside_a_carousel_is_refused(ig):
    with pytest.raises(Refused):
        ig.create_container(ContainerRequest(ContainerKind.VIDEO, url="v"))


def test_insights_must_match_the_product_type(ig):
    image = publish(ig, IMAGE)

    with pytest.raises(Refused):
        ig.media_insights(image, ProductType.REELS)


def test_fail_next_rejects_unknown_operations(ig):
    with pytest.raises(ValueError):
        ig.fail_next("pubilsh", Unavailable("typo"))


# Credential


def test_untracked_credential_never_expires(ig, clock):
    clock.advance(days=400)

    assert ig.account().username


def test_renewal_follows_metas_rules(clock):
    from jorgex_social.instagram.errors import AuthError

    ig = FakeInstagram(clock, credential_issued_at=clock.now())

    with pytest.raises(Refused, match="24 hours"):
        ig.refresh_token()

    clock.advance(hours=25)
    renewal = ig.refresh_token()
    assert renewal.expires_in == timedelta(days=60)

    clock.advance(days=60)
    with pytest.raises(AuthError):
        ig.refresh_token()
    with pytest.raises(AuthError):
        ig.account()


def test_revoked_credential_fails_every_call(ig):
    from jorgex_social.instagram.errors import AuthError

    ig.revoke()

    with pytest.raises(AuthError):
        ig.account()
    with pytest.raises(AuthError):
        ig.create_container(IMAGE)


PERSON = "17900000000000042"


def test_one_private_reply_per_comment_within_seven_days(ig, clock):
    media = publish(ig, IMAGE)
    first, second = ig.add_comment(media, "a"), ig.add_comment(media, "b", author_id=PERSON)

    ig.reply_private(first, "hi")
    with pytest.raises(Refused, match="one private reply"):
        ig.reply_private(first, "again")
    clock.advance(days=7, seconds=1)
    with pytest.raises(Refused, match="7 days"):
        ig.reply_private(second, "late")

    assert [target for _, target, _ in ig.sent] == [first]


def test_a_private_reply_opens_a_conversation_with_the_author(ig):
    comment = ig.add_comment(publish(ig, IMAGE), "a", author_id=PERSON)

    ig.reply_private(comment, "hi")

    [conversation] = ig.list_conversations()
    [message] = ig.list_messages(conversation.id)
    assert (message.sender_id, message.text) == (ACCOUNT_ID, "hi")


def test_messages_need_the_24_hour_window_and_fit_in_1000_bytes(ig, clock):
    with pytest.raises(Refused, match="window"):
        ig.send_message(PERSON, "first")  # the account cannot start a conversation
    ig.add_message(PERSON, "hello")
    with pytest.raises(Refused, match="1000 bytes"):
        ig.send_message(PERSON, "é" * 501)

    ig.send_message(PERSON, "hi")
    clock.advance(hours=24, seconds=1)
    with pytest.raises(Refused, match="window"):
        ig.send_message(PERSON, "late")

    assert ig.sent == [("send_message", PERSON, "hi")]


def test_only_the_20_most_recent_messages_are_readable(ig, clock):
    for n in range(25):
        ig.add_message(PERSON, f"m{n}")
        clock.advance(seconds=1)

    [conversation] = ig.list_conversations()
    messages = ig.list_messages(conversation.id)

    assert [m.text for m in messages] == [f"m{n}" for n in range(24, 4, -1)]
    assert ig.list_conversations(since=clock.now()) == []


def test_public_replies_fit_in_2200_characters(ig):
    comment = ig.add_comment(publish(ig, IMAGE), "a")

    with pytest.raises(Refused):
        ig.reply_public(comment, "x" * 2201)
    with pytest.raises(Refused, match="unknown comment"):
        ig.reply_public("nope", "x")
    ig.reply_public(comment, "x" * 2200)
