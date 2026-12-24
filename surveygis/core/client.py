"""SurveyGIS /api/v1 client. No QGIS imports: the transport is passed in."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

# method, url, headers, body -> status, headers (lower case), body
Transport = Callable[[str, str, Dict[str, str], Optional[bytes]], Tuple[int, Dict[str, str], bytes]]


class ApiError(Exception):
    """The server answered with an error."""

    def __init__(self, status: int, detail: str, code: str = ""):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code


class ConnectionProblem(Exception):
    """No answer: whether the server did the work is unknown."""


class MfaRequired(Exception):
    def __init__(self, token: str):
        super().__init__("two-step sign-in")
        self.token = token


def urllib_transport(method: str, url: str, headers: Dict[str, str], body: Optional[bytes]) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # nosec B310
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise ConnectionProblem(str(getattr(e, "reason", e))) from e


def clean_server(text: str) -> str:
    """The API address from what a person types. Plain http is for this computer only."""
    url = text.strip()
    if url and "://" not in url:
        url = "https://" + url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Enter the server address, for example https://api.surveygis.in")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("The address must start with https:// so your password is not sent in the clear.")
    if parts.username or parts.password:
        raise ValueError("Leave the user name and password out of the server address.")
    return url.rstrip("/")


class Client:
    RETRIES = 4

    def __init__(self, base_url: str, transport: Transport = urllib_transport, sleep: Callable[[float], None] = time.sleep):
        self.base = clean_server(base_url)
        self.transport = transport
        self.sleep = sleep
        self.access: Optional[str] = None
        self.refresh: Optional[str] = None
        self.user: Dict[str, Any] = {}
        self.status = 0  # of the last answer

    # ------------------------------------------------------------ plumbing
    def _send(self, method: str, path: str, body: Any, params: Optional[Dict[str, Any]], auth: bool) -> Tuple[int, bytes]:
        url = self.base + path
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
        headers = {"Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self.access:
            headers["Authorization"] = f"Bearer {self.access}"
        for attempt in range(self.RETRIES + 1):
            status, answer, raw = self.transport(method, url, headers, payload)
            # 429 means it was not done, so it is safe to repeat for any method.
            if status != 429 or attempt == self.RETRIES:
                return status, raw
            try:
                wait = float(answer.get("retry-after") or 2 * (attempt + 1))
            except ValueError:
                wait = 2.0 * (attempt + 1)
            if wait > 60:
                return status, raw
            self.sleep(wait)
        raise AssertionError("unreachable")

    def call(self, method: str, path: str, body: Any = None, params: Optional[Dict[str, Any]] = None, auth: bool = True) -> Any:
        status, raw = self._send(method, path, body, params, auth)
        if status == 401 and auth and self.refresh:
            self._refresh()
            status, raw = self._send(method, path, body, params, auth)
        self.status = status
        data: Any = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                data = None
        if status >= 400:
            problem = data if isinstance(data, dict) else {}
            raise ApiError(status, str(problem.get("detail") or problem.get("title") or f"The server answered {status}."), str(problem.get("code") or ""))
        if raw and data is None:
            raise ApiError(status, "This address answered, but not as a SurveyGIS server.")
        return data if data is not None else {}

    def _refresh(self) -> None:
        try:
            data = self.call("POST", "/api/v1/auth/refresh", {"refresh_token": self.refresh}, auth=False)
        except ApiError as e:
            if e.status == 429 or e.status >= 500:
                raise  # the server could not answer: the session may still be good
            self.access = self.refresh = None
            raise ApiError(401, "Your session has ended. Sign in again.", "signed_out") from e
        self.access = data.get("access_token")
        self.refresh = data.get("refresh_token") or self.refresh

    def _pages(self, path: str, limit: int) -> Iterator[Dict[str, Any]]:
        cursor: Optional[str] = None
        while True:
            page = self.call("GET", path, params={"limit": limit, "cursor": cursor})
            yield from page.get("items") or []
            cursor = page.get("next_cursor")
            if not cursor:
                return

    # ------------------------------------------------------------ sign in
    def _signed_in(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if data.get("mfa_required"):
            raise MfaRequired(str(data.get("mfa_token") or ""))
        if not data.get("access_token"):
            raise ApiError(200, "This address answered, but not as a SurveyGIS server.")
        self.access, self.refresh, self.user = data["access_token"], data.get("refresh_token"), data.get("user") or {}
        return self.user

    def login(self, identifier: str, password: str) -> Dict[str, Any]:
        who = identifier.strip()
        body: Dict[str, Any] = {"password": password, ("email" if "@" in who else "phone"): who.lower()}
        return self._signed_in(self.call("POST", "/api/v1/auth/login", body, auth=False))

    def verify(self, token: str, code: str) -> Dict[str, Any]:
        code = code.strip().replace(" ", "")
        key = "code" if code.isdigit() and len(code) == 6 else "recovery_code"
        return self._signed_in(self.call("POST", "/api/v1/auth/mfa/verify", {"mfa_token": token, key: code}, auth=False))

    def logout(self) -> None:
        try:
            if self.refresh:
                self.call("POST", "/api/v1/auth/logout", {"refresh_token": self.refresh})
        except (ApiError, ConnectionProblem):
            pass
        self.access = self.refresh = None
        self.user = {}

    # ------------------------------------------------------------ catalogue
    def orgs(self) -> List[Dict[str, Any]]:
        return list(self._pages("/api/v1/orgs", 200))

    def projects(self, org: str) -> List[Dict[str, Any]]:
        return list(self._pages(f"/api/v1/orgs/{org}/projects", 200))

    def project(self, org: str, project: str) -> Dict[str, Any]:
        return self.call("GET", f"/api/v1/orgs/{org}/projects/{project}")

    def layers(self, org: str, project: str) -> List[Dict[str, Any]]:
        return list(self._pages(f"/api/v1/orgs/{org}/projects/{project}/layers", 200))

    def forms(self, org: str, project: str, layer: str) -> List[Dict[str, Any]]:
        """The forms of one layer; none when the account may not list forms."""
        try:
            return [f for f in self._pages(f"/api/v1/orgs/{org}/projects/{project}/forms", 200) if f.get("layer_id") == layer]
        except ApiError as e:
            if e.status in (403, 404):
                return []
            raise

    # ------------------------------------------------------------ features
    def features(self, org: str, layer: str) -> List[Dict[str, Any]]:
        return list(self._pages(f"/api/v1/orgs/{org}/layers/{layer}/features", 500))

    def feature(self, org: str, fid: str) -> Optional[Dict[str, Any]]:
        try:
            return self.call("GET", f"/api/v1/orgs/{org}/features/{fid}")
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    def create(self, org: str, layer: str, geometry: Any, properties: Dict[str, Any], client_id: Optional[str] = None) -> Dict[str, Any]:
        """A server that knows client_id makes one feature for it however often it
        is sent, and answers a repeat with 200 (see self.status) instead of 201."""
        path = f"/api/v1/orgs/{org}/layers/{layer}/features"
        body: Dict[str, Any] = {"geometry": geometry, "properties": properties}
        if not client_id:
            return self.call("POST", path, body)
        try:
            return self.call("POST", path, {**body, "client_id": client_id})
        except ApiError as e:
            why = e.detail.lower()
            if e.status in (400, 422) and ("client_id" in why or "unknown field" in why):
                return self.call("POST", path, body)  # refused, so nothing was made
            raise

    def knows_client_id(self, org: str, layer: str) -> bool:
        """Asked in a way that makes nothing on any server: the client_id is over
        the 100 character limit and there is no shape. A server that knows
        client_id complains about its length; an older one about the shape."""
        try:
            self.call("POST", f"/api/v1/orgs/{org}/layers/{layer}/features", {"client_id": "x" * 101})
        except ApiError as e:
            why = e.detail.lower()
            return e.status == 422 and "client_id" in why and "unknown" not in why
        return False

    def update(self, org: str, fid: str, version: int, geometry: Any = None, properties: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"version": version}
        if geometry is not None:
            body["geometry"] = geometry
        if properties:
            body["properties"] = properties
        return self.call("PATCH", f"/api/v1/orgs/{org}/features/{fid}", body)

    def delete(self, org: str, fid: str) -> None:
        try:
            self.call("DELETE", f"/api/v1/orgs/{org}/features/{fid}")
        except ApiError as e:
            if e.status != 404:
                raise
