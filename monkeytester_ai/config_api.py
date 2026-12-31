"""GET/POST /config and the GitHub Copilot sign-in routes: the plugin owns its provider
choice, models, remote address and secrets, and never returns a secret. Split out of
gateway.py; Gateway inherits ConfigMixin, and gateway re-exports CONFIG_KEYS,
NOT_SIGNED_IN and REMOTE_NOT_SET."""
from __future__ import annotations

import secrets
from dataclasses import replace

from . import config as cfgmod
from . import copilot as copilotmod
from . import remote as remotemod
from . import runtime
from .common import PROVIDERS, BadRequest, _log, error_body, parse_json, valid_plugin_name

NOT_SIGNED_IN = "sign in to GitHub Copilot first"
REMOTE_NOT_SET = "set remote_url and remote_model first"
CONFIG_KEYS = {"model", "token", "port", "provider", "copilot_model",
               "remote_url", "remote_model", "remote_resize", "remote_api_key", "name"}


class ConfigMixin:
    """The config and sign-in routes for Gateway. Uses the gateway's cfg, name, provider
    and model selection, copilot, remote_key, save_settings and the model listings."""

    def copilot_public(self):
        """The copilot block of GET /config. Never includes a token."""
        info = self.copilot.public()
        models, error = self.copilot_models() if info["configured"] else ([], None)
        info.update(model=self.copilot_model, models=models, error=error)
        return info

    def remote_public(self):
        """The remote block of GET /config. Never includes the API key."""
        models, error = self.remote_models()
        return {"url": self.remote_url, "model": self.remote_model,
                "models": [{"id": model_id} for model_id in models],
                "resize": self.remote_resize, "key": self.remote_key.public(),
                "error": error}

    def config_get(self):
        token = self.cfg.token
        return {
            "name": self.name,
            "default_name": cfgmod.PLUGIN_DEFAULT_NAME,
            "provider": self.provider,
            "model": {"selected": self.cfg.model, "installed": self.installed_models()},
            "copilot": self.copilot_public(),
            "remote": self.remote_public(),
            # last4 only for tokens long enough that four characters don't give most away.
            "token": {"configured": bool(token), "last4": token[-4:] if len(token) >= 8 else None},
            "port": self.cfg.gateway_port,
            "ollama_port": self.cfg.ollama_port,
            "max_pixels": self.cfg.max_pixels,
            "api_version": cfgmod.API_VERSION,
            "service": runtime.service_status(),
        }

    def _validated_copilot_model(self, model):
        if not isinstance(model, str) or not model:
            raise BadRequest("copilot_model must be a non-empty string")
        if not self.copilot.configured():
            raise BadRequest(NOT_SIGNED_IN)
        try:
            available = [m["id"] for m in self.copilot.list_models()]
        except copilotmod.CopilotError as exc:
            raise BadRequest(f"could not list Copilot models: {exc}", 502, "upstream_error")
        if model not in available:
            raise BadRequest(f"{model} is not a Copilot vision model of this account "
                             f"(available: {', '.join(available) or 'none'})")
        return model

    def _validated_remote(self, request):
        """(url, model, resize, key) after the remote_* keys of a POST /config, or
        BadRequest. Nothing is stored here; the server is asked within 5 seconds.
        key is None when unchanged, "" to remove, else the new key."""
        key = None
        if "remote_api_key" in request:
            value = request["remote_api_key"]
            if value is not None and not isinstance(value, str):
                raise BadRequest("remote_api_key must be a string, or null to remove it")
            key = (value or "").strip()
        effective_key = self.remote_key.get() if key is None else key
        url, model = self.remote_url, self.remote_model
        listed = None  # model ids of the server at `url`, once fetched
        if "remote_url" in request:
            value = request["remote_url"]
            if not isinstance(value, str):
                raise BadRequest("remote_url must be a string")
            if not value.strip():
                url, model = "", ""
            else:
                try:
                    url = remotemod.normalize_url(value)
                except ValueError as exc:
                    raise BadRequest(str(exc))
                try:
                    listed = remotemod.list_models(url, effective_key)
                except remotemod.RemoteError as exc:
                    raise BadRequest(str(exc))
                if url != self.remote_url and model not in listed:
                    model = ""  # the old server's model; pick one of the new server's
        if "remote_model" in request:
            value = request["remote_model"]
            if not isinstance(value, str) or not value:
                raise BadRequest("remote_model must be a non-empty string")
            if not url:
                raise BadRequest("set remote_url first")
            if listed is None:
                try:
                    listed = remotemod.list_models(url, effective_key)
                except remotemod.RemoteError as exc:
                    raise BadRequest(str(exc))
            if value not in listed:
                raise BadRequest(f"{value} is not served by {url} "
                                 f"(available: {', '.join(listed) or 'none'})")
            model = value
        resize = self.remote_resize
        if "remote_resize" in request:
            if not isinstance(request["remote_resize"], bool):
                raise BadRequest("remote_resize must be true or false")
            resize = request["remote_resize"]
        return url, model, resize, key

    def config_set(self, body: bytes):
        """POST /config. Returns (status, payload). A rotated token's value appears
        exactly once, in the response to the request that rotated it."""
        request = parse_json(body)
        if not isinstance(request, dict) or not request:
            raise BadRequest("body must be a non-empty object")
        unknown = sorted(set(request) - CONFIG_KEYS)
        if unknown:
            raise BadRequest(f"unknown setting: {unknown[0]}")
        if "port" in request:
            raise BadRequest("a running server cannot rebind; stop the service and restart it "
                             "with MTAI_PORT (reinstall the login service with the new value)")
        # Validate everything that can fail before changing anything.
        name = self.name
        if "name" in request:
            name = request["name"]
            if not valid_plugin_name(name):
                raise BadRequest("name must be uppercase: 1-64 characters A-Z, 0-9, '_' or '-', "
                                 "starting with a letter or digit", code="bad_request")
        provider = request.get("provider", self.provider)
        if provider not in PROVIDERS:
            raise BadRequest('provider must be "local", "remote" or "copilot"')
        if "provider" in request and provider == "copilot" and not self.copilot.configured():
            raise BadRequest(NOT_SIGNED_IN)
        copilot_model = self.copilot_model
        if "copilot_model" in request:
            copilot_model = self._validated_copilot_model(request["copilot_model"])
        remote_url, remote_model, remote_resize, remote_key = self._validated_remote(request)
        if provider == "remote" and not (remote_url and remote_model):
            if "provider" in request:
                raise BadRequest(REMOTE_NOT_SET)
            # The address was cleared or moved to a server without the selected model.
            _log("the remote server address or model is no longer set; switching to local")
            provider = "local"
        model = self.cfg.model
        if "model" in request:
            model = request["model"]
            if not isinstance(model, str) or not model:
                raise BadRequest("model must be a non-empty string")
            installed = self.installed_models()
            if not installed:
                raise BadRequest("cannot validate the model while Ollama is offline")
            if model not in installed:
                raise BadRequest(f"{model} is not installed (installed: {', '.join(installed)})")
        new_token = None
        if "token" in request:
            value = request["token"]
            if isinstance(value, dict):
                if set(value) != {"generate"} or value["generate"] is not True:
                    raise BadRequest('token object must be {"generate": true}')
                value = secrets.token_hex(32)
            if not isinstance(value, str) or not value.strip():
                raise BadRequest("token must be a non-empty string")
            new_token = value.strip()
        selection = (provider, copilot_model, model, remote_url, remote_model, remote_resize)
        changed = selection != (self.provider, self.copilot_model, self.cfg.model,
                                self.remote_url, self.remote_model, self.remote_resize)
        if name != self.name:
            _log(f"plugin name changed from {self.name} to {name}")
            self.name = name
            changed = True
        if remote_key is not None:
            if remote_key:
                self.remote_key.set(remote_key)
            else:
                self.remote_key.remove()
        self.provider, self.copilot_model = provider, copilot_model
        self.remote_url, self.remote_model, self.remote_resize = (remote_url, remote_model,
                                                                  remote_resize)
        if model != self.cfg.model:
            self.cfg = replace(self.cfg, model=model)
        if changed:
            self.save_settings()
        if new_token:
            self.cfg = replace(self.cfg, token=new_token)
            try:
                runtime.persist_service_token(new_token)
            except (OSError, ValueError) as exc:
                # The old token is already dead: answering 500 here would hide the new one
                # from the only client that may learn it, locking everyone out.
                _log(f"could not store the rotated token in the login service plist "
                     f"({type(exc).__name__}); it is valid until the service restarts")
        payload = {"ok": True, "config": self.config_get()}
        if new_token:
            payload["new_token"] = new_token
        return 200, payload

    # --- GitHub Copilot sign-in ---

    def copilot_device_start(self):
        try:
            return 200, self.copilot.start_device_flow()
        except copilotmod.CopilotError as exc:
            return 502, error_body("upstream_error", f"GitHub device sign-in failed: {exc}")

    def copilot_device_poll(self):
        reply = self.copilot.poll_device_flow()
        if reply.get("state") == "done":
            reply.update(self.copilot_public())
        return 200, reply

    def copilot_remove(self):
        self.copilot.remove()
        if self.provider == "copilot":
            self.provider = "local"
            self.save_settings()
        return 200, self.copilot_public()
