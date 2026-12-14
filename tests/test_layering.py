"""Static governance of the package import graph, cognitive isolation, and runner boundaries."""

import ast
from graphlib import CycleError, TopologicalSorter
from importlib import import_module
from pathlib import Path
import re
import subprocess
import sys

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "a_share_research"

POLICY_STATEFUL = {"policy/registry.py", "policy/account_view.py", "policy/presentation.py", "policy/service.py"}
RESEARCH_MODELS = {"report.py", "forecasts.py", "valuation.py", "stance.py", "agenda.py", "batches.py", "charts.py"}
RESEARCH_CORE = {
    "prompts.py", "material.py", "checking.py", "reviewing.py", "drafts.py", "eval_report.py",
    "model_profile.py", "runner_process.py", "research_tools.py", "research_mcp.py", "research.py",
}
PURE_EXTRA = {
    "__init__.py", "gate.py", "contract.py", "tools/control.py", "account/__init__.py",
    "account/reconciliation.py", "account/positions.py", "account/cycle_models.py", "capital_simulation.py",
} | RESEARCH_MODELS
INFRA_MODULES = {
    "db.py", "fs_atomic.py", "research_queries.py", "skill_bundle.py", "screening_factors.py", "companies.py", "market.py",
    "sources.py", "conditions.py", "industry.py", "evidence.py", "disclosure_checks.py", "price.py",
    "consensus_backfill.py", "api_keys.py", "oauth_store.py", "oauth.py", "login_token.py",
}
ENTRY_MODULES = {
    "template_filters.py", "web.py", "web_auth.py", "web_account.py", "worker.py",
    "integrity.py", "backup.py", "deploy.py",
}
PURE_MODELS = RESEARCH_MODELS | {
    "screening_factors.py", "contract.py", "core/stock_codes.py", "core/json_schema.py", "core/market_data.py",
}

ALLOWED_TIERS = {
    "pure": {"pure"},
    "infra": {"pure", "infra"},
    "domain": {"pure", "infra", "domain"},
    "entry": {"pure", "infra", "domain", "entry"},
}
PROVIDER_IMPORTERS = {
    "market.py", "sources.py", "companies.py", "event_discovery.py", "research.py", "policy/service.py", "oauth.py",
}
LAZY_PROVIDERS = {
    "companies.py": ("stock_list", "cninfo_disclosures"),
    "oauth.py": ("github_user_id", "github_oauth"),
}
PURE_IMPORTS = {
    "__future__", "bisect", "calendar", "collections", "contextlib", "copy", "dataclasses", "datetime", "decimal",
    "hashlib", "jinja2", "json", "logging", "math", "numbers", "pydantic", "re", "statistics", "threading",
    "typing", "zoneinfo",
}
DISK_LOADERS = {"FileSystemLoader", "PackageLoader", "ModuleLoader", "FileSystemBytecodeCache"}
SQL_METHODS = {"execute", "executemany", "executescript"}


def _tier(path: str) -> str:
    """Assign each module to one of four directory-convention tiers; new business modules default to domain."""
    if path.startswith("core/providers/") or path in INFRA_MODULES:
        return "infra"
    if (path.startswith("core/") or (path.startswith("policy/") and path not in POLICY_STATEFUL)
            or path in PURE_EXTRA):
        return "pure"
    if (path.startswith("tools/") and path != "tools/control.py") or path in ENTRY_MODULES:
        return "entry"
    return "domain"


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


def test_package_four_tier_import_direction(graph):
    for path, targets in graph.items():
        source_tier = _tier(path)
        for target in targets:
            assert _tier(target) in ALLOWED_TIERS[source_tier], f"{path} ({source_tier}) -> {target} ({_tier(target)})"


def _assert_acyclic(graph):
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise AssertionError(f"import cycle: {exc.args[1]}") from exc


def test_package_import_graph_has_no_cycles(graph):
    _assert_acyclic(graph)


