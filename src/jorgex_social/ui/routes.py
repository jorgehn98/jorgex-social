"""Web interface for the operator (docs: interfaz). Every page of an account lives under
`/ui/a/{account}/…` and works on that account alone: the account comes from the URL, never from the
session, so two tabs on two accounts cannot cross. Pages read through the read-only session and
reuse the API's own query functions; only signing in and out and Settings write."""

import hashlib
import ipaddress
import logging
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from jorgex_social.access import operator
from jorgex_social.access.deps import ReadSessionDep
from jorgex_social.access.limits import client_key, is_listed
from jorgex_social.access.models import OperatorSession
from jorgex_social.access.proxy import via_proxy
from jorgex_social.account import appearance, scope
from jorgex_social.account.api import account_out, incidents_page
from jorgex_social.account.connection import status_at
from jorgex_social.account.models import Connection
from jorgex_social.publishing import media as storage
from jorgex_social.publishing.api import get_post, list_posts, next_scheduled
from jorgex_social.publishing.models import Media, MediaType, PostStatus
from jorgex_social.replies.api import RuleOut, list_deliveries, list_events, list_rules
from jorgex_social.stats.api import account_history, latest_per_media, media_history
from jorgex_social.ui.chart import line_chart

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
COOKIE = "jxs_session"
# The account the operator used last, for where `/ui/` and the old URLs send them next. It never
# decides what a request works on: every page and form carries its account in the URL.
ACCOUNT_COOKIE = "jxs_account"
# A convenience, not a login: it lapses with the session, and `/ui/` falls back to the first
# connected account.
ACCOUNT_COOKIE_MAX_AGE = int(operator.SESSION_LIFETIME.total_seconds())
INVALID = "Invalid credentials."
TOO_MANY = "Too many attempts. Try again later."
BUSY = "The server is busy. Try again in a moment."
HOME = "/ui/"
MAX_FORM_BYTES = 4096
# Appearance alone carries a CSS and an icon, each of up to 256 KB.
MAX_SETTINGS_BYTES = 1024 * 1024
SETTINGS_HOME = "/ui/settings/appearance"
DEFAULT_ICON = (HERE / "static" / "favicon.svg").read_bytes()
# An SVG opened directly is a document on this origin: this keeps any script in it from running.
ICON_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"}
# The pages need nothing from anywhere else: no scripts at all, styles, fonts and images from
# this origin only.
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
POST_SECTIONS = [
    (PostStatus.SCHEDULED, "Scheduled"),
    (PostStatus.PUBLISHING, "Publishing"),
    (PostStatus.OUTCOME_UNKNOWN, "Outcome unknown"),
    (PostStatus.FAILED, "Failed"),
    (PostStatus.PUBLISHED, "Published"),
]
# Shown last and folded (a <details>, no JavaScript): they never go out on their own.
FOLDED_SECTIONS = [(PostStatus.DRAFT, "Drafts"), (PostStatus.CANCELLED, "Cancelled")]

templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["when"] = lambda d: d.strftime("%Y-%m-%d %H:%M UTC") if d else "—"
templates.env.filters["day"] = lambda d: d.strftime("%Y-%m-%d") if d else "—"


class LoginRequired(Exception):
    pass


class SignInTooOld(LoginRequired):
    """The session is valid but too old for this page: its cookie still serves the others."""


class PageNotFound(Exception):
    """A page's account that does not exist, belongs to the other mode or is not connected yet, or
    a post or media of another account: 404, the same answer the API gives. Rendering it as a page
    keeps the operator inside the interface instead of showing them a bare error."""

    def __init__(self, what: str) -> None:
        self.what = what
        super().__init__(what)


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback  # 127.0.0.0/8 and ::1
    except ValueError:
        return False


