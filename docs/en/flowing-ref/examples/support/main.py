"""Assemble a local knowledge base, application activity service, and two ticket Agents."""

from flowing import Agent, Runtime, ScriptTool


class KnowledgeBase:
    """Example local knowledge base; applications can supply a retrieval service."""

    def search(self, ticket_id: str, query: str) -> dict:
        return {
            "ticket_id": ticket_id,
            "query": query,
            "sources": [{
                "title": "Return policy",
                "text": "Unopened items may be returned within 30 days with proof of purchase.",
            }],
        }


class Activity:
    """Application-owned activity records, separate from Agent persistent state."""

    def __init__(self):
        self.searches: list[dict] = []
        self.previews: list[dict] = []

    async def record_search(self, agent_id: str, count: int):
        self.searches.append({"agent_id": agent_id, "count": count})

    async def publish_preview(self, agent_id: str, text: str):
        self.previews.append({"agent_id": agent_id, "text": text})


class SearchKnowledge(ScriptTool):
    name = "search-knowledge"
    description = "Search the knowledge base for the current ticket."

    async def execute(self, *, query: str, ticket_id: str, caller: Agent) -> dict:
        knowledge = caller.get_resource("knowledge")
        return knowledge.search(ticket_id, query)


async def main() -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    runtime.set_model_tags("@/model-tags.yaml")
    runtime.register_resource("knowledge", KnowledgeBase())
    runtime.register_resource("activity", Activity())
    runtime.provide("locale", "en")
    runtime.register_tool(SearchKnowledge())
    for ticket_id in ("42", "43"):
        await runtime.mount(
            "@/support.fya", agent_id=f"ticket-{ticket_id}", ticket_id=ticket_id,
        )
    return runtime
