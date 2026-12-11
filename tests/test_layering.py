"""Static governance of the complete package and its Web and runner entry points."""

import ast
from collections import Counter
from functools import cache
from pathlib import Path
import re
import subprocess
import sys

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "a_share_research"

# Paths are explicit, including package initializers. A new file needs a tier decision.
TIER_MAP = {
    path: tier
    for tier, paths in {
        "0": """
            __init__.py core/__init__.py core/boards.py core/stock_codes.py core/trading_costs.py
            core/account_nav.py core/json_schema.py core/market_data.py gate.py contract.py
            report.py forecasts.py valuation.py stance.py agenda.py batches.py charts.py tools/control.py
            account/__init__.py account/reconciliation.py account/positions.py account/cycle_models.py
            policy/__init__.py policy/identity.py policy/domain.py policy/framework_catalog.py policy/models.py
            policy/risk.py policy/position_size.py policy/portfolio_scenario.py policy/research_cards.py
            policy/monitor_engine.py capital_simulation.py
        """,
        "1": """
            db.py research_queries.py skill_bundle.py screening_factors.py core/providers/__init__.py
            core/providers/http_common.py core/providers/tushare_common.py core/providers/tushare_financials.py
            core/providers/tushare_fundamentals.py core/providers/tushare_quotes.py core/providers/tushare_valuation.py
            core/providers/sina_quotes.py core/providers/cninfo_disclosures.py core/providers/github_oauth.py
            companies.py market.py sources.py conditions.py industry.py evidence.py disclosure_checks.py
            price.py consensus_backfill.py api_keys.py oauth_store.py oauth.py login_token.py
        """,
        "2A": """
            account/evidence.py account/position_store.py account/cycle_store.py account/ledger.py
            account/audit.py account/nav.py
        """,
        "2B": """
            prompts.py material.py checking.py reviewing.py drafts.py eval_report.py model_profile.py
            runner_process.py research_tools.py research_mcp.py research.py
        """,
        "2C-1": "policy/registry.py policy/account_view.py policy/presentation.py policy/service.py",
        "2C-2": """
            scans.py ready_set.py event_discovery.py screening.py backtest.py validation.py hypotheses.py
            zones.py judgment_scoring.py capital_quotes.py
        """,
        "2C-3": """
            reading.py capital_recommendations.py overview.py candidates.py capital_snapshot.py
            capital_material.py capital_scoring.py capital_decide.py
        """,
        "2D": "service.py",
        "3": """
            template_filters.py tools/__init__.py tools/advisor_text.py tools/scheduling.py tools/registry.py
            tools/remote_mcp.py web.py web_auth.py web_account.py worker.py integrity.py backup.py deploy.py
        """,
    }.items()
    for path in paths.split()
}
ALLOWED_TIERS = {
    "0": {"0"},
    "1": {"0", "1"},
    "2A": {"0", "1", "2A"},
    "2B": {"0", "1", "2B"},
    "2C-1": {"0", "1", "2A", "2C-1"},
    "2C-2": {"0", "1", "2A", "2B", "2C-1", "2C-2"},
    "2C-3": {"0", "1", "2A", "2B", "2C-1", "2C-2", "2C-3"},
    "2D": {"0", "1", "2A", "2B", "2C-1", "2C-2", "2C-3", "2D"},
    "3": set(TIER_MAP.values()),
}
RESEARCH_MODELS = {"report.py", "forecasts.py", "valuation.py", "stance.py", "agenda.py", "batches.py", "charts.py"}
PURE_MODULES = RESEARCH_MODELS | {
    "screening_factors.py", "contract.py", "core/stock_codes.py", "core/json_schema.py", "core/market_data.py",
}
FORBIDDEN = {"db", "sources", "market", "runner_process", "service", "research", "screening", "web", "worker"}
LAYER_FORBIDDEN = {
    "core": {"account", "policy", "tools", "research", "research_tools", "material", "evidence", "db",
             "web", "worker", "screening"},
    "account": {"policy", "tools", "research", "research_tools", "screening", "web", "worker"},
    "policy": {"tools", "web", "worker", "screening"},
    "ready_set.py": {"policy"},
    "candidates.py": {"policy"},
    "event_discovery.py": {"policy", "service"},
}
TOKEN_READERS = {"market.py"}
# Direct users outside the provider library. The OAuth and company lookups are lazy.
PROVIDER_IMPORTERS = {
    "market.py", "sources.py", "companies.py", "event_discovery.py", "research.py", "policy/service.py", "oauth.py",
}
LAZY_PROVIDERS = {
    "companies.py": ("stock_list", "cninfo_disclosures"),
    "oauth.py": ("github_user_id", "github_oauth"),
}


