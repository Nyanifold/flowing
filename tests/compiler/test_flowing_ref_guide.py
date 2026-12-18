"""双语核心参考的完整应用：校验真实定义、绑定、执行规则与恢复。"""

import asyncio
import json
import re
import shutil
from pathlib import Path

import pytest

from flowing.message import MessageKind, StructBlock, TextBlock
from flowing.runtime import launch
from harness import add_fake_provider, script_provider, text_response, tool_call_response


ROOT = Path(__file__).resolve().parents[2]
FILES = ("main.py", "host.py", "support.fya", "reviewer.fya", "model-tags.yaml")
DRAFT = json.dumps({"reply": "The policy permits this return.", "needs_human": False, "reason": "Verified."})


@pytest.fixture(params=("zh_CN", "en"))
def guide_language(request):
    return request.param


@pytest.fixture
def support_project(tmp_path, fixtures_dir, monkeypatch, guide_language):
    """从固定 fixture 复制项目和无凭证模型配置，隔离用户配置与持久化。"""
    project = tmp_path / "support"
    suffix = "-en" if guide_language == "en" else ""
    shutil.copytree(fixtures_dir / f"fya/flowing-ref-support{suffix}", project)
    config = tmp_path / "config"
    shutil.copytree(fixtures_dir / "providers/flowing-ref", config)
    monkeypatch.setenv("FLOWING_CONFIG_HOME", str(config))
    for name in ("FLOWING_PROVIDERS_PATH", "FLOWING_MODELS_PATH", "FLOWING_MODEL_TAGS"):
        monkeypatch.delenv(name, raising=False)
    return project


def test_published_example_matches_behavior_fixture(fixtures_dir, guide_language):
    """正文展示的完整文件与被行为测试执行的文件逐字节一致。"""
    suffix = "-en" if guide_language == "en" else ""
    fixture = fixtures_dir / f"fya/flowing-ref-support{suffix}"
    example = ROOT / "docs" / guide_language / "flowing-ref/examples/support"
    chapter = (ROOT / "docs" / guide_language / "flowing-ref/06-agent-applications-and-collaboration.md").read_text()
    blocks = re.findall(r"^```(?:python|text|yaml)\n(.*?)^```[ \t]*$", chapter, re.M | re.S)
    for name in FILES:
        source = (fixture / name).read_bytes()
        assert (example / name).read_bytes() == source, name
        assert source.decode().strip() in [block.strip() for block in blocks], name


async def test_support_binding_callbacks_methods_and_recovery(support_project):
    runtime = await launch(str(support_project))
    try:
        provider = add_fake_provider(runtime, name="reference-provider")
        agent = await runtime.get_agent("ticket-42", strict=True)
        other = await runtime.get_agent("ticket-43", strict=True)
        assert type(agent) is type(other)
        definition = agent._assemble_context().tools[0]
        assert set(definition.params_schema) == {"query"}

        agent.set_live_preview(False)
        assert not provider.received
        assert await runtime.get_agent("ticket-42", strict=True) is agent
        assert agent.live_preview is False
        script_provider(provider, tool_call_response(("search-knowledge", {"query": "return policy"}))[0], text_response(DRAFT))
        result = await asyncio.wait_for(agent.query("Check the return policy."), 5)
        assert result.status == "completed"
        assert json.loads(result.final_text)["needs_human"] is False
        assert agent.state.search_count == agent.state.completed_searches == 1
        assert other.state.search_count == 0
        activity = runtime.get_resource("activity")
        assert activity.searches == [{"agent_id": "ticket-42", "count": 1}]
        assert not activity.previews
        tools = [m for m in agent.chain.walk(agent.current_head_id) if m.kind is MessageKind.TOOL]
        assert next(b.data for b in tools[0].content if isinstance(b, StructBlock))["ticket_id"] == "42"

        runtime.provide("locale", "fr")
        agent.set_live_preview(True)
        script_provider(provider, text_response(DRAFT))
        await asyncio.wait_for(agent.query("Summarize the evidence."), 5)
        assert "Reply in fr" in "".join(s.content for s in provider.received[-1].system_prompt)
        assert activity.previews

        await runtime.mount("@/reviewer.fya", agent_id="reviewer")
        reviewer = await runtime.get_agent("reviewer", strict=True)
        script_provider(provider, text_response('{"approved": true, "notes": "Grounded."}'))
        review = await asyncio.wait_for(reviewer.query(DRAFT), 5)
        assert json.loads(review.final_text)["approved"] is True
        agent.set_live_preview(False)
    finally:
        await runtime.shutdown()

    runtime = await launch(str(support_project))
    try:
        recovered = await runtime.get_agent("ticket-42", strict=True)
        assert recovered is not agent
        assert recovered.state.search_count == 1
        assert recovered.state.completed_searches == 1
        assert recovered.live_preview is True
        assert recovered.can_search() is True
        assert not runtime.get_resource("activity").searches
        assert len(list(recovered.chain.walk(recovered.current_head_id))) > 1
    finally:
        await runtime.shutdown()


async def test_search_budget_and_output_repair_reach_model(support_project):
    runtime = await launch(str(support_project))
    try:
        provider = add_fake_provider(runtime, name="reference-provider")
        agent = await runtime.get_agent("ticket-42", strict=True)
        calls = [tool_call_response(("search-knowledge", {"query": "returns"}))[0] for _ in range(4)]
        script_provider(provider, *calls, text_response("invalid JSON"), text_response(DRAFT))
        result = await asyncio.wait_for(agent.query("Check the policy and draft a reply."), 5)
        assert result.status == "completed"
        assert agent.state.search_count == agent.state.completed_searches == 3
        assert len(runtime.get_resource("activity").searches) == 3
        context = provider.received[-1]
        tool_results = [m for m in context.messages if m.kind is MessageKind.TOOL]
        assert [m.tool_status for m in tool_results] == ["completed", "completed", "completed", "blocked"]
        all_text = "\n".join(b.text for m in context.messages for b in m.content if isinstance(b, TextBlock))
        assert "Search budget exhausted" in all_text
        assert "Invalid JSON" in all_text
    finally:
        await runtime.shutdown()


async def test_invalid_output_exhausts_bounded_repair(support_project):
    runtime = await launch(str(support_project))
    try:
        provider = add_fake_provider(runtime, name="reference-provider")
        agent = await runtime.get_agent("ticket-42", strict=True)
        script_provider(provider, *(text_response("invalid JSON") for _ in range(4)))
        result = await asyncio.wait_for(agent.query("Return the structured draft."), 5)
        assert result.status == "error"
    finally:
        await runtime.shutdown()