def cookie_is_secure(request: Request) -> bool:
    """Secure, except over plain http to a loopback host: the SSH tunnel (and local development)
    reach the interface at http://localhost, where a browser that does not treat localhost as a
    secure origin would drop a Secure cookie. Any other host, as a proxy would forward, gets
    Secure, in simulation and in real mode alike."""
    return not (request.url.scheme == "http" and _is_loopback(request.url.hostname))


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or (443 if parts.scheme == "https" else 80)


def same_origin(request: Request) -> None:
    """CSRF check for every form post, on top of the SameSite=Strict cookie. The Origin must be
    the configured public URL (not whatever Host says), or a loopback one when the request did
    not come through the proxy: that is the SSH tunnel. Browsers send Origin on every POST; a
    request with neither Origin nor Sec-Fetch-Site is not from a browser form, and is refused.
    Our own Referrer-Policy (no-referrer) makes browsers send `Origin: null` on these posts, so
    a null Origin falls back to Sec-Fetch-Site, which a page cannot set."""
    if request.method != "POST":
        return
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        if request.headers.get("sec-fetch-site") == "same-origin":
            return
        raise HTTPException(403)
    found = _origin(origin)
    public_url = request.app.state.settings.public_url
    if found is not None and public_url and found == _origin(public_url):
        return
    if found is not None and _is_loopback(found[1]) and not via_proxy(request.scope):
        return
    raise HTTPException(403)


def safe_next(value: str | None) -> str:
    """Where to go after signing in: only a path of this interface, never another site."""
    if not value or "\\" in value or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return HOME
    parts = urlsplit(value)
    segments = unquote(parts.path).split("/")
    if parts.scheme or parts.netloc or segments[:2] != ["", "ui"] or {".", ".."} & set(segments):
        return HOME
    return value


def require_operator(request: Request) -> OperatorSession:
    session_id = request.cookies.get(COOKIE)
    now = request.app.state.clock.now()
    found = None
    if session_id:
        with request.app.state.read_sessionmaker() as session, session.begin():
            found = operator.find_session(session, session_id, now)
    if found is None:
        raise LoginRequired
    if operator.needs_activity_recorded(found, now):
        try:
            with request.app.state.sessionmaker() as session, session.begin():
                operator.record_activity(session, found, now)
        except OperationalError:
            # Bookkeeping only (a lock timeout): the page is served; the next one retries.
            log.warning("could not record the session's activity", exc_info=True)
    return found


def require_recent_sign_in(
    request: Request, signed_in: Annotated[OperatorSession, Depends(require_operator)]
) -> OperatorSession:
    """Runs before the page binds the request to a session: bound to this old one, it would be
    refused to the new session that signing in again creates."""
    if request.app.state.clock.now() - signed_in.created_at >= operator.CONSENT_MAX_SIGN_IN_AGE:
        raise SignInTooOld
    return signed_in


RecentSignIn = Annotated[OperatorSession, Depends(require_recent_sign_in)]


def _product_name(request: Request) -> appearance.Name:
    try:
        with request.app.state.read_sessionmaker() as session, session.begin():
            return appearance.name_of(session)
    except SQLAlchemyError:
        # Only a label: not worth failing a page over, least of all the sign-in.
        log.warning("could not read the product name", exc_info=True)
        return appearance.DEFAULT


def render(
    request: Request,
    name: str,
    status_code: int = 200,
    *,
    product_name: appearance.Name | None = None,
    **context,
) -> Response:
    product_name = product_name or _product_name(request)
    context |= {"product_name": product_name.text, "name_parts": product_name.parts()}
    return templates.TemplateResponse(
        request, name, context, status_code=status_code, headers=HEADERS
    )


async def render_off_loop(
    request: Request, name: str, status_code: int = 200, **context
) -> Response:
    """`render` for async handlers. Its read would otherwise block the event loop for as long as the
    pool makes it wait, and the connections it waits for need that loop to be released."""
    product_name = await run_in_threadpool(_product_name, request)
    return render(request, name, status_code, product_name=product_name, **context)


def account_home(connection_id: str) -> str:
    """The pages of one account live under this prefix; its home is the prefix and a slash."""
    return f"/ui/a/{connection_id}"


