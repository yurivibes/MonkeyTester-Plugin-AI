"""The HTTP API MonkeyTester talks to. See API.md for the contract.

The service also implements the MonkeyTester device plugin contract
(PLUGIN_API.md in the MonkeyTester repo, contract_version 1): it publishes
/health, /devices, /actions and /jobs, and the plugin half of the API owns the
model choice. Plugin routes answer errors in the contract's flat shape
{"error": message, "code": code}; the MonkeyTester-Plugin-AI routes keep its own
nested shape from API.md.

Three providers answer chat requests: "local" (the private Ollama, with the Qwen
resize/rescale pipeline), "remote" (an OpenAI-compatible server at a user-entered
address, see remote.py; the Qwen pipeline is on unless remote_resize is false) and
"copilot" (GitHub Copilot, see copilot.py, passed through unchanged except for the
model). The choice of provider, each provider's model, the remote address and its
resize switch are persisted in <runtime>/settings.json, as is a user-chosen plugin
name (plugin.name in /health; the default is config.PLUGIN_DEFAULT_NAME).
"""
from __future__ import annotations

import ipaddress
import os
import platform
import sys
import threading
import time
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import config as cfgmod
from . import copilot as copilotmod
from . import imaging, runtime
from . import remote as remotemod
from .docs_page import docs_html
from .chat import (  # noqa: F401 - re-exported
    DATA_URL, MAX_IMAGE_BYTES, MAX_IMAGES, UPSTREAM_TIMEOUT_SECS, ChatMixin, _upstream_error)
from .jobs import (  # noqa: F401 - re-exported
    ACTION_NAMES, ACTIONS, JOB_TERMINAL, JOBS_KEPT_MS, JobsMixin)
from .config_api import (  # noqa: F401 - re-exported
    CONFIG_KEYS, NOT_SIGNED_IN, REMOTE_NOT_SET, ConfigMixin)
from .http_api import (  # noqa: F401 - re-exported
    CLIENT_TIMEOUT_SECS, COPILOT_ROUTES, DOCS_HEADERS, MAX_BODY_BYTES, make_handler)
from .common import (  # noqa: F401 - re-exported: gateway.<name> keeps working
    DEVICE_ID, LEGACY_PLUGIN_NAME_RE, PLUGIN_CONTRACT, PLUGIN_CONTRACT_VERSION, PLUGIN_NAME_RE,
    PROVIDERS, BadRequest, _internal_error, _log, contract_error, error_body, migrate_stored_name,
    parse_json, valid_plugin_name)

LOOPBACK_NAMES = ("localhost", "localhost.", "ip6-localhost")


# The step commands the MonkeyTester runner executes for this plugin (`<plugin.name>: CLICK ...`),
# advertised as /health "commands" so the viewer's Record test can turn recorded actions into
# steps. `action` is the recorded action kind each command covers (tap, text, check; long_press
# is reserved); the viewer takes the first match. Keep in sync with README.md and API.md.
COMMANDS = [
    {"name": "CLICK", "usage": "<element description>", "action": "tap"},
    {"name": "INPUT", "usage": "<field description> \"<text>\"", "action": "text"},
    {"name": "VERIFY", "usage": "<what must be on screen>", "action": "check"},
]


# GET /docs renders the repo's README.md, read at request time and resolved from this
# file (not the CWD). The service runs from the checkout (flake.nix insists on it), so the
# README is normally there; when it isn't, /health omits "docs" and /docs answers 404.
README_PATH = Path(__file__).resolve().parent.parent / "README.md"
def readme_available():
    """Cheap check behind /health's "docs" field: README.md is a readable file."""
    return README_PATH.is_file() and os.access(README_PATH, os.R_OK)


def docs_page():
    """The rendered README.md for GET /docs, or None when it can't be read."""
    try:
        text = README_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return docs_html(cfgmod.SERVICE_NAME, text, cfgmod.SERVICE_VERSION)


def is_loopback(host):
    """True when a bind address only listens on this machine."""
    host = (host or "").strip().strip("[]").lower()
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_error(host, token):
    """Why serving on `host` is refused, or None: any non-loopback bind needs MTAI_TOKEN
    (the gateway fronts Ollama, which has no auth of its own, and holds the Copilot
    sign-in and the remote API key)."""
    if (token or "").strip() or is_loopback(host):
        return None
    return (f"--lan (listening on {host}) requires MTAI_TOKEN, because Ollama has no auth "
            "of its own. Generate one with `python3 -c 'import secrets; "
            "print(secrets.token_hex(32))'`, then either export MTAI_TOKEN=<token> and run "
            "`bin/monkeytester-ai service install --lan` (writes it into the LaunchAgent "
            "plist's EnvironmentVariables), or add <key>MTAI_TOKEN</key> to that plist "
            "yourself. Enter the same token for the plugin in the MonkeyTester viewer's "
            "Settings. Without --lan the service listens on 127.0.0.1 only. See SECURITY.md.")


