"""Shared, credential-scoped tools behind one registry."""


def validation_message(errors) -> str:
    fields = []
    for error in errors[:8]:
        path = '.'.join(str(part) for part in error['loc']) or 'arguments'
        reason = error['msg'].removeprefix('Value error, ')
        fields.append(f'{path[:160]}: {reason[:240]}')
    return '；'.join(fields)[:1000]
