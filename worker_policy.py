"""Small dispatcher-discovery policy. Importing it never probes or starts a worker."""
import json
import os
import urllib.request
from urllib.parse import urlsplit

ASSIGNED_ROLES = frozenset(("auto", "asr", "translate", "embed", "disabled"))


class NoRosterRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A gateway token must never follow a redirect, even to a same-host path.
        return None


def worker_allows(worker, task):
    """Reported hardware role is descriptive; assignedRole is the scheduling policy."""
    if not isinstance(worker, dict) or worker.get("live") is not True or worker.get("safeToLoad") is False:
        return False
    assigned = worker.get("assignedRole", "auto")
    return task in ("asr", "translate", "embed") and assigned in ("auto", task)


def endpoint_ok(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("http", "https") and bool(url.hostname) and not (url.username or url.password or url.query or url.fragment)
    except ValueError:
        return False


def read_roster(host, opener=None):
    if not endpoint_ok(host):
        raise ValueError("Worker host must be an HTTP(S) base URL without credentials or query parameters")
    token = (os.environ.get("SASAYAKI_TOKEN") or "").strip()
    if len(token) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ValueError("Invalid SASAYAKI_TOKEN value")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(host.rstrip("/") + "/workers.json", headers=headers, method="GET")
    opener = opener or urllib.request.build_opener(NoRosterRedirects()).open
    with opener(request, timeout=5) as response:
        raw = response.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("Worker roster exceeded the 1 MiB limit")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("workers"), list):
        raise ValueError("Invalid worker roster")
    if payload.get("rolePolicyOk") is False:
        raise ValueError("Worker role policy unavailable; discovery is disabled")
    return payload["workers"]


def asr_endpoints(workers):
    """Only the advertised ASR service, never an inferred port or Ollama URL."""
    seen, endpoints = set(), []
    for worker in workers:
        if not worker_allows(worker, "asr") or not endpoint_ok(worker.get("asr")):
            continue
        url = worker["asr"].rstrip("/")
        if url not in seen:
            seen.add(url)
            endpoints.append(url)
        if len(endpoints) >= 32:
            break
    return endpoints
