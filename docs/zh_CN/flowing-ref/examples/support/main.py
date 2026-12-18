"""装配本地知识库、应用事件服务与两个工单 Agent。"""

from flowing import Agent, Runtime, ScriptTool


class KnowledgeBase:
    """演示用本地知识库；实际应用可替换为检索服务。"""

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
    """由应用持有的事件记录；它不属于 Agent 的持久状态。"""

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