def _assert_subdomain(path, target):
    source_domain = path.split("/")[0]
    domain = target.split("/")[0].removesuffix(".py")
    edge = f"{path} -> {target}"
    if path == "db.py":
        assert target == "report.py", edge
    if source_domain == "core":
        assert domain == "core" or (path.startswith("core/providers/") and target == "fs_atomic.py"), edge
    if source_domain == "account":
        assert domain not in {"policy", "tools", "research", "research_tools", "screening", "web", "worker"}, edge
        assert target not in RESEARCH_MODELS, edge
    if path in (RESEARCH_CORE | RESEARCH_MODELS):
        assert domain not in {"account", "policy"}, edge
    if source_domain == "policy":
        assert not domain.startswith(("screening", "scans")) and domain not in {"tools", "web", "worker"}, edge
    if path in POLICY_STATEFUL:
        blocked = {m.removesuffix(".py") for m in RESEARCH_CORE} | {
            "scans", "ready_set", "event_discovery", "backtest", "validation", "hypotheses",
            "zones", "judgment_scoring", "reading", "overview", "candidates", "service",
        }
        assert domain not in blocked and not domain.startswith(("screening", "capital_")), edge
    if path in {"ready_set.py", "candidates.py", "event_discovery.py"}:
        assert domain != "policy", edge
    if path == "event_discovery.py":
        assert domain != "service", edge
    if path in PURE_MODELS:
        assert domain not in {"db", "sources", "market", "runner_process", "service",
                              "research", "screening", "web", "worker"}, edge
    if path == "tools/scheduling.py":
        assert target != "tools/registry.py", edge
    if path == "market.py":
        assert domain in {"db", "companies", "core", "industry"}, edge
    if path == "sources.py":
        assert domain != "screening", edge


def test_subdomain_import_direction(graph):
    for path, targets in graph.items():
        for target in targets:
            _assert_subdomain(path, target)


def _bindings(imported):
    result = {}
    for node, alias, target in imported:
        if isinstance(node, ast.Import) and not alias.asname:
            target = target.split(".")[0]
        result[alias.asname or alias.name.split(".")[0]] = target
    return result


def _qualified(expr, bindings):
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        return f"{_qualified(expr.value, bindings)}.{expr.attr}"
    if isinstance(expr, ast.Subscript):
        return _qualified(expr.value, bindings)
    return ""


def test_market_gateway_boundary(trees, imports):
    forbidden = {"a_share_research.screening._pro", "a_share_research.screening._trade_days"}
    importers, token_readers = set(), set()
    for path, tree in trees.items():
        if path.startswith("core/providers/"):
            continue
        source = (PACKAGE / path).read_text()
        if path != "market.py":
            assert "pro_api(" not in source, path
        if "TUSHARE_TOKEN" in source:
            token_readers.add(path)
        if path.startswith("policy/"):
            assert "TushareMarketDataProvider" not in source, path

        if path in LAZY_PROVIDERS:
            function, provider = LAZY_PROVIDERS[path]
            lazy_body = {
                node for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.name == function
                for statement in fn.body for node in ast.walk(statement)
            }
        bindings = _bindings(imports[path])
        for node, _, target in imports[path]:
            if path != "screening.py":
                assert target not in forbidden, (path, target)
            if target.startswith("a_share_research.core.providers"):
                importers.add(path)
                if path in LAZY_PROVIDERS:
                    assert target == f"a_share_research.core.providers.{provider}" and node in lazy_body, (path, target)

        if path != "screening.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    assert _qualified(node, bindings) not in forbidden, (path, node.lineno)
    assert importers <= PROVIDER_IMPORTERS, sorted(importers - PROVIDER_IMPORTERS)
    assert token_readers == {"market.py"}