class Gateway(ChatMixin, ConfigMixin, JobsMixin):
    def __init__(self, cfg, resizer=imaging.resize_with_sips, copilot=None):
        self.cfg = cfg
        self.default_model = cfg.model  # MTAI_MODEL: the fallback for a stale persisted model
        self.resizer = resizer
        self.copilot = copilot or copilotmod.CopilotClient(cfg.copilot_config)
        self.remote_key = remotemod.RemoteKey(cfg.remote_config)
        self.provider = "local"
        self.copilot_model = copilotmod.DEFAULT_MODEL
        self.remote_url = ""      # normalised, without /v1
        self.remote_model = ""
        self.remote_resize = True
        self.name = cfgmod.PLUGIN_DEFAULT_NAME  # plugin.name in /health; renamable via POST /config
        self.jobs = {}
        self._job_seq = 0
        self._jobs_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._load_settings()

    # --- persisted selection ---

    def _load_settings(self):
        """settings.json wins over MTAI_MODEL; without a file nothing changes."""
        stored = copilotmod.read_json(self.cfg.settings_path)
        name = stored.get("name")
        migrated = migrate_stored_name(name)
        if migrated is not None:
            if migrated != name:
                # Kept in memory only; the next save_settings writes the uppercase name
                # (or drops it when it is the default).
                _log(f"plugin name {name!r} in settings.json read as {migrated}")
            self.name = migrated
        elif name is not None:
            _log(f"ignoring invalid plugin name {name!r} in settings.json; "
                 f"using {cfgmod.PLUGIN_DEFAULT_NAME}")
        model = stored.get("model")
        if isinstance(model, str) and model:
            self.cfg = replace(self.cfg, model=model)
        copilot_model = stored.get("copilot_model")
        if isinstance(copilot_model, str) and copilot_model:
            self.copilot_model = copilot_model
        try:
            self.remote_url = remotemod.normalize_url(stored.get("remote_url") or "")
        except ValueError:
            self.remote_url = ""
        remote_model = stored.get("remote_model")
        if self.remote_url and isinstance(remote_model, str):
            self.remote_model = remote_model
        if isinstance(stored.get("remote_resize"), bool):
            self.remote_resize = stored["remote_resize"]
        provider = stored.get("provider")
        if provider == "copilot" and not self.copilot.configured():
            _log("provider copilot was selected but GitHub Copilot is not signed in; using local")
        elif provider == "remote" and not self.remote_ready():
            _log("provider remote was selected but no remote server address and model are "
                 "set; using local")
        elif provider in PROVIDERS:
            self.provider = provider

    def save_settings(self):
        settings = {
            "provider": self.provider, "model": self.cfg.model,
            "copilot_model": self.copilot_model, "remote_url": self.remote_url,
            "remote_model": self.remote_model, "remote_resize": self.remote_resize}
        if self.name != cfgmod.PLUGIN_DEFAULT_NAME:  # no "name" means the default name
            settings["name"] = self.name
        with self._settings_lock:
            copilotmod.write_private_json(self.cfg.settings_path, settings)

    def reconcile_local_model(self):
        """After Ollama starts: a persisted local model that is gone falls back to MTAI_MODEL."""
        installed = self.installed_models()
        if installed and self.cfg.model not in installed:
            _log(f"selected model {self.cfg.model} is no longer installed; "
                 f"falling back to {self.default_model}")
            self.cfg = replace(self.cfg, model=self.default_model)

    @property
    def active_model(self):
        if self.provider == "copilot":
            return self.copilot_model
        if self.provider == "remote":
            return self.remote_model
        return self.cfg.model

    def remote_ready(self):
        """Config-only: an address and a model are set (no network, /health uses it)."""
        return bool(self.remote_url and self.remote_model)

    def _local_state(self):
        """(ollama reachable, local model loaded)."""
        try:
            return True, runtime.model_loaded(self.cfg)
        except (OSError, ValueError):
            return False, False

    def _usable(self):
        """(active provider usable, model_loaded, Ollama reachable). Copilot's and the
        remote server's parts are config-only checks: no network, so /health never
        blocks on them."""
        reachable, loaded = self._local_state()
        if self.provider == "copilot":
            signed_in = self.copilot.configured()
            return signed_in, signed_in, reachable
        if self.provider == "remote":
            ready = self.remote_ready()
            return ready, ready, reachable
        return reachable, loaded, reachable

    def health(self):
        usable, loaded, reachable = self._usable()
        payload = {
            "ok": usable,
            "service": cfgmod.SERVICE_NAME,
            "api_version": cfgmod.API_VERSION,
            "provider": self.provider,
            "model": self.active_model,
            "model_loaded": loaded,
            "ollama": "running" if reachable else "unreachable",
            "contract": PLUGIN_CONTRACT,
            "contract_version": PLUGIN_CONTRACT_VERSION,
            "plugin": {"name": self.name, "default_name": cfgmod.PLUGIN_DEFAULT_NAME,
                       "renamable": True, "version": cfgmod.SERVICE_VERSION},
            "host": {"os": sys.platform, "hostname": platform.node()},
            "devices": 1,
            "capabilities": [],
            "commands": [dict(command) for command in COMMANDS],
            "error": None,
        }
        if readme_available():
            payload["docs"] = "/docs"
        return payload

    def models(self):
        return {"object": "list", "data": [{"id": self.active_model, "object": "model"}]}

    def models_list(self):
        installed = self.installed_models()
        error = None
        if self.provider == "copilot":
            listed, error = self.copilot_models()
            data = [{"id": m["id"], "object": "model", "name": m["name"], "vendor": m["vendor"]}
                    for m in listed]
        elif self.provider == "remote":
            listed, error = self.remote_models()
            data = [{"id": model_id, "object": "model"} for model_id in listed]
        else:
            data = [{"id": name, "object": "model"} for name in installed]
        return {"object": "list", "data": data, "provider": self.provider,
                "selected": self.active_model, "installed": installed, "error": error}

    def installed_models(self):
        """Models in the private Ollama copy; empty when Ollama is unreachable."""
        try:
            return runtime.list_models(self.cfg)
        except (OSError, ValueError):
            return []

    def copilot_models(self):
        """(vision models, error or None); ([], None) when not signed in."""
        if not self.copilot.configured():
            return [], None
        try:
            return self.copilot.list_models(), None
        except copilotmod.CopilotError as exc:
            return [], f"could not list Copilot models: {exc}"

    def remote_models(self, url=None, key=None):
        """(model ids of the remote server, error or None); ([], None) when no address is
        set. Gives up after remote.MODELS_TIMEOUT_SECS, so GET /config never hangs."""
        url = self.remote_url if url is None else url
        if not url:
            return [], None
        try:
            return remotemod.list_models(url, self.remote_key.get() if key is None else key), None
        except remotemod.RemoteError as exc:
            return [], str(exc)

    def devices(self):
        usable, loaded, _ = self._usable()
        return {"devices": [{
            "id": DEVICE_ID,
            "kind": "visual-model",
            "model": self.active_model,
            "state": "ready" if usable else "offline",
            "details": {"provider": self.provider,
                        "port": self.cfg.gateway_port,
                        "ollama_port": self.cfg.ollama_port,
                        "token_configured": bool(self.cfg.token),
                        "model_loaded": loaded},
        }], "error": None}

    def actions(self):
        return {"actions": ACTIONS}

    def docs(self):
        """The rendered README.md for GET /docs, or None (see docs_page)."""
        return docs_page()

