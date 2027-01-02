# Installing Cadence

This guide takes you from a clean server to a running installation connected to your own Instagram
professional accounts. Start in simulation, which needs no Meta account, and switch to real mode
only once the service runs.

Every installation uses its own Meta app and its own credentials, and serves one or more of your
own Instagram accounts. Each account has its own credential. Nothing is shared between installations
or between accounts, and nobody provides accounts, hosting or support for you.

**Never paste a token, an app secret or a verify token into a chat, an issue, a pull request or a
screenshot.** If one leaks, assume generating a new token does not invalidate the old one: remove the app from
the account's app permissions in Instagram (or reset the app secret in Meta's dashboard), then
connect again with `connect-instagram`.

- [Requirements](#requirements)
- [Start in simulation](#start-in-simulation)
- [One installation, several accounts](#one-installation-several-accounts)
- [Reverse proxy](#reverse-proxy)
- [Web interface](#web-interface)
- [Your own look](#your-own-look)
- [Create your Meta app](#create-your-meta-app)
- [Switch to real mode](#switch-to-real-mode)
- [Webhook](#webhook)
- [Backups](#backups)
- [Restore](#restore)
- [Upgrade](#upgrade)
- [Rolling back](#rolling-back)

## Requirements

- Docker with the Compose plugin.
- For real mode only:
  - one or more of your own Instagram **professional** accounts (Business or Creator). A personal
    account cannot use the API;
  - a Meta developer account, to create your own Meta app;
  - a public domain served over HTTPS. Instagram downloads the media to publish from this service,
    and Meta sends webhook notifications to it, so real mode does not work without it;
  - a public privacy policy URL and a terms of service URL for the Meta app.

One Docker image runs two services with `docker compose`: `api`, the REST API, and `worker`, which
publishes on schedule, takes insights snapshots, renews the Instagram credential and sends automatic
replies. Both run as an unprivileged user on a read-only filesystem; everything they write (the SQLite
database, uploaded media and the secret key) lives in the `data` volume, mounted at `/data`.

## Start in simulation

```sh
git clone <repository-url> cadence && cd cadence
cp .env.example .env
docker compose up -d --build
curl http://127.0.0.1:8000/health      # {"status":"ok","simulation":true}
```

The `api` service applies the database migrations before it starts serving, and creates the secret
key on the first run. The `worker` starts only once `api` is healthy, so it never runs against a
database that is still being migrated. The API listens on `127.0.0.1:8000` only; put a reverse proxy
in front of it (see [Reverse proxy](#reverse-proxy)).

Run exactly one worker: two would both publish what is due. The worker holds a lock file next to the
database, so a second one (`--scale worker=2`) exits with an error and restarts in a loop. The lock is
reliable on a local Docker volume, not necessarily on a network filesystem; keep `/data` local.

The worker's healthcheck is `cadence worker-health`. The command fails, printing which
account and since when, when a connected account has gone without a completed poll of its comments
and messages for 30 minutes, or five times the longer of `CADENCE_REPLY_POLL_SECONDS` and
`CADENCE_WORKER_INTERVAL_SECONDS` if that is longer: a hung worker, or polls that keep
failing. Docker marks the container `unhealthy` after three failures in a row, a minute apart, and
does not restart it for that, so point your container monitoring at it. While a post is being
published the worker counts as busy, not hung, since publishing holds every account's polls; only
accounts already marked `revoked`, `expired` or `unreadable` still fail it then. A long rate limit
from Meta, or a credential that no longer works, stops the polls too and fails it as well; the
message shows the account's status and when its connection was last checked, normally every hour.
So does a missing permission: Instagram refuses with code 10 or 200 to 299, and the poll reads no
comments or no conversation at all. If the status is `ok` and the connection was checked recently, see
in the worker's log what was refused before you connect the account again with a token that has all
the permissions. If it is a single conversation, it may be something of that person's, and it passes
once the conversation has been quiet for 24 hours.
An account whose credential was revoked, has expired or cannot be read keeps the command failing until
you connect it again and a poll completes. One `unhealthy` container covers every account, so while
it lasts it can hide a later failure of another one: if you are not going to reconnect an account,
turn its kill switch on. Accounts with the kill switch on are left out, and so are the ones not
connected yet. The same time is `replies_polled_at` in `GET /v1/account`.
A fresh install runs in simulation mode: a fake Instagram with synthetic data, and no call ever
reaches Meta. Simulation has a single fake account, so connecting again refreshes it. In real mode a
token works on one account and can reach nothing of any other, so connect each account first and
then create a token for it, granting only the groups the client needs:

```sh
# In simulation the fake account accepts any placeholder token; nothing reaches Meta.
docker compose exec api cadence connect-instagram
docker compose exec api cadence create-token --name my-agent --account simulated_account \
  --grant posts=write --grant scheduling=write --grant stats=read
curl -H "Authorization: Bearer cad_your_token_here" http://127.0.0.1:8000/v1/token
```

`--account` takes the account's username or its `account_id` (the connection's id), as
`list-tokens` shows them; with more than one account connected, create one token per account. A
token works only in the mode of its account: a service in real mode refuses a token of the
simulated account with `account_in_other_mode`, and the other way round, because the worker only
publishes to the accounts of its own mode. Create a token per mode instead of reusing one. The token is printed once and works on that account
alone. `cadence list-tokens` and `revoke-token --name ...` manage them the same way. The API
reference is at `/docs` in simulation; in real mode it answers 404 unless
`CADENCE_API_DOCS=true`.

## One installation, several accounts

An installation has one operator, one Meta app and one public domain, and serves one or more
Instagram professional accounts, all of them yours. Serving accounts of other people needs Meta's
advanced access and is out of scope: with standard access the app only reaches accounts that have a
role (tester) in it, so add each of your own accounts there (see
[Create your Meta app](#create-your-meta-app)).

Each account has its own credential, posts, scheduled publications, rules, replies, statistics,
audit log, incidents and kill switch. Connect each one with `connect-instagram`; then create one
token per account per agent with `create-token --account`, because a token sees one account and can
reach no other. Run `connect-instagram` again whenever its Instagram credential needs renewing or
replacing: connecting the same account refreshes its credential in place and leaves its posts and
tokens alone, and connecting a different account adds it without touching the others. There is no
command to delete a connection or its data.

The web interface shows one account at a time. Each account lives at `/ui/a/{account}/`, and the
account card on Home switches between the accounts you have connected; the header shows the active
account and links back to Home. `/ui/` opens the one you used last.
`{account}` is the connection id this installation gives the account (`account_id` in
`list-tokens`, `connection_id` in `GET /v1/token`), not Instagram's user id.

These belong to the installation, not to one account:

- **Appearance**: product name, icon and CSS. Any token with `account:write` changes the name and
  icon for every account and for the sign-in page; the CSS is only written from Settings.
- **The catalog** of post types, sizes and limits.
- **`/health`**, which reports the service, not an account.
- **The webhook configuration**: callback URL, verify token and app secret. Each account still
  subscribes to the app separately (see [Webhook](#webhook)).

There is no combined view and no total across accounts: every page, number and API answer is one
account's.

## Reverse proxy

Only a few paths need to be public: `/ui`, the web interface (see [Web interface](#web-interface)),
`/m/*`, the short-lived media URLs Instagram downloads from to publish, `/health`, `/webhook`,
where Meta notifies new comments and messages (see [Webhook](#webhook)), and what remote agents use
(see [Remote MCP](#remote-mcp)): `/mcp`, the OAuth endpoints (`/authorize`, `/token`, `/register`,
`/revoke` and their `/.well-known/oauth-*` metadata) and `/upload/*`, the one-use upload URLs.
Everything else answers 404 at the proxy. The API itself (`/v1`) stays on `127.0.0.1:8000` and is reached through an SSH tunnel
(below). A [Caddy](https://caddyserver.com/) site on the same host, which also obtains the HTTPS
certificate; replace the domain with yours:

```caddyfile
social.example.com {
	header {
		# Start modest; raise max-age to a year (31536000) once HTTPS on this domain is known to work.
		Strict-Transport-Security "max-age=86400"
		X-Content-Type-Options nosniff
		Referrer-Policy no-referrer
		X-Frame-Options DENY
		-Server
	}

	@public {
		path /m/* /health
		method GET HEAD
	}
	handle @public {
		# GET requests carry no body; uploads arrive only through the SSH tunnel.
		request_body {
			max_size 1KB
		}
		reverse_proxy 127.0.0.1:8000 {
			header_up X-Forwarded-For {remote_host}
		}
	}
	@webhook {
		path /webhook
		method GET POST
	}
	handle @webhook {
		# Meta's notifications are small; the service refuses bodies over 1 MB in any case.
		request_body {
			max_size 1MB
		}
		reverse_proxy 127.0.0.1:8000 {
			header_up X-Forwarded-For {remote_host}
		}
	}
	@ui {
		path /ui /ui/*
		method GET HEAD POST
	}
	handle @ui {
		# Settings, with its CSS and icon, is the largest body here; the service refuses more than 1 MB.
		request_body {
			max_size 1MB
		}
		reverse_proxy 127.0.0.1:8000 {
			header_up X-Forwarded-For {remote_host}
		}
	}

	@mcp {
		path /mcp /authorize /token /register /revoke /.well-known/oauth-authorization-server /.well-known/oauth-protected-resource/*
		method GET POST DELETE OPTIONS
	}
	handle @mcp {
		# MCP messages and OAuth forms are small; the service refuses OAuth bodies over 16 KB.
		request_body {
			max_size 1MB
		}
		reverse_proxy 127.0.0.1:8000 {
			header_up X-Forwarded-For {remote_host}
			# /mcp answers with event streams; pass each event on at once.
			flush_interval -1
		}
	}
	@upload {
		path /upload/*
		method POST
	}
	handle @upload {
		# One file per one-use URL; the service stops at 300 MB too.
		request_body {
			max_size 301MB
		}
		reverse_proxy 127.0.0.1:8000 {
			header_up X-Forwarded-For {remote_host}
		}
	}

	handle {
		respond 404
	}
}
```

`header_up X-Forwarded-For {remote_host}` **replaces** whatever the client sent with the address it
connected from; never let the proxy append to a client's header. The service believes that header
only from the proxy (`CADENCE_FORWARDED_ALLOW_IPS`), and limits sign-in attempts per address.
With Docker, the proxy reaches the container from the gateway of the network `compose.yaml` defines
(`172.30.250.1` unless you set `CADENCE_DOCKER_SUBNET` and `CADENCE_DOCKER_GATEWAY` in
`.env`), so that is the address trusted. Without Docker the default trusts `127.0.0.1` and `::1`.

The service also answers 404 to `/v1`, `/docs`, `/redoc` and `/openapi.json` for any request that
carries `X-Forwarded-For` (or `Forwarded`, or `X-Real-IP`), so a mistake in the proxy's allowlist
does not publish the API. A proxy other than Caddy must set `X-Forwarded-For` on every request it
forwards for both protections to work.

Check that the service sees real addresses once the proxy is up: sign in once with a wrong
password from your browser through the public URL, then look at the access log:

```sh
docker compose logs api | grep '/ui/login'
```

The line must show your own public address. If it shows the Docker gateway (`172.30.250.1`) instead,
the trusted address does not match the proxy and every visitor shares one sign-in limit, yours
included: fix `CADENCE_FORWARDED_ALLOW_IPS` (or the two Docker variables) before going on.

Caddy writes no access log unless you add a `log` directive; if you do, it already redacts the
`Authorization` and `Cookie` headers, so leave `log_credentials` off. It does not redact paths: an
upload URL's path is its credential (one use, ten minutes), so keep such a log private, or leave it
off as above. The service's own access log shows `/upload/[redacted]`.

To use the API from your machine, open a tunnel and talk to `localhost` as if the API ran there:

```sh
ssh -N -L 8000:127.0.0.1:8000 <server>
curl -H "Authorization: Bearer cad_your_token_here" http://localhost:8000/v1/token
```

Point the MCP server at `http://localhost:8000` while the tunnel is open (see
[MCP server](README.md#mcp-server)).

## Web interface

A web interface shows one account at a time at `/ui/a/{account}/`: the connection, scheduled and
published posts, insights, rules, events and incidents, with an account switcher on the Home card;
the header shows the active account and links back to Home. Only Settings can change anything, and
only with a recent sign-in (see
[Your own look](#your-own-look)); agents and scripts keep using the API. Settings belongs to the
whole installation, so its header offers only Home: the section links need an account and live under
`/ui/a/{account}/`. It is for one operator, who signs in with a password and a TOTP code from an
authenticator app:

```sh
docker compose exec api cadence create-operator   # asks for the password (12+ characters)
docker compose exec api cadence enroll-totp       # shows an otpauth:// URI, asks for a code
```

`enroll-totp` prints the secret as an `otpauth://` URI (and as a plain key) for your authenticator
app, and only enables it once you type a code the app shows. Running it again replaces the second
factor; `set-password` changes the password. Both sign every browser out.

With the proxy above, open `https://social.example.com/ui/`. `CADENCE_PUBLIC_URL` must be that
same origin: every form the interface posts (signing in and out, Settings) must come from it, which is what
stops another site from posting on your behalf. Through the SSH tunnel, `http://localhost:8000/ui/`
works too. The session cookie is `Secure` for every host except a loopback one (`localhost`,
`127.0.0.0/8`, `::1`) over plain http, which is how the tunnel reaches it. Sessions last 7 days at
most and end after 24 hours without activity. The OAuth consent page and Settings ask for your
password and code again when you signed in over an hour ago; the rest of the interface stays signed
in.

Each client address (IPv6: each `/64`) gets 5 sign-in attempts a minute and 20 an hour
(`CADENCE_LOGIN_LIMIT_PER_MINUTE`, `CADENCE_LOGIN_LIMIT_PER_HOUR`); beyond that the
service answers 429 without checking anything. There is no account lockout, so nobody can keep you
out by failing on purpose from elsewhere. Password checks are expensive by design; at most two run at
once, and a sign-in that cannot get a turn within two seconds gets 503.

The audit log records each sign-in with the client's address (IPv6: its `/64`). Denied sign-ins older
than 90 days are deleted at the next successful sign-in, since anyone can make the service write
them; every other entry stays.

Three sign-ins with the right password and a wrong code within an hour, with no successful sign-in
between them, open the incident `sign_in_password_accepted`: **your password may have leaked**, and
only the second factor stopped whoever has it. The page they get is the same as for a wrong password,
so nothing tells them. If it was not you, run `set-password`. Changing the password or the second
factor is the only thing that closes it: signing in or acknowledging it does not, so after your own
mistyped codes you close it the same way. The audit log's denied `operator.login` entries show the
addresses, with `wrong_code` as their reason.

## Remote MCP

An agent connects to `https://social.example.com/mcp` with nothing but that URL: no token to copy,
no tunnel. It needs `CADENCE_PUBLIC_URL` set (it is the OAuth issuer; without it neither `/mcp`
nor OAuth exist), the proxy above, and the operator with a password and a TOTP code (see
[Web interface](#web-interface)). With Claude Code:

```sh
claude mcp add --transport http cadence https://social.example.com/mcp
```

or, in a `.mcp.json`:

```json
{
  "mcpServers": {
    "cadence": { "type": "http", "url": "https://social.example.com/mcp" }
  }
}
```

The first time, the client opens your browser on this service: sign in (even if you are already
signed in, when that was over an hour ago), and a consent page shows the name the client gives
itself (unverified: anyone can claim any name), where the answer goes back to (the client's own
machine, `localhost` or `127.0.0.1` with a port), which of your connected accounts the client may
use (exactly one; with a single account it is already chosen) and the six groups, each with write,
read or deny. Approve only a connection you started yourself, and only the groups the agent
needs. Every token the client gets from that consent works on that account and on no other: for a
second account, the client goes through consent again. The client then keeps and renews its tokens
on its own (access tokens last an hour; the renewal token thirty days and changes on every use).
Without a connected account the page says so and grants nothing: connect one first
(`connect-instagram`).

Every tool of the local MCP server is there, and each call is checked against what you granted: a
denied group answers with a `forbidden` error. Files are not read from a path, which would be the
server's: the `create_upload_url` tool gives a one-use URL, valid ten minutes, and the agent sends
the file from its machine with `curl --data-binary @/path/to/photo.jpg '<url>'`. The URL is the only
credential; it takes one file, up to 300 MB. A grant gets at most 12 unused URLs at once and 20 an
hour.

Grants are listed and ended from the server:

```sh
docker compose exec api cadence list-grants
docker compose exec api cadence revoke-grant --id <id>   # or --all
```

Ending a grant ends its tokens and upload URLs; the client stays registered, so it can ask for your
consent again. Changing the password (`set-password`) or the second factor (`enroll-totp`) ends every
grant. If a client keeps failing to connect after that, clear what it stored and start again; with
Claude Code, `claude mcp logout cadence` (the name you gave it in `claude mcp add`).

A grant lasts 90 days from your consent (`expires_at` in `list-grants`), however often its tokens are
refreshed. Past that its tokens and upload URLs stop working and the client asks for your consent
again.

Clients may only register redirect URIs on the loopback address, so an approved code always goes
back to the machine that asked. A client that needs an https redirect must be listed in
`CADENCE_OAUTH_REDIRECT_URIS`. If that address redirects to another host, as after a client
changes domain, list every address it goes through too: otherwise Chromium stops at the consent page
after **Allow**. The OAuth endpoints are limited per client address: `/register`
to 10 a minute and 30 an hour, and `/authorize`, `/token`, `/revoke` and `/upload` to 30 a minute
and 300 an hour between the four of them, one budget they share. Clients nobody approved are
forgotten after an hour.

## Your own look

The interface ships with this project's name and a neutral icon. To set your own, open the profile
menu at the top right and go to Settings, Appearance:

- **Product name**, 1 to 40 characters, shown in the header, on the sign-in page and in the title.
  You can pick a part of it to show in the accent colour.
- **Custom CSS**, up to 256 KB, loaded after the default stylesheet. Every colour of the interface is
  a CSS variable; the page lists them all with their defaults and has a complete light theme to copy.
  A custom property that is not on the list gets a notice in case it is a typo, and is saved all the
  same. The pages' Content-Security-Policy limits your CSS to resources from this site, with no script.
  It applies everywhere except the OAuth consent page, which keeps only your name and icon: that page
  grants access to one of your accounts, and CSS could disguise what you are granting.
- **Icon**, a PNG, ICO or SVG file up to 256 KB, used as the favicon and beside the name.

The name, CSS and icon are public, because the sign-in page needs them, so put nothing private there.
They live in the database, so your backups carry them. Saving requires a sign-in under an hour old
and a refused save loses what you typed, so long CSS edits are safer in a file. Agents use `GET` and `PUT /v1/appearance` with
the `account` group, or the MCP tools `get_appearance` and `set_appearance`, for the name and icon.
The appearance is the installation's, not one account's: `PUT /v1/appearance` with `account:write`
of any account changes the name and icon for every account and its sign-in page.

CSS is the exception: only the Settings page can write it. The API and MCP can read it but refuse to
change it, whatever the token's permissions, because valid CSS can change what a page shows, for
example hide an open incident. Their reset leaves it untouched.

CSS can hide the page that would undo it (`body { display: none }`). To recover, this command clears
the CSS, name and icon, as the Settings page's reset does:

```sh
docker compose exec api cadence reset-appearance
```

Upgrading an existing installation: raise your proxy's request body limit for `/ui` to 1 MB, as in
[the example above](#reverse-proxy), or saving a large CSS or icon fails with 413.

## Create your Meta app

The service uses the Instagram API with Instagram login (`graph.instagram.com`). Your app only serves
your own accounts, each of which has a role in the app. On the app this guide was tested with,
**standard access** was enough: no App Review, no advanced access and no business verification. That
has not been re-verified on a newly created app; see the note below.

Meta's dashboard changes often, so names and places below may differ slightly from what you see.

**What has been verified, and what has not.** These steps were followed on one existing app in
October 2026. On that app, Meta accepted publishing (Live) with standard access and no App Review;
once Live, the API returned comments and direct messages from accounts with no role in the app, and
public and private replies worked; the `comments` and `messages` webhooks arrived within seconds.
Creating a brand-new app from scratch, and publishing a new app under the same conditions, have
**not** been re-verified. If Meta asks a new app for App Review or business verification before it
can go Live, this guide does not cover it.

**Meta now labels "API setup with Instagram login" as legacy** and recommends the unified login
setup for new integrations. The Instagram login setup still works and is what this service uses; it
just will not get new features.

### 1. Prepare the Instagram account

Switch the account to a professional account (Business or Creator) in the Instagram app's settings.

### 2. Create the app

In the [Meta for Developers](https://developers.facebook.com/apps/) dashboard, create an app and
choose the use case **Manage messages and content on Instagram**. This adds the Instagram product
with the **API setup with Instagram login** page used below.

### 3. Add the permissions

Under the use case's **Permissions and features**, add these five permissions. Each one should show
standard access, ready for testing:

- `instagram_business_basic`
- `instagram_business_content_publish`
- `instagram_business_manage_comments`
- `instagram_business_manage_insights`
- `instagram_business_manage_messages`

### 4. Fill in the basic settings

In **App settings > Basic**, fill in the app domain (for example `social.example.com`), the privacy
policy URL, the terms of service URL, the category and a contact email. On the tested app, Meta
considered the required settings complete without a data deletion URL or an app icon.

The privacy policy is yours to write; this project does not provide one, and nothing here is legal
advice.

### 5. Add the account and generate the token

On **API setup with Instagram login**, in the step to generate access tokens, add your Instagram
account and generate a token for it. If the dashboard asks for it, add the account as an Instagram
tester under **App roles > Roles** first and accept the invitation from the account.

With standard access the app only reaches accounts that have a role in it, so repeat this for each
own account you want to connect: add it as a tester, accept the invitation from that account, and
generate its token.

The token is long-lived (60 days). Copy it straight into the connect command in
[Switch to real mode](#switch-to-real-mode); do not save it in a file, a note or a chat. The service
renews it before it expires. If it ever expires, generate a new one here and connect again.

### 6. Publish the app

In the dashboard's **Publish** section, publish the app (Live mode). This matters: while the app is
in development, the API does not return comments or messages from accounts without a role in the
app (on the tested app, the comment count went up but the list came back empty), and webhooks need a
published app. You can return to development later with **Unpublish**.

You should not need advanced access or App Review: they are for apps that serve other people's
accounts, and this one serves only yours. If a new app behaves differently, please open an issue
(without secrets).

## Switch to real mode

1. Connect each of your own accounts while the service is still in simulation. The command reads
   the long-lived Instagram access token from standard input, without echoing it, checks it
   against Instagram and stores it encrypted. There is no `--token` argument: it would stay in the
   shell history.

   ```sh
   docker compose run --rm -e CADENCE_SIMULATION=false api cadence connect-instagram
   ```

   Without an interactive terminal, paste the token into a shell variable and pipe it, so it is
   never written to a file:

   ```sh
   read -rs IG_TOKEN
   printf '%s\n' "$IG_TOKEN" | docker compose run --rm -T -e CADENCE_SIMULATION=false \
     api cadence connect-instagram
   unset IG_TOKEN
   ```

   Run it once per account. Connecting the same account again refreshes its credential and leaves
   its posts and tokens alone; a different account is added as another account, and no existing
   account is replaced.
2. In `.env`, set `CADENCE_PUBLIC_URL=https://social.example.com` (your domain) and
   `CADENCE_SIMULATION=false`.
3. Apply the change with `docker compose up -d`. `GET /v1/account` reports the connection, open
   incidents, the kill switch and the webhook. Create a token for each real account, since the one
   you made in simulation works on the simulated account alone:

   ```sh
   docker compose exec api cadence create-token --name my-agent --account <its username> \
     --grant posts=write --grant scheduling=write --grant stats=read
   ```

   `list-tokens` shows which account each token works on.

In real mode the worker starts even before any account is connected: it has nothing to publish
until there is one, picks up each account you connect on its next pass, and does not need a restart
when you add another.

## Webhook

Without it, automatic replies still work: the worker polls comments and messages every two minutes.
With it, Meta notifies each new comment and message as it happens and the reply goes out within
seconds (Meta's messaging policy documentation, at the time of writing, asks automated replies to
answer within 30 seconds). Polling keeps running and catches anything a notification missed; a
comment seen both ways is answered once. The callback URL, verify token and app secret are the
installation's, shared by every account; what each account subscribes is its own.

The app must be published (Live) first.

1. Generate a random verify token, for example `openssl rand -hex 32`.
2. In `.env`, set `CADENCE_WEBHOOK_VERIFY_TOKEN` to it and `CADENCE_META_APP_SECRET` to
   the **Instagram app secret**: the one shown with the Instagram app ID on the
   **API setup with Instagram login** page. It is not the app secret under **App settings > Basic**;
   notifications signed with the Instagram app secret would fail verification against that one and
   get 403. Keep `.env` readable only by you (`chmod 600 .env`). Apply with `docker compose up -d`.
   Until both variables are set, `/webhook` answers 404.
3. Make `/webhook` public at the proxy (see [Reverse proxy](#reverse-proxy)).
4. On **API setup with Instagram login**, in the step to configure webhooks, enter the callback URL
   `https://social.example.com/webhook` and the verify token, and verify. Meta calls the URL and the
   service answers its challenge.
5. Subscribe to the `comments` and `messages` fields.
6. Subscribe each of your accounts to the app: turn on the webhook subscription for the account in
   the same step (the alternative is `POST /<IG_ID>/subscribed_apps` with
   `subscribed_fields=comments,messages`, described in Meta's "Set up Instagram Webhooks" guide).
   Repeat for every account you connected.

Meta's guide says comment notifications need advanced access and a public account. On the tested
app, they arrived with standard access. If yours never arrive, polling still answers them, and the
incident `webhook_silent` opens when the webhook has been silent for a day and polling finds a comment
or message from that day, at least ten minutes old, that it did not report.

Every notification must carry Meta's signature (`X-Hub-Signature-256`) made with the Instagram app
secret; anything else gets 403 and is not processed. Notification bodies hold other people's text
and are never logged or stored. `GET /v1/account` shows when the last valid notification arrived.

A direct message you send by hand from Instagram pauses automatic replies to that person for
`CADENCE_HUMAN_PAUSE_MINUTES` (30), so a rule does not talk over you. Meta echoes messages sent
from the Instagram app as webhook notifications, which is what triggers the pause; without the
webhook, `POST /v1/conversations/{id}/pause` does the same by hand. A pause also holds back replies
to that person's comments, but only when Instagram uses the same id for a comment's author and a
message's sender: seen matching in one test on an account with Instagram login, not documented by
Meta.

That automatic pause needs a stored conversation, one in `GET /v1/conversations`. If you write first
to someone who has not sent the account a message the service has read (they only commented, say, or
wrote before you installed it), nothing is paused, and their answer or next comment can still fire a
rule. Once they have written, your next message by hand does pause, unless an automatic answer to their
messages went out less than two minutes before, or a private reply is being sent at that moment:
Meta's echo may then be that reply's, so write again later or pause by hand.

Two kinds of comment do not come from your own posts as they are:

- **Ads made from a post.** They have a media id of their own. When Meta's notification also names the
  original post (`original_media_id`), the comment counts as one on that post and its rule answers.
  Meta often leaves it out, by developers' reports, and it is not confirmed that it sends it with
  Instagram login. Without it only a rule for every post can answer, and polling is not expected to
  find the comment, so check the comments of your ads yourself.
- **Mentions.** A comment that mentions your account on someone else's post is notified as a comment
  too. It reaches a rule for every post, never one tied to a post. What Instagram answers when the
  rule replies to one is not verified; if that matters, tie your rules to your posts.

## When a post does not go out on time

- **Late.** The worker does one thing at a time, so a long video can hold back the next posts. One
  that was only waiting its turn goes out up to two hours late, or up to
  `CADENCE_PUBLISH_GRACE_MINUTES` (30) if you set that longer. One whose time passed more than
  those grace minutes ago with the worker down, the kill switch on or the credential unreadable is
  not published: it fails as `missed_schedule`, as does anything past the limit, even if its media
  were being prepared.
- **Passing errors.** Before the publish call nothing can be live, so a timeout or a temporary error
  from Instagram is tried again within the same attempt.
- **Failed.** While an account has `failed` posts its incident `publish_failed` stays open, with
  their ids. Schedule each one again or delete it and the incident closes on the worker's next pass.
  A new failure clears the acknowledgement of an open incident. After an upgrade, posts that failed
  long ago open it too.
- **`outcome_unknown`.** Instagram can answer the publish call with an error and publish anyway. The
  service then looks for the post in the account's listing, and after five minutes publishes the
  same container again, once, if Instagram still has it ready, the switch is off, the post is within
  the limit above and the 50 posts a day leave room. That first attempt then reads `not_published`,
  which only means it was tried again. Anything of the same type in the listing since that attempt
  that is no other post's stops the retry, whatever its caption: it may be this post, or the same
  piece published by hand. It is taken for the post only when it is the only one, with the same
  caption, at the time of the attempt and with no other post alike in doubt. Without proof the post
  stays `outcome_unknown` and after an hour the incident `publish_unresolved` opens. Look at the
  account in the Instagram app before settling it with `POST /v1/posts/{id}/resolve`:
  `not_published` on a post that is live leads to publishing it twice. That answer is refused with
  `too_soon` until 15 minutes after the last attempt; look again after the time it gives.
- **Published without its id.** Instagram can confirm a post without saying which media it is. It is
  marked `published` at once, and its id, link and rules are filled in if it shows in the listing,
  with nothing else it could be, in the next 15 minutes. Stories are never listed.
- **Published without its caption.** Instagram sometimes publishes a post without the caption it was
  sent and answers as usual. The hourly statistics sweep compares the account's listing with the
  posts of the last 30 days, and the incident `caption_missing` stays open, with their ids, while any
  of them is live with an empty caption. The post is live: do not publish it again. Add the caption
  in the Instagram app and the incident closes on the next sweep, or by itself 30 days after the post
  went out. If you removed the caption on purpose, acknowledge it. Another post without its caption
  clears the acknowledgement. A caption that is only different is not reported, and a trial reel that
  Instagram leaves out of the listing cannot be checked.

## Preparing a post and its rule together

A rule can be ready before its post has a media id, so a scheduled post needs nobody watching it:
`POST /v1/posts`, `POST /v1/rules` with `post_id`, `POST /v1/rules/{id}/activate`, then
`POST /v1/posts/{id}/schedule`.

Until the post is published the rule shows `waiting_for_post` and answers nothing on any post. When
the worker or `POST /v1/posts/{id}/resolve` marks the post published, the rule gets the post's
`media_ref` by itself. A comment written in the moments before that is answered at the next poll, up
to `CADENCE_REPLY_POLL_SECONDS` (120) later, with the usual reply windows counted from the
comment. After an `outcome_unknown` settled later, comments from hours or days earlier are answered
too, within the 24-hour public and 7-day private windows.

- It does not work for a post published by hand in the Instagram app: add `media_ref` to the rule
  afterwards.
- Comments from before the rule's activation are never answered. Moving an active rule to another post,
  or to every post, sets `activated_at` to that moment, so comments written before the change are not
  answered either. Sending the post it already has does not.
- Deleting the post (`DELETE /v1/posts/{id}`, only for draft, cancelled or failed posts) archives
  the rule, since it could never fire.
- `post_id` applies to comment rules only, and is refused for stories and cancelled posts. A rule whose
  post is later cancelled, or fails, keeps waiting and gets the warning `post_not_going_out`. One whose
  draft is later edited into a story gets `post_is_a_story`, and answers nothing on it.
- A post the service marks as published without knowing its media id (`external_ref` stays empty)
  leaves the rule waiting with the warning `post_without_media_id`; set `media_ref` by hand.
- Setting `media_ref` on a rule ends the link to the post; `media_ref: null` makes the rule apply to
  every post.

## Protecting the account

Too many automatic replies can get an Instagram account restricted, so they are held back on purpose:

- A rule answers one person once per post, however many times they repeat the keyword. A later
  comment on another post, or one matching another rule, is answered.
- A rule answers one person's direct messages at most once every
  `CADENCE_REPLY_COOLDOWN_MINUTES` (60). Here and in the previous point, a reply that Instagram
  refused does not count, since nothing went out, and one that ended as `unknown` does.
- At most `CADENCE_REPLIES_PER_MINUTE` (12) replies go out in any minute, per account. The rest
  stay pending and the worker continues on later passes: answers to direct messages first, then
  replies to comments, each from the oldest.
- At most `CADENCE_HOURLY_PRIVATE_REPLY_CAP` (500) private replies go out in any hour, per
  account: the direct messages sent because of a comment. Meta allows 750 an hour. At most
  `CADENCE_HOURLY_PUBLIC_REPLY_CAP` (300) public replies go out in any hour, per account. Meta
  publishes no limit for those; the cap is a safety net against a runaway rule. Answers to a direct
  message have
  no hourly cap: Meta allows 100 a second, and the per-minute pace holds them. A reply over a cap is
  not skipped: it stays pending and goes out once enough of the last hour has passed, in that same order,
  unless its window (24 hours for a public reply or a message, 7 days for a private reply) closes
  first or the account's kill switch is turned on meanwhile. Each kind waits on its own cap:
  reaching one does not hold the others.
- A public reply not sent within 24 hours of the comment is skipped.
- When Instagram gives no usable answer to a reply (a server error, a timeout), it may have gone out:
  it ends as `unknown` and is never sent again. The account's other replies then wait for the next
  poll (`CADENCE_REPLY_POLL_SECONDS`, 120), so an outage does not spend them all, and after a
  poll that could read neither comments nor messages nothing is sent until one can. A reply that
  never left, because the connection was refused or the name did not resolve, stays pending. A rate
  limit holds only its own kind of reply until the next poll.
- A direct message that is exactly one of `CADENCE_OPT_OUT_WORDS` (`stop`, `unsubscribe`,
  `baja`) silences that person for good, as Meta's Developer Policies (5.2b) ask to respect opt-outs
  immediately. Case, accents, invisible characters and punctuation, symbols or emoji at either end are
  ignored, so "Stop!" and "stop ❤️" count, but the rest of the message must match exactly, so
  "stop it" and "please stop by the store" do not.
  Nothing is sent back, not even a confirmation, and no rule fires. Replies already pending end as `paused`; those to the
  person's comments only if Instagram uses the same id for a comment's author and a message's sender:
  seen matching in one test on an account with Instagram login, not documented by Meta. The person shows as `paused_forever` in `GET /v1/conversations`, with
  `conversation.opted_out` in the audit log. Only `POST /v1/conversations/{id}/resume` undoes it: a
  pause with `until` is refused. An empty value turns this off.
- A rule that replies publicly needs at least 5 public variants, and one with private replies (to a
  comment or to a message) at least 3, that differ in more than case, accents or spacing; anything
  less is refused with a 422. This is this service's own floor, not a Meta rule: users of automation
  tools report that many identical replies look like a bot, with no number from Meta. A rule stored earlier with fewer keeps answering, but
  any edit to it, even of its name alone, is refused with that same message until its content is
  fixed.
- Rules get `warnings` in the API, the MCP and the web interface: public replies on every post, a link
  in a comment's first private message, or a variant with no letter or digit. These are reported by
  automation users, not published by Meta, so a rule with warnings can still be activated. A comment
  rule on every post without `expires_at` also gets one, since it answers on posts published later.
- A rule can have `expires_at`, a future time: from then on it matches nothing, and the worker
  deactivates it on its next poll (`rule.expired` in the audit log). Replies already queued are
  still sent, and a comment or message the service reads after the end gets none, even if it was
  written before. To extend it, set a later
  `expires_at`, or `null` for no end, and activate it again; activating a rule past its
  `expires_at` is refused. Each active rule tied to a post keeps that post in the comment poll,
  one or more Instagram calls every poll, so ending campaign rules also saves calls against
  Meta's limit.
- At most 50 posts are published in any 24 hours per account, the lower of the two figures Meta's
  page gives. Over that, the next due post fails as `daily_limit` without calling Instagram, and can
  be scheduled again. Only posts published by this service count; Meta's own count, with the ones
  you publish by hand, is the real limit.

If Instagram reports an account as restricted (error code 368, or code and subcode 10/1893063,
100/2534029, 613/2018338, 4/2207051, 9/2018352 or 25/2207050), the service stops work on that
account alone: its kill switch turns on and its incident
`account_restricted` opens with the code and subcode. The other accounts keep running. Scheduled
posts wait and replies due meanwhile are skipped for good. Turning the switch off skips whatever
reply is still waiting, even one held by a cap since before it turned on; only one already being
sent is left alone. A comment or message the service first reads after that is answered as usual,
even if it was written while the switch was on. Check the account in Instagram, deal with
the cause, and only then turn that account's switch off with `PUT /v1/account/kill-switch` using a
token of that account, which closes the incident. If Instagram refuses again, both come back.

What the service cannot do for you:

- After a restriction the API can keep answering while the account is limited, so check **Account
  Status** in the Instagram app rather than trusting that calls succeed. Likewise, a delivery marked
  `sent` means Instagram accepted the reply, not that it reached the person.
- Do not write captions or replies that require following, liking or commenting to receive promised
  content: Meta's spam policy lists engagement gating.
- An opt-out written during a full outage of over 24 hours is not seen, because messages that old are
  not read. Nobody is answered from that time either, but the person stays unpaused, so a later
  message from them can fire a rule.
- After an outage of over an hour, check the webhook subscription in Meta's dashboard. Meta's pages
  disagree on whether it unsubscribes the account: one says it may after an hour of failures, another
  talks about 36 hours of retries.
- Automated replies must say they are automated where the law requires it. That is yours to write into
  the variants and to check for your country.
- Meta's Messenger policy asks bots to answer within 30 seconds. Its scope on Instagram is not stated.
  Polling can take up to `CADENCE_REPLY_POLL_SECONDS` (120), so the webhook is what meets it.

## Backups

Back up the database and the secret key, and keep them apart: the key decrypts the Instagram
credential stored in the database, so one without the other is useless to a thief, and the database
is useless to you without its key. Keep both outside the clone, so neither can end up in a commit or
in an image.

Copy the database with SQLite's online backup, which is consistent while both services keep running:

```sh
install -d -m 700 ~/cadence-backups
docker compose exec api python -c "import sqlite3; sqlite3.connect('/data/cadence.db').backup(sqlite3.connect('/data/backup.db'))"
docker compose cp api:/data/backup.db ~/cadence-backups/cadence-$(date +%F-%H%M%S).db
chmod 600 ~/cadence-backups/*.db
docker compose exec api rm /data/backup.db
```

Copy the key once, and again only if you replace it. Take it off the server to a separate secure
place (a password manager or an encrypted drive), never next to the database backups:

```sh
install -d -m 700 ~/cadence-key
docker compose cp api:/data/secret.key ~/cadence-key/secret.key
# move it to its secure place, then delete the local copy
```

Copy the files of the posts that have not gone out too: without them a restored draft or scheduled
post cannot be published. A file is deleted seven days after its post is published, or seven days
after you upload it if no post uses it.

```sh
docker compose exec -T api tar -C /data -cf - media > ~/cadence-backups/media-$(date +%F-%H%M%S).tar
```

It fails with `Cannot stat` while nothing has been uploaded yet. Keep a copy of `.env` as well. It
can hold the webhook's app secret, so keep it with the key and not with the database backups.

## Restore

A restored database is the one of the day of the backup: it does not know what was published,
answered, revoked or opted out of since. So `cadence restore` leaves **every account with its
kill switch on**, and nothing is published or answered until you turn it off. No rule answers what
was written before the restore, unless Meta's webhook notifies a comment late: it only gives the
time of the notification. Every browser is signed out.

It is for lost or damaged data, not to change version (see [Rolling back](#rolling-back)). Restore
only backups you made yourself: the service trusts what they say, the paths of its files included.
Never copy a backup over the database by hand: what SQLite left next to the old one would mix with
it.

1. Stop both services. A publication in progress can take up to 20 minutes. On a new server there is
   nothing to stop: go to step 2.

   ```sh
   docker compose stop
   ```

2. Put back what is lost besides the database, **before** restoring it. On a new server, first bring
   your `.env` and run `docker compose build`. Then the key, since starting without it creates one
   that opens nothing in the backup, and the media:

   ```sh
   docker compose run --rm -T api sh -c 'umask 077 && cat > /data/secret.key' < secret.key
   docker compose run --rm -T api tar -C /data -xf - < ~/cadence-backups/<media>.tar
   ```

3. Restore the database:

   ```sh
   docker compose run --rm -T api cadence restore < ~/cadence-backups/<backup>.db > ~/cadence-backups/restore-report.json
   ```

   The backup can be of this version or of an earlier one. The command checks it, migrates it and
   prepares it next to the database, so it needs free space for a few times its size. If it fails,
   it says why and what state the live database is in. The one there was is kept in the same volume,
   damaged or not, and the report says where (`previous_database`).
4. **Before you start the services**, look at this part of the report:

   | In the report | What to do |
   | --- | --- |
   | `secret_key` | `problem` must be `null`. If not, put back the key the backup was made with (step 2). Without that key, run `migrate` if the file is missing, which creates a new one, then `enroll-totp`, and `connect-instagram` for each account in `unreadable_credentials`, each with `docker compose run --rm api cadence`. `connect-instagram` works in the mode the service is in, simulation or real: leave the accounts of the other one for when you switch. |
   | `active_tokens`, `active_grants` | The ones you had revoked since the backup work again, and can even turn the switch off. Revoke them now with the commands below. |

   ```sh
   docker compose run --rm api cadence revoke-token --name <name>
   docker compose run --rm api cadence revoke-grant --id <id>
   ```

   The operator's password and second factor are those of the backup too. If you changed them
   because someone else knew them, change them again now with `set-password` and `enroll-totp`.
5. Start the services, and give the worker a poll with the switch on. It reads the messages of the
   last 24 hours and pauses again whoever opted out in them:

   ```sh
   docker compose up -d
   docker compose exec api python -c "import sqlite3; print(*sqlite3.connect('/data/cadence.db').execute('SELECT network, username, replies_polled_at FROM connections'), sep='\n')"
   ```

   Repeat the second command until each connected account of the mode the service is in shows a time
   (UTC) later than the restore, which takes a couple of minutes. Those are the ones of the network
   `instagram` in real mode, and `simulation` in simulation: the others are never polled. If one of
   them does not get there because its credential does not work, run `connect-instagram` again for it.
6. Go through the rest of the report, account by account:

   | In the report | What to do |
   | --- | --- |
   | `accounts` | Those with `kill_switch_was_on` were already stopped at the time of the backup. Find out why before you turn them on again. An account connected since the backup is not there: connect it again. |
   | `posts_in_doubt` | They were due, or being published, and may be live. In its first minutes the worker marks as published the ones it recognises in the account's listing. It cannot recognise a story, nor a post with something later of the same type that this database does not have. Look for the rest in the Instagram app and settle each one with `POST /v1/posts/{id}/resolve`; `not_published` is refused in the first 15 minutes. They never go out again by themselves. |
   | `scheduled_posts` | They will go out at their time. Cancel the ones that you published early, changed or cancelled since the backup. |
   | `missing_media` | The posts in `post_ids` cannot be published until you upload the file again and put it in the post. |

   And what the report cannot know:

   - **Drafts and failed posts** may have been published since. Delete the ones that are live.
   - **Opt-outs and pauses.** Check every opt-out since the backup in the Instagram inbox: the poll
     misses the ones older than a day, or buried under many later messages. The pauses you set by
     hand since are lost too, and Instagram does not show them. Pause each person with
     `POST /v1/conversations/{id}/pause` and `{"forever": true}`. Someone who does not appear in
     `GET /v1/conversations` cannot be paused yet: if that matters, deactivate the message rules, or
     a new message from them can get an automatic answer.
   - **Rules** are as they were: one you turned off since the backup is active again.
7. Turn each account's switch off, with a token of that account that has `account=write`, or ask your
   agent to do it with `set_kill_switch`. It is one switch per account:

   ```sh
   read -rs TOKEN
   curl -fsS -X PUT http://127.0.0.1:8000/v1/account/kill-switch \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"enabled": false}'
   ```

   Scheduled posts whose time passed meanwhile go out if they are less than 30 minutes late
   (`CADENCE_PUBLISH_GRACE_MINUTES`), and fail as `missed_schedule` otherwise.
8. Once everything is right, delete the previous database, with the path in `previous_database`. If
   it was damaged, there can also be files with the same name ending in `-wal` and `-shm`:

   ```sh
   docker compose exec api rm <previous_database>
   ```

## Upgrade

Back up the database first, since migrations run on start. Then:

```sh
git pull
docker compose up -d --build
```

The first upgrade to the version that publishes `/ui` (with a fixed subnet in `compose.yaml`) needs
the network recreated, which `up` alone does not do:

```sh
docker compose down && docker compose up -d --build
```

Then run the real-address check in [Reverse proxy](#reverse-proxy) before relying on the sign-in
limits.

A token that existed before the version that bound each one to an account is bound to the
installation's account by that upgrade. If the database had no connection at all (a simulation
install that created a token before connecting anything), that account was never connected: it
still belongs to the `instagram` mode, so a service in simulation refuses its tokens with
`account_in_other_mode`. Run `connect-instagram` in simulation (any placeholder token is accepted)
and create a new token for the account `list-tokens` then shows.

The migrations create one row for an installation that had data but no connected account, and that
row keeps the posts, API tokens and OAuth grants written before the upgrade. The first
`connect-instagram` after the upgrade fills it, so it must be run with the Instagram account that
owned that data: connecting a different account would put it on the row of the new one. The command
prints how many rows the filled row already owned (`carried`), which is the moment to stop and check
the account if the numbers do not fit.

Compose stops the old worker before it replaces `api`, so the new version migrates with no worker
running, and starts the new worker once `api` is healthy again. On stop, the worker finishes the
publication in progress before exiting, so an upgrade or `docker compose down` can take up to
20 minutes while one is running.

Each migration is applied whole or not at all, so if one is interrupted `api` runs it again when it
restarts. You are responsible for keeping your installation updated.

### From jorgex-social to Cadence

Until January 2027 this project was called `jorgex-social`. Its settings, its command and its
database file took the new name, and the old ones are not read: an installation upgraded as usual
would start empty and in simulation. Do this once, in the directory you already have. Do not rename
that directory, because Compose names the data volume after it.

1. [Back up](#backups) with the earlier version still running, as its own INSTALL.md says, and then
   stop it. A publication in progress can take up to 20 minutes:

   ```sh
   docker compose stop
   ```

2. Get the new version, rename the settings in `.env`, and rename the database in the volume. It is
   one command, so that nothing else runs after a step that fails:

   ```sh
   git pull && docker compose build &&
   sed -i 's/JORGEX_SOCIAL_/CADENCE_/' .env &&
   docker compose run --rm api sh -c '
     if ls /data/cadence.db* >/dev/null 2>&1; then echo "there is a cadence.db already: nothing moved" >&2; exit 1; fi
     for f in /data/jorgex-social.db*; do mv "$f" "/data/cadence.db${f#/data/jorgex-social.db}" || exit 1; done'
   ```

   If it says that there is a `cadence.db` already, Cadence has started before the database was
   renamed and made an empty one. Do not delete or move anything until you know which of the two
   holds your data: the other one is the empty one, with its `-wal` and `-shm` files.
3. Start it, and check that it has your data. `/health` must say the mode you had, and the second
   command must list the tokens you had:

   ```sh
   docker compose up -d --wait
   curl http://127.0.0.1:8000/health
   docker compose exec api cadence list-tokens
   ```

Posts, rules, API tokens and OAuth grants stay as they were, and tokens that start with `jxs_` keep
working. You sign in to the web interface again. Scripts that run `jorgex-social` and the local MCP
server's entry need the new names: `cadence`, `cadence-mcp`, `CADENCE_URL` and `CADENCE_TOKEN`.

## Rolling back

An earlier version does not start on a database a newer one has migrated: its `migrate` stops with
an error. Take the database back first, **with the newer version still in place**, since only that
one has the migrations to undo. What you did since the upgrade stays, except what the table below
lists.

**Before anything else**, make sure the newer version, the one you want to leave, is what is
checked out and built. Every step until the change of version runs it, and some start it: with the
earlier one already built, its worker could publish again a post that is already live.

```sh
git checkout <newer>
docker compose build
```

An earlier image gives itself away with `invalid choice: 'downgrade'`, with `Can't locate revision`
in the log of `api`, or by saying that the database is from a newer version. When both versions end
in the same revision there is no such sign, so do this in any case.

1. Find the revision the earlier version needs. `<earlier>` is its tag or commit; `git reflog` shows
   the one you ran before the last `git pull`:

   ```sh
   git ls-tree --name-only <earlier> src/cadence/migrations/versions/
   ```

   If it prints nothing, that version is from before the project was called Cadence: look in
   `src/jorgex_social/migrations/versions/` instead. It is the number the last file starts with, for
   example `0019`. `0014` is the earliest you can go
   back to: before it, the database does not hold all of who opted out and which comments were
   answered.
2. Back up the database, as in [Backups](#backups). If `api` does not stay up, use
   `docker compose run --rm api` there instead of `docker compose exec api`.
3. Stop both services. As in an upgrade, a publication in progress can take up to 20 minutes:

   ```sh
   docker compose stop
   ```

4. Check that no post is in doubt, **even if there is no migration to undo**: an earlier version can
   publish again a post that is already live. This must print `[]`:

   ```sh
   docker compose run --rm api python -c "import sqlite3; print(sqlite3.connect('/data/cadence.db').execute('SELECT id, status FROM posts WHERE status IN (\'publishing\', \'outcome_unknown\')').fetchall())"
   ```

   If it lists any, run `docker compose up -d`, let the worker finish them or settle them yourself
   (see `outcome_unknown` in
   [When a post does not go out on time](#when-a-post-does-not-go-out-on-time)), and go back to
   step 3.
5. Undo the migrations. If the newer version ends in the same number as the earlier one
   (`git ls-tree --name-only HEAD src/cadence/migrations/versions/`), there is nothing to undo:
   skip this step.

   ```sh
   docker compose run --rm api cadence downgrade 0019
   ```

   It prints the revision it left and the one it reached. It goes the whole way on a temporary copy
   first, in the same volume, so it needs free space for a few times the size of the database. If
   anything refuses or fails there, it says why and the database stays as it was;
   `docker compose up -d` starts the newer version again.
6. Only if the earlier version is from before the project was called Cadence, give the database and
   the settings their old names back, still with the newer version in place:

   ```sh
   docker compose run --rm api sh -c '
     if ls /data/jorgex-social.db* >/dev/null 2>&1; then echo "there is a jorgex-social.db already: nothing moved" >&2; exit 1; fi
     for f in /data/cadence.db*; do mv "$f" "/data/jorgex-social.db${f#/data/cadence.db}" || exit 1; done' &&
   sed -i 's/CADENCE_/JORGEX_SOCIAL_/' .env
   ```

7. Change version and start:

   ```sh
   git checkout <earlier>
   docker compose up -d --build
   ```

What each step back drops, newest first. Going back to `0017`, for example, undoes `0020`, `0019`
and `0018`:

| Undoing | What is lost or changed |
| --- | --- |
| `0020` | The end of each rule (`expires_at`). Active rules that had one are turned off. |
| `0019` | When each account's comments and messages were last polled. |
| `0018` | The AI label of every post. Scheduled posts with the label go back to draft. |
| `0017` | Which account each API token and OAuth grant works on. Upgrading again binds them all to one account, so it refuses with more than one Instagram account, or while a token or grant in force works on the simulated account, even if it is the only one. Revoke those first, with `docker compose run --rm api cadence revoke-token --name <name>` or `revoke-grant --id <id>`. |
| `0016` | The account of each audit log entry. The kill switch becomes one for the installation, on if any account had it on. With no account at all, the `sign_in_password_accepted` incident is deleted. Run `connect-instagram` again afterwards: the earlier version may not open the stored credential. It refuses, with `UNIQUE constraint failed`, if posts of the simulated and the real account share an `idempotency_key`. |
| `0015` | The trial setting of every reel. Scheduled trial reels go back to draft. |

Open incidents that the earlier version does not know, such as `publish_failed` or
`caption_missing`, stay open there: nothing closes them until you upgrade again.

A backup is not the way to change version: it is for lost or damaged data. Restoring one loses
everything done since it was taken, and an earlier version cannot restore a backup of a newer one.
See [Restore](#restore).
