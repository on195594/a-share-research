"""Projections for reviewed delivery."""

from a_share_research import report as report_body


def published(report: dict) -> dict:
    """Fields of a passed report that are saved; optional judgment fields only when the contract produced them."""
    return {k: report[k] for k in report_body.PUBLISHED_REQUIRED_FIELDS} | {
        k: report[k] for k in report_body.PUBLISHED_FIELDS if k not in report_body.PUBLISHED_REQUIRED_FIELDS and k in report}