def page_account(request: Request, account: str, session: ReadSessionDep) -> Connection:
    """The account a page works on, taken from its URL and from nowhere else. An id that is
    unknown, of the other mode or not connected yet is not found, like another account's row in
    the API: the answer never says which of the three it was."""
    found = session.get(Connection, account)
    if found is None or found.network != request.app.state.network or not scope.connected(found):
        raise PageNotFound("account")
    return found


AccountPage = Annotated[Connection, Depends(page_account)]


def remembered_account(request: Request, session) -> Connection | None:
    """The account the operator used last, if it is still a connected account of this mode, else
    the first connected one. Only `/ui/` and the old URLs read it: what a request works on is in
    its URL. None: nothing is connected, and the home says so without an account to name."""
    remembered = request.cookies.get(ACCOUNT_COOKIE)
    if remembered:
        found = session.get(Connection, remembered)
        if found and found.network == request.app.state.network and scope.connected(found):
            return found
    first = scope.accounts_of(session, request.app.state.network, connected_only=True)
    return first[0] if first else None


def remember_account(request: Request, response: Response, connection_id: str) -> Response:
    """Notes the account the operator is on, for where `/ui/` opens next: a preference, never a
    decision about what a page or a form works on."""
    if request.cookies.get(ACCOUNT_COOKIE) != connection_id:
        response.set_cookie(
            ACCOUNT_COOKIE,
            connection_id,
            max_age=ACCOUNT_COOKIE_MAX_AGE,
            path="/ui",
            secure=cookie_is_secure(request),
            httponly=True,
            samesite="strict",
        )
    return response


def render_account_page(
    request: Request, connection: Connection, name: str, status_code: int = 200, **context
) -> Response:
    """A page of one account. The templates build every link and image from `base`, so none of
    them can point at another account or lose the account on the way."""
    response = render(
        request,
        name,
        status_code,
        base=account_home(connection.id),
        active_account=connection,
        **context,
    )
    return remember_account(request, response, connection.id)


def _not_found_page(request: Request, error: PageNotFound) -> Response:
    return render(request, "not_found.html", 404, what=error.what)


def _login_redirect(request: Request, reason: LoginRequired) -> Response:
    location = "/ui/login"
    back = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    if request.method == "GET" and safe_next(back) == back != HOME:
        location += "?" + urlencode({"next": back})
    elif isinstance(reason, SignInTooOld) and request.url.path.startswith("/ui/settings/"):
        # The form cannot be kept, but the operator goes back to it rather than to Home.
        location += "?" + urlencode({"next": SETTINGS_HOME})
    response = RedirectResponse(location, status_code=303, headers=HEADERS)
    # Expired or unknown: no use keeping it, nor the account it was used for.
    if COOKIE in request.cookies and not isinstance(reason, SignInTooOld):
        response.delete_cookie(COOKIE, path="/ui")
        response.delete_cookie(ACCOUNT_COOKIE, path="/ui")
    return response


public = APIRouter(prefix="/ui", include_in_schema=False, dependencies=[Depends(same_origin)])
pages = APIRouter(
    prefix="/ui",
    include_in_schema=False,
    dependencies=[Depends(same_origin), Depends(require_operator)],
)

# Everything of one account, from that account's id in the path: the dependency refuses every
# request that would work on another account, the other mode or a row not connected yet.
account_pages = APIRouter(
    prefix="/ui/a/{account}",
    include_in_schema=False,
    dependencies=[Depends(same_origin), Depends(require_operator), Depends(page_account)],
)

# Every section of Settings needs a recent sign-in, here rather than on each route.
settings_pages = APIRouter(
    prefix="/ui/settings",
    include_in_schema=False,
    dependencies=[Depends(same_origin), Depends(require_recent_sign_in)],
)


# Appearance, public because the sign-in page needs it. Read-only, so a flood cannot take the write
# lock; every page links both, so the pages themselves need no extra read for them.


