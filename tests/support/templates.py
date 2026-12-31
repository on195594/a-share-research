"""Shared autoescaped template environment for offline rendering checks."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request

from support.continuation import read_body

from a_share_research import batches, reading, template_filters
from a_share_research.evidence import report_source_view, citation_link

TEMPLATES = Path(__file__).resolve().parents[2] / "a_share_research/templates"
ENV = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
ENV.filters.update(template_filters.FILTERS)
ENV.globals["asset_version"] = "test"
# web.py renders through TemplateResponse, which always supplies request to base.html.
ENV.globals["request"] = Request({"type": "http", "path": "/", "query_string": b"", "headers": []})
ENV.globals.update(citation_link=citation_link, batch_status_labels=batches.STATUS_LABELS)


def render(name: str, **context) -> str:
    if name == 'report.html':
        context.setdefault('run', {'intent': 'user_question'})
        body = read_body(context['body'])
        context['source_view'] = report_source_view(body)
        context['can_research'] = True
        context['evidence'] = reading.evidence_context(body, context['report'].get('period'))
        context['judgment'] = reading.report_judgment(context['report'], body)
        context.setdefault('mode', {'input_mode': 'blind', 'holdings_snapshot': None})
    return ENV.get_template(name).render(csrf="", steps={}, request_id="r", **context)