class Supervisor:
    """Keeps Ollama running and, with the local provider, the selected model loaded.

    Takes the Gateway, not a Config, because POST /config can swap the model (and
    token) while the service runs: preloading the old model would pin it in memory."""

    def __init__(self, app, ollama):
        self.app = app
        self.ollama = ollama
        self.stopping = threading.Event()

    def run(self):
        self._preload()
        while not self.stopping.wait(2.0):
            if self.ollama.alive():
                continue
            _log("Ollama exited; restarting")
            try:
                self.ollama.start()
                self._preload()
            except (runtime.RuntimeError_, OSError) as exc:
                # Keep trying: a dead supervisor thread would leave the model down for good.
                _log(str(exc))
                self.stopping.wait(5.0)

    def _preload(self):
        """Only the local provider keeps a model in memory; switching back to local
        lets the next chat request load it."""
        if self.app.provider != "local":
            return
        cfg = self.app.cfg
        started = time.monotonic()
        try:
            runtime.preload(cfg)
            _log(f"{cfg.model} loaded in {time.monotonic() - started:.1f}s")
        except (OSError, ValueError) as exc:
            _log(f"could not preload {cfg.model}: {exc}")


def serve(cfg, lan=False):
    """Run Ollama and the gateway until interrupted."""
    bind = "0.0.0.0" if lan else "127.0.0.1"  # nosec B104 - --lan is opt-in and needs MTAI_TOKEN
    problem = bind_error(bind, cfg.token)
    if problem:
        raise runtime.RuntimeError_(problem)
    app = Gateway(cfg)
    ollama = runtime.OllamaServer(cfg)
    ollama.start()
    supervisor = Supervisor(app, ollama)
    try:
        runtime.verify_model(cfg)
        app.reconcile_local_model()
        httpd = ThreadingHTTPServer((bind, cfg.gateway_port), make_handler(app))
    except (OSError, runtime.RuntimeError_):
        ollama.stop()
        raise

    import signal

    def shutdown(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=supervisor.run, daemon=True).start()
    _log(f"listening on {bind}:{cfg.gateway_port}, provider {app.provider}, "
         f"model {app.active_model}")
    try:
        httpd.serve_forever()
    finally:
        supervisor.stopping.set()
        httpd.server_close()
        ollama.stop()