def _revalidated(
    request: Request, body: bytes, media_type: str, headers: dict[str, str] | None = None
) -> Response:
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    answer = {
        "Cache-Control": "no-cache",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
        **(headers or {}),
    }
    sent = request.headers.get("if-none-match", "").split(",")
    if etag in {value.strip().removeprefix("W/") for value in sent}:
        return Response(status_code=304, headers=answer)
    return Response(body, media_type=media_type, headers=answer)


@public.get("/appearance.css")
def appearance_css(request: Request, session: ReadSessionDep):
    return _revalidated(request, appearance.css_of(session).encode(), "text/css")


@public.get("/icon")
def icon(request: Request, session: ReadSessionDep):
    stored = appearance.icon_of(session)
    body, media_type = (stored.data, stored.type) if stored else (DEFAULT_ICON, appearance.SVG)
    return _revalidated(request, body, media_type, ICON_HEADERS)


# Signing in and out


@public.get("/login")
def login_form(request: Request):
    return render(request, "login.html", next=safe_next(request.query_params.get("next")))


async def _read_body(request: Request, limit: int) -> bytes:
    """Counts what actually arrives, so a missing or false Content-Length changes nothing."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(413)
    return body


async def read_form(request: Request) -> dict[str, str]:
    # Parsed by hand, with a cap on the body (nothing legitimate here is large) and on the number
    # of fields. python-multipart is installed now (the mcp SDK needs it), but this needs nothing
    # from it.
    body = await _read_body(request, MAX_FORM_BYTES)
    try:
        fields = parse_qs(body.decode(errors="replace"), max_num_fields=10)
    except ValueError:  # more fields than any form here has
        raise HTTPException(400) from None
    return {name: values[0] for name, values in fields.items()}


def _counts_the_proxy(request: Request) -> bool:
    """Whether the address counted is the proxy's rather than a visitor's: either it is a
    trusted proxy that sent no X-Forwarded-For, or a header was sent and not believed (uvicorn
    then leaves the client as the peer, which appears nowhere in the header)."""
    host = request.client.host if request.client else None
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded is None:
        return is_listed(host, request.app.state.settings.forwarded_allow_ips)
    return host not in {entry.strip() for entry in forwarded.split(",")}


def _end_presented_session(request: Request) -> None:
    session_id = request.cookies.get(COOKIE)
    if session_id:
        # Looked up first in a read transaction, so a made-up cookie never takes the write lock.
        with request.app.state.read_sessionmaker() as session, session.begin():
            stored = operator.is_stored(session, session_id)
        if stored:
            with request.app.state.sessionmaker() as session, session.begin():
                operator.log_out(session, session_id)


@public.post("/login")
async def login(request: Request):
    state = request.app.state
    client = client_key(request.client.host if request.client else None)
    wait = state.login_limiter.hit(client, state.clock.now())
    if wait is not None:
        # Turned away before the body, argon2 or the database, so with the default name: only
        # this line records it.
        log.warning("sign-in refused: too many attempts", extra={"client": client})
        if _counts_the_proxy(request):
            log.warning(
                "the sign-in limit is counting the reverse proxy's address, so every visitor "
                "shares one count: check JORGEX_SOCIAL_FORWARDED_ALLOW_IPS and that the proxy "
                "sets X-Forwarded-For (ignore this if it was the SSH tunnel)",
                extra={"client": client},
            )
        response = render(
            request,
            "login.html",
            429,
            product_name=appearance.DEFAULT,
            error=TOO_MANY,
            next=HOME,
        )
        response.headers["Retry-After"] = str(int(wait.total_seconds()) + 1)
        return response
    form = await read_form(request)
    next_page = safe_next(form.get("next"))
    try:
        session_id = await run_in_threadpool(
            operator.log_in,
            state.sessionmaker,
            state.read_sessionmaker,
            state.settings.secret_key_file,
            form.get("password", ""),
            form.get("code", ""),
            client,
            state.clock.now(),
        )
    except operator.Busy:
        log.warning("sign-in refused: every password check slot is busy")
        return await render_off_loop(request, "login.html", 503, error=BUSY, next=next_page)
    if session_id is None:
        return await render_off_loop(request, "login.html", 401, error=INVALID, next=next_page)
    try:
        # The cookie it replaces would otherwise stay valid for days, unseen.
        await run_in_threadpool(_end_presented_session, request)
    except OperationalError:
        # A lock timeout must not cost the sign-in, whose code is already spent: it lapses alone.
        log.warning("could not end the session this sign-in replaces", exc_info=True)
    response = RedirectResponse(next_page, status_code=303, headers=HEADERS)
    response.set_cookie(
        COOKIE,
        session_id,
        max_age=int(operator.SESSION_LIFETIME.total_seconds()),
        path="/ui",
        secure=cookie_is_secure(request),
        httponly=True,
        samesite="strict",
    )
    return response


@public.post("/logout")
def logout(request: Request):
    _end_presented_session(request)
    response = RedirectResponse("/ui/login", status_code=303, headers=HEADERS)
    response.delete_cookie(COOKIE, path="/ui")
    # The account was a convenience of that session, not something to keep after signing out.
    response.delete_cookie(ACCOUNT_COOKIE, path="/ui")
    return response


# Where the operator keeps working, and the URLs from before the account was in the path.


@pages.get("/")
def start(request: Request, session: ReadSessionDep):
    """`/ui/` sends the operator to the account they used last, or to the first connected one. With
    nothing connected there is no account to name, and the home says so, as it always has."""
    account = remembered_account(request, session)
    if account is None:
        return render(
            request,
            "home.html",
            account=account_out(request, session, None, installation=True),
            accounts=[],
            # The operator's own incidents are the installation's, so they outlive an account.
            incidents=incidents_page(
                session, None, request.app.state.network, installation=True, open=True, limit=20
            ),
            upcoming=[],
        )
    response = RedirectResponse(account_home(account.id) + "/", status_code=303, headers=HEADERS)
    return remember_account(request, response, account.id)


# The pages as they were before the account went into the URL. A GET opens the same page under the
# account `/ui/` would open; only GET is routed, so no form can post to an account it does not name.
LEGACY_PAGES = (
    "/posts",
    "/posts/{post_id}",
    "/stats",
    "/stats/{media_ref}",
    "/rules",
    "/events",
    "/incidents",
    "/media/{media_id}",
)


def _legacy_page(request: Request, session: ReadSessionDep) -> Response:
    account = remembered_account(request, session)
    if account is None:
        return RedirectResponse(HOME, status_code=303, headers=HEADERS)
    target = f"{account_home(account.id)}/{request.url.path.removeprefix('/ui/')}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return RedirectResponse(target, status_code=303, headers=HEADERS)


for _path in LEGACY_PAGES:
    pages.add_api_route(_path, _legacy_page, methods=["GET"])


def _switcher(request: Request, session) -> list[dict]:
    """The connected accounts of the mode, one row each: the only place a page names more than one
    account, and it never adds them up (decision 10, point 6)."""
    now = request.app.state.clock.now()
    return [
        {
            "base": account_home(row.id),
            "username": row.username,
            "network": row.network,
            "status": status_at(row, now),
        }
        for row in scope.accounts_of(session, request.app.state.network, connected_only=True)
    ]


@account_pages.get("/")
def home(request: Request, session: ReadSessionDep, account: AccountPage):
    return render_account_page(
        request,
        account,
        "home.html",
        account=account_out(request, session, account, installation=True),
        accounts=_switcher(request, session),
        # The operator also sees the installation's own incidents, such as a leaked password.
        incidents=incidents_page(
            session, account.id, account.network, installation=True, open=True, limit=20
        ),
        upcoming=next_scheduled(session, account.id, limit=5),
    )


def _thumbnail(session, media_dir: Path, post: dict) -> str | None:
    """The first image's media id, if it is a JPEG whose file is still on disk."""
    if not post["items"]:
        return None
    media = session.get(Media, post["items"][0])
    if media is None or media.type != MediaType.JPEG or media.deleted_at:
        return None
    return media.id if storage.path_of(media_dir, media).is_file() else None


