"""Grant admin:alerts to the tokens that administer the server (Task 80)

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-29

Alert rules and notification channels could be changed with ``query:read``. They
now need ``admin:alerts``. Tokens that may manage tokens could give themselves
the scope anyway, so they receive it and keep working.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

_SCOPE = "admin:alerts"
_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_TOKENS = sa.table("api_tokens", sa.column("id", sa.Integer()), sa.column("scopes", _JSON))


def _rewrite(change: str) -> None:
    bind = op.get_bind()
    for token_id, scopes in bind.execute(sa.select(_TOKENS.c.id, _TOKENS.c.scopes)).all():
        held = list(scopes or [])
        if change == "grant" and "admin:tokens" in held and _SCOPE not in held:
            held.append(_SCOPE)
        elif change == "withdraw" and _SCOPE in held:
            held.remove(_SCOPE)
        else:
            continue
        bind.execute(_TOKENS.update().where(_TOKENS.c.id == token_id).values(scopes=held))


def upgrade() -> None:
    _rewrite("grant")


def downgrade() -> None:
    _rewrite("withdraw")
