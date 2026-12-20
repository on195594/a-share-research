"""Render frozen fact notes and read-only workspace evidence files."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined


def text_environment(directory: str) -> Environment:
    """Same whitespace and JSON rules, separate template roots and caches."""
    env = Environment(loader=FileSystemLoader(Path(__file__).with_name(directory)), undefined=StrictUndefined,
                      autoescape=False, keep_trailing_newline=True)
    env.policies["json.dumps_kwargs"] = {"sort_keys": True, "ensure_ascii": False}
    return env


_ENV = text_environment("formats")


def render_format(template: str, **facts: object) -> str:
    return _ENV.get_template(template).render(**facts)
