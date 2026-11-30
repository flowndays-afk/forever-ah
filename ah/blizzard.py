"""Minimal Battle.net API client (stdlib only)."""
from __future__ import annotations

import base64
import email.utils
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

OAUTH_URL = "https://oauth.battle.net/token"


class BlizzardError(RuntimeError):
    pass


class Client:
    def __init__(self, region: str, locale: str, client_id: str | None = None, client_secret: str | None = None):
        self.region = region
        self.locale = locale
        self.client_id = client_id or os.environ.get("BLIZZARD_CLIENT_ID")
        self.client_secret = client_secret or os.environ.get("BLIZZARD_CLIENT_SECRET")
        if not self.client_id or not self.client_secret:
            raise BlizzardError("请设置环境变量 BLIZZARD_CLIENT_ID 和 BLIZZARD_CLIENT_SECRET")
        self._token: str | None = None
        self._token_exp = 0.0
        self.base = f"https://{region}.api.blizzard.com"

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        auth = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        req = urllib.request.Request(
            OAUTH_URL,
            data=b"grant_type=client_credentials",
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        self._token = body["access_token"]
        self._token_exp = time.time() + int(body.get("expires_in", 3600))
        return self._token

    def get(self, path: str, namespace: str, params: dict | None = None, if_modified_since: float | None = None,
            retries: int = 3) -> tuple[int, dict | None, float | None]:
        """Returns (status, json_or_None, last_modified_epoch). 304 -> (304, None, ims)."""
        q = {"namespace": namespace, "locale": self.locale, **(params or {})}
        url = f"{self.base}{path}?{urllib.parse.urlencode(q)}"
        headers = {"Authorization": f"Bearer {self._get_token()}", "Accept-Encoding": "identity"}
        if if_modified_since:
            headers["If-Modified-Since"] = email.utils.formatdate(if_modified_since, usegmt=True)
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as r:
                    lm = r.headers.get("Last-Modified")
                    lm_ts = email.utils.parsedate_to_datetime(lm).timestamp() if lm else None
                    return r.status, json.load(r), lm_ts
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return 304, None, if_modified_since
                if e.code in (404, 403):
                    return e.code, None, None
                if e.code == 429 or e.code >= 500:
                    last_err = e
                    time.sleep(2 ** attempt * 2)
                    continue
                raise BlizzardError(f"{e.code} {url}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = e
                time.sleep(2 ** attempt * 2)
        raise BlizzardError(f"请求失败: {url}: {last_err}")

    def ns(self, template: str) -> str:
        return template.format(region=self.region)
