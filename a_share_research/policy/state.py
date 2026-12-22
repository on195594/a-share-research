"""Verified reads of registered policy identities and the active pointer; no account, research or evaluation access."""
from datetime import datetime
import json
import sqlite3

from a_share_research import db
from a_share_research.policy import identity, risk


class PolicyError(ValueError):
    def __init__(self, message, status=409, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def read_version(conn: sqlite3.Connection, selected: str) -> dict:
    """Verify a registered manifest against the identity used to select it."""
    row = conn.execute('SELECT manifest FROM policy_versions WHERE identity=?', (selected,)).fetchone()
    if row is None:
        raise PolicyError('政策身份未登记；不能将旧投影 profile 当作完整政策', 404)
    try:
        manifest = json.loads(row[0])
        if (not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int
                or not isinstance(manifest.get('policy'), str)
                or not isinstance(manifest.get('parameters'), dict) or not manifest['parameters']
                or manifest.get('identity') != selected):
            raise identity.IdentityError('policy manifest malformed or differs from key')
        if manifest['schema_version'] == identity.SCHEMA_VERSION:
            identity.verify(manifest)
        elif manifest['schema_version'] in (1, 2, 3):
            manifest = {key: manifest[key] for key in ('schema_version', 'policy', 'parameters', 'identity')}
        else:
            raise identity.IdentityError('未知政策身份版本')
    except (ValueError, KeyError, TypeError) as exc:
        raise PolicyError(f'政策身份记录损坏：{exc}') from None
    return manifest


def read_activation(conn: sqlite3.Connection) -> dict | None:
    cursor = conn.execute('SELECT * FROM policy_activations ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    return dict(zip((column[0] for column in cursor.description), row)) if row is not None else None


def read_state(conn: sqlite3.Connection) -> dict:
    """Read the current pointer and its verified manifest, including archived versions."""
    activation = read_activation(conn)
    if activation is None:
        return dict(activation=None, manifest=None, installed=False)
    manifest = read_version(conn, activation['identity'])
    return dict(activation=activation, manifest=manifest, installed=identity.installed(manifest))


def active_policy(conn: sqlite3.Connection) -> tuple[dict, dict]:
    state = read_state(conn)
    if state['activation'] is None:
        raise PolicyError('生效政策尚未启用，请先读取当前指针')
    if not state['installed']:
        raise PolicyError('当前生效政策的身份版本与运行版本不一致，须重新登记并启用')
    return state['activation'], state['manifest']


def validate_effective(manifest: dict, *, now: datetime | None = None) -> None:
    """Validate installed policy parameters and their confirmation/effective window."""
    parameters = manifest['parameters']
    try:
        risk.validate_parameters(parameters)
    except risk.RiskPolicyError as exc:
        raise PolicyError(f'政策参数无效：{exc}') from None
    check_time = datetime.fromisoformat(db.now()) if now is None else now
    if (parameters['source'] == 'not_applied_account_scope_required'
            or risk.policy_window_status(parameters, check_time) is not None):
        raise PolicyError('当前政策参数未确认或不在生效期内')


def untradable_boards(conn: sqlite3.Connection) -> list[str]:
    """Read the board restrictions bound to the verified, effective policy identity."""
    _, manifest = active_policy(conn)
    validate_effective(manifest)
    return manifest['parameters'].get('untradable_boards', [])
