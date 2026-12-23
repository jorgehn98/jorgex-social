"""one credential, one account

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-17 12:00:00.000000

Every API token and every OAuth grant gains the one account it works on, required: the API takes
the account of a call from its credential and from nothing else (decision 10). Existing credentials
get the installation's account: the only connection there is, or the one that is not the
simulation's. A database with credentials and no connection at all gets the one a first write would
have created, which owns what it writes until `connect-instagram` fills it: that account has no
external id, and since it is an `instagram` row, a simulation service refuses its tokens
(`account_in_other_mode`, access/deps.py) until the account is connected.

The audit log keeps the past readable: the rows that are an account's get it too, so a token of
that account sees what happened before the upgrade. The operator's own entries (sign-ins, Settings,
the connection commands) stay without an account, as they are no account's.

When the credentials of one database point at more than one account (several connections, none of
them the simulation's), there is no right answer and the migration stops without touching the
schema, so it can run again once the ambiguity is gone.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

import jorgex_social.db

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = sa.String(length=36)
# The network of the account a first write creates, and of the simulated one (instagram/fake.py).
REAL_NETWORK = "instagram"
SIMULATION_NETWORK = "simulation"
# The tables that gain an account: one credential, one account.
CREDENTIALS = ("api_tokens", "oauth_grants")
# actor_type of the entries that are no account's (account/models.py:ActorType).
OPERATOR_ACTOR = "operator"
# How long a grant lasts from its consent (oauth/store.py).
GRANT_LIFETIME = timedelta(days=90)


def _scalar(bind, sql: str, **params):
    return bind.execute(sa.text(sql), params).scalar()


def _new_account(bind) -> str:
    """A connection nobody has connected yet: what a first write creates, so a database with
    credentials but no account keeps working as it did before this migration."""
    connection_id = str(uuid.uuid7())
    bind.execute(
        sa.text(
            "INSERT INTO connections (id, network, external_account_id, username, status)"
            " VALUES (:id, :network, '', '', 'ok')"
        ),
        {"id": connection_id, "network": REAL_NETWORK},
    )
    return connection_id


def _unambiguous_account(bind) -> str | None:
    """The account a rule can name without guessing: the only connection there is, or the only one
    that is not the simulation's. None when there is no connection at all; RuntimeError when there
    are several candidates, before anything is written, so the migration can run again."""
    connections = bind.execute(sa.text("SELECT id, network FROM connections ORDER BY id")).all()
    if not connections:
        return None
    if len(connections) == 1:
        return connections[0].id
    real = [connection.id for connection in connections if connection.network != SIMULATION_NETWORK]
    if len(real) == 1:
        return real[0]
    raise RuntimeError(
        f"cannot tell which account these credentials belong to: {len(connections)} connections "
        f"and {len(real)} of them not the simulation's. Bind them by hand and run this migration "
        "again."
    )


def _the_account(bind) -> str:
    """The account every existing credential goes to, created when the database has none: the
    account a first write would have made."""
    return _unambiguous_account(bind) or _new_account(bind)


def _add_account(table: str) -> None:
    """The column, nullable: the backfill fills it before it is made required."""
    with op.batch_alter_table(table, schema=None) as batch_op:
        batch_op.add_column(sa.Column("account_id", UUID, nullable=True))


def _fill(table: str, account_id: str) -> None:
    op.execute(sa.text(f"UPDATE {table} SET account_id = :account").bindparams(account=account_id))
    leftover = _scalar(op.get_bind(), f"SELECT count(*) FROM {table} WHERE account_id IS NULL")
    if leftover:
        raise RuntimeError(f"{table} has {leftover} rows without an account")


def _fill_audit(account_id: str) -> None:
    """The historical entries that are an account's get it: otherwise a token would read nothing
    older than this upgrade. The operator's own stay null (they are no account's), and so do the
    ones already named.

    The log is append-only through database triggers, so the one that refuses UPDATE is dropped
    for this statement and recreated exactly as 0016 left it."""
    op.execute("DROP TRIGGER IF EXISTS audit_log_no_update")
    op.execute(
        sa.text(
            "UPDATE audit_log SET account_id = :account"
            " WHERE account_id IS NULL AND actor_type != :operator"
        ).bindparams(account=account_id, operator=OPERATOR_ACTOR)
    )
    op.execute(
        "CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log "
        "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END"
    )


def _require(batch_op, table: str) -> None:
    batch_op.alter_column("account_id", existing_type=UUID, nullable=False)
    batch_op.create_foreign_key(
        f"fk_{table}_account_id_connections", "connections", ["account_id"], ["id"]
    )


def upgrade() -> None:
    bind = op.get_bind()
    # Before any DDL: an ambiguous database stops here, with the schema still at 0016, so the
    # migration can run again once the operator has chosen.
    unresolved = _unambiguous_account(bind)
    credentials = any(_scalar(bind, f"SELECT count(*) FROM {table}") for table in CREDENTIALS)
    account = _the_account(bind) if credentials else unresolved
    for table in CREDENTIALS:
        _add_account(table)
    if credentials:
        for table in CREDENTIALS:
            _fill(table, account)
    # A fresh install has no credential and no connection: it gains neither, and nothing to name
    # the audit rows with.
    if account is not None:
        _fill_audit(account)
    for table in CREDENTIALS:
        with op.batch_alter_table(table, schema=None) as batch_op:
            _require(batch_op, table)


def downgrade() -> None:
    # Before any DDL: where the upgrade could not tell whose each credential is, dropping their
    # accounts would lose them for good and leave no way back up.
    bind = op.get_bind()
    try:
        _unambiguous_account(bind)
    except RuntimeError:
        accounts = _scalar(bind, "SELECT count(*) FROM connections")
        raise RuntimeError(
            f"this database has {accounts} accounts, and before this revision API tokens and "
            "OAuth grants do not say which one they work on: upgrading again could not bind them. "
            "It cannot go back past 0017."
        ) from None
    # The upgrade binds every credential to the real account when there is one, and it may be
    # connected on the earlier version: one that works on the simulation, even if that is the only
    # account now, would come back with its permissions on the real one.
    simulated = _scalar(
        bind,
        "WITH simulated AS (SELECT id FROM connections WHERE network = :network)"
        " SELECT (SELECT count(*) FROM api_tokens"
        " WHERE revoked_at IS NULL AND account_id IN simulated)"
        " + (SELECT count(*) FROM oauth_grants"
        " WHERE revoked_at IS NULL AND account_id IN simulated AND created_at > :since)",
        network=SIMULATION_NETWORK,
        since=(datetime.now(UTC) - GRANT_LIFETIME).isoformat(timespec="microseconds"),
    )
    if simulated:
        raise RuntimeError(
            f"{simulated} API token(s) or OAuth grant(s) in force work on the simulated account, "
            "and upgrading again would bind them to the real one: revoke them first (list-tokens "
            "and list-grants show the account of each)."
        )
    for table in reversed(CREDENTIALS):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_constraint(f"fk_{table}_account_id_connections", type_="foreignkey")
            batch_op.drop_column("account_id")
