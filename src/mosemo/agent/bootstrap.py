"""Agent assembly for the assembly roots: mapping and the purger."""

from mosemo.agent.application.purge import AgentPurger
from mosemo.agent.infrastructure.purges import AgentRowDeleter
from mosemo.agent.infrastructure.tables import map_tables

__all__ = ["create_agent_purger", "map_tables"]


def create_agent_purger() -> AgentPurger:
    return AgentPurger(rows=AgentRowDeleter())
