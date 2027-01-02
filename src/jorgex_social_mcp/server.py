"""MCP server over stdio that turns each tool into one call to the jorgex-social REST API.

It adds no capability and no rule: the API decides everything and checks the token's permissions
on every call. Tools are registered only for the groups the token can use, as a convenience for
the agent, not as security.
"""

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from jorgex_social_mcp.client import Api, ApiError, check_token, check_url, segment

# By extension, so the API gets a Content-Type it accepts; the server re-checks the signature.
UPLOAD_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
# Plain strings, not enums: the API validates them, and its catalog is the only list to keep.
PostType = Annotated[
    str, Field(description="Post type: one of the keys of get_catalog's post_types.")
]
CLEARABLE = Literal["cover_media_id", "thumb_offset_ms", "trial", "source_ref"]
Trial = Annotated[
    str | None,
    Field(
        description="Reels only: publish as a trial reel, shown only to non-followers at first. "
        "manual: it stays a trial until the operator shares it with followers in the Instagram "
        "app. auto: Instagram shares it with followers if it performs well. Several variants of "
        "one video must be manual: auto judges each reel alone and can share more than one."
    ),
]
AiGenerated = Annotated[
    bool | None,
    Field(
        description="Instagram's AI info label: true when the photo or video was made or "
        "realistically altered with AI; ask the operator when unsure. Not for a caption written "
        "with AI. Stories cannot carry it yet. It is part of content_hash."
    ),
]
Channel = Annotated[
    str, Field(description="comment (top-level comments on posts) or message (direct messages).")
]
RuleId = Annotated[str, Field(description="Rule id, as returned by create_rule or list_rules.")]
RuleContent = Annotated[
    dict[str, Any],
    Field(
        description="keywords (list, required), exclude (list), match (word, contains or "
        "exact; default word), public_replies (comment rules only) and private_replies (the "
        "private reply to a comment, or the answer to a message): lists of variants, one picked "
        "at random. public_replies needs at least 5 variants and private_replies at least 3, "
        "that differ in more than case, accents or spacing, or none at all. Matching ignores "
        "case and accents. The API validates it and says what is wrong."
    ),
]
ConversationId = Annotated[
    str, Field(description="Conversation id, as returned by list_conversations or list_events.")
]

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
# Cannot be undone, but touches only this service.
DELETE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
# Acts on the real Instagram account unless the service runs in simulation, or, for resolve_post,
# decides whether a post may be published to it again.
ON_ACCOUNT = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

_RANK = {"deny": 0, "read": 1, "write": 2}
# The level of a tool any valid token may call, whatever its permissions.
ANY = "any"

# What cannot be undone, first, and then what no single tool description says: the order of the
# flows, what touches the real account and the errors any tool can give. Everything else goes in
# the description of the tool it governs: Claude Code cuts instructions, and the description of a
# tool that loads upfront, at 4,096 characters (tests check both). A backticked identifier here
# is always a tool name (tests check it), so the guide never points at a tool the server does not
# have.
_INSTRUCTIONS = """\
jorgex-social publishes to and answers on the operator's own Instagram accounts: posts (prepare, \
schedule, publish), automatic replies to comments and direct messages, and stored statistics. \
Each tool's description holds the rules of that tool: read it before calling it.

Never do these; the harm cannot be undone:
- outcome_unknown means Instagram may already have published the post. Never schedule it again to \
retry: it could publish twice. Never resolve not_published without a human checking the account \
in Instagram: absence from `list_instagram_media` proves nothing. `resolve_post` says when you \
may settle it as published yourself; otherwise leave the post as it is and report its \
publish_unresolved incident.
- Always pass expected_hash, the content_hash you reviewed, to `publish_now` and `schedule_post`.
- Never retry `publish_now` or `schedule_post` blindly after an error or no answer: check the \
post with `get_post` first.
- The kill switch turns on by itself when Instagram restricts the account (account_restricted \
incident). Never turn it off with `set_kill_switch` on your own after that: a human must first \
check Account Status in the Instagram app. Calls that succeed prove nothing. Never turn it off \
after a restored backup either (`audit_log`: kill_switch.on, cause restored) unless a human asks.
- Never `resume_conversation` a paused_forever conversation unless a human asks: it lifts that \
person's opt-out.

Start with `get_token`, to see what this token may do and the one account it works on, and \
`get_account`. The installation may serve several of the operator's own accounts; this token sees \
only that one, and there is no account parameter. With simulation false, `publish_now`, \
`schedule_post` (at its time), `activate_rule` and turning the kill switch off act on the real \
account, and a publication cannot be undone from here. With simulation true nothing reaches \
Instagram.

Publishing:
1. `get_catalog`: post types, item and caption limits, accepted files.
2. {upload}
3. `create_post` with the media ids and an idempotency_key. Fix its errors with `update_post`; \
content edits change content_hash, so review the one it returns.
4. Review the post (`get_post`), then `schedule_post` for a future time or `publish_now`.
5. Follow it with `get_post`, which says what each status and failure (missed_schedule, \
daily_limit, kill_switch) asks of you.

Replies: `create_rule` makes an inactive rule, `test_rules` shows what it would match and send, \
`activate_rule` makes it answer. For a post that is not out yet: `create_post`, `create_rule` \
with its post_id, `activate_rule`, `schedule_post`, in that order. `list_deliveries` shows what \
was sent or why not.

Open incidents (`list_incidents`) need a human: report them. publish_failed only says which posts \
failed: `get_post` says what each one asks of you.

Lists are newest first unless said otherwise. Pass limit explicitly and page with offset until a \
page comes back shorter than limit; tools without offset say how to page.

Errors are JSON with a stable code and the HTTP status; act on the code:
- invalid_token: missing, unknown or revoked; stop. forbidden: this token lacks the group or \
level named; do not retry, tell the operator.
- not_found: wrong id, or already deleted. invalid_state: its status does not allow it (for a \
post, the error lists status and allowed).
- unreachable, or a 5xx status: retry later, then report it, except as said above for publishing.
- Others: fix what the message, detail or errors say; the tool's description explains its own \
codes.
"""

