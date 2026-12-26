"""The one Autonomy selector's machine side: the Full level, the per-machine limits and the daily autonomy report.

Levels (the harness menu's Autonomy select): Ask and Finish request are chosen per chat scope (harness.py); Full is
chosen for the whole machine and shows in every scope while it is on.
- Full is available only on a dedicated machine: not an instance, AI_MANAGER_MACHINE_ROLE is not main, and both
  Autopilot locks hold (AI_MANAGER_AUTOPILOT=full in the env, the owner's sudoers rule; autopilot.Locks). The app can
  never set a lock. Its on/off state is Autopilot's local soft switch (autopilot.PAUSED, never synced): Full on = the
  goal loop runs (autopilot.Engine), notice turns may start auto tasks for bugs found on their own (auto_mode.py,
  without the separate auto-mode switch), and Machine access (autonomy.py) has full control while its sub-option is on.
- Limits are stored per machine (LIMITS, local DB, never synced). Finish request: auto tasks per 24 hours (default 10,
  a number only). Full: jobs and tokens per 24 hours, each a number or None ("no limit"); None only where Full is
  available, so Main always has numbers. A job is an autonomous task: an auto task or an Autopilot step.
  Only the owner changes limits (this API); the manager has no action for them, and Autopilot's never-list keeps
  "changing autopilot's own rules or limits" for the owner.
- Report: once a day (from REPORT_HOUR local time), or at once when autonomous work stops (limit reached, a follow-up
  loop stopped, auto mode paused, Full turned off, a goal paused/stopped/done), one short plain message in each project
  chat with autonomous activity since its last report: what was done on its own, tokens spent (usage_cost), what is left.
"""

import json
import time
from datetime import datetime

from . import usage_cost

LIMITS = "autonomy_limits"
REPORTED = "autonomy_report:"  # + project id -> {"at": time of the last report}
WINDOW = 24 * 3600
DEFAULTS = {"finish_request": {"jobs": 10}, "full": {"jobs": 20, "tokens": 2_000_000}}
JOBS_MAX, TOKENS_MIN, TOKENS_MAX = 1000, 1000, 10**10
NO_LIMIT = ("no limit", "nolimit", "none", "unlimited", "∞")
REPORT_HOUR = 7
STOP_EVENTS = ("autonomy.loop_stopped", "autonomy.limit_reached", "auto_mode.paused", "autopilot.paused",
               "autopilot.stopped", "autopilot.done")
STEP_KEY = "autopilot:%"  # tasks.request_key of Autopilot steps (autopilot.KEY_PREFIX)
JOB_EVENT = "task.auto_started"  # auto_mode.KIND
FOLLOWUP_EVENT = "task.auto_followup"  # followups.KIND
RESUME_EVENT = "task.auto_resumed"  # resume.EVENT: each automatic resume of an interrupted task is a job


def parse(value, field, allow_none):
    """A limit from the UI: a whole number, or "no limit" (None) where allowed."""
    if value is None or (isinstance(value, str) and value.strip().lower() in NO_LIMIT):
        if not allow_none:
            raise ValueError("No limit is only possible for Full on a dedicated machine; enter a number")
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("_", "").replace(" ", "")
        value = int(text) if text.isdigit() else value
    low, high = (1, JOBS_MAX) if field == "jobs" else (TOKENS_MIN, TOKENS_MAX)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{'Jobs' if field == 'jobs' else 'Tokens'} per day: a whole number {low}..{high}"
                         + (' or "no limit"' if allow_none else ""))
    return value


def limits(db):
    saved = db.setting(LIMITS) or {}
    return {level: {field: (saved.get(level) or {}).get(field, default) for field, default in fields.items()}
            for level, fields in DEFAULTS.items()}


def used(db, now=None, conn=None):
    """Autonomous jobs started in the last 24 hours and the tokens their executions used (usage_cost)."""
    since = (now or time.time()) - WINDOW

    def rows(sql, params):
        return conn.execute(sql, params).fetchall() if conn else db.all(sql, params)
    jobs = {r["task_id"] for r in rows("SELECT task_id FROM events WHERE kind=? AND created_at>?", (JOB_EVENT, since))}
    jobs |= {r["id"] for r in rows("SELECT id FROM tasks WHERE request_key LIKE ? AND created_at>?", (STEP_KEY, since))}
    resumes = rows("SELECT task_id FROM events WHERE kind=? AND created_at>?", (RESUME_EVENT, since))
    count = len(jobs) + len(resumes)  # every automatic resume is one more job on top of the task's own
    jobs |= {r["task_id"] for r in resumes}  # and its tokens count
    tokens, estimated = 0, False
    if jobs:
        marks = ",".join("?" * len(jobs))
        for row in rows(f"SELECT usage,length(input) AS input_chars,length(output) AS output_chars,model FROM executions WHERE task_id IN ({marks}) AND started_at>?",
                        (*jobs, since)):
            part = usage_cost.summarize(dict(row))
            tokens += part["input"] + part["output"]
            estimated = estimated or part["estimated"]
    return {"jobs": count, "tokens": tokens, "estimated": estimated}