@account_pages.get("/posts")
def posts(request: Request, session: ReadSessionDep, account: AccountPage):
    media_dir = request.app.state.settings.media_dir
    sections = []
    for status, title in POST_SECTIONS + FOLDED_SECTIONS:
        # Scheduled ones soonest first; the rest newest first.
        if status is PostStatus.SCHEDULED:
            found = next_scheduled(session, account.id, limit=100)
        else:
            found = list_posts(session, account.id, status=status, limit=100)
        for post in found:
            post["thumbnail"] = _thumbnail(session, media_dir, post)
        sections.append((title, found, (status, title) in FOLDED_SECTIONS))
    return render_account_page(request, account, "posts.html", sections=sections)


@account_pages.get("/posts/{post_id}")
def post_detail(post_id: str, request: Request, session: ReadSessionDep, account: AccountPage):
    try:
        post = get_post(post_id, session, account.id)
    except HTTPException:
        return render_account_page(request, account, "not_found.html", 404, what="post")
    media_dir = request.app.state.settings.media_dir
    items = [session.get(Media, media_id) for media_id in post["items"]]
    on_disk = {m.id: storage.path_of(media_dir, m).is_file() for m in items if m}
    return render_account_page(
        request,
        account,
        "post.html",
        post=post,
        items=items,
        on_disk=on_disk,
        thumbnail=_thumbnail(session, media_dir, post),
    )