def _assert_pure(path, tree):
    for node, _, target in _imports(path, tree):
        if path == "policy/identity.py" and target == "pathlib.PurePosixPath" and isinstance(node, ast.ImportFrom):
            continue
        root = target.split(".")[0]
        assert root in PURE_IMPORTS or root == PACKAGE.name, f"{path}:{node.lineno}: impure import {target}"
        if root == "jinja2":
            assert target.split(".")[-1] not in DISK_LOADERS, f"{path}:{node.lineno}: disk loader {target}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in DISK_LOADERS, f"{path}:{node.lineno}: disk loader {node.attr}"
        if isinstance(node, ast.Call):
            name = _qualified(node.func, {}).split(".")[-1]
            assert name not in {"open", "__import__", "read_text", "read_bytes"} | DISK_LOADERS | SQL_METHODS, (
                f"{path}:{node.lineno}: impure call {name}"
            )


def test_pure_computation_allowlist(trees):
    for path, tree in trees.items():
        if _tier(path) == "pure":
            _assert_pure(path, tree)


def _assert_closed_models(classes):
    from pydantic import BaseModel
    from pydantic.v1 import BaseModel as LegacyModel

    for cls in classes:
        if issubclass(cls, BaseModel):
            extra = cls.model_config.get("extra")
        elif issubclass(cls, LegacyModel):
            extra = cls.__config__.extra
        else:
            continue
        assert extra == "forbid", f"{cls.__module__}.{cls.__name__}: BaseModel must forbid extra fields"


def test_pure_pydantic_models_are_closed():
    for module, path in MODULE_PATHS.items():
        if _tier(path) == "pure":
            _assert_closed_models(
                cls for cls in vars(import_module(module)).values()
                if isinstance(cls, type) and cls.__module__ == module
            )


def test_paging_reads_are_reached_only_through_bounded_tool_arguments(trees):
    # SQLite treats LIMIT -1 as unbounded; only the registry validates these page limits.
    readers = {("ledger", "events"), ("cycle_store", "history")}
    found = set()
    for path, tree in trees.items():
        stem = Path(path).stem
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (node.value.id, node.attr) in readers:
                found.add(path)
            elif isinstance(node, ast.ImportFrom) and node.module and any(
                    (node.module.rsplit(".", 1)[-1], alias.name) in readers for alias in node.names):
                found.add(path)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and (stem, node.id) in readers:
                found.add(path)
    assert found == {"tools/registry.py"}


