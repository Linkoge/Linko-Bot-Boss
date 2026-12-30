"""Observe usage while app-server notifications still have routing and turn context."""

import logging
import time
from contextvars import ContextVar

from . import token_diagnostics
from .usage_base import Totals, count, minute, model_key, model_name, obj
from .usage_ledger import change_helper
from .usage_summary import Turn

# Only one-shot helpers use the ledger's counters. Manager/worker turns and project memory reviews already have durable records.
helper_project = ContextVar("usage_helper_project", default=False)
log = logging.getLogger(__name__)


async def start_helper(server, params, project_id):
    """Mark a fresh helper thread without adding application fields to the provider request."""
    marker = helper_project.set(project_id)
    try:
        return await server.request("turn/start", params)
    finally:
        helper_project.reset(marker)


class Observation:
    def __init__(self, project, model):
        self.project, self.model = project, model
        self.turn_id = None
        self.attempts = {}
        self.started = {}
        self.saved = {}
        self.when = minute(time.time())
        self.diagnostics = token_diagnostics.active.get()
        self.ended = False

    def save(self, data_dir, attempt):
        """Record the attempt's current usage in the minutes of its reports, replacing what was saved before."""
        current, meter = Totals(), self.attempts.get(attempt)
        if meter and meter.models:
            meter.add(current, self.project, 7)
        else:
            current.add(self.started.get(attempt, self.when), self.project, missing=1, category=7)
        change_helper(data_dir, self.saved.get(attempt), current)
        self.saved[attempt] = current


class UsageTransport:
    def __init__(self, data_dir, provider):
        self.data_dir = data_dir
        self.provider, _ = model_key(provider, "")
        self.routes = {}
        self.active = {}

    def start(self, params):
        thread = params.get("threadId")
        model = model_name(params.get("model"))
        if self.provider == "openai":
            route, reported = self.routes.get(thread, ("", ""))
            if not model or route == model:
                model = reported or model
        previous = self.active.pop(thread, None)
        # Standalone transport consumers can observe usage without an installation counter store.
        project = helper_project.get() if self.data_dir is not None else False
        observation = self.active[thread] = Observation(project, model)
        if previous:
            self.finalize(previous)
        return observation

    def finish(self, observation):
        if observation.project is False or not observation.turn_id:
            return
        for attempt in observation.started.keys() | observation.attempts.keys() or {0}:
            observation.save(self.data_dir, attempt)

    def reset(self):
        active, self.active = self.active, {}
        self.routes.clear()
        for observation in active.values():
            self.finalize(observation)

    def finalize(self, observation):
        try:
            self.finish(observation)
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("Local usage counter could not be finalized")
        if observation.diagnostics and observation.turn_id:
            observation.diagnostics.finish(observation.turn_id, self.provider, observation.ended)

    def observe(self, method, params, diagnostics=None):
        thread = params.get("threadId")
        if not isinstance(thread, str) or not (observation := self.active.get(thread)):
            return
        turn = obj(params.get("turn"))
        turn_id = params.get("turnId") or turn.get("id")
        if not isinstance(turn_id, str):
            return
        # Bind from turn/started or the turn/start reply. An old replay may use the same thread.
        if method == "turn/started" and not observation.turn_id:
            observation.turn_id = turn_id
        if turn_id != observation.turn_id:
            return
        if method == "turn/started" and (attempt := count(params.get("usageAttempt"))):
            observation.started.setdefault(attempt, minute(time.time()))
        if method == "model/rerouted":
            observation.model = model_name(params.get("toModel") or params.get("to")) or observation.model
        if observation.diagnostics and self.provider == "anthropic" and isinstance(diagnostics, dict):
            attempt = params.get("usageAttempt") or obj(params.get("tokenUsage")).get("usageAttempt")
            observation.diagnostics.claude(attempt, diagnostics)
        if method == "thread/tokenUsage/updated" and isinstance(usage := params.get("tokenUsage"), dict):
            reported = model_name(usage.get("model")) or observation.model
            usage.update(accountingProvider=self.provider, accountingModel=reported)
            if observation.diagnostics and self.provider == "openai":
                observation.diagnostics.codex(usage)
            if observation.project is not False:
                attempt = count(usage.get("usageAttempt"))
                meter = observation.attempts.setdefault(attempt, Turn())
                meter.update(usage, model_key(self.provider, reported), minute(time.time()))
                if meter.models:
                    observation.save(self.data_dir, attempt)
        if method == "turn/completed":
            self.active.pop(thread, None)
            observation.ended = True
            self.finalize(observation)
            if observation.project is not False:
                self.routes.pop(thread, None)

    def tool_diagnostics(self, params):
        observation = self.active.get(params.get("threadId"))
        if observation and observation.turn_id and observation.turn_id == params.get("turnId"):
            return observation.diagnostics
