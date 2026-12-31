"""Plugin jobs (PLUGIN_API.md in the MonkeyTester repo): the set-model action, POST
/jobs, GET /jobs/<id>?wait= and cancel. Split out of gateway.py; Gateway inherits
JobsMixin, and gateway re-exports ACTIONS, ACTION_NAMES, JOBS_KEPT_MS and JOB_TERMINAL."""
from __future__ import annotations

import time
from dataclasses import replace

from . import copilot as copilotmod
from . import remote as remotemod
from .common import DEVICE_ID, BadRequest, _log, contract_error, parse_json

JOBS_KEPT_MS = 10 * 60 * 1000
JOB_TERMINAL = ("passed", "failed", "timeout", "error", "cancelled")

ACTIONS = [
    {
        "name": "set-model",
        "description": "Choose the model of the active provider that answers future chat "
                       "requests: an installed Ollama model (local; the next request may "
                       "reload it), a model served by the remote server, or a vision "
                       "model of the signed-in Copilot account.",
        "params": {"model": {"type": "string", "required": True}},
        "default_timeout_ms": 60000,
        "needs_device": False,
    },
]
ACTION_NAMES = {action["name"] for action in ACTIONS}


class JobsMixin:
    """The job routes for Gateway. Uses the gateway's jobs, _job_seq, _jobs_lock,
    provider, model selection, save_settings and installed_models."""


    def _now_ms(self) -> int:
        return int(time.time() * 1000)

    def start_job(self, body: bytes):
        """POST /jobs. Runs the action and answers 202 with the finished job; set-model
        is instant, so a caller's first GET /jobs/<id> already sees a terminal state."""
        try:
            request = parse_json(body)
        except BadRequest:
            return contract_error(400, "bad_request", "body is not valid JSON")
        if not isinstance(request, dict):
            return contract_error(400, "bad_request", "job body must be an object")
        action = request.get("action")
        params = request.get("params") or {}
        timeout_ms = request.get("timeout_ms")
        device = request.get("device")
        if not isinstance(action, str) or not action:
            return contract_error(400, "bad_request", "action must be a non-empty string")
        if device is not None and device != DEVICE_ID:
            return contract_error(404, "unknown_device", f"unknown device: {device}")
        if action not in ACTION_NAMES:
            return contract_error(404, "unknown_action", f"unknown action: {action}")
        if not isinstance(timeout_ms, int) or timeout_ms <= 0:
            timeout_ms = None
        model = params.get("model") if isinstance(params, dict) else None
        if not isinstance(model, str) or not model:
            return contract_error(400, "bad_request", "params.model must be a non-empty string")
        started = self._now_ms()
        with self._jobs_lock:
            self._prune_jobs_locked()
            if any(job["state"] not in JOB_TERMINAL for job in self.jobs.values()):
                return contract_error(409, "device_busy", "a job is already running")
            self._job_seq += 1
            job = {"id": f"j-{self._job_seq:04x}", "device": DEVICE_ID, "action": action,
                   "params": dict(params), "state": "running", "started_ms": started,
                   "finished_ms": None, "result": None, "error": None,
                   "log": [f"job started: {action} on {DEVICE_ID}"]}
            self.jobs[job["id"]] = job
        try:
            self._run_set_model(job, model, started, timeout_ms)
        except Exception as exc:  # a job must always end; a "running" one blocks every next job
            _log(f"job {job['id']} failed: {exc!r}")
            with self._jobs_lock:
                if job["state"] not in JOB_TERMINAL:
                    job.update(state="error", finished_ms=self._now_ms(), result=None,
                               error={"code": "internal",
                                      "message": f"internal error: {type(exc).__name__}"},
                               log=job["log"] + [f"internal error: {type(exc).__name__}"])
        with self._jobs_lock:
            done = dict(job)
        return 202, {"job": done}

    def _run_set_model(self, job, model, started, timeout_ms):
        """Validate and apply a set-model job, then end it. A job cancelled meanwhile
        stays cancelled and changes nothing, and so does a provider switched by POST
        /config while the model was being checked (it was checked for the old one)."""
        provider = self.provider
        previous = self.active_model
        problem = self._set_model_problem(model, provider)
        with self._jobs_lock:
            if job["state"] in JOB_TERMINAL:  # cancelled while the model was checked
                return
            if problem is None and self.provider != provider:
                problem = (f"the provider changed from {provider} to {self.provider} while "
                           f"{model} was being checked; run the job again")
            if problem is None:
                state, error = "passed", None
                result = {"previous": previous, "current": model}
                log = job["log"] + [f"provider {provider}; previous model {previous}; "
                                    f"selected model {model}"]
                if model != previous:
                    if provider == "copilot":
                        self.copilot_model = model
                    elif provider == "remote":
                        self.remote_model = model
                    else:
                        self.cfg = replace(self.cfg, model=model)
                    self.save_settings()
            else:
                state = "failed"
                error = {"code": "model_unavailable", "message": problem}
                result = None
                log = job["log"] + [problem]
            finished = self._now_ms()
            if timeout_ms is not None and finished - started > timeout_ms:
                state = "timeout"
                error = {"code": "timeout", "message": f"job exceeded {timeout_ms} ms"}
            job.update(state=state, finished_ms=finished, result=result, error=error, log=log)

    def _set_model_problem(self, model, provider=None):
        """Why `model` can't be selected for `provider` (default: the active one), or None."""
        provider = provider or self.provider
        if provider == "copilot":
            if not self.copilot.configured():
                return "GitHub Copilot is not signed in"
            try:
                available = [m["id"] for m in self.copilot.list_models()]
            except copilotmod.CopilotError as exc:
                return f"could not list Copilot models: {exc}"
            if model not in available:
                return (f"{model} is not a Copilot vision model of this account "
                        f"(available: {', '.join(available) or 'none'})")
            return None
        if provider == "remote":
            if not self.remote_url:
                return "the remote server is not configured"
            try:
                available = remotemod.list_models(self.remote_url, self.remote_key.get())
            except remotemod.RemoteError as exc:
                return str(exc)
            if model not in available:
                return (f"{model} is not served by {self.remote_url} "
                        f"(available: {', '.join(available) or 'none'})")
            return None
        installed = self.installed_models()
        if model not in installed:
            return (f"{model} is not installed in the private Ollama "
                    f"(installed: {', '.join(installed) or 'none'})")
        return None

    def get_job(self, job_id: str, wait: float):
        """GET /jobs/<id>?wait=<seconds>. Blocks up to `wait` (0-60) until terminal."""
        deadline = time.monotonic() + max(0.0, min(wait, 60.0))
        while True:
            with self._jobs_lock:
                job = self.jobs.get(job_id)
                snapshot = dict(job) if job else None
            if snapshot is None:
                return contract_error(404, "not_found", f"unknown job: {job_id}")
            if snapshot["state"] in JOB_TERMINAL or time.monotonic() >= deadline:
                return 200, snapshot
            time.sleep(0.05)

    def cancel_job(self, job_id: str):
        """POST /jobs/<id>/cancel. A job that already finished stays in its state."""
        with self._jobs_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return contract_error(404, "not_found", f"unknown job: {job_id}")
            if job["state"] not in JOB_TERMINAL:
                job.update(state="cancelled", finished_ms=self._now_ms(),
                           error={"code": "cancelled", "message": "cancelled on request"})
            return 200, {"job": dict(job)}

    def _prune_jobs_locked(self):
        """Finished jobs stay queryable for at least 10 minutes (the contract's floor)."""
        now = self._now_ms()
        for job_id, job in list(self.jobs.items()):
            if job["state"] in JOB_TERMINAL and job["finished_ms"] and now - job["finished_ms"] > JOBS_KEPT_MS:
                del self.jobs[job_id]
