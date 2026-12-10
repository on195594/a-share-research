"""Web, market gateway, research and policy → account → core import boundaries."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import subprocess
import sys

import pytest

from a_share_research import db

PACKAGE = Path(__file__).resolve().parents[1] / "a_share_research"
PURE_MODULES = (
    "valuation", "stance", "forecasts", "agenda", "screening_factors",
    "batches", "core/stock_codes", "core/json_schema", "core/market_data",
) + tuple(name for name in ("report", "contract") if (PACKAGE / f"{name}.py").exists())
FORBIDDEN = {"db", "sources", "market", "runner_process", "service", "research", "screening", "web", "worker"}
LAYER_FORBIDDEN = {
    "core": {
        "account", "policy", "tools", "research", "research_tools", "material",
        "evidence", "db", "web", "worker", "screening",
    },
    "account": {
        "policy", "tools", "research", "research_tools", "screening", "web", "worker",
    },
    "policy": {
        "tools", "web", "worker", "screening",
    },
    "ready_set.py": {"policy"},
    "candidates.py": {"policy"},
    "event_discovery.py": {"policy"},
}


@pytest.mark.parametrize("path", [
    path for layer in LAYER_FORBIDDEN
    for path in ([PACKAGE / layer] if layer.endswith(".py") else sorted((PACKAGE / layer).rglob("*.py")))
], ids=lambda path: str(path.relative_to(PACKAGE)))
def test_layer_import_direction(path):
    relative = path.relative_to(PACKAGE)
    forbidden = LAYER_FORBIDDEN[relative.parts[0]]
    package = ".".join((PACKAGE.name, *relative.parts[:-1]))
    violations = []
    # Walk every node, including lazy imports inside functions and classes.
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        else:
            continue
        for name in names:
            if name.startswith("a_share_research.") and name.split(".")[1] in forbidden:
                violations.append(f"{node.lineno}: {name}")
    assert not violations, f"{relative}: forbidden imports {violations}"


def test_web_does_not_load_market_dependencies(tmp_path):
    db.migrate_database(tmp_path / "app.db").close()
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
import a_share_research.web
for name in ("pandas", "tushare", "akshare", "numpy", "a_share_research.core.providers",
             "a_share_research.policy", "a_share_research.tools.registry"):
    assert name not in sys.modules, f"web loaded {name}"
"""],
        cwd=PACKAGE.parent,
        env={
            "DATA_DIR": str(tmp_path),
            "PUBLIC_BASE_URL": "http://127.0.0.1",
            "SESSION_SECRET": "layering-test-secret-32-characters",
            "DEV_LOGIN": "1",
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_policy_page_read_loads_metadata_without_policy_runtime_or_market(tmp_path):
    db.migrate_database(tmp_path / "app.db").close()
    result=subprocess.run([sys.executable,'-c','''
import sys
import a_share_research.web as web
from a_share_research.policy.presentation import owner_view, registered_profiles
assert owner_view(web.conn)['status']=='inactive'
assert registered_profiles(web.conn)==[]
for name in ('pandas','numpy','tushare','akshare','a_share_research.policy.v0',
             'a_share_research.policy.evaluation','a_share_research.policy.capture',
             'a_share_research.core.providers'):
    assert name not in sys.modules, f'policy page loaded {name}'
'''],cwd=PACKAGE.parent,env={'DATA_DIR':str(tmp_path),'PUBLIC_BASE_URL':'http://127.0.0.1',
        'SESSION_SECRET':'layering-test-secret-32-characters','DEV_LOGIN':'1'},
        capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr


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


def _module_imports(node):
    # Include conditional module imports, but not imports inside functions or classes.
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            module = f"a_share_research.{module}".rstrip(".")
        yield module
        yield from (f"{module}.{alias.name}" for alias in node.names)
    for child in ast.iter_child_nodes(node):
        yield from _module_imports(child)


@pytest.mark.parametrize("module", PURE_MODULES)
def test_pure_module_imports(module):
    tree = ast.parse((PACKAGE / f"{module}.py").read_text())
    violations = {
        name for name in _module_imports(tree)
        if name.startswith("a_share_research.") and name.split(".")[1] in FORBIDDEN
    }
    assert not violations, f"{module}: forbidden imports {sorted(violations)}"


def test_package_uses_absolute_imports():
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, (str(path.relative_to(PACKAGE)), node.lineno)


# The policy capture only checks that the market credential is configured before refreshing its cache.
TOKEN_READERS = {"market.py", "policy/capture.py"}
# Transitional direct provider users outside market.py; shrink this list, never grow it.
PROVIDER_IMPORTERS = {
    "market.py", "sources.py", "companies.py", "event_discovery.py", "research.py",
    "policy/capture.py", "policy/daily_brief.py", "policy/v0/commands_holdings.py", "policy/v0/market_quotes.py",
}


def test_market_gateway_boundary():
    forbidden = {"a_share_research.screening._pro", "a_share_research.screening._trade_days"}
    importers = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        name = path.relative_to(PACKAGE).as_posix()
        if name.startswith("core/providers/"):
            continue  # the provider library owns its client and credential
        source = path.read_text()
        if name != "market.py":
            assert "pro_api(" not in source, name
        if name not in TOKEN_READERS:
            assert "TUSHARE_TOKEN" not in source, name
        if name.startswith("policy/"):
            # Policy market data goes through market.market_data_provider() and its raw-response cache.
            assert "TushareMarketDataProvider" not in source, name

        tree = ast.parse(source)
        imports = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports[alias.asname or alias.name.split(".")[0]] = (
                        alias.name if alias.asname else alias.name.split(".")[0]
                    )
                    _check_dependency(name, alias.name)
                    if alias.name.startswith("a_share_research.core.providers") and not name.startswith("core/"):
                        importers.add(name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for alias in node.names:
                    target = f"{module}.{alias.name}"
                    imports[alias.asname or alias.name] = target
                    _check_dependency(name, target)
                    if target.startswith("a_share_research.core.providers") and not name.startswith("core/"):
                        importers.add(name)
                    if name != "screening.py":
                        assert target not in forbidden, (name, target)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            parts = []
            root = node
            while isinstance(root, ast.Attribute):
                parts.append(root.attr)
                root = root.value
            if isinstance(root, ast.Name):
                target = ".".join([imports.get(root.id, root.id), *reversed(parts)])
                if name != "screening.py":
                    assert target not in forbidden, (name, target)
    assert importers <= PROVIDER_IMPORTERS, sorted(importers - PROVIDER_IMPORTERS)


def _check_dependency(name: str, target: str) -> None:
    if not target.startswith("a_share_research."):
        return
    dependency = target.split(".")[1]
    if name == "market.py":
        assert dependency in {"db", "companies", "core"}, target  # core is the merged provider library
    if name == "sources.py":
        assert dependency != "screening", target
