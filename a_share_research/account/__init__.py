"""Economic account identities and errors shared by journal and cost-basis operations."""


class LedgerError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def account_key(account_id: str) -> str:
    if not isinstance(account_id, str) or not 1 <= len(account_id.strip()) <= 80:
        raise LedgerError('账户标识须为1–80字符', 422)
    return account_id.strip()
