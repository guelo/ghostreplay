from __future__ import annotations

from typing import TypeVar

from sqlalchemy import Select
from sqlalchemy.orm import Query


_QueryT = TypeVar("_QueryT", bound=Query)


def for_no_key_update(query: _QueryT) -> _QueryT:
    """Apply the sanctioned PostgreSQL writer lock shape.

    ``populate_existing`` is required because the row may already be present in
    the Session identity map; the locking read must refresh that instance.
    SQLAlchemy renders ``key_share=True`` (without ``read=True``) as
    ``FOR NO KEY UPDATE`` on PostgreSQL.
    """
    return query.populate_existing().with_for_update(key_share=True)


def for_key_share(statement: Select) -> Select:
    """Keep the rows from being deleted until commit, and nothing more.

    PostgreSQL's foreign key check takes this same lock when a row that points at them is
    written. It does not conflict with ``for_no_key_update``, so it adds no waiting among
    the writers. Select columns, not entities: this does not refresh loaded instances.
    """
    return statement.with_for_update(read=True, key_share=True)