@account_pages.get("/media/{media_id}")
def media_file(media_id: str, request: Request, session: ReadSessionDep, account: AccountPage):
    """The image of a post, for its thumbnail; only JPEGs of this account still on disk."""
    media = session.get(Media, media_id)
    if (
        media is not None
        and media.account_id == account.id
        and media.type == MediaType.JPEG
        and not media.deleted_at
    ):
        path = storage.path_of(request.app.state.settings.media_dir, media)
        if path.is_file():
            return FileResponse(path, media_type="image/jpeg", headers=HEADERS)
    # Under the account's pages, like every other 404 of one: the account is still known.
    return render_account_page(request, account, "not_found.html", 404, what="media")


@account_pages.get("/stats")
def stats(request: Request, session: ReadSessionDep, account: AccountPage):
    history = account_history(session, account.id, limit=90)
    oldest_first = list(reversed(history))
    # The count is the one when it was read, not the day's: one sweep stores the same reading with
    # every day it fills in, and a day whose metrics came late carries a newer one.
    follower_readings = sorted({s.taken_at: s.followers for s in history}.items())
    return render_account_page(
        request,
        account,
        "stats.html",
        history=history,
        reach_chart=line_chart(
            [(s.period_start, s.metrics.get("reach")) for s in oldest_first],
            title="Reach per day",
            series="primary",
        ),
        followers_chart=line_chart(follower_readings, title="Followers", series="secondary"),
        media=latest_per_media(session, account.id, limit=100),
    )


@account_pages.get("/stats/{media_ref}")
def media_stats(media_ref: str, request: Request, session: ReadSessionDep, account: AccountPage):
    snapshots = media_history(media_ref, session, account.id, limit=365)
    if not snapshots:
        return render_account_page(request, account, "not_found.html", 404, what="media")
    metrics = sorted({name for s in snapshots for name in s.metrics})
    return render_account_page(
        request,
        account,
        "media_stats.html",
        media_ref=media_ref,
        snapshots=snapshots,
        metrics=metrics,
    )


