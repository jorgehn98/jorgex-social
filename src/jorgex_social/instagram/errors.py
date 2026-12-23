class InstagramError(Exception):
    """Base error. `code` and `subcode` are Meta's; messages never include the access token."""

    def __init__(
        self, message: str, *, code: int | None = None, subcode: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode


class Refused(InstagramError):
    """Instagram answered and said no (4xx), so a write should not have happened.

    `media_publish` is the exception: after a transient refusal or a restriction the post can be
    live, and the container can keep reading FINISHED (publishing.worker decides).
    """

    def __init__(self, message: str, *, transient: bool = False, **kwargs) -> None:
        super().__init__(message, **kwargs)
        self.transient = transient


class RateLimited(Refused):
    """Too many calls; retry later. A write did not happen."""


class AccountRestricted(Refused):
    """Instagram has restricted the account or warned it about its behaviour. Unlike a rate limit,
    waiting and trying again is the wrong answer: everything that writes must stop until a human
    has looked at the account (kill_switch.trip)."""


class AuthError(Refused):
    """The credential is invalid or expired (code 190). Missing permissions arrive as Refused."""


class CredentialUnavailable(InstagramError):
    """The stored credential could not be read (no connection, or a secret key that does not
    decrypt it). Raised before anything is sent, so no write happened."""


class Unavailable(InstagramError):
    """No usable answer: 5xx, a server fault under any status, timeout or lost connection. A write
    may or may not have happened."""


class NotSent(Unavailable):
    """The connection was never made (no DNS answer, or refused), so nothing was sent. Only that
    proves it: a timeout or a reset can come after Instagram has the request."""
