"""Prepared client bundles must not install, connect, expose credentials, or change existing configuration."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tomllib

import pytest

spec=importlib.util.spec_from_file_location('client_prepare',Path(__file__).parents[1]/'ops/clients/prepare.py')
prepare=importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)

MCP_URL = 'https://research.example:8443/mcp'


@pytest.fixture(autouse=True)
def bundle_repo(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    for name in ('scripts/ashare.py', 'skill/a-share/SKILL.md', 'ops/clients/prepare.py'):
        (root/name).parent.mkdir(parents=True)
        shutil.copyfile(prepare.ROOT/name, root/name)
    subprocess.run(['git','init','-q',root],check=True)
    subprocess.run(['git','add','.'],cwd=root,check=True)
    subprocess.run(['git','-c','user.name=test','-c','user.email=test@localhost','commit','-qm','baseline'],cwd=root,check=True)
    monkeypatch.setattr(prepare,'ROOT',root)
    return root


def test_dirty_bundle_inputs_refused_before_output(tmp_path, bundle_repo):
    (bundle_repo/'skill/uncommitted').touch()
    with pytest.raises(ValueError, match='未提交'):
        prepare.prepare(tmp_path/'out',tmp_path/'home',MCP_URL)
    assert not (tmp_path/'out').exists()


def test_bundle_is_parseable_disabled_and_keeps_host_state_untouched(tmp_path):
    home=tmp_path/'home with spaces'
    home.mkdir()
    existing=home/'.codex'
    existing.mkdir()
    config=existing/'config.toml'
    config.write_text('model = "existing"\n')
    output=tmp_path/'prepared'
    manifest=prepare.prepare(output,home,MCP_URL)
    assert config.read_text()=='model = "existing"\n'
    assert not (home/'.local').exists() and not (home/'.config').exists()
    assert manifest['status']=='prepared-only' and 'role' not in manifest
    assert (output/'bin/ashare').stat().st_mode&0o777==0o700
    for relative,digest in manifest['files'].items():
        assert hashlib.sha256((output/relative).read_bytes()).hexdigest()==digest
    assert manifest['cli_config_destination'] == str(home/'.config/ashare/hermes-assistant.json')
    assert manifest['skill_destinations']['pi'] == str(home/'.pi/agent/skills/a-share')
    assert json.loads((output/'credentials.example.json').read_text()) == {'url': MCP_URL, 'token': ''}
    codex=tomllib.loads((output/'configs/codex.config.toml').read_text())['mcp_servers']['ashare']
    records={'codex':codex}
    for host,file,root in [('claude','claude.mcp.json','mcpServers'),('hermes','hermes.config.json','mcp_servers'),
                           ('agy','agy/ashare/mcp_config.json','mcpServers'),('pi','pi.mcp.json','mcpServers')]:
        records[host]=json.loads((output/'configs'/file).read_text())[root]['ashare']
    for host, value in records.items():
        assert value['url'] == MCP_URL
        assert not {'command', 'args', 'env'} & value.keys()
        token_var = f'ASHARE_{host.upper()}_ASSISTANT_TOKEN'
        if host == 'codex':
            assert value['bearer_token_env_var'] == token_var
        else:
            assert value['headers'] == {'Authorization': 'Bearer ${' + token_var + '}'}
        if host == 'agy':
            assert [item['name'] for item in value['variables']] == [token_var]
    assert json.loads((output/'configs/agy/ashare/plugin.json').read_text())['name'] == 'ashare'
    assert all(records[host]['enabled'] is False for host in ('codex','hermes','pi'))
    pi_config = json.loads((output/'configs/pi.mcp.json').read_text())
    assert pi_config['$schema'] == 'https://pi.dev/schemas/mcp.schema.json'
    assert records['pi']['description'] == '连接 A 股研究、账户账本与政策监控 MCP 服务。'
    assert records['pi']['timeout'] == 40
    assert records['claude']['type']=='http' and 'enabled' not in records['claude']
    assert records['hermes']['timeout']==40 and 'tool_timeout' not in records['hermes']


def test_existing_review_bundle_is_never_overwritten(tmp_path):
    output=tmp_path/'existing'
    output.mkdir()
    marker=output/'keep'
    marker.write_text('owner file')
    with pytest.raises(FileExistsError):prepare.prepare(output,tmp_path/'home',MCP_URL)
    assert marker.read_text()=='owner file' and list(output.iterdir())==[marker]


@pytest.mark.parametrize('directory',['.agents/skills/prepared','.codex/new','.hermes/new','.pi/agent/skills/prepared','.local/bin/staging','.config/ashare/new'])
def test_prepare_refuses_auto_loaded_or_install_locations(tmp_path,directory):
    home=tmp_path/'home'
    home.mkdir()
    with pytest.raises(ValueError):prepare.prepare(home/directory,home,MCP_URL)
    assert list(home.iterdir())==[]


def test_relative_paths_refused(tmp_path):
    for output,home in [(Path('relative'),tmp_path), (tmp_path/'out',Path('relative'))]:
        with pytest.raises(ValueError):prepare.prepare(output,home,MCP_URL)


@pytest.mark.parametrize('url', ['http://research.example/mcp', 'https://research.example/tools',
                                 'https://research.example/mcp?key=secret'])
def test_invalid_endpoint_is_rejected_before_writing_bundle(tmp_path, url):
    with pytest.raises(ValueError, match='mcp-url'):
        prepare.prepare(tmp_path/'out', tmp_path/'home', url)
    assert not (tmp_path/'out').exists()
