#!/usr/bin/env python3
"""
ecof_api.py — Client for the ECoF Data API, the California Academy of Sciences'
keyed JSON interface to Eschmeyer's Catalog of Fishes.
https://collections.calacademy.org/ecof/data/

Every script that reads the catalog goes through this module. It replaces the
requests those scripts used to make to the catalog's HTML search pages.

Setup:
    1. Get a key from the sign-up form at https://collections.calacademy.org/ecof/data/
       (a confirmation link is emailed; the key is shown when you open it).
    2. export ECOF_API_KEY=ecof_...

ECOF_API_URL overrides the base URL (for a test instance).

Limits are per key. Researcher access: 60 requests a minute, 5,000 a day and
10,000 names in any 30 days. Project access: 120, 20,000 and 100,000. A request
for one record counts one name; a list counts one per record returned; a name
check counts one per name.

The client paces itself to the per-minute limit, from the X-RateLimit headers
and, when the API still answers 429 for the minute, its Retry-After. Any other
error stops the run with the API's own message, including a 429 for the daily
or 30-day limit. There is no other source to fall back to.
"""

import os
import time

import requests

API_URL = os.environ.get(
    "ECOF_API_URL", "https://collections.calacademy.org/ecof/data").rstrip("/")
MATCH_BATCH   = 500   # names per POST /v1/names/match (the API's maximum)
PER_PAGE      = 500   # records per page of a list (the API's maximum)
MAX_RETRIES   = 3     # retries on connection failure
RETRY_BACKOFF = 10    # seconds for first retry; doubles each attempt
USER_AGENT = (
    "FishNameChecker/1.0 (scientific research tool; "
    "contact via https://github.com/zdzbinden/FISHFINDER)"
)


class ApiError(Exception):
    """The API refused a request or could not be reached. The message says why."""


class Client:
    """One API key's session. Counts what it uses: .requests and .records."""

    def __init__(self):
        key = os.environ.get("ECOF_API_KEY")
        if not key:
            raise ApiError(
                f"ECOF_API_KEY is not set. Get a key at {API_URL}/ and export it.")
        self.session = requests.Session()
        self.session.headers.update({"X-API-Key": key, "User-Agent": USER_AGENT})
        self.requests = 0
        self.records = 0
        self._minute_left = None   # X-RateLimit-Remaining of the last response
        self._minute_reset = 0     # X-RateLimit-Reset, Unix time

    def _request(self, method: str, path: str, **kwargs) -> dict:
        if self._minute_left == 0:
            time.sleep(max(0.0, self._minute_reset - time.time()) + 1)
        url = f"{API_URL}/v1/{path}"
        wait = RETRY_BACKOFF
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = self.session.request(method, url, timeout=30, **kwargs)
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == MAX_RETRIES:
                    raise ApiError(f"could not reach {url}: {e}") from e
                print(f"\n  retry {attempt}/{MAX_RETRIES} in {wait}s ({e})", flush=True)
                time.sleep(wait)
                wait *= 2
        self.requests += 1
        retry_after = int(r.headers.get("Retry-After", 0))
        if r.status_code == 429 and 0 < retry_after <= 60:   # the per-minute limit
            time.sleep(retry_after + 1)
            return self._request(method, path, **kwargs)
        if not r.ok:
            raise ApiError(_explain(r))
        self._minute_left = int(r.headers["X-RateLimit-Remaining"])
        self._minute_reset = int(r.headers["X-RateLimit-Reset"])
        return r.json()

    def species(self, **params) -> list[dict]:
        """GET /v1/species: every record matching `params`, all pages.

        genus + species match a name as described or as a current name, which is
        what the catalog's own species search returns. Records in a list carry no
        status history; species_record() does.
        """
        out, page = [], 1
        while True:
            body = self._request("GET", "species",
                                 params={**params, "page": page, "per_page": PER_PAGE})
            out += body["results"]
            self.records += len(body["results"])
            if len(out) >= body["total"]:
                return out
            page += 1

    def species_record(self, species_id: int) -> dict:
        """GET /v1/species/{id}: one record, with status_history."""
        record = self._request("GET", f"species/{species_id}")["result"]
        self.records += 1
        return record

    def match_names(self, names: list[str]) -> dict[str, list[dict]]:
        """POST /v1/names/match: {name: its records}, MATCH_BATCH names a request.

        A binomial matches the records described under exactly that name and the
        valid species that currently bear it. It does not return that species'
        synonyms.
        """
        out = {}
        for i in range(0, len(names), MATCH_BATCH):
            body = self._request("POST", "names/match",
                                 json={"names": names[i:i + MATCH_BATCH]})
            for row in body["results"]:
                out[row["input"]] = row["matches"]
                self.records += max(1, len(row["matches"]))
        return out


def _explain(r: requests.Response) -> str:
    """One line for a refused request, built from what the API returned."""
    try:
        detail = r.json()["detail"]
    except (ValueError, KeyError):
        detail = r.text[:200]
    msg = f"HTTP {r.status_code} from {r.url}: {detail}"
    if r.status_code == 401:
        msg += f"\nGet a key at {API_URL}/ and set ECOF_API_KEY."
    elif r.status_code == 429:
        if "Retry-After" in r.headers:
            secs = int(r.headers["Retry-After"])
            at = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + secs))
            msg += f"\nRetry after {at} ({secs} s from now)."
        msg += ("\nLimits of this key: "
                f"{r.headers.get('X-RateLimit-Limit', '?')} requests a minute, "
                f"{r.headers.get('X-Daily-Limit', '?')} a day "
                f"({r.headers.get('X-Daily-Remaining', '?')} left today). "
                f"GET {API_URL}/v1/me shows the key's use.")
    return msg