def _module(path):
    parts = [PACKAGE.name, *Path(path).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


MODULE_PATHS = {_module(path): path for path in TIER_MAP}


@pytest.fixture(scope="module")
def trees():
    return {
        path.relative_to(PACKAGE).as_posix(): ast.parse(path.read_text(), filename=str(path))
        for path in sorted(PACKAGE.rglob("*.py"))
    }


def _assert_registered(paths):
    paths = set(paths)
    unknown = sorted(paths - TIER_MAP.keys())
    missing = sorted(TIER_MAP.keys() - paths)
    assert not unknown and not missing, f"unregistered: {unknown}, missing: {missing}"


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


def _dependencies(path, tree):
    for node, _, target in _imports(path, tree):
        if target == PACKAGE.name or target.startswith(PACKAGE.name + "."):
            # 'from package import submodule' targets the submodule. An imported
            # function/value instead points to the module (possibly __init__) defining it.
            module = target if target in MODULE_PATHS or isinstance(node, ast.Import) else node.module
            assert module in MODULE_PATHS, f"{path}:{node.lineno}: unknown module {module}"
            yield MODULE_PATHS[module]


def test_package_tier_map_and_import_direction(trees):
    _assert_registered(trees)
    assert Counter(TIER_MAP.values()) == {
        "0": 33, "1": 27, "2A": 6, "2B": 11, "2C-1": 4, "2C-2": 10, "2C-3": 8, "2D": 1, "3": 13,
    }
    for path, tree in trees.items():
        for target in _dependencies(path, tree):
            assert TIER_MAP[target] in ALLOWED_TIERS[TIER_MAP[path]], f"{path} -> {target}"


def _assert_acyclic(graph):
    """Tarjan's SCCs. A singleton is a cycle only when it imports itself."""
    indices = {}
    low = {}
    stack = []
    active = set()

    def visit(path):
        indices[path] = low[path] = len(indices)
        stack.append(path)
        active.add(path)
        for target in sorted(graph[path]):
            if target not in indices:
                visit(target)
                low[path] = min(low[path], low[target])
            elif target in active:
                low[path] = min(low[path], indices[target])
        if low[path] == indices[path]:
            component = []
            while True:
                member = stack.pop()
                active.remove(member)
                component.append(member)
                if member == path:
                    break
            assert len(component) == 1 and path not in graph[path], f"import cycle: {sorted(component)}"

    for path in sorted(graph):
        if path not in indices:
            visit(path)


def test_package_import_graph_has_no_cycles(trees):
    _assert_acyclic({path: set(_dependencies(path, tree)) for path, tree in trees.items()})


def _assert_subdomain(path, target):
    source_domain = path.split("/")[0]
    domain = target.split("/")[0].removesuffix(".py")
    edge = f"{path} -> {target}"
    assert path != "db.py", edge
    assert domain not in LAYER_FORBIDDEN.get(source_domain, ()), edge
    if source_domain == "core":
        assert domain == "core", edge
    if source_domain == "account":
        assert target not in RESEARCH_MODELS, edge
    if TIER_MAP[path] == "2B" or path in RESEARCH_MODELS:
        assert domain not in {"account", "policy"}, edge
    if source_domain == "policy":
        assert not domain.startswith(("screening", "scans")), edge
    if path in PURE_MODULES:
        assert domain not in FORBIDDEN, edge
    if path == "tools/scheduling.py":
        assert target != "tools/registry.py", edge
    if path == "market.py":
        assert domain in {"db", "companies", "core", "industry"}, edge
    if path == "sources.py":
        assert domain != "screening", edge


def test_subdomain_import_direction(trees):
    for path, tree in trees.items():
        for target in _dependencies(path, tree):
            _assert_subdomain(path, target)


def _bindings(path, tree):
    result = {}
    for node, alias, target in _imports(path, tree):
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


def test_market_gateway_boundary(trees):
    forbidden = {"a_share_research.screening._pro", "a_share_research.screening._trade_days"}
    importers = set()
    token_readers = set()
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
        bindings = _bindings(path, tree)
        for node, _, target in _imports(path, tree):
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
    assert token_readers == TOKEN_READERS


PURE_IMPORTS = {
    "__future__", "bisect", "calendar", "collections", "contextlib", "copy", "dataclasses", "datetime", "decimal",
    "hashlib", "jinja2", "json", "logging", "math", "numbers", "pydantic", "re", "statistics", "threading",
    "typing", "zoneinfo",
}
DISK_LOADERS = {"FileSystemLoader", "PackageLoader", "ModuleLoader", "FileSystemBytecodeCache"}
SQL_METHODS = {"execute", "executemany", "executescript"}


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
        if TIER_MAP[path] == "0":
            _assert_pure(path, tree)


def _assert_closed_models(trees):
    """Follow local and imported bases by qualified name; catch subclasses reopening a closed base."""
    models = {}
    reexports = {}

    def collect(node, module, scope, bindings):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            imported = _bindings(module, node)
            bindings.update(imported)
            if module == scope:
                reexports.update({f"{module}.{name}": target for name, target in imported.items()})
            return
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = f"{scope}.{node.name}"
            if isinstance(node, ast.ClassDef):
                bases = [_qualified(base, bindings) for base in node.bases]
                bindings[node.name] = scope
                bindings = bindings.copy()
                models[scope] = node, bases, bindings
            else:
                bindings = bindings.copy()
        for child in ast.iter_child_nodes(node):
            collect(child, module, scope, bindings)

    for path, tree in trees.items():
        module = _module(path)
        collect(tree, module, module, {})

    def configured_extra(keywords, default):
        for kw in keywords:
            if kw.arg == "extra":
                return "forbid" if isinstance(kw.value, ast.Constant) and kw.value.value == "forbid" else "open"
            if kw.arg is None:  # An unpacked config cannot be proved closed.
                return "unknown"
        return default

    @cache
    def extra(name):
        if name in {"pydantic.BaseModel", "pydantic.main.BaseModel", "pydantic.v1.BaseModel", "pydantic.v1.main.BaseModel"}:
            return "ignore"  # Pydantic's default
        if name not in models:
            return extra(reexports[name]) if name in reexports else None
        node, bases, bindings = models[name]
        inherited = [mode for base in bases if (mode := extra(base)) is not None]
        if not inherited:
            return None
        mode = inherited[-1]
        for statement in node.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                if any(isinstance(target, ast.Name) and target.id == "model_config" for target in targets):
                    config = statement.value
                    if not isinstance(config, ast.Call) or _qualified(config.func, bindings) != "pydantic.ConfigDict":
                        return "unknown"
                    mode = configured_extra(config.keywords, mode)
        return configured_extra(node.keywords, mode)

    for name in sorted(models):
        assert extra(name) in {None, "forbid"}, f'{name}: BaseModel must forbid extra fields'


def test_pure_pydantic_models_are_closed(trees):
    _assert_closed_models({path: tree for path, tree in trees.items() if TIER_MAP[path] == "0"})


def _assert_no_sql(path, tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in SQL_METHODS, f"{path}:{node.lineno}: SQL call {node.func.attr}"


def test_presenters_do_not_issue_sql(trees):
    for path, tree in trees.items():
        if path.startswith("tools/") or (TIER_MAP[path] == "3" and path not in {"integrity.py", "backup.py", "deploy.py"}):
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


def test_only_providers_and_deploy_import_network_clients(trees):
    network = {"requests", "httpx", "urllib.request", "http.client", "socket"}
    for path, tree in trees.items():
        if path == "deploy.py" or path.startswith("core/providers/"):
            continue
        for node, _, target in _imports(path, tree):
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


# Each synthetic regression runs the same checker as the real-tree gate.
def test_rejects_unregistered_module():
    with pytest.raises(AssertionError, match=r"unregistered: \['unregistered.py'\]"):
        _assert_registered(TIER_MAP.keys() | {"unregistered.py"})


@pytest.mark.parametrize("second", ["from a_share_research import stance", "from a_share_research import valuation"])
def test_rejects_same_tier_cycle_or_self_loop(second):
    sources = {"stance.py": "class C:\n def lazy(self):\n  from a_share_research import valuation", "valuation.py": second}
    with pytest.raises(AssertionError, match=r"import cycle: .*valuation.py"):
        _assert_acyclic({path: set(_dependencies(path, ast.parse(source))) for path, source in sources.items()})


def test_rejects_environment_read_in_pure_module():
    with pytest.raises(AssertionError, match=r"stance.py:2: impure import os"):
        _assert_pure("stance.py", ast.parse("def lazy():\n import os\n return os.getenv('ENV')"))


def test_rejects_aliased_filesystem_loader_in_pure_module():
    tree = ast.parse("import jinja2 as j\nloader = j.FileSystemLoader\nloader('/tmp')")
    with pytest.raises(AssertionError, match=r"stance.py:2: disk loader FileSystemLoader"):
        _assert_pure("stance.py", tree)


def test_rejects_unclosed_model():
    with pytest.raises(AssertionError, match=r"report\.Draft: BaseModel must forbid"):
        _assert_closed_models({"report.py": ast.parse("from pydantic import BaseModel as Model\nclass Draft(Model): pass")})


def test_rejects_unclosed_local_model_when_another_scope_reuses_its_name():
    tree = ast.parse("""
def make_model():
    from pydantic import BaseModel as Base
    class Draft(Base): pass
class Elsewhere:
    from datetime import date as Base
    class Draft(Base): pass
""")
    with pytest.raises(AssertionError, match=r"make_model\.Draft: BaseModel must forbid"):
        _assert_closed_models({"report.py": tree})


def test_rejects_indirect_model_reopening_imported_closed_base():
    sources = {
        "report.py": "import pydantic as p\nclass Draft(p.BaseModel):\n model_config = p.ConfigDict(extra='forbid')",
        "stance.py": "from a_share_research.report import Draft as Parent\nclass Child(Parent): pass\n"
                     "class Reopened(Child, extra='allow'): pass",
    }
    with pytest.raises(AssertionError, match=r"stance\.Reopened: BaseModel must forbid"):
        _assert_closed_models({path: ast.parse(source) for path, source in sources.items()})


def test_rejects_account_importing_policy():
    path = "account/ledger.py"
    tree = ast.parse("def lazy():\n from a_share_research.policy import domain")
    with pytest.raises(AssertionError, match=r"account/ledger.py -> policy/domain.py"):
        for target in _dependencies(path, tree):
            _assert_subdomain(path, target)


def test_rejects_worker_sql():
    with pytest.raises(AssertionError, match=r"worker.py:1: SQL call execute"):
        _assert_no_sql("worker.py", ast.parse("conn.execute('SELECT 1')"))


def test_rejects_runner_type_escape():
    with pytest.raises(AssertionError, match="runner.ts: as any"):
        _assert_runner_pure("runner.ts", "const value = payload as any", set())
