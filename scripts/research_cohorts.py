"""Offline comparisons: partition by frozen research roles, retain the full profiles for audit."""


def role_key(roles: dict, profile: str | None) -> tuple:
    # A missing role cannot establish equivalence across two different full profiles.
    pair = tuple(tuple((roles.get(role) or {}).get(field) for field in ('provider', 'model', 'reasoning', 'max_tokens'))
                 for role in ('author', 'reviewer'))
    complete = all(provider and model and reasoning for provider, model, reasoning, _ in pair)
    return pair, None if complete else (profile or '未记录')


def profile_audit(rows) -> dict:
    profiles = sorted({row.get('profile_sha256') or '未记录' for row in rows})
    if len(profiles) == 1:
        return dict(profile_sha256=profiles[0])
    return dict(profile_sha256=None, profile_sha256s=profiles)
