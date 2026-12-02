from sqlalchemy import Column, DateTime, Table, Uuid

from mosemo.platform.database.persistence import ORM_METADATA, mapper_registry
from mosemo.retention.domain.purges import AccountPurge

# No foreign key: the row stays after the account row is deleted.
account_purges = Table(
    "account_purges",
    ORM_METADATA,
    Column("account_id", Uuid, primary_key=True),
    Column("requested_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
)


def map_tables() -> None:
    """Map the retention entity to its table once per process."""
    if AccountPurge not in {mapper.class_ for mapper in mapper_registry.mappers}:
        mapper_registry.map_imperatively(AccountPurge, account_purges)