def _assert_no_sql(path, tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in SQL_METHODS, f"{path}:{node.lineno}: SQL call {node.func.attr}"


def test_presenters_do_not_issue_sql(trees):
    for path, tree in trees.items():
        if path.startswith("tools/") or (_tier(path) == "entry" and path not in {"integrity.py", "backup.py", "deploy.py"}):
            _assert_no_sql(path, tree)


def test_web_and_policy_page_do_not_load_heavy_dependencies(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", """
import os, sys
from pathlib import Path
from a_share_research import db
db.migrate_database(Path(os.environ["DATA_DIR"]) / "app.db").close()
import a_share_research.web as w
blocked = {"pandas", "numpy", "tushare", "akshare", "a_share_research.core.providers",
           "a_share_research.policy.monitor_engine", "a_share_research.policy.service", "a_share_research.tools.registry"}
assert not (blocked & sys.modules.keys()), sorted(blocked & sys.modules.keys())
from a_share_research.policy.presentation import owner_view
assert owner_view(w.conn)["status"] == "inactive"
assert not (blocked & sys.modules.keys()), sorted(blocked & sys.modules.keys())
"""],
        cwd=PACKAGE.parent,
        env={
            "DATA_DIR": str(tmp_path), "PUBLIC_BASE_URL": "http://127.0.0.1",
            "SESSION_SECRET": "layering-test-secret-32-characters", "DEV_LOGIN": "1",
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_http_gateways_do_not_load_market_dependencies():
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from a_share_research.core.providers import cninfo_disclosures, github_oauth, http_common, sina_quotes
for name in ("pandas", "numpy", "tushare", "akshare", "a_share_research.policy", "a_share_research.tools.registry"):
    assert name not in sys.modules, f"HTTP gateway loaded {name}"
"""],
        cwd=PACKAGE.parent, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_only_providers_and_deploy_import_network_clients(imports):
    network = {"requests", "httpx", "urllib.request", "http.client", "socket"}
    for path, imported in imports.items():
        if path == "deploy.py" or path.startswith("core/providers/"):
            continue
        for node, _, target in imported:
            assert not any(target == mod or target.startswith(mod + ".") for mod in network), (
                f"{path}:{node.lineno}: network import {target}"
            )


def _assert_runner_pure(path, source, evidence_names):
    escapes = re.search(r":\s*any\b|\bas\s+any\b|@ts-(?:ignore|expect-error)\b", source)
    assert not escapes, f"{path}: {escapes.group()}"
    for match in re.finditer(r"""(["'`])(\w+)\1""", source):
        assert match[2] not in evidence_names, f"{path}: hardcoded tool {match[2]}"


def test_runner_uses_server_tool_names_and_preserves_types():
    from a_share_research.research_tools import EVIDENCE_EXPLORE_TOOLS

    paths = sorted((PACKAGE.parent / "agent-runner").glob("*.ts"))
    assert paths and EVIDENCE_EXPLORE_TOOLS
    for path in paths:
        _assert_runner_pure(path.name, path.read_text(), EVIDENCE_EXPLORE_TOOLS)


@pytest.mark.parametrize("second", ["from a_share_research import stance", "from a_share_research import valuation"])
def test_rejects_same_tier_cycle_or_self_loop(second):
    sources = {"stance.py": "class C:\n def lazy(self):\n  from a_share_research import valuation", "valuation.py": second}
    with pytest.raises(AssertionError, match=r"import cycle: .*valuation.py"):
        _assert_acyclic({path: set(_dependencies(path, _imports(path, ast.parse(source)))) for path, source in sources.items()})


def test_rejects_environment_read_in_pure_module():
    with pytest.raises(AssertionError, match=r"stance.py:2: impure import os"):
        _assert_pure("stance.py", ast.parse("def lazy():\n import os\n return os.getenv('ENV')"))


def test_rejects_aliased_filesystem_loader_in_pure_module():
    tree = ast.parse("import jinja2 as j\nloader = j.FileSystemLoader\nloader('/tmp')")
    with pytest.raises(AssertionError, match=r"stance.py:2: disk loader FileSystemLoader"):
        _assert_pure("stance.py", tree)


def test_rejects_unclosed_model():
    from pydantic import BaseModel as Model

    class Draft(Model):
        pass

    with pytest.raises(AssertionError, match=r"\.Draft: BaseModel must forbid"):
        _assert_closed_models([Draft])


def test_rejects_indirect_model_reopening_imported_closed_base():
    from a_share_research.account.reconciliation import Value as Parent

    class Child(Parent):
        pass

    class Reopened(Child, extra="allow"):
        pass

    _assert_closed_models([Child])
    with pytest.raises(AssertionError, match=r"\.Reopened: BaseModel must forbid"):
        _assert_closed_models([Reopened])


def test_rejects_account_importing_policy():
    path = "account/ledger.py"
    tree = ast.parse("def lazy():\n from a_share_research.policy import domain")
    with pytest.raises(AssertionError, match=r"account/ledger.py -> policy/domain.py"):
        for target in _dependencies(path, _imports(path, tree)):
            _assert_subdomain(path, target)


def test_rejects_worker_sql():
    with pytest.raises(AssertionError, match=r"worker.py:1: SQL call execute"):
        _assert_no_sql("worker.py", ast.parse("conn.execute('SELECT 1')"))


def test_rejects_runner_type_escape():
    with pytest.raises(AssertionError, match="runner.ts: as any"):
        _assert_runner_pure("runner.ts", "const value = payload as any", set())


def test_type_check_exclusions_name_existing_modules_only():
    """The ty exclusion list only shrinks; a deleted or renamed module must leave it too."""
    import tomllib

    excluded = tomllib.loads((PACKAGE.parent / "pyproject.toml").read_text())["tool"]["ty"]["src"]["exclude"]
    assert excluded == sorted(set(excluded))
    assert [path for path in excluded if not (PACKAGE.parent / path).is_file()] == []
