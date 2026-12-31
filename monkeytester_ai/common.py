"""Shared pieces of the gateway modules: plugin identity, the two error shapes, request
JSON parsing, plugin-name rules and the service log. Split out of gateway.py, which
re-exports every name here, so `gateway.BadRequest` etc. keep working."""
from __future__ import annotations

import json
import re
import sys

from . import config as cfgmod

DEVICE_ID = "gateway"
PLUGIN_CONTRACT = "monkeytester-plugin"
PLUGIN_CONTRACT_VERSION = 1
PROVIDERS = ("local", "remote", "copilot")

# PLUGIN_NAME_RE of PLUGIN_API.md (MonkeyTester repo): what /health plugin.name may be.
# Plugin names are uppercase: tests call the plugin as `<NAME>: <action>`.
PLUGIN_NAME_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,63}")
# The pre-uppercase rule, only to migrate a name saved in settings.json by an older version.
LEGACY_PLUGIN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def valid_plugin_name(value):
    return isinstance(value, str) and PLUGIN_NAME_RE.fullmatch(value) is not None


def migrate_stored_name(value):
    """A name from settings.json: an old lowercase/mixed-case name is uppercased (a saved
    "vision" becomes "VISION"), and an old default ("monkeytester-ai" / "MONKEYTESTER-AI")
    becomes the current default. Returns None for anything that was never a valid name."""
    if isinstance(value, str) and LEGACY_PLUGIN_NAME_RE.fullmatch(value) is not None:
        upper = value.upper()
        if upper in {n.upper() for n in cfgmod.LEGACY_DEFAULT_NAMES}:
            return cfgmod.PLUGIN_DEFAULT_NAME
        return upper
    return None


class BadRequest(Exception):
    def __init__(self, message, status=400, code="invalid_request"):
        super().__init__(message)
        self.status = status
        self.code = code


def parse_json(body):
    """The decoded JSON body, or BadRequest (also for invalid UTF-8 and nesting too
    deep for the parser)."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise BadRequest("body is not valid JSON") from None


def error_body(code, message):
    """The one MonkeyTester-Plugin-AI error shape, shared with the Mobile Controller. See API.md."""
    return {"error": {"code": code, "message": message}}


def contract_error(status, code, message):
    """The plugin contract's error shape. See PLUGIN_API.md in the MonkeyTester repo."""
    return status, {"error": message, "code": code}


def _log(message):
    print(f"[monkeytester-ai] {message}", file=sys.stderr, flush=True)


def _internal_error(exc):
    """The 500 body: the exception type only. The details (which could name paths
    or upstream replies) go to the service log, never to the client."""
    _log(f"request failed: {exc!r}")
    return error_body("internal_error", f"internal error: {type(exc).__name__}")