LOCAL_UPLOAD = "`upload_media` with the absolute path of each file; it returns the media id."

CSS_SETTINGS_ONLY = (
    "CSS is only editable by the operator in Settings: ask them to paste it there, and do not try "
    "to work around this."
)


def instructions(upload: str) -> str:
    """The server's MCP instructions. Local and remote servers differ only in how files are
    uploaded, which `upload` describes."""
    return _INSTRUCTIONS.format(upload=upload)


Limit = Annotated[int | None, Field(description="Maximum number of results.")]
Offset = Annotated[int | None, Field(description="Results to skip, for paging.")]
PostId = Annotated[str, Field(description="Post id, as returned by create_post or list_posts.")]
ExpectedHash = Annotated[
    str | None,
    Field(
        description="The content_hash you reviewed; always pass it. The API refuses with "
        "content_changed if the post changed since."
    ),
]


def _local_error(code: str, message: str) -> ToolError:
    return ToolError(json.dumps({"status": None, "code": code, "message": message}))


def tool_definitions(api: Api) -> list[tuple[str, str, Callable[..., str], ToolAnnotations]]:
    """(group, level, tool, annotations). The docstring of each tool is what the agent reads.
    The service's remote MCP (jorgex_social/remote_mcp) registers these same definitions."""

    def call(method: str, path: str, *ids: str, **kwargs) -> str:
        """`path` takes each id in a `{}`, escaped."""
        # One JSON text block, as the API answered: the SDK would turn a list into one block per
        # item, and an empty list into no content at all.
        try:
            return json.dumps(api.request(method, path.format(*map(segment, ids)), **kwargs))
        except ApiError as exc:
            # As it came from the API: the agent decides by `code`.
            raise ToolError(exc.args[0]) from None

    limits: dict[str, int] = {}

    def upload_limit() -> int:
        # From the catalog, so it follows the server; it does not change while the server runs.
        if "max_bytes" not in limits:
            limits["max_bytes"] = json.loads(call("GET", "/v1/catalog"))["upload"]["max_bytes"]
        return limits["max_bytes"]

    # access

    def get_token() -> str:
        """The account this token works on and what it may do. `account.id` is the account's id on
        the network (the same one `get_account` reports, null until it is connected),
        `account.connection_id` the id this installation gives it, with its username and network.
        `permissions` gives the level of each group (posts, scheduling, stats, account, rules,
        events): deny, read or write. Call it first; a tool whose group is not granted at its level
        fails with forbidden, and a token of the other mode (simulation against a real service, or
        the other way round) fails with account_in_other_mode.

        Every tool acts on that account alone: posts, media, rules, events, statistics, incidents,
        the audit log and the kill switch are that account's. The installation may serve several of
        the operator's own accounts; no other one is reachable with this token, and an id of another
        account answers not_found or unknown_media, exactly as a made-up one does. For another
        account, the operator gives you another token with its own permissions.
        """
        return call("GET", "/v1/token")

    # posts

    def get_catalog() -> str:
        """Limits per post type (items, media types, caption) and accepted uploads, as the server
        enforces them. Read before preparing a post. The catalog belongs to the installation: every
        account accepts the same types and limits."""
        return call("GET", "/v1/catalog")

    def list_posts(
        status: Annotated[
            str | None,
            Field(
                description="Only posts in this status: draft, scheduled, publishing, published, "
                "failed, outcome_unknown or cancelled."
            ),
        ] = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """Posts, newest first, each with its content_hash and catalog errors and warnings. Only
        drafts, scheduled and failed posts are checked; the others always show none."""
        return call("GET", "/v1/posts", query={"status": status, "limit": limit, "offset": offset})

    def get_post(post_id: PostId) -> str:
        """One post with its publish attempts. Catalog errors and warnings are only worked out for
        drafts, scheduled and failed posts.

        What its status asks of you:
        - scheduled or publishing: wait.
        - published: done; permalink may be null. external_ref too: Instagram confirmed the post
          without giving its id, and the service fills it if it finds the post in the listing in the
          next 15 minutes. It stays null for a story.
        - failed: see failure, and schedule it again once its cause is fixed. To change it, create a
          new post.
        - outcome_unknown: the service cannot tell whether Instagram published the post and keeps
          checking: it looks for the post in the account's listing and, after five minutes, may
          publish the same container again, once, if Instagram still has it ready. After an hour it
          opens a publish_unresolved incident. Never schedule it again to retry: it could publish
          twice. See resolve_post. An attempt resolved_as not_published with another attempt after
          it on the same container_ref proves nothing: it only means the container was tried again.

        Some values of failure:
        - missed_schedule: its time passed by more than the grace window with the worker down, the
          kill switch on or the credential unreadable, or by more than two hours (or the grace
          window, if longer) for any reason, preparing its media included. A post delayed only
          because the worker was busy goes out late within that limit. Schedule it again.
        - daily_limit: 50 posts were already published in the last 24 hours, so it failed without
          reaching Instagram. Schedule it again for later.
        - kill_switch: its containers were being made when the kill switch turned on. Schedule it
          again.
        """
        return call("GET", "/v1/posts/{}", post_id)

    def upload_media(
        path: Annotated[
            str, Field(description="Absolute path of a local .jpg, .jpeg, .mp4 or .mov file.")
        ],
    ) -> str:
        """Upload one local file to the service and return its media id, to use in create_post or
        update_post. Reads only that file and sends it unchanged; the server checks its real type
        from the content. Uploaded media are not published by themselves, and unused ones are purged
        after a while.

        invalid_path, not_a_file and file_error mean the path cannot be read. too_large: the file is
        over the catalog's max_bytes. unsupported_media_type: it is not JPEG, MP4 or MOV.
        """
        file = Path(path)
        if not file.is_absolute():
            raise _local_error("invalid_path", "The path must be absolute.")
        content_type = UPLOAD_CONTENT_TYPES.get(file.suffix.lower())
        if content_type is None:
            raise _local_error(
                "unsupported_media_type",
                f"Extension must be one of {', '.join(sorted(UPLOAD_CONTENT_TYPES))}.",
            )
        # A directory, FIFO or device is not an upload, and opening a FIFO would block.
        if not file.is_file():
            raise _local_error("not_a_file", f"Not a regular file: {path}")
        try:
            with file.open("rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                # Checked here because the server refuses an oversized upload as soon as it reads
                # Content-Length, and the client, still sending, only sees a broken connection.
                limit = upload_limit()
                if size > limit:
                    raise _local_error("too_large", f"Uploads are limited to {limit} bytes.")
                return call("POST", "/v1/media", raw=(fh, content_type, size))
        except OSError as exc:
            raise _local_error("file_error", f"{exc.strerror or exc}: {path}") from None

    def create_post(
        type: PostType,
        items: Annotated[list[str], Field(description="Media ids, in order.")],
        caption: str = "",
        cover_media_id: Annotated[
            str | None, Field(description="Media id of the cover image, where the type allows.")
        ] = None,
        thumb_offset_ms: Annotated[
            int | None, Field(description="Video frame used as thumbnail, in milliseconds.")
        ] = None,
        trial: Trial = None,
        ai_generated: AiGenerated = None,
        source_ref: Annotated[
            str | None, Field(description="Your own reference for this post.")
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                description="Recommended: sending the same key again returns the post created "
                "first instead of a second one. It is unique within the account, so another "
                "account may use the same one."
            ),
        ] = None,
    ) -> str:
        """Create a draft. Returns it with its content_hash and the catalog errors and warnings; a
        draft with errors is kept but cannot be scheduled. Does not schedule or publish.
        unknown_media: those media ids do not exist (unused uploads are purged); upload the files
        again.

        Do not write a caption that requires following, liking or commenting to receive promised
        content: Meta's spam policy lists engagement gating.

        To compare variants of one video, publish each as a separate reel with trial manual, compare
        them with media_stats and media_history, and tell the operator which one does best: only the
        operator can share it with followers, in the Instagram app. With trial auto, several
        near-identical reels could reach followers.
        """
        body = {
            "type": type,
            "items": items,
            "caption": caption,
            "cover_media_id": cover_media_id,
            "thumb_offset_ms": thumb_offset_ms,
            "trial": trial,
            "ai_generated": ai_generated,
            "source_ref": source_ref,
            "idempotency_key": idempotency_key,
        }
        return call("POST", "/v1/posts", json_body={k: v for k, v in body.items() if v is not None})

    def update_post(
        post_id: PostId,
        type: PostType | None = None,
        items: Annotated[list[str] | None, Field(description="Media ids, in order.")] = None,
        caption: str | None = None,
        cover_media_id: str | None = None,
        thumb_offset_ms: int | None = None,
        trial: Trial = None,
        ai_generated: AiGenerated = None,
        source_ref: str | None = None,
        clear: Annotated[
            list[CLEARABLE] | None, Field(description="Optional fields to remove.")
        ] = None,
    ) -> str:
        """Edit a draft or a scheduled post; only the fields given change. A scheduled post goes
        back to draft and has to be scheduled again. Other statuses cannot be edited: to change a
        failed post, create a new one. Returns the new content_hash, to review before scheduling.
        unknown_media: those media ids do not exist (unused uploads are purged); upload the files
        again. What create_post says about captions and trial reels applies here too."""
        given = {
            "type": type,
            "items": items,
            "caption": caption,
            "cover_media_id": cover_media_id,
            "thumb_offset_ms": thumb_offset_ms,
            "trial": trial,
            "ai_generated": ai_generated,
            "source_ref": source_ref,
        }
        given = {k: v for k, v in given.items() if v is not None}
        both = sorted(set(clear or []) & set(given))
        if both:
            raise _local_error("invalid_value", f"Both given and cleared: {', '.join(both)}.")
        body: dict[str, Any] = {field: None for field in clear or []} | given
        return call("PATCH", "/v1/posts/{}", post_id, json_body=body)

    # scheduling

    def schedule_post(
        post_id: PostId,
        scheduled_for: Annotated[
            str, Field(description="When to publish, ISO 8601 with offset, in the future.")
        ],
        expected_hash: ExpectedHash = None,
    ) -> str:
        """Schedule a draft, scheduled or failed post for a future time. At that time the service
        publishes it to the real account, unless it runs in simulation. The post must pass the
        catalog. Editing it later returns it to draft.

        Always pass expected_hash. Never retry blindly after an error or no answer: check the post
        with get_post first.

        - in_the_past: give a corrected future time. publish_now is only for a post the operator
          wants published right now, never the way around a wrong date.
        - content_changed: the post changed since you reviewed it; read it again and review the new
          content_hash.
        - invalid_post: it fails the catalog; see errors.
        - public_url_missing: the operator must set the service's public URL; nothing to do from
          here.
        """
        body = {"scheduled_for": scheduled_for, "expected_hash": expected_hash}
        return call(
            "POST",
            "/v1/posts/{}/schedule",
            post_id,
            json_body={k: v for k, v in body.items() if v is not None},
        )

    def publish_now(post_id: PostId, expected_hash: ExpectedHash = None) -> str:
        """Schedule a draft, scheduled or failed post for now: the worker publishes it to the real
        account on its next pass, unless the service runs in simulation. Cannot be undone once
        published. The post must pass the catalog.

        Always pass expected_hash. Follow it with get_post; do not call this again for the same post
        unless get_post shows it failed. Never retry blindly after an error or no answer: check the
        post with get_post first. content_changed, invalid_post and public_url_missing mean the same
        as in schedule_post.
        """
        body = {"expected_hash": expected_hash} if expected_hash is not None else {}
        return call("POST", "/v1/posts/{}/publish-now", post_id, json_body=body)

    def cancel_post(post_id: PostId) -> str:
        """Cancel a draft or scheduled post. It will not be published and cannot be edited or
        scheduled again. Does not delete anything already on Instagram."""
        return call("POST", "/v1/posts/{}/cancel", post_id)

    def delete_post(post_id: PostId) -> str:
        """Delete a draft, cancelled or failed post and its publish attempts from this service;
        scheduled, publishing, published and outcome_unknown posts are refused with
        invalid_state (cancel a scheduled one first). Rules made for the post are archived, as
        they could never fire; the answer lists them in archived_rule_ids. Deletes nothing on
        Instagram. Its media stay usable by other posts and are purged once unused. Cannot be
        undone; calling it again answers not_found."""
        return call("DELETE", "/v1/posts/{}", post_id)

    def resolve_post(
        post_id: PostId,
        outcome: Annotated[
            Literal["published", "not_published"],
            Field(
                description="not_published: only after a human checked the account in Instagram. "
                "published: when the conditions in this tool's description are met."
            ),
        ],
        media_ref: Annotated[
            str | None, Field(description="Instagram media id, only with published.")
        ] = None,
    ) -> str:
        """Settle a post in outcome_unknown. A wrong answer can make the post go out twice, and it
        cannot be taken back. When in doubt, leave the post as it is and report its
        publish_unresolved incident.

        not_published: never without a human checking the account in Instagram first. Absence from
        list_instagram_media proves nothing: stories are never listed, trial reels may not be, and
        the snapshot can be an hour old or more. It returns the post to draft, to be scheduled again
        on purpose.
        - too_soon: the last attempt ended less than 15 minutes ago and may still go live. The
          human must check the account after allowed_from; an earlier look does not count.

        published: you may settle it yourself only when all of this is true:
        - list_instagram_media has a fetched_at later than the attempt's started_at (in get_post).
          With several attempts, take the first one that has the last one's container_ref: the
          service may have tried that container twice, and the live post can be from the first try,
          even if that attempt says not_published.
        - It has exactly one media with a timestamp after that started_at and the post's
          product_type and media_type (image: FEED and IMAGE; carousel: FEED and CAROUSEL_ALBUM;
          reel: REELS and VIDEO).
        - The operator did not publish by hand in that window; ask if unsure.
        - No other post of the same type is in outcome_unknown, or published with external_ref null,
          and could have gone live in that window (list_posts, get_post): the media could be its.
        If any of this fails, a human decides. Otherwise pass that media's id as media_ref.
        media_ref_taken: another post already has that media id; check it.

        The call itself publishes nothing.
        """
        body = {"outcome": outcome, "media_ref": media_ref}
        return call(
            "POST",
            "/v1/posts/{}/resolve",
            post_id,
            json_body={k: v for k, v in body.items() if v is not None},
        )

    # stats

    def account_stats(
        since: Annotated[str | None, Field(description="ISO 8601 with offset.")] = None,
        until: Annotated[str | None, Field(description="ISO 8601 with offset.")] = None,
        limit: Limit = None,
    ) -> str:
        """Account metrics per closed day, newest first, from the stored snapshots: the 90 most
        recent stored days unless limit says otherwise. No offset: page back with until.

        followers is the count when it was read, at taken_at, not on that day: days stored by the
        same sweep repeat one reading. To follow its growth, take one value per taken_at."""
        return call(
            "GET", "/v1/stats/account", query={"since": since, "until": until, "limit": limit}
        )

    def media_stats(limit: Limit = None, offset: Offset = None) -> str:
        """The latest stored metrics of each published media, newest publication first. Meta does
        not document whether a trial reel has statistics before it is shared with followers: if a
        variant has none yet, say so instead of ranking it."""
        return call("GET", "/v1/stats/media", query={"limit": limit, "offset": offset})

    def media_history(
        media_ref: Annotated[str, Field(description="Instagram media id.")], limit: Limit = None
    ) -> str:
        """Every stored snapshot of one media, newest first (365 unless limit says otherwise; no
        offset). Empty if none has been taken yet."""
        return call("GET", "/v1/stats/media/{}", media_ref, query={"limit": limit})

    def list_instagram_media() -> str:
        """The account's newest feed posts and reels (up to 25), newest first: id (the media id for
        resolve_post and for a rule's media_ref), product_type, media_type, permalink and timestamp.
        A snapshot from the worker's last listing, not a live call: check fetched_at (null if never
        listed). It is refreshed by the hourly statistics sweep and each time the worker looks for a
        feed post or reel in outcome_unknown, or published without its id, so it can be up to an
        hour old, or older while the sweep fails. Stories are never listed, and Meta does not
        document whether a trial reel is before it is shared with followers: absence from here never
        proves that a post was not published. No paging: it is the whole snapshot."""
        return call("GET", "/v1/instagram-media")

    # account

    def get_account() -> str:
        """The account this token works on, as the service sees it: whether the service runs in
        simulation (true: nothing reaches Instagram; false: publishing, rules and the kill switch
        act on the real account), connection status, publishing limits, kill switch, number of this
        account's open incidents, its webhook (configured, time of the last valid notification) and
        replies_polled_at. Never includes the credential, and never another account.

        replies_polled_at is the last completed poll of comments and messages, minutes old while the
        worker runs; publishing a post holds it back while it lasts. Null or hours old on a
        connected account with a working credential and the kill switch off means replies may have
        stopped: tell a human, since the worker needs checking on the server.
        """
        return call("GET", "/v1/account")

    def list_incidents(
        open: Annotated[
            bool | None, Field(description="true: only open; false: only closed.")
        ] = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """This account's channel incidents, newest first: another account's, and the installation's
        own (the operator's sign-ins), never appear. Open incidents need a human; acknowledging one
        does not close it. An open incident's cause is still there, except account_restricted, which
        stays open until the kill switch is turned off.

        publish_unresolved: a post has been in outcome_unknown for an hour; see resolve_post.
        publish_failed: the account has failed posts, listed in post_ids; get_post says why each one
        failed. It closes on the worker's next pass once every one is scheduled again or deleted.
        caption_missing: the posts in post_ids are live, but Instagram shows them without the
        caption they were sent with. They are published: never publish or create them again. Only
        the operator can add the caption, in the Instagram app; get_post has the text. It closes on
        the next hourly check once the caption is there, or 30 days after the post went out.
        account_restricted: Instagram reported the account as restricted, with Meta's code and
        subcode; see set_kill_switch.
        """
        return call(
            "GET",
            "/v1/account/incidents",
            query={"open": open, "limit": limit, "offset": offset},
        )

    def audit_log(
        object_type: str | None = None,
        object_id: str | None = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """This account's audit log of writes and denied calls, newest first: never another
        account's and never the installation's own (the operator's sign-ins and Settings).
        Everything else stays."""
        query = {"object_type": object_type, "object_id": object_id, "limit": limit}
        return call("GET", "/v1/account/audit", query={**query, "offset": offset})

    def acknowledge_incident(
        incident_id: Annotated[str, Field(description="Incident id, from list_incidents.")],
    ) -> str:
        """Mark one of this account's incidents as seen. It stays open until its cause is gone, or
        for account_restricted until the kill switch is turned off. A new failed post clears the
        acknowledgement of publish_failed, and another post without its caption that of
        caption_missing. Another account's incident answers not_found."""
        return call("POST", "/v1/account/incidents/{}/acknowledge", incident_id)

    def set_kill_switch(enabled: bool) -> str:
        """Act on the kill switch of this token's account alone; no other account's can be read or
        set from here.

        Never turn it off on your own after an account_restricted incident: ask a human to check
        Account Status in the Instagram app first. It turns on by itself when Instagram reports the
        account as restricted, and that incident holds Meta's code and subcode. After a restriction
        the API can keep answering while the account is limited, so calls that succeed prove
        nothing. Turning it off closes the incident, and if Instagram refuses again both come back.
        Nor after a restored backup (audit_log: kill_switch.on with cause restored): the service
        does not know what it published or answered since, so a scheduled post may already be live.
        A human checks that first and asks for it.

        On: the service stops writing to the network for that account (no publishing, no replies);
        scheduled posts stay scheduled and replies due meanwhile are skipped for good. Off: replies
        still waiting are skipped too, even those held by a cap since before it turned on, except
        one already being sent; a comment or message first read afterwards is answered as usual. Due
        posts publish, an outcome_unknown post may get its one retry (see get_post), and
        active rules answer again on the real account, unless the service runs in simulation. Posts
        past their grace window fail as missed_schedule, and a post whose containers were being made
        when it turned on fails with failure kill_switch; both must be scheduled again.
        """
        return call("PUT", "/v1/account/kill-switch", json_body={"enabled": enabled})

    def get_appearance() -> str:
        """The web interface's product name, the part of it in the accent colour and its CSS; its
        icon's type and size in bytes (icon null: the default icon); the CSS variables that can be
        overridden, with their defaults; and warnings: custom properties in the CSS the interface
        does not read, likely typos. The appearance belongs to the installation, not to this
        account, so every account sees the same one."""
        return call("GET", "/v1/appearance")

    def set_appearance(
        name: Annotated[
            str | None, Field(description="Product name, 1 to 40 characters after stripping.")
        ] = None,
        name_highlight: Annotated[
            str | None,
            Field(
                description="The part of the name shown in the accent colour: first occurrence, "
                "case-sensitive. It must occur in the name. An empty string removes it. Changing "
                "the name so that the current highlight no longer occurs is refused unless you "
                "pass this too."
            ),
        ] = None,
        icon_base64: Annotated[
            str | None, Field(description="A PNG, ICO or SVG file up to 256 KB, in base64.")
        ] = None,
        clear_icon: Annotated[bool, Field(description="Back to the default icon.")] = False,
        reset: Annotated[
            bool,
            Field(
                description="Name, highlight and icon back to the defaults; the CSS stays. Alone, "
                "with no other field."
            ),
        ] = False,
    ) -> str:
        """Change the installation's web interface name, its highlight and its icon, including on
        its public sign-in page. It belongs to the installation, not to this account: with this
        token's `account:write` it changes for every account. Nothing reaches Instagram. Only what
        you pass changes, and invalid_appearance means nothing did. CSS is only editable by the
        operator in Settings: ask them to paste it there, and do not try to work around this."""
        return call(
            "PUT",
            "/v1/appearance",
            json_body={
                "name": name,
                "name_highlight": name_highlight,
                "icon_base64": icon_base64,
                "clear_icon": clear_icon,
                "reset": reset,
            },
        )

    # rules

    def list_rules(
        channel: Annotated[str | None, Field(description="comment or message.")] = None,
        active: bool | None = None,
        archived: Annotated[
            bool | None, Field(description="true: only archived rules, which are hidden otherwise.")
        ] = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """Automatic reply rules in the order they are tried: lower priority first, then the
        oldest. The first rule that matches an event wins."""
        query = {"channel": channel, "active": active, "archived": archived, "limit": limit}
        return call("GET", "/v1/rules", query={**query, "offset": offset})

    def get_rule(rule_id: RuleId) -> str:
        """One rule with its content."""
        return call("GET", "/v1/rules/{}", rule_id)

    def test_rules(
        channel: Channel,
        text: Annotated[str, Field(description="A sample comment or message.")],
        media_ref: Annotated[
            str | None, Field(description="Instagram media id the comment would be on.")
        ] = None,
        rule_id: Annotated[
            str | None,
            Field(description="Test this rule, even if inactive; otherwise the active rules."),
        ] = None,
    ) -> str:
        """Which rule a sample text would fire and which variants it could send. Stores nothing
        and sends nothing. Opt-out words are not applied: a direct message that is exactly one of
        them fires no rule, whatever this says. With the rule_id of a rule waiting for its post, it
        shows what the rule would match once bound and a note says it is waiting; otherwise
        waiting rules fire nothing. Expired rules are treated the same way."""
        body = {"channel": channel, "text": text, "media_ref": media_ref, "rule_id": rule_id}
        return call(
            "POST", "/v1/rules/test", json_body={k: v for k, v in body.items() if v is not None}
        )

    def create_rule(
        name: str,
        channel: Channel,
        content: RuleContent,
        media_ref: Annotated[
            str | None,
            Field(description="Only comments on this Instagram media id; omit for every post."),
        ] = None,
        post_id: Annotated[
            str | None,
            Field(
                description="Only comments on this post of this service, not yet published or "
                "already out; not with media_ref, and not a story or a cancelled post. The rule "
                "waits, answering nothing, until the post is published."
            ),
        ] = None,
        priority: Annotated[
            int | None, Field(description="Lower is tried first; default 100.")
        ] = None,
        expires_at: Annotated[
            str | None,
            Field(
                description="When the rule stops matching, ISO 8601 with offset, in the future. "
                "The worker then deactivates it. Replies already queued are still sent. Omit for "
                "no end."
            ),
        ] = None,
    ) -> str:
        """Create an inactive rule. It answers nothing until activate_rule; try it before with
        test_rules.

        Variants: public_replies needs at least 5 and private_replies at least 3, that differ in
        more than case, accents or spacing, or none at all: this service's own floor, not a Meta
        rule, refused with status 422 and not warned about. Do not write replies that require
        following, liking or commenting to receive promised content: Meta's spam policy lists
        engagement gating.

        Warnings: the answer lists what automation users report as risky (public replies on every
        post, a link in the first private message, replies with no words). They are reported
        practice, not Meta's published rules, and block nothing: tell the operator and fix them if
        you can.

        End: give an expires_at to every rule made for a campaign. From then on it matches nothing
        and the worker deactivates it (rule.expired in the audit log); replies queued before are
        still sent, and a comment read after the end gets none, even if written before it. A comment
        rule on every post without one has the warning every_post_without_expiry, since it also
        answers on posts published later. Each active rule tied to a post keeps that post in the
        comment poll, so a forgotten one costs Instagram calls until it expires or is deactivated.

        A post that is not out yet: pass its post_id, activate the rule, then schedule the post;
        nothing else is needed. Until the post is published the rule is waiting_for_post and answers
        nothing; if the post is cancelled or failed it has the warning post_not_going_out. When the
        post is published the rule gets its media_ref, and a comment written in the moments before
        that is answered at the next poll, up to JORGEX_SOCIAL_REPLY_POLL_SECONDS later. After an
        outcome_unknown settled later, comments from hours or days earlier are answered too, within
        the 24-hour public and 7-day private windows. A post published with no media id leaves the
        rule waiting with the warning post_without_media_id: set its media_ref with update_rule. A
        post published by hand in the Instagram app never binds: add its media_ref afterwards with
        update_rule. Comments from before activation, or from before that update, are not answered.
        A story cannot be linked, and a linked post edited into a story gets the warning
        post_is_a_story, because the rule answers nothing on it.

        Ads: a comment on an ad made from the rule's post counts only when Meta's notification names
        the original post, which it often does not.
        """
        body = {
            "name": name,
            "channel": channel,
            "content": content,
            "media_ref": media_ref,
            "post_id": post_id,
            "priority": priority,
            "expires_at": expires_at,
        }
        return call("POST", "/v1/rules", json_body={k: v for k, v in body.items() if v is not None})

    def update_rule(
        rule_id: RuleId,
        name: str | None = None,
        content: Annotated[
            RuleContent | None, Field(description="Replaces the whole content.")
        ] = None,
        media_ref: Annotated[
            str | None, Field(description="Answer on this media id; ends any link to a post.")
        ] = None,
        post_id: Annotated[
            str | None,
            Field(
                description="Tie the rule to this post of this service, replacing its media_ref; "
                "as in create_rule."
            ),
        ] = None,
        priority: int | None = None,
        expires_at: Annotated[
            str | None,
            Field(description="A new end, ISO 8601 with offset, in the future; as in create_rule."),
        ] = None,
        clear: Annotated[
            list[Literal["media_ref", "expires_at"]] | None,
            Field(
                description="media_ref: apply the rule to every post, ending any link to a post. "
                "expires_at: the rule has no end."
            ),
        ] = None,
    ) -> str:
        """Edit a rule; only the fields given change. An active rule keeps answering, with the new
        content from now on. Moving an active rule to another post, or to every post, sets its
        activated_at to now, so comments written before the change are not answered; sending the
        post it already has does not. Archived rules cannot be edited. A rule deactivated because it
        expired stays inactive: give it a later expires_at, or clear it, and activate_rule again.

        public_replies needs at least 5 variants and private_replies at least 3, that differ in more
        than case, accents or spacing, or none at all: this service's own floor, not a Meta rule. A
        rule stored with fewer keeps answering, but any edit, even of its name alone, gets that same
        refusal until content fixes it. What create_rule says about reply copy, warnings, expires_at
        and linked posts applies here too.
        """
        given = {
            "name": name,
            "content": content,
            "media_ref": media_ref,
            "post_id": post_id,
            "priority": priority,
            "expires_at": expires_at,
        }
        given = {k: v for k, v in given.items() if v is not None}
        both = sorted(set(clear or []) & set(given))
        if both:
            raise _local_error("invalid_value", f"Both given and cleared: {', '.join(both)}.")
        body: dict[str, Any] = {field: None for field in clear or []} | given
        return call("PATCH", "/v1/rules/{}", rule_id, json_body=body)

    def activate_rule(rule_id: RuleId) -> str:
        """Start answering with this rule on the real account, unless the service runs in
        simulation. Only comments and messages written from now on fire it. A rule with warnings
        activates all the same; read them first. A rule waiting for its post can be activated, and
        starts answering when the post is published. A rule past its expires_at is refused with
        invalid_state: set a later one, or clear it, first."""
        return call("POST", "/v1/rules/{}/activate", rule_id)

    def deactivate_rule(rule_id: RuleId) -> str:
        """Stop answering with this rule. Replies already queued are still sent."""
        return call("POST", "/v1/rules/{}/deactivate", rule_id)

    def archive_rule(rule_id: RuleId) -> str:
        """Deactivate and archive a rule, for good: it can no longer be edited or activated.
        To stop it for now, use deactivate_rule."""
        return call("POST", "/v1/rules/{}/archive", rule_id)

    def pause_conversation(
        conversation_id: ConversationId,
        until: Annotated[
            str | None, Field(description="ISO 8601 with offset, in the future.")
        ] = None,
        forever: Annotated[bool | None, Field(description="true: until resumed.")] = None,
    ) -> str:
        """Stop automatic messages to one person while a human answers, until a time or until
        resumed; give exactly one of until or forever. Queued messages to them are skipped. Replies
        to their comments are too, but only when Instagram uses the same id for a comment's author
        and a message's sender: seen matching in one test, not documented by Meta. With the webhook
        configured, a conversation also pauses for a while on its own when the account answers it by
        hand, but only if list_conversations already has that person and no rule answered their
        messages in the last two minutes: writing first to someone who has not written pauses
        nothing, and a rule can still answer them. A conversation paused for good, as an opt-out is,
        refuses until with invalid_state: only resume_conversation ends it."""
        body = {"until": until, "forever": forever}
        return call(
            "POST",
            "/v1/conversations/{}/pause",
            conversation_id,
            json_body={k: v for k, v in body.items() if v is not None},
        )

    def resume_conversation(conversation_id: ConversationId) -> str:
        """Lift a pause, or an opt-out. Never use it on a paused_forever conversation unless a human
        asks: it lifts the opt-out of a person who sent an opt-out word, and it is the only way to.
        What was skipped while paused is not sent afterwards."""
        return call("POST", "/v1/conversations/{}/resume", conversation_id)

    # events

    def list_events(
        type: Annotated[str | None, Field(description="comment or message.")] = None,
        rule_id: str | None = None,
        matched: Annotated[
            bool | None, Field(description="true: fired a rule; false: fired none.")
        ] = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """Comments and messages seen, newest first: identifiers and the rule they fired. Their
        text and usernames are never stored, only identifiers; a comment's author id is kept, but
        not returned here."""
        query = {"type": type, "rule_id": rule_id, "matched": matched, "limit": limit}
        return call("GET", "/v1/events", query={**query, "offset": offset})

    def list_deliveries(
        status: Annotated[
            str | None, Field(description="pending, sent, failed or skipped.")
        ] = None,
        reason: Annotated[
            str | None,
            Field(
                description="Why skipped or failed: kill_switch, paused, window_closed, "
                "cooldown, already_answered, hourly_cap (older replies only), refused or unknown."
            ),
        ] = None,
        action: Annotated[
            str | None, Field(description="public_reply, private_reply or message.")
        ] = None,
        rule_id: str | None = None,
        event_id: str | None = None,
        limit: Limit = None,
        offset: Offset = None,
    ) -> str:
        """Automatic replies, newest first: what was sent, or why not. sent means Instagram accepted
        the reply, not that it was delivered. Replies go out at a limited pace per minute, answers
        to direct messages before replies to comments and each from the oldest, and public ones have
        their own, lower hourly cap, so a pending one may simply be waiting. It also waits for a
        later poll when Instagram limits the rate of its kind of reply, cannot be reached, rejects
        the credential or gave no usable answer to another reply.
        already_answered: each rule answers a person once per post. cooldown: the rule answered that
        person's messages a moment ago. Neither counts a refused reply, and both count an unknown
        one, which may have gone out. window_closed includes public
        replies, which expire 24 hours after the comment. hourly_cap appears only on older replies:
        a reply over a cap now waits as pending."""
        query = {
            "status": status,
            "reason": reason,
            "action": action,
            "rule_id": rule_id,
            "event_id": event_id,
            "limit": limit,
        }
        return call("GET", "/v1/deliveries", query={**query, "offset": offset})

    def list_conversations(
        paused: bool | None = None, limit: Limit = None, offset: Offset = None
    ) -> str:
        """People who wrote by direct message, most recent first, with their 24-hour window and
        pause. paused true lists those paused now; false, everyone else.

        Someone who opted out shows as paused_forever, and in audit_log as conversation.opted_out:
        they sent a direct message that is exactly one of the operator's opt-out words, ignoring
        case, accents, invisible characters and punctuation, symbols or emoji at its ends. It fires
        no rule, nothing is sent back, and it pauses that person for good. It reaches their comments
        under the same condition as pause_conversation. Never lift it unless a human asks.
        """
        return call(
            "GET",
            "/v1/conversations",
            query={"paused": paused, "limit": limit, "offset": offset},
        )

    return [
        ("access", ANY, get_token, READ),
        ("posts", "read", get_catalog, READ),
        ("posts", "read", list_posts, READ),
        ("posts", "read", get_post, READ),
        ("posts", "write", upload_media, WRITE),
        ("posts", "write", create_post, WRITE),
        ("posts", "write", update_post, WRITE),
        ("posts", "write", delete_post, DELETE),
        ("scheduling", "write", schedule_post, ON_ACCOUNT),
        ("scheduling", "write", publish_now, ON_ACCOUNT),
        ("scheduling", "write", cancel_post, WRITE),
        ("scheduling", "write", resolve_post, ON_ACCOUNT),
        ("stats", "read", account_stats, READ),
        ("stats", "read", media_stats, READ),
        ("stats", "read", media_history, READ),
        ("stats", "read", list_instagram_media, READ),
        ("account", "read", get_account, READ),
        ("account", "read", list_incidents, READ),
        ("account", "read", audit_log, READ),
        ("account", "read", get_appearance, READ),
        ("account", "write", acknowledge_incident, WRITE),
        ("account", "write", set_kill_switch, WRITE),
        ("account", "write", set_appearance, WRITE),
        ("rules", "read", list_rules, READ),
        ("rules", "read", get_rule, READ),
        ("rules", "read", test_rules, READ),
        ("rules", "write", create_rule, WRITE),
        ("rules", "write", update_rule, WRITE),
        ("rules", "write", activate_rule, ON_ACCOUNT),
        ("rules", "write", deactivate_rule, WRITE),
        ("rules", "write", archive_rule, WRITE),
        ("rules", "write", pause_conversation, WRITE),
        ("rules", "write", resume_conversation, WRITE),
        ("events", "read", list_events, READ),
        ("events", "read", list_deliveries, READ),
        ("events", "read", list_conversations, READ),
    ]


class Server(MCPServer):
    """Refuses arguments a tool does not declare. The SDK drops them, so an agent would get a
    success for something that was not done: publish_now(content_hash=...) without the check, or
    a create_rule(media_id=...) that answers on every post."""

    async def list_tools(self):
        return [
            tool.model_copy(
                update={"input_schema": {**tool.input_schema, "additionalProperties": False}}
            )
            for tool in await super().list_tools()
        ]

    async def call_tool(self, name, arguments, context=None):
        if name == "set_appearance" and "css" in arguments:
            error = _local_error("invalid_appearance", CSS_SETTINGS_ONLY)
            raise ToolError(f"Error executing tool {name}: {error}")
        accepted = next(
            (
                t.input_schema.get("properties", {})
                for t in await self.list_tools()
                if t.name == name
            ),
            None,
        )
        # None: an unknown tool, which the SDK refuses itself.
        if accepted is not None and (unknown := sorted(arguments.keys() - accepted.keys())):
            error = _local_error(
                "invalid_value",
                f"Unknown arguments: {', '.join(unknown)}. {name} accepts: "
                f"{', '.join(accepted) or 'none'}. Nothing was done.",
            )
            raise ToolError(f"Error executing tool {name}: {error}")
        return await super().call_tool(name, arguments, context)


def build_server(api: Api) -> MCPServer:
    """Asks the API what the token may do and registers only those tools."""
    answer = api.request("GET", "/v1/token")
    permissions = answer.get("permissions") if isinstance(answer, dict) else None
    if not isinstance(permissions, dict):
        raise ApiError(
            {
                "status": None,
                "code": "invalid_response",
                "message": "GET /v1/token did not return the token's permissions.",
            }
        )
    server = Server("jorgex-social", instructions=instructions(LOCAL_UPLOAD))
    for group, level, tool, annotations in tool_definitions(api):
        if level == ANY or _RANK.get(permissions.get(group, "deny"), 0) >= _RANK[level]:
            server.add_tool(tool, annotations=annotations, structured_output=False)
    return server


def main() -> None:
    url = os.environ.get("JORGEX_SOCIAL_URL")
    token = os.environ.get("JORGEX_SOCIAL_TOKEN")
    if not url or not token:
        sys.exit("jorgex-social-mcp: set JORGEX_SOCIAL_URL and JORGEX_SOCIAL_TOKEN.")
    try:
        check_url(url)
        check_token(token)
    except ValueError as exc:
        sys.exit(f"jorgex-social-mcp: {exc}")
    try:
        server = build_server(Api(url, token))
    except ApiError as exc:
        sys.exit(f"jorgex-social-mcp: cannot read the token's permissions: {exc}")
    server.run("stdio")
