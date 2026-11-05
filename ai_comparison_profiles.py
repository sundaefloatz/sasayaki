"""Saved local comparison endpoints. No import-time IO or model inference.

Only derived, endpoint-bound environment names identify credentials. Deleting a
profile retires its ID so the same credential cannot be retargeted by recreating it.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_PROFILES = 8
MAX_RETIRED_IDS = 128
MAX_STORE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_MODELS = 100
DISCOVERY_TIMEOUT = 3
ID = re.compile(r"[0-9a-f]{32}\Z")
REVISION = re.compile(r"[0-9a-f]{64}\Z")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,255}\Z")


class ProfileError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def _helpers():
    import ai_comparison_jobs
    return ai_comparison_jobs


def _generator():
    import generate_translation_candidate
    return generate_translation_candidate


def normalize_endpoint(value):
    try:
        if not isinstance(value, str) or len(value) > 256 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
            raise ValueError()
        parsed = urllib.parse.urlsplit(value)
        if parsed.hostname == "localhost" and parsed.username is None and parsed.password is None:
            value = urllib.parse.urlunsplit((parsed.scheme, "127.0.0.1" +
                ((":" + str(parsed.port)) if parsed.port else ""), parsed.path, parsed.query, parsed.fragment))
        parsed = urllib.parse.urlsplit(_generator().local_endpoint(value))
        address = ipaddress.ip_address(parsed.hostname)
        host = "[" + str(address) + "]" if address.version == 6 else str(address)
        return urllib.parse.urlunsplit((parsed.scheme, host + ((":" + str(parsed.port)) if parsed.port else ""), "/v1", "", ""))
    except Exception:
        raise ProfileError("LOCAL_LITERAL_ENDPOINT_REQUIRED", 403) from None


def key_env(profile_id):
    if not isinstance(profile_id, str) or not ID.fullmatch(profile_id):
        raise ProfileError("PROFILE_ID_INVALID")
    return "SASAYAKI_CANDIDATE_KEY_" + profile_id.upper()


def profile_key(profile):
    if profile["auth"] == "none":
        return None
    value = os.environ.get(key_env(profile["id"]))
    if (not value or not value.strip() or len(value) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in value)):
        raise ProfileError("PROFILE_KEY_MISSING_OR_INVALID", 409)
    return value


def _profile(value):
    if not isinstance(value, dict) or set(value) != {"id", "label", "endpoint", "model", "auth"}:
        raise ProfileError("PROFILE_FIELDS_INVALID")
    key_env(value["id"])
    label = value["label"]
    if (not isinstance(label, str) or not 1 <= len(label) <= 64 or not label.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in label)):
        raise ProfileError("PROFILE_LABEL_INVALID")
    if not isinstance(value["model"], str) or not MODEL.fullmatch(value["model"]):
        raise ProfileError("PROFILE_MODEL_INVALID")
    if value["auth"] not in ("none", "profile"):
        raise ProfileError("PROFILE_AUTH_INVALID")
    return {"id": value["id"], "label": label.strip(), "endpoint": normalize_endpoint(value["endpoint"]),
            "model": value["model"], "auth": value["auth"]}


def _profiles(values):
    if not isinstance(values, list) or len(values) > MAX_PROFILES:
        raise ProfileError("PROFILE_LIMIT_EXCEEDED")
    result = [_profile(value) for value in values]
    if len({value["id"] for value in result}) != len(result):
        raise ProfileError("PROFILE_ID_DUPLICATE")
    return result


def _public(profile):
    configured = False
    if profile["auth"] == "profile":
        try:
            profile_key(profile)
            configured = True
        except ProfileError:
            pass
    return {**profile, "key_env": key_env(profile["id"]) if profile["auth"] == "profile" else None,
            "key_configured": configured, "usable": profile["auth"] == "none" or configured}


def _revision(record):
    return hashlib.sha256(_generator().encoded(record)).hexdigest()


class ProfileStore:
    def __init__(self, data_root):
        try:
            self.data = _helpers().checked(data_root)
            self.path = _helpers().checked(self.data / "ai_comparison_profiles.json", missing=True, file=True)
            self.lock_path = self.data / ".ai_comparison_profiles.lock"
        except Exception:
            raise ProfileError("PROFILE_PATH_REFUSED", 403) from None

    def _record(self):
        if not self.path.exists():
            return {"version": 1, "profiles": [], "retired_ids": []}
        try:
            value = _helpers().load(self.path, MAX_STORE_BYTES)
            if not isinstance(value, dict) or set(value) != {"version", "profiles", "retired_ids"} or type(value["version"]) is not int or value["version"] != 1:
                raise ValueError()
            profiles = _profiles(value["profiles"])
            retired = value["retired_ids"]
            if (not isinstance(retired, list) or len(retired) > MAX_RETIRED_IDS
                    or any(not isinstance(item, str) or not ID.fullmatch(item) for item in retired)
                    or len(set(retired)) != len(retired) or set(retired) & {item["id"] for item in profiles}):
                raise ValueError()
            return {"version": 1, "profiles": profiles, "retired_ids": sorted(retired)}
        except Exception:
            raise ProfileError("PROFILE_STORE_INVALID", 409) from None

    def read(self):
        record = self._record()
        return {"profiles": [_public(value) for value in record["profiles"]], "revision": _revision(record)}

    def save(self, profiles, revision):
        if not isinstance(revision, str) or not REVISION.fullmatch(revision):
            raise ProfileError("PROFILE_REVISION_INVALID")
        values = _profiles(profiles)
        try:
            with _helpers().lock(self.lock_path):
                old = self._record()
                if revision != _revision(old):
                    raise ProfileError("PROFILE_REVISION_CONFLICT", 409)
                previous = {value["id"]: value for value in old["profiles"]}
                incoming = {value["id"]: value for value in values}
                for profile_id, value in incoming.items():
                    if profile_id in old["retired_ids"]:
                        raise ProfileError("PROFILE_ID_RETIRED", 409)
                    if profile_id in previous and value["endpoint"] != previous[profile_id]["endpoint"]:
                        raise ProfileError("PROFILE_ENDPOINT_IMMUTABLE", 409)
                retired = set(old["retired_ids"]) | (set(previous) - set(incoming))
                if len(retired) > MAX_RETIRED_IDS:
                    raise ProfileError("PROFILE_HISTORY_LIMIT", 409)
                record = {"version": 1, "profiles": values, "retired_ids": sorted(retired)}
                if record != old:
                    _helpers().write(self.path, record)
                    if self._record() != record:
                        raise ProfileError("PROFILE_SAVE_READBACK_FAILED", 503)
                return {"profiles": [_public(value) for value in values], "revision": _revision(record)}
        except ProfileError:
            raise
        except Exception as exc:
            if getattr(exc, "code", None) == "COMPARISON_BUSY":
                raise ProfileError("PROFILE_BUSY", 409) from None
            raise ProfileError("PROFILE_SAVE_FAILED", 503) from None

    def get(self, profile_id):
        key_env(profile_id)
        for value in self._record()["profiles"]:
            if value["id"] == profile_id:
                return value
        raise ProfileError("PROFILE_NOT_FOUND", 404)

    def discover(self, payload):
        if not isinstance(payload, dict) or set(payload) not in ({"endpoint"}, {"profile_id"}):
            raise ProfileError("REQUEST_FIELDS_INVALID")
        if "profile_id" in payload:
            profile = self.get(payload["profile_id"])
            result = discover_models(profile["endpoint"], api_key=profile_key(profile))
            return {"profile_id": profile["id"], **result}
        return discover_models(payload["endpoint"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProfileError("PROFILE_DISCOVERY_REDIRECT_REFUSED", 403)


def discover_models(endpoint, *, api_key=None):
    """One GET /models, no proxies or redirects, no mutation or inference."""
    endpoint = normalize_endpoint(endpoint)
    if api_key is not None and (not isinstance(api_key, str) or not api_key.strip() or len(api_key) > 4096
            or any(ord(c) < 32 or ord(c) > 126 for c in api_key)):
        raise ProfileError("PROFILE_KEY_MISSING_OR_INVALID", 409)
    headers = {"Accept": "application/json"}
    if api_key is not None:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(endpoint + "/models", headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    deadline = time.monotonic() + DISCOVERY_TIMEOUT
    raw = bytearray()
    try:
        with opener.open(request, timeout=DISCOVERY_TIMEOUT) as response:
            if response.status != 200:
                raise ProfileError("PROFILE_DISCOVERY_HTTP_ERROR", 503)
            reader = getattr(response, "read1", None) or response.read
            expected = getattr(response, "length", None)
            while len(raw) <= MAX_RESPONSE_BYTES:
                if time.monotonic() >= deadline:
                    raise ProfileError("PROFILE_DISCOVERY_TIMEOUT", 503)
                part = reader(min(65536, MAX_RESPONSE_BYTES + 1 - len(raw)))
                if not isinstance(part, bytes):
                    raise ProfileError("PROFILE_DISCOVERY_INVALID_RESPONSE", 503)
                if not part:
                    break
                raw.extend(part)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProfileError("PROFILE_DISCOVERY_RESPONSE_TOO_LARGE", 503)
            if type(expected) is int and len(raw) != expected:
                raise ProfileError("PROFILE_DISCOVERY_INVALID_RESPONSE", 503)
        body = _generator().strict_json(bytes(raw))
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise ProfileError("PROFILE_DISCOVERY_INVALID_RESPONSE", 503)
        if len(body["data"]) > MAX_MODELS:
            raise ProfileError("PROFILE_DISCOVERY_TOO_MANY_MODELS", 503)
        models = []
        seen = set()
        for entry in body["data"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not MODEL.fullmatch(entry["id"]):
                raise ProfileError("PROFILE_DISCOVERY_INVALID_RESPONSE", 503)
            if entry["id"] not in seen:
                models.append({"id": entry["id"]})
                seen.add(entry["id"])
        return {"endpoint": endpoint, "models": models}
    except ProfileError:
        raise
    except urllib.error.HTTPError as exc:
        code = ("PROFILE_DISCOVERY_AUTH_REJECTED" if exc.code in (401, 403) else
                "PROFILE_DISCOVERY_REDIRECT_REFUSED" if 300 <= exc.code < 400 else "PROFILE_DISCOVERY_HTTP_ERROR")
        exc.close()
        raise ProfileError(code, 503) from None
    except (TimeoutError,):
        raise ProfileError("PROFILE_DISCOVERY_TIMEOUT", 503) from None
    except (json.JSONDecodeError, UnicodeError, ValueError):
        raise ProfileError("PROFILE_DISCOVERY_INVALID_RESPONSE", 503) from None
    except Exception:
        raise ProfileError("PROFILE_DISCOVERY_UNAVAILABLE", 503) from None