@account_pages.get("/rules")
def rules(request: Request, session: ReadSessionDep, account: AccountPage):
    def out(found) -> list[RuleOut]:
        return [RuleOut.model_validate(rule, from_attributes=True) for rule in found]

    return render_account_page(
        request,
        account,
        "rules.html",
        rules=out(list_rules(session, account.id, limit=1000)),
        archived=out(list_rules(session, account.id, archived=True, limit=1000)),
    )


@account_pages.get("/events")
def events(request: Request, session: ReadSessionDep, account: AccountPage):
    names = {rule.id: rule.name for rule in list_rules(session, account.id, limit=1000)}
    names |= {r.id: r.name for r in list_rules(session, account.id, archived=True, limit=1000)}
    return render_account_page(
        request,
        account,
        "events.html",
        events=list_events(session, account.id, limit=100),
        deliveries=list_deliveries(session, account.id, limit=100),
        rule_names=names,
    )


@account_pages.get("/incidents")
def incidents(request: Request, session: ReadSessionDep, account: AccountPage):
    return render_account_page(
        request,
        account,
        "incidents.html",
        incidents=incidents_page(
            session, account.id, account.network, installation=True, limit=200
        ),
    )


# Settings: one route and one template extending settings_layout.html per section.


@settings_pages.get("")
def settings_home():
    return RedirectResponse(SETTINGS_HOME, status_code=303, headers=HEADERS)


def _appearance_page(
    request: Request,
    status_code: int = 200,
    *,
    error: str | None = None,
    entered: dict[str, str] | None = None,
) -> Response:
    with request.app.state.read_sessionmaker() as session, session.begin():
        name = appearance.name_of(session)
        form = entered or {
            "name": name.text,
            "name_highlight": name.highlight,
            "css": appearance.css_of(session),
        }
        has_icon = appearance.icon_of(session) is not None
    return render(
        request,
        "settings_appearance.html",
        status_code,
        error=error,
        saved="saved" in request.query_params,
        form=form,
        has_icon=has_icon,
        warnings=appearance.warnings(form["css"]),
        variables=appearance.VARIABLES,
        light_theme=appearance.LIGHT_THEME,
    )


@settings_pages.get("/appearance")
def appearance_page(request: Request):
    return _appearance_page(request)


def _save_appearance(request: Request, entered: dict[str, str], changes: dict) -> Response:
    state = request.app.state
    try:
        with state.sessionmaker() as session, session.begin():
            appearance.update_by_operator(session, state.clock.now(), **changes)
    except appearance.InvalidAppearance as error:
        return _appearance_page(request, 422, error=str(error), entered=entered)
    # 303, so reloading the page does not send the form again.
    return RedirectResponse(f"{SETTINGS_HOME}?saved=1", status_code=303, headers=HEADERS)


@settings_pages.post("/appearance")
async def appearance_save(request: Request):
    # Read whole first, so nothing is parsed, and no temporary file opened, for a body over the cap.
    body = await _read_body(request, MAX_SETTINGS_BYTES)

    async def replay() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    received = Request(request.scope, replay).form(
        max_files=1, max_fields=6, max_part_size=MAX_SETTINGS_BYTES
    )
    async with received as form:
        entered = {
            field: value if isinstance(value := form.get(field), str) else ""
            for field in ("name", "name_highlight", "css")
        }
        upload = form.get("icon")
        # A form with no file chosen still sends the field, empty.
        icon = (await upload.read() or None) if isinstance(upload, UploadFile) else None
        reset, clear_icon = bool(form.get("reset")), bool(form.get("clear_icon"))
    changes = {"reset": True} if reset else {**entered, "icon": icon, "clear_icon": clear_icon}
    return await run_in_threadpool(_save_appearance, request, entered, changes)


def install(app: FastAPI) -> None:
    app.add_exception_handler(LoginRequired, _login_redirect)
    app.add_exception_handler(PageNotFound, _not_found_page)
    app.mount("/ui/static", StaticFiles(directory=HERE / "static"), name="ui-static")
    app.include_router(public)
    app.include_router(pages)
    app.include_router(account_pages)
    app.include_router(settings_pages)
