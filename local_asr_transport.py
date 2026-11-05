"""Explicit local-only transport for ASR candidate jobs; no proxy or redirects."""
import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request

_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7"))
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class LocalASRError(ValueError):
    pass


def transcription_url(base):
    try:
        value = urllib.parse.urlsplit(base)
        host = value.hostname
        if (value.scheme not in ("http", "https") or not host or "%" in host
                or value.username is not None or value.password is not None
                or value.query or value.fragment or value.path not in ("", "/")
                or any(ord(c) <= 32 or ord(c) == 127 for c in base)):
            raise ValueError
        address = ipaddress.ip_address(host)
        if not any(address in net for net in _NETWORKS):
            raise ValueError
        if value.port is not None and not 1 <= value.port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise LocalASRError("ASR_CANDIDATE_REQUIRES_LAN_OR_LOOPBACK_IP") from None
    return base.rstrip("/") + "/transcribe"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LocalASRError("ASR_CANDIDATE_REDIRECT_REFUSED")


def post_transcription(base, *, data, headers, timeout):
    url = transcription_url(base)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise LocalASRError("ASR_CANDIDATE_HTTP_FAILURE")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise LocalASRError("ASR_CANDIDATE_RESPONSE_TOO_LARGE")
        result = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except LocalASRError:
        raise
    except (OSError, ValueError, urllib.error.URLError):
        raise LocalASRError("ASR_CANDIDATE_REQUEST_FAILED") from None
