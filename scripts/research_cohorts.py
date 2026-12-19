"""Offline comparisons: partition by frozen research roles, retain the full profiles for audit."""


ROLES = ('author', 'reviewer')
REQUIRED_FIELDS = ('provider', 'model', 'reasoning')
ROLE_FIELDS = (*REQUIRED_FIELDS, 'max_tokens')


def model_roles(body: dict) -> dict:
    """Preserve missing fields in frozen reports; never substitute today's configuration."""
    judgment = body.get('judgment') or {}
    roles = {}
    for role in ROLES:
        config = judgment.get(role) or {}
        roles[role] = {field: config.get(field) for field in ROLE_FIELDS if field in REQUIRED_FIELDS or field in config}
    return roles


def role_key(roles: dict, profile: str | None) -> tuple:
    # A missing role cannot establish equivalence across two different full profiles.
    configs = [roles.get(role) or {} for role in ROLES]
    pair = tuple(tuple(config.get(field) for field in ROLE_FIELDS) for config in configs)
    complete = all(config.get(field) for config in configs for field in REQUIRED_FIELDS)
    return pair, None if complete else (profile or '未记录')


def profile_audit(rows) -> dict:
    profiles = sorted({row.get('profile_sha256') or '未记录' for row in rows})
    if len(profiles) == 1:
        return dict(profile_sha256=profiles[0])
    return dict(profile_sha256=None, profile_sha256s=profiles)
