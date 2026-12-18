"""Reusable operations, instance budget policies, and a Runtime installation unit."""

from flowing import Agent, Runtime, ScriptTool
from flowing.errors import Intercepted
from flowing.plugins import Plugin


class RecordStore:
    """Example query service owned and managed by RecordsPlugin."""

    def __init__(self):
        self.closed = False
        self.queries: list[dict] = []

    def search(self, scope: str, query: str) -> dict:
        if self.closed:
            raise RuntimeError("Record store is closed")
        result = {"scope": scope, "query": query, "matches": []}
        self.queries.append(result)
        return result

    async def close(self):
        self.closed = True


class SearchRecords(ScriptTool):
    name = "search-records"
    description = "Search records in a selected collection."

    async def execute(self, *, query: str, scope: str = "public", caller: Agent) -> dict:
        store = caller.get_resource("records:store")
        return store.search(scope, query)


def use_tool_budget(agent: Agent, *, tool_name: str, limit: int = 3):
    """Set a tool budget for this instance and return a remaining-budget function."""
    if limit < 0:
        raise ValueError("Tool budget must be non-negative")
    key = f"tool_budget:{tool_name}"
    agent.state.register(key, 0)

    def remaining():
        return max(0, limit - agent.state[key])

    def guard(current, call):
        if remaining() == 0:
            raise Intercepted("Tool budget exhausted. Use the available results.")
        current.state[key] += 1
        return call

    agent.hooks.before_tool_call[tool_name](guard, by=f"tool-budget:{tool_name}")
    return remaining


class RecordsPlugin(Plugin):
    name = "records"
    dependencies = []
    namespace = "records"

    def __init__(self):
        self.store = RecordStore()

    def install(self, runtime: Runtime) -> None:
        runtime.register_resource("records:store", self.store)
        runtime.register_tool(SearchRecords(), namespace=self.namespace)

    async def shutdown(self) -> None:
        await self.store.close()
