"""Static governance of the package import graph, cognitive isolation, and runner boundaries."""

import ast
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "a_share_research"

RESEARCH_MODELS = {"report.py", "forecasts.py", "valuation.py", "stance.py", "agenda.py", "batches.py", "charts.py"}
RUNNER_SHARED = {"model_profile.py", "runner_mcp.py", "runner_process.py", "fast_mcp.py"}
PORTFOLIO = {"portfolio_analysis.py", "portfolio_evidence.py", "portfolio_facts.py"}
JUDGMENTS = {
    "overview.py", "holdings_context.py", "service.py", "scans.py", "reading.py", "research_queries.py", "research.py",
    "research_mcp.py", "research_tools.py", "announcement_labels.py",
}
RESEARCH_CORE = {
    "formats.py", "prompts.py", "material.py", "checking.py", "reviewing.py", "memo.py", "workspace.py", "drafts.py",
    "eval_report.py", "research_tools.py", "research_mcp.py", "research.py",
}


def _module(path: str) -> str:
    parts = [PACKAGE.name, *Path(path).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULE_PATHS = {_module(p.relative_to(PACKAGE).as_posix()): p.relative_to(PACKAGE).as_posix()
                for p in sorted(PACKAGE.rglob("*.py"))}


@pytest.fixture(scope="module")
def trees():
    return {
        path: ast.parse((PACKAGE / path).read_text(), filename=str(PACKAGE / path))
        for path in MODULE_PATHS.values()
    }


def _imports(path, tree):
    """Yield each imported name, including class, function and TYPE_CHECKING scopes."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}:{node.lineno}: relative import"
            for alias in node.names:
                yield node, alias, f"{node.module}.{alias.name}"


@pytest.fixture(scope="module")
def imports(trees):
    return {path: list(_imports(path, tree)) for path, tree in trees.items()}


def _dependencies(path, imported):
    for node, _, target in imported:
        if target == PACKAGE.name or target.startswith(PACKAGE.name + "."):
            module = target if target in MODULE_PATHS or isinstance(node, ast.Import) else node.module
            assert module in MODULE_PATHS, f"{path}:{node.lineno}: unknown module {module}"
            yield MODULE_PATHS[module]


@pytest.fixture(scope="module")
def graph(imports):
    return {path: set(_dependencies(path, imported)) for path, imported in imports.items()}


def test_package_import_graph_has_no_cycles(graph):
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise AssertionError(f"import cycle: {exc.args[1]}") from exc


def _reachable(graph, start):
    seen, pending = set(), list(graph.get(start, ()))
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(graph.get(node, ()))
    return seen


def test_core_domain_isolation(graph):
    for path, targets in graph.items():
        source_domain = path.split("/")[0]
        # Direct edges alone let a shared query module carry policy or capital into an isolated domain.
        reached = _reachable(graph, path)
        policy = {p for p in reached if p.startswith("policy/")}
        capital = {p for p in reached if p.startswith("capital_")}
        if source_domain == "account":
            assert not (found := policy | capital | reached & JUDGMENTS), f"{path} transitively imports {sorted(found)}"
        if path in RESEARCH_CORE | RESEARCH_MODELS | RUNNER_SHARED | {"research_queries.py"}:
            assert not (found := policy | capital), f"{path} transitively imports {sorted(found)}"
        if path in PORTFOLIO:
            assert not (found := policy | capital | reached & JUDGMENTS), f"{path} transitively imports {sorted(found)}"
        for target in targets:
            domain = target.split("/")[0].removesuffix(".py")
            edge = f"{path} -> {target}"
            if source_domain == "account":
                assert domain not in {"policy", "tools", "research", "research_tools", "screening", "web", "worker"}, edge
                assert target not in RESEARCH_MODELS, edge
            if path in (RESEARCH_CORE | RESEARCH_MODELS | RUNNER_SHARED):
                assert domain not in {"account", "policy"}, edge
            if path in PORTFOLIO:
                assert domain != "report", edge  # Shared plumbing may still reach report's table types.
            if path in {"ready_set.py", "candidates.py", "event_discovery.py", "screening.py"}:
                # Discovery reads which boards the account may trade, never a policy judgment.
                assert domain != "policy" or target == "policy/state.py", edge
            if source_domain == "policy":
                assert not domain.startswith(("screening", "scans", "capital")) and domain not in {"overview", "tools", "web", "worker"}, edge
    assert "overview.py" not in graph["capital_snapshot.py"]
    state = {p for p in _reachable(graph, "policy/state.py") if p.startswith(("policy/", "account/"))}
    assert state == {"policy/identity.py", "policy/risk.py", "account/reconciliation.py"}
    for path in ("candidates.py", "holdings_context.py"):
        assert "overview.py" not in _reachable(graph, path), path


def test_task_mcp_and_runner_boundaries(graph):
    """Shared MCP protocol and process launcher sit below task handlers; private task MCPs stay task-local."""
    for path, targets in graph.items():
        if "research_mcp.py" in targets:
            assert path == "research.py", path
        if "fast_mcp.py" in targets:
            assert path in {"capital_decide.py", "portfolio_analysis.py", "announcement_labels.py"}, path
    research_private = {"research.py", "research_mcp.py", "research_tools.py", "checking.py", "memo.py"}
    other_tasks = PORTFOLIO | {"capital_decide.py", "announcement_labels.py"}
    task_material = {"workspace.py", "material.py", "sources.py", "market.py"}
    for infra in RUNNER_SHARED:
        reached = _reachable(graph, infra) & (
            research_private | other_tasks | task_material | {"fast_mcp.py", "scans.py", "web.py", "worker.py"})
        assert not reached, f"{infra} transitively imports {sorted(reached)}"
    for path in other_tasks:
        reached = _reachable(graph, path) & research_private
        assert not reached, f"{path} transitively imports {sorted(reached)}"
    assert not (_reachable(graph, "announcement_labels.py") & (PORTFOLIO | {"capital_decide.py"}))
    assert not (_reachable(graph, "formats.py") & (RESEARCH_CORE | RESEARCH_MODELS | RUNNER_SHARED))
    capital_domain = {"capital_recommendations.py", "capital_snapshot.py", "capital_material.py", "capital_scoring.py"}
    assert "prompts.py" not in graph["research.py"]  # Orchestration delegates wording to the task MCP.
    evidence_domain = {"material.py", "workspace.py", "memo.py", "checking.py", "evidence.py", "research_tools.py",
                       "drafts.py", "report.py", "valuation.py", "portfolio_facts.py"}
    for path in capital_domain | evidence_domain | {"account/reconciliation.py", "account/cycle_models.py"}:
        assert "prompts.py" not in _reachable(graph, path), f"{path} transitively imports prompts.py"
    assert not (_reachable(graph, "prompts.py") & (
        RESEARCH_MODELS | research_private | other_tasks | capital_domain | RUNNER_SHARED | {"scans.py", "web.py", "worker.py"}
    ))


def test_network_and_market_gateway_boundaries(trees, imports):
    network = {"requests", "httpx", "urllib.request", "http.client", "socket"}
    token_readers = set()
    for path, tree in trees.items():
        if not path.startswith("core/providers/"):
            source = (PACKAGE / path).read_text()
            if path != "market.py":
                assert "pro_api(" not in source, path
            if "TUSHARE_TOKEN" in source:
                token_readers.add(path)
            if path.startswith("policy/"):
                assert "TushareMarketDataProvider" not in source, path
        if path != "deploy.py" and not path.startswith("core/providers/"):
            for node, _, target in imports[path]:
                assert not any(target == mod or target.startswith(mod + ".") for mod in network), (
                    f"{path}:{node.lineno}: network import {target}"
                )
    assert token_readers == {"market.py"}


def test_runner_uses_server_tool_names_and_preserves_types():
    from a_share_research.research_tools import EVIDENCE_TOOLS

    paths = sorted((PACKAGE.parent / "agent-runner").glob("*.ts"))
    assert paths and EVIDENCE_TOOLS
    for path in paths:
        source = path.read_text()
        escapes = re.search(r":\s*any\b|\bas\s+any\b|@ts-(?:ignore|expect-error)\b", source)
        assert not escapes, f"{path.name}: {escapes.group()}"
        for match in re.finditer(r"""(["'`])(\w+)\1""", source):
            assert match[2] not in EVIDENCE_TOOLS, f"{path.name}: hardcoded tool {match[2]}"


def test_type_check_exclusions_name_existing_modules_only():
    """The ty exclusion list only shrinks; a deleted or renamed module must leave it too."""
    import tomllib

    excluded = tomllib.loads((PACKAGE.parent / "pyproject.toml").read_text())["tool"]["ty"]["src"]["exclude"]
    assert excluded == sorted(set(excluded))
    assert [path for path in excluded if not (PACKAGE.parent / path).is_file()] == []
