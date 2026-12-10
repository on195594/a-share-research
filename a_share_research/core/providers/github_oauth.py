"""GitHub OAuth code exchange and authenticated user lookup."""

import requests

from a_share_research.core.market_data import ProviderTransportError
from a_share_research.core.providers.http_common import DEFAULT_TIMEOUT, make_session, transport_errors


def _json_object(response: requests.Response) -> dict:
    response.raise_for_status()
    if not 200 <= response.status_code < 300:
        raise ProviderTransportError(f"GitHub returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise ProviderTransportError("GitHub returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ProviderTransportError("GitHub returned an invalid response")
    return payload


def exchange_code(*, client_id: str, client_secret: str, code: str, redirect_uri: str) -> str:
    # The code is single-use. Do not retry the exchange or forward credentials on a redirect.
    with transport_errors("GitHub OAuth exchange"):
        response = requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={"client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri},
            timeout=DEFAULT_TIMEOUT, allow_redirects=False,
        )
        token = _json_object(response).get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise ProviderTransportError("GitHub did not return an access token")
    return token


def fetch_user(token: str) -> dict:
    with make_session() as session, transport_errors("GitHub user lookup"):
        response = session.get(
            "https://api.github.com/user",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
            timeout=DEFAULT_TIMEOUT, allow_redirects=False,
        )
        user = _json_object(response)
    if type(user.get("id")) is not int:
        raise ProviderTransportError("GitHub did not return a user ID")
    return user
