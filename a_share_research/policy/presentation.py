"""Read-only policy presentation for the authenticated owner web session.

The route must authenticate its session first. This module neither accepts API
credentials nor executes policy/account calculations or loads market providers.
"""
from datetime import datetime

from a_share_research import db
from a_share_research.policy import registry, risk


STATES = {
    'inactive': ('尚未启用政策', '尚无生效记录。由所有者完成登记与启用后，这里会显示对应政策。'),
    'unregistered': ('尚未登记完整政策', '已有旧版本指针，但缺少完整政策登记。请由所有者核对并登记当前版本。'),
    'invalid': ('政策记录需要核对', '当前政策记录未通过完整性检查，暂不展示参数。请核对登记记录。'),
    'implementation_changed': ('政策版本需要核对', '当前运行版本与生效政策身份版本不一致。重新登记并启用后可继续政策采集。'),
    'not_effective': ('政策参数尚未生效', '参数尚未生效或账户范围尚未确认，暂不能用于新的政策采集。'),
    'expired': ('政策参数已到期', '有效期已结束。请由所有者确认新的参数与适用期间。'),
    'active': ('政策已启用', '当前运行版本与生效登记一致。'),
}


def _source(conn, parameters):
    row = conn.execute('SELECT account_id,account_scope,opened_at FROM account_books WHERE is_bound=1').fetchone()
    if row is None:
        return dict(status='missing', title='账户来源尚未登记', message='尚无绑定的账户账本。',
                    updated_at=None, account_id=None, account_scope=None, scope_matches=None)
    account, scope, opened = row
    matches = parameters.get('account_scope') == scope if parameters is not None else None
    return dict(status='scope_mismatch' if matches is False else 'ledger',
                title='账户范围不一致' if matches is False else '账户账本',
                message='账本绑定的账户范围与政策不同，请核对后再采集。' if matches is False else '账户数据按已登记账本读取。',
                updated_at=opened, account_id=account, account_scope=scope, scope_matches=matches)


def owner_view(conn, *, now=None):
    """Return one consistent owner-only read; authorization belongs to the web route."""
    now=now or datetime.now(db.SHANGHAI)
    result=dict(status='inactive',activation=None,manifest=None,installed=False)
    with db.transaction(conn,immediate=False):
        try:
            state=registry._read_state(conn)
            result.update(state)
            if state['manifest'] is not None:
                result['manifest']={k:v for k,v in state['manifest'].items() if k not in ('files','guides')}
                if state['activation']['policy']!=result['manifest']['policy']:
                    raise ValueError('activation policy differs from manifest')
                activated = datetime.fromisoformat(state['activation']['activated_at'])
                if activated.utcoffset() is None:
                    raise ValueError('激活时刻须含时区')
                params = result['manifest']['parameters']
                period = ('not_effective' if params.get('source') == 'not_applied_account_scope_required'
                          else risk.policy_window_status(params, now)) if state['installed'] else None
                result['status']=period or ('active' if state['installed'] else 'implementation_changed')
        except registry.PolicyError as exc:
            result.update(status='unregistered' if exc.status==404 else 'invalid',activation=None,manifest=None,installed=False)
        except (ValueError,TypeError,KeyError,RecursionError):
            result.update(status='invalid',activation=None,manifest=None,installed=False)
        result['source']=_source(conn,result['manifest']['parameters'] if result['manifest'] else None)
    result['title'],result['message']=STATES[result['status']]
    return result
