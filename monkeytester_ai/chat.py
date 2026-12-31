"""Chat completions: the provider branch, the Qwen resize / system hint / rescale
pipeline and forwarding to Ollama or the remote server. Split out of gateway.py;
Gateway inherits ChatMixin, and gateway re-exports the constants (patch them here,
in chat, to change the limits in tests)."""
from __future__ import annotations

import base64
import binascii
import http.client
import json
import re
import urllib.error
import urllib.request

from . import copilot as copilotmod
from . import imaging
from . import remote as remotemod
from .common import BadRequest, error_body, parse_json

MAX_IMAGES = 16                         # image parts per chat request
MAX_IMAGE_BYTES = 15 * 1024 * 1024      # one decoded image
UPSTREAM_TIMEOUT_SECS = 300
DATA_URL = re.compile(r"^data:image/[a-z+.-]+;base64,(.*)$", re.DOTALL | re.IGNORECASE)


class ChatMixin:
    """POST /v1/chat/completions for Gateway. Uses the gateway's cfg, provider,
    copilot, copilot_model, remote_* settings, remote_key and resizer."""


    def chat(self, body: bytes):
        """Return (status, response dict) for a chat completion request."""
        request = parse_json(body)
        if not isinstance(request, dict) or not isinstance(request.get("messages"), list):
            raise BadRequest("messages must be a list")
        if request.get("stream"):
            raise BadRequest("streaming is not supported")
        self._check_image_count(request)
        if self.provider == "copilot":
            return self._chat_copilot(request)
        if self.provider == "remote":
            return self._chat_remote(request)
        request["model"] = self.cfg.model
        geometry = self._prepare_images(request)
        status, reply = self._forward(request)
        if status == 200 and geometry:
            self._restore_coordinates(reply, geometry)
        return status, reply

    def _chat_remote(self, request):
        """The remote server gets the Local pipeline (resize, system hint, rescale) when
        remote_resize is on, which suits a Qwen2.5-VL there; off, the request goes as sent
        with only the model replaced, as for Copilot."""
        if not self.remote_ready():
            return 503, error_body("model_unavailable", "the remote server is not configured")
        url, resize = self.remote_url, self.remote_resize
        request["model"] = self.remote_model
        geometry = self._prepare_images(request) if resize else None
        status, reply = self._forward(request, base_url=url,
                                      headers=remotemod.auth_headers(self.remote_key.get()),
                                      backend=f"remote server {url}")
        if status == 200 and geometry:
            self._restore_coordinates(reply, geometry)
        return status, reply

    def _chat_copilot(self, request):
        """Copilot gets the request as sent, with only the model replaced: GPT-class
        models answer in pixels of the image they were given, so there is nothing to
        resize or rescale."""
        if not self.copilot.configured():
            return 503, error_body("model_unavailable", "GitHub Copilot is not signed in")
        request["model"] = self.copilot_model
        try:
            status, reply = self.copilot.chat(request, timeout=UPSTREAM_TIMEOUT_SECS)
        except copilotmod.CopilotError as exc:
            if exc.status is not None:
                return exc.status, error_body("upstream_error", str(exc))
            return 503, error_body("model_unavailable", f"GitHub Copilot unavailable: {exc}")
        if status != 200:
            return status, error_body("upstream_error", str(reply))
        return status, reply

    @staticmethod
    def _check_image_count(request):
        """At most MAX_IMAGES image parts, whichever provider answers."""
        count = 0
        for message in request["messages"]:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                count += sum(1 for part in content
                             if isinstance(part, dict) and part.get("type") == "image_url")
        if count > MAX_IMAGES:
            raise BadRequest(f"at most {MAX_IMAGES} images per request", 413, "body_too_large")

    def _prepare_images(self, request):
        """Resize every image; return geometry only when there is exactly one.

        With several images a coordinate doesn't say which image it refers to,
        so replies to those requests are not rescaled.
        """
        sizes = []
        for message in request["messages"]:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    sizes.append(self._resize_part(part))
        if len(sizes) != 1:
            return None
        src_w, src_h, new_w, new_h = sizes[0]
        request["messages"].insert(0, {
            "role": "system",
            "content": f"The image is {new_w}x{new_h} pixels. Report any coordinates "
                       "as absolute pixel values in that image. A single [x, y] point "
                       "for an element must be the center of that element.",
        })
        return src_w, src_h, new_w, new_h

    def _resize_part(self, part):
        image_url = part.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else None
        match = DATA_URL.match(url) if isinstance(url, str) else None
        if not match:
            raise BadRequest("image_url must be a base64 data URL")
        if len(match.group(1)) * 3 // 4 > MAX_IMAGE_BYTES + 3:
            raise BadRequest(f"an image exceeds {MAX_IMAGE_BYTES} bytes", 413, "body_too_large")
        try:
            data = base64.b64decode(match.group(1), validate=True)
        except (binascii.Error, ValueError):
            raise BadRequest("image_url is not valid base64")
        try:
            fmt, src_w, src_h = imaging.image_size(data)
            new_w, new_h = imaging.smart_resize(src_w, src_h, self.cfg.max_pixels)
            if (new_w, new_h) != (src_w, src_h):
                data = self.resizer(data, fmt, new_w, new_h)
        except imaging.ImageError as exc:
            raise BadRequest(str(exc))
        encoded = base64.b64encode(data).decode()
        image_url["url"] = f"data:image/{fmt};base64,{encoded}"
        return src_w, src_h, new_w, new_h

    def _forward(self, request, base_url=None, headers=None, backend="model backend"):
        """POST to {base_url}/v1/chat/completions (default: the private Ollama)."""
        req = urllib.request.Request(
            copilotmod.require_http((base_url or self.cfg.ollama_url) + "/v1/chat/completions"),
            data=json.dumps(request).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT_SECS) as resp:  # nosec B310 - require_http above
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            with exc:
                raw = exc.read()
            message = _upstream_error(raw)
            if base_url:
                message = f"{backend} answered HTTP {exc.code}: {message}"
            return exc.code, error_body("upstream_error", message)
        except (OSError, ValueError) as exc:
            return 503, error_body("model_unavailable", f"{backend} unavailable: {exc}")
        except http.client.HTTPException as exc:  # e.g. BadStatusLine: not an HTTP server
            return 503, error_body("model_unavailable",
                                   f"{backend} unavailable: {type(exc).__name__}")

    @staticmethod
    def _restore_coordinates(reply, geometry):
        src_w, src_h, new_w, new_h = geometry
        for choice in reply.get("choices") or []:
            message = choice.get("message") or {}
            if isinstance(message.get("content"), str):
                message["content"] = imaging.rescale_reply(
                    message["content"], src_w / new_w, src_h / new_h, src_w, src_h
                )


def _upstream_error(raw: bytes) -> str:
    try:
        error = json.loads(raw).get("error")
    except (ValueError, AttributeError):
        return raw.decode(errors="replace")[:500]
    if isinstance(error, dict):
        return str(error.get("message") or error)
    return str(error)
