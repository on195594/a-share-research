"""Economic account identities and errors shared by journal and cost-basis operations."""
from a_share_research import api_keys


MAX_PAGE_LIMIT = 1000


class LedgerError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def account_key(account_id: str) -> str:
    if not isinstance(account_id, str) or not 1 <= len(account_id.strip()) <= 80:
        raise LedgerError('账户标识须为1–80字符', 422)
    return account_id.strip()


def page_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_LIMIT:
        raise LedgerError(f'分页条数须为1–{MAX_PAGE_LIMIT}的整数', 422)
    return limit


def authorize(conn, principal: api_keys.Principal) -> None:
    if not api_keys.is_active(conn, principal.key_id):
        raise LedgerError('研究凭据无效或已撤销', 403)