class Level:
    """The machine's Full level and limits. locks: autopilot.Locks; access: autonomy.Autonomy (optional)."""

    def __init__(self, db, settings, locks, access=None, clock=time.time):
        self.db, self.settings, self.locks, self.access, self.clock = db, settings, locks, access, clock
        self.reported_at = 0.0

    def available(self):
        """(True, '') or (False, short reason). Main and an instance never probe sudo."""
        from .autopilot import is_main
        if self.settings.restricted:
            return False, "not on an instance"
        if is_main():
            return False, "VM only"
        if not self.locks.config() or not self.locks.os_lock():
            return False, "not set up"
        return True, ""

    def full(self):
        from .autopilot import PAUSED
        return self.available()[0] and not self.db.setting(PAUSED)

    def set_full(self, on):
        """The owner's choice in the Autonomy select. On needs the VM locks; off also stops Machine access at once."""
        from .autopilot import PAUSED
        if not isinstance(on, bool):
            raise ValueError("on must be true or false")
        ok, reason = self.available()
        if on and not ok:
            raise ValueError(f"Full autonomy is not available here ({reason}): it needs a dedicated machine set up in "
                             "Settings > Autopilot")
        before = self.full()
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (PAUSED, json.dumps(not on)))
            if before != on:
                self.db.event(conn, "autonomy.level_changed", {"full": on})
        if self.access and self.access.grant == "full" and before != on:
            self.access.set(on and self.access.possible())  # Machine access is Full's sub-option: on with it, off (killing shells) without it
        return on

    def active(self):
        """('full'|'finish_request', its limits)."""
        level = "full" if self.full() else "finish_request"
        return level, limits(self.db)[level]

    def set_limits(self, body):
        if not isinstance(body, dict) or body.get("level") not in DEFAULTS:
            raise ValueError("Send level (finish_request or full) and jobs and/or tokens")
        level = body["level"]
        allow_none = level == "full" and self.available()[0]
        current = limits(self.db)
        changes = {k: v for k, v in body.items() if k != "level"}
        if not changes or changes.keys() - DEFAULTS[level].keys():
            raise ValueError(f"{level} has only: {', '.join(DEFAULTS[level])}")
        for field, value in changes.items():
            current[level][field] = parse(value, field, allow_none)
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (LIMITS, json.dumps(current)))
            self.db.event(conn, "autonomy.limits_changed", {"level": level, **current[level]})
        return self.view()

    def over(self, conn=None):
        """Why autonomous work may not start another job now, or ''."""
        level, limit = self.active()
        spent = used(self.db, self.clock(), conn)
        if limit.get("jobs") is not None and spent["jobs"] >= limit["jobs"]:
            return f"the limit of {limit['jobs']} autonomous jobs per 24 hours is reached"
        if level == "full" and limit.get("tokens") is not None and spent["tokens"] >= limit["tokens"]:
            return f"the limit of {limit['tokens']} tokens per 24 hours for autonomous jobs is reached"
        return ""

    def limit_reached(self, reason):
        """Record a reached limit once per 24 hours (it triggers the report)."""
        if self.db.one("SELECT 1 FROM events WHERE kind='autonomy.limit_reached' AND created_at>?",
                       (self.clock() - WINDOW,)):
            return
        with self.db.transaction() as conn:
            self.db.event(conn, "autonomy.limit_reached", {"reason": reason})

    def view(self):
        ok, reason = self.available()
        return {"full": self.full(), "available": ok, "reason": reason, "limits": limits(self.db),
                "used": used(self.db, self.clock())}

    # Report -----------------------------------------------------------------------------------------------------------

    def report_tick(self, every=60):
        """From the scheduler: at most once a minute, post every due report. Returns the projects reported."""
        now = self.clock()
        if now - self.reported_at < every:
            return []
        self.reported_at = now
        return self.report(now)

    def report(self, now=None):
        now = now or self.clock()
        projects = [r["project_id"] for r in self.db.all(
            """SELECT DISTINCT project_id FROM events WHERE kind IN (?,?) AND created_at>? AND project_id IS NOT NULL
            UNION SELECT DISTINCT project_id FROM tasks WHERE request_key LIKE ? AND created_at>?""",
            (JOB_EVENT, FOLLOWUP_EVENT, now - 7 * WINDOW, STEP_KEY, now - 7 * WINDOW))]
        return [p for p in projects if self.report_project(p, now)]

    def due(self, project_id, now):
        saved = self.db.setting(REPORTED + project_id) or {}
        since = saved.get("at") or now - WINDOW
        stopped = self.db.one(f"SELECT 1 FROM events WHERE kind IN ({','.join('?' * len(STOP_EVENTS))}) "
                              "AND created_at>? AND (project_id IS NULL OR project_id=?)",
                              (*STOP_EVENTS, since, project_id))
        stopped = stopped or self.db.one("SELECT 1 FROM events WHERE kind='autonomy.level_changed' AND created_at>? "
                                         "AND json_extract(history_text(payload),'$.full')=0", (since,))
        today = datetime.fromtimestamp(now)
        daily = (today.hour >= REPORT_HOUR and (not saved.get("at")
                                                or datetime.fromtimestamp(saved["at"]).date() != today.date()))
        return since, bool(stopped) or daily

    def report_project(self, project_id, now):
        since, due = self.due(project_id, now)
        if not due:
            return False
        jobs = self.db.all(
            """SELECT t.id,t.description,t.state,t.blocker,t.created_at FROM tasks t WHERE t.project_id=? AND t.created_at>?
            AND (t.request_key LIKE ? OR t.id IN (SELECT task_id FROM events WHERE kind IN (?,?) AND created_at>?))
            ORDER BY t.created_at""", (project_id, since, STEP_KEY, JOB_EVENT, FOLLOWUP_EVENT, since))
        if not jobs:
            return False
        text = self.report_text(project_id, jobs, since)
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (REPORTED + project_id, json.dumps({"at": now})))
            conversation = conn.execute("SELECT id FROM conversations WHERE context=?", (project_id,)).fetchone()
            if conversation:
                conn.execute("INSERT OR IGNORE INTO messages(id,conversation_id,role,content,status,created_at) "
                             "VALUES(?,?,'assistant',?,'completed',?)",
                             (f"autonomy-report-{project_id}-{int(now)}", conversation["id"], text, now))
            self.db.event(conn, "autonomy.reported", {"jobs": len(jobs)}, project_id)
        return True

    def report_text(self, project_id, jobs, since):
        marks = ",".join("?" * len(jobs))
        rows = self.db.all(f"SELECT usage,length(input) AS input_chars,length(output) AS output_chars,model FROM executions WHERE task_id IN ({marks})",
                           tuple(j["id"] for j in jobs))
        parts = [usage_cost.summarize(dict(r)) for r in rows]
        tokens = sum(p["input"] + p["output"] for p in parts)
        spent = (("~" if any(p["estimated"] for p in parts) else "") + usage_cost.short(tokens) + " tokens"
                 if parts else "no worker runs yet")
        lines = [f"Autonomy report: {len(jobs)} job{'s' if len(jobs) != 1 else ''} on my own, {spent}."]
        for job in jobs[:5]:
            title = " ".join(job["description"].split())[:70]
            outcome = job["state"] if job["state"] != "failed" else "failed: " + " ".join(job["blocker"].split())[:60]
            lines.append(f"- {title}: {outcome}")
        if len(jobs) > 5:
            lines.append(f"- and {len(jobs) - 5} more")
        open_ = sum(j["state"] not in ("done", "failed") for j in jobs)
        left = [f"{open_} still running or queued"] if open_ else []
        for goal in self.db.all("SELECT title,status,pause_reason FROM autopilot_goals WHERE project_id=? "
                                "AND status IN ('active','paused','waiting')", (project_id,)):
            left.append(f"goal \"{goal['title'][:50]}\" {goal['status']}"
                        + (f" ({goal['pause_reason'][:80]})" if goal["pause_reason"] else ""))
        stopped = self.db.all("SELECT payload FROM events WHERE kind='autonomy.loop_stopped' AND project_id=? "
                              "AND created_at>?", (project_id, since))
        if stopped:
            left.append(f"{len(stopped)} follow-up loop{'s' if len(stopped) > 1 else ''} stopped (same failure twice)")
        if reason := self.over():
            left.append(reason)
        lines.append("Left: " + ("; ".join(left[:4]) if left else "nothing") + ".")
        return "\n".join(lines)
