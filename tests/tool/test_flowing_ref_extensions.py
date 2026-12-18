"""核心参考中自写 Tool、Composable、Plugin 与差异绑定的行为。"""

import ast
import importlib.util
import re
from pathlib import Path
import shutil
import sys

import pytest

from flowing import Runtime
from flowing.tool import ToolCall


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=("zh_CN", "en"))
def guide_language(request):
    return request.param


@pytest.fixture
def extension_project(tmp_path, fixtures_dir, monkeypatch, guide_language):
    """从 fixture 构造独立项目，按正常 Python 导入规则提供扩展模块。"""
    project = tmp_path / "extensions"
    suffix = "-en" if guide_language == "en" else ""
    shutil.copytree(fixtures_dir / f"fya/flowing-ref-extensions{suffix}", project)
    config = tmp_path / "config"
    shutil.copytree(fixtures_dir / "providers/flowing-ref", config)
    monkeypatch.setenv("FLOWING_CONFIG_HOME", str(config))
    for name in ("FLOWING_PROVIDERS_PATH", "FLOWING_MODELS_PATH", "FLOWING_MODEL_TAGS"):
        monkeypatch.delenv(name, raising=False)
    spec = importlib.util.spec_from_file_location("app_extensions", project / "app_extensions.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "app_extensions", module)
    spec.loader.exec_module(module)
    return project, module


def test_extension_files_match_published_example(fixtures_dir, guide_language):
    suffix = "-en" if guide_language == "en" else ""
    fixture = fixtures_dir / f"fya/flowing-ref-extensions{suffix}"
    language_root = ROOT / "docs" / guide_language / "flowing-ref"
    example = language_root / "examples/extensions"
    chapter = (language_root / "04-extending-capabilities.md").read_text()
    all_chapters = "\n".join(path.read_text() for path in language_root.glob("*.md"))
    all_blocks = re.findall(r"^```(?:python|text|yaml)\n(.*?)^```[ \t]*$", all_chapters, re.M | re.S)
    for path in fixture.rglob("*"):
        if path.is_file():
            source = path.read_bytes()
            assert source == (example / path.relative_to(fixture)).read_bytes()
            if path.name != "app_extensions.py":
                assert any(source.decode().strip() in block for block in all_blocks), path.name
    required = {"RecordStore", "SearchRecords", "use_tool_budget", "RecordsPlugin"}
    expected = {node.name: ast.dump(node) for node in ast.parse((fixture / "app_extensions.py").read_text()).body if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in required}
    found = {}
    for block in re.findall(r"^```python\n(.*?)^```[ \t]*$", chapter, re.M | re.S):
        for node in ast.parse(block).body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in required:
                found[node.name] = ast.dump(node)
    assert found == expected


async def test_plugin_views_budget_and_default_subagent(extension_project):
    project, module = extension_project
    runtime = Runtime(project_root=project, persist_dir="@/.flowing")
    runtime.set_model_tags("@/model-tags.yaml")
    plugin = module.RecordsPlugin()
    runtime.install(plugin)
    try:
        agent = await runtime.create_agent("@/budget-agent.fya")
        definitions = {tool.name: tool for tool in agent._assemble_context().tools}
        assert set(definitions) == {"search-policy", "search-orders"}
        assert all(set(tool.params_schema) == {"query"} for tool in definitions.values())
        for index in range(2):
            result = await agent.tool_call(ToolCall(id=f"policy-{index}", name="search-policy", args={"query": "returns"}))
            assert result.status == "completed"
            assert plugin.store.queries[-1]["scope"] == "policies"
        result = await agent.tool_call(ToolCall(id="blocked", name="search-policy", args={"query": "returns"}))
        assert result.status == "blocked"
        assert agent.remaining_policy_budget() == 0
        assert len(plugin.store.queries) == 2
        result = await agent.tool_call(ToolCall(id="orders", name="search-orders", args={"query": "order-7"}))
        assert result.status == "completed"
        assert plugin.store.queries[-1]["scope"] == "orders"
        child = await agent.create_subagent("@/reviewer.fya")
        assert child.locale == "en"
        identity = agent.node_id
        await agent.destroy()
        recovered = await runtime.get_agent(identity, strict=True)
        assert recovered.remaining_policy_budget() == 0
        assert runtime.get_resource("records:store") is plugin.store
        assert not plugin.store.closed
    finally:
        await runtime.shutdown()
    assert plugin.store.closed


async def test_python_and_fya_tool_definition_channels(extension_project):
    project, _ = extension_project
    runtime = Runtime(project_root=project, persist_dir="@/.flowing")
    try:
        runtime.register_tool("@/tools/normalize-title.py")
        runtime.register_tool("@/tools/format-title.fya")
        runtime.register_tool("@/tools/check.fya")
        runtime.register_tool("@/tools/find-record.fya")
        normalize = runtime.tool_registry.get("@/tools/normalize-title.py")
        formatter = runtime.tool_registry.get("@/tools/format-title.fya")
        assert normalize.execute(title="  First   title  ") == "First title"
        assert formatter.execute(title="  First   title  ", prefix="> ") == "> First title"
        assert set(formatter.definition.params_schema) == {"title", "prefix"}
        assert set(runtime.tool_registry.get("@/tools/check.fya").definition.params_schema) == {"path"}
        assert set(runtime.tool_registry.get("@/tools/find-record.fya").definition.params_schema) == {"record_id"}
    finally:
        await runtime.shutdown()
