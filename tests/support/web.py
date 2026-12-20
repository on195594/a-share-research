"""Browser request builders for local web tests."""

import hashlib

from bs4 import BeautifulSoup
from starlette.requests import Request

from a_share_research.oauth_store import token_hash
from a_share_research import api_keys, db


def models_form(page) -> dict:
    """Merge every purpose's form from one response, with its CSRF and revision tokens.

    The page submits one purpose at a time; posting the merge also covers a multi-purpose submission."""
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    form = 'form[action^="/connections/models#"]'
    values = {e["name"]: e["value"] for e in soup.select(f"{form} input[name]")}
    values.update({e["name"]: e.select_one("option[selected]")["value"] for e in soup.select(f"{form} select")})
    return values


def legacy_web_proxy(conn, token):
    """Reproduce a pre-S4 web proxy PAT to exercise its retirement."""
    key_id = conn.execute("INSERT INTO api_keys(name, token_hash, created_at, role) VALUES (?, ?, ?, 'assistant')",
                          (api_keys.WEB_PROXY_NAME, hashlib.sha256(token.encode()).hexdigest(), db.now())).lastrowid
    return api_keys.Principal(key_id, 'assistant')


def page_request(path, *, cookie="", accept="text/html", query=""):
    headers = [(b"cookie", cookie.encode()), (b"accept", accept.encode())]
    return Request({"type": "http", "method": "GET", "path": path, "headers": headers,
                    "query_string": query.encode(), "scheme": "http", "server": ("localhost", 80)})


def browser_request(web):
    session = page_request("/")
    web.auth.start_session(session)
    token = session.state.session_token
    return Request({'type': 'http', 'method': 'POST', 'scheme': 'http', 'path': '/', 'query_string': b'',
                    'headers': [(b'cookie', f'session={token}'.encode())], 'server': ('127.0.0.1', 8627)}), web.csrf_token(token_hash(token))
