"""Manager actions and the scheduler loop that drives the task core."""

import asyncio
import copy
import hashlib
import json
import logging
import sqlite3
import time

from pathlib import Path

from . import (
    admin_api, browser_agent, chat_memory, cloud_access, confirm, fast_lane, flaky, host_helper, office_work, scratch,
    project_messaging, taint)
from . import harness as harnesses
from .chat import internal_result
from .chat_memory import NAMES as CHAT_MEMORY
from .core import Tasks
from .auto_mode import TRIGGER as AUTO_TRIGGER
from .followups import TRIGGERS, Followups, refuse
from .harness import MANAGER_ACTIONS
from .history import Maintenance
from .pipeline import RESTRICTED
from .project_memory import ProjectMemory
from .providers import start_for
from .recovery import SilentObserver
from .repository import inspect_repository
from .screenshots import screenshot
from .todos import Todos

log = logging.getLogger(__name__)

MANAGER_TOOL = {
    "type": "function",
    "name": "manager_action",
    "description": "Read project code directly with list_files, search_code and read_document (read-only; no execution). Inspect UI with screenshot. Record To-Dos, delegate/control tasks and projects, or retrieve evidence/history. Passing work always merges and deploys if the project has a saved setup; otherwise the application auto-queues a Create deploy setup task (report its status). Use deploy for an owner-requested deploy, save_deploy_setup to replace one setup, deployment_status to inspect it. emergency_repair does host work the owner's request needs (installs, permissions, users, services, config); never a normal deploy. In a turn started by a worker result, deploy retries this request's failed deploy and emergency_repair fixes a host cause; both need reason. model/effort apply to Automatic delegation and to emergency_repair with rationale; with continue, when the owner typed that request, they move that one task (also queued, held or running: from its next round) to this tier or model on either provider. Reads support offset pagination.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(MANAGER_ACTIONS),
            },
            "url": {"type": "string", "description": "HTTP(S) page reachable by the server, including Tailscale; no login."},
            "device": {"type": "string", "enum": ["desktop", "mobile"]},
            "tiles": {"type": "string", "description": "One-based indexes/ranges: 1-3,8,last. Maximum 8 per call. Omit for overview."},
            "selector": {"type": "string", "description": "One CSS selector or exact accessible name/text, centered in a tile; omit tiles."},
            "project_id": {"type": "string"},
            "setup": {"type": ["object", "null"], "description": "One deploy setup, or null to remove. Command fields are argv arrays: deploy_command (or service name), backup_command, health_command (or health_url), rollback_command. Backup, health and rollback are mandatory. Commands run in the project repository; DEPLOY_BACKUP_DIR, DEPLOY_REPO, DEPLOY_COMMIT and DEPLOY_PREVIOUS are provided. No shell expansion."},
            "conversation_id": {"type": "string"},
            "acceptance": {"type": "string"},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "dependencies": {"type": "array", "maxItems": 20, "items": {"type": "string"}, "description": "delegate: IDs of tasks of this project (as delegate returned them) that must be done and merged before this one starts; the application enforces it. continue, owner-typed turn only: replaces that list, [] clears it."},
            "hold": {"type": "boolean", "description": "delegate only: queue it held, until the owner's answer; then release it."},
            "whole_request": {"type": "boolean", "description": "cancel only, when the owner stops the whole request: every unfinished task of it. With task_id naming any one of them, or without when this chat has only that request."},
            "selected_context": {"type": "array", "items": {"type": "string"}},
            "objective": {"type": "string"},
            "task_id": {"type": "string"},
            "job_id": {"type": "string", "description": "cancel only: an admin job or deploy. cancel stops any job; without an id, this chat's. A waiting task the owner means: pass its exact task_id. If it returns candidates, ask the owner which one."},
            "execution_id": {"type": "string"},
            "todo_id": {"type": "string", "description": "archive_todo removes this To-Do or Idea from the list (restorable) when the owner asks; optional task_id: the done task that made it unnecessary. In a result turn: only a ready To-Do, task_id required."},
            "kind": {"type": "string", "enum": ["idea", "ready"], "description": "save_todo: 'idea' = unrefined, discuss in chat, never startable; 'ready' = a complete worker brief the owner can Start. list_todos: optional filter."},
            "todos": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "string"}},
            "model": {"type": "string"},
            "effort": {"type": "string"},
            "rationale": {"type": "string", "maxLength": 240, "description": "emergency_repair only: "
                          "why the model and effort fit the operation’s complexity and risk."},
            "harness": {"type": "string", "description": "delegate only: a worker harness id from context harness.worker_options; omit for the project's default worker harness. A task keeps its first harness."},
            "fast": {"type": "boolean", "description": "delegate only: the fast lane (one light worker, no tests or repair rounds, straight to live). Only when the owner's own typed message asks for it. Objective: the short plain order, not a brief. The app reports the result to the owner itself."},
            "parallel_with": {"type": "array", "items": {"type": "string"}, "description": "With parallel:true, list only independent task IDs, required running partner first (may still be waiting)."},
            "parallel": {"type": "boolean", "description": "delegate, or release for a queued task (held: only when the owner asks): start it beside the project's running work (at most 3). Your own judgement: set it when the job is independent of all unfinished work, or specify parallel_with for a subset."},
            "title": {"type": "string"},
            "details": {"type": "string", "description": "To-Do details, or additional instructions for continue; appended alongside objective."},
            "path": {"type": "string"},
            "reason": {"type": "string", "description": "Why; for an automatic follow-up with followup_trigger 'incomplete', exactly what part of the original request is not done; for 'auto', one line on why this new task is worth doing."},
            "followup_trigger": {"type": "string", "enum": [*TRIGGERS, AUTO_TRIGGER], "description": "Only in a turn started by a worker result notice, for delegate/continue that finishes or fixes the owner's ORIGINAL request: repair_exhausted (task failed after all repair rounds), incomplete (worker reported part not done), deploy_failed (deploy failed or rolled back for a code reason). 'auto': only while the owner's auto mode is on, delegate a NEW normal task (with reason). Omit in owner-typed turns."},
            "enabled": {"type": "boolean", "description": "set_auto_mode: true = on, false = off. Only when the owner typed it."},
            "query": {"type": "string"},
            "status": {"type": "string", "enum": ["queued", "held", "running", "done", "failed"]},
            "message_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


RESTRICTED_ACTIONS = {"deploy", "deployment_status", "save_deploy_setup", "emergency_repair", "repair_status"}
RESTRICTED_TOOL = copy.deepcopy(MANAGER_TOOL)
RESTRICTED_TOOL["description"] = (
    "Read project files directly with list_files, search_code and read_document (read-only; no execution). Inspect a page "
    "with screenshot. Record To-Dos, delegate/control tasks, or retrieve evidence/history for the one project. "
    "model/effort apply to delegate when the worker setting is Automatic; with continue, when the owner typed that request, "
    "they move that one task (also queued, held or running: from its next round) to this tier or model on either provider. Reads support offset pagination.")
RESTRICTED_TOOL["inputSchema"]["properties"]["action"]["enum"] = [
    a for a in MANAGER_TOOL["inputSchema"]["properties"]["action"]["enum"] if a not in RESTRICTED_ACTIONS]
del RESTRICTED_TOOL["inputSchema"]["properties"]["setup"]
del RESTRICTED_TOOL["inputSchema"]["properties"]["job_id"]
del RESTRICTED_TOOL["inputSchema"]["properties"]["fast"]
del RESTRICTED_TOOL["inputSchema"]["properties"]["parallel"]
del RESTRICTED_TOOL["inputSchema"]["properties"]["parallel_with"]
del RESTRICTED_TOOL["inputSchema"]["properties"]["rationale"]


class Scheduler:
    restricted = False

    def __init__(self, db, registry, settings, core, chat, pipeline=None):
        self.db, self.registry, self.settings, self.core, self.chat = db, registry, settings, core, chat
        self.observer = SilentObserver(db)
        self.maintenance = Maintenance(db)
        self.tasks, self.job = Tasks(db), None
        self.lock = asyncio.Lock()
        self.scratch_at = 0.0
        self.error = ""
        self.pipeline = pipeline or core.pipeline
        self.restricted = settings.restricted
        self.followups = Followups(db, registry, self.pipeline)
        self.fast_lane = fast_lane.FastLane(core)
        self.autopilot = None  # autopilot.Engine, set by create_app; its tick is a no-op without the config lock
        self.level = None  # autonomy_level.Level (Full, limits, daily report), set by create_app

    async def manager_action(self, selected_project, params):
        args = params["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        if params["tool"] != "manager_action":
            raise ValueError("Unknown manager action")
        action = args["action"]
        if self.restricted and action in RESTRICTED_ACTIONS:
            raise ValueError(RESTRICTED)
        # The turn's manager harness may only narrow the actions; code below enforces every rule regardless.
        if params.get("harness"):
            harness, autonomy = harnesses.get(self.db, "manager", params["harness"]), params.get("autonomy")
        else:
            harness, autonomy = harnesses.manager_turn(self.db, selected_project)
        if (level := getattr(self, "level", None)) and level.full():
            autonomy = harnesses.FULL  # the machine's Full level overrides every scope's Ask / Finish request
        if harness.id == browser_agent.HARNESS:  # its turns get browser tools only; no manager action, ever
            raise ValueError("The Browser harness has no manager actions")
        if action in MANAGER_ACTIONS and action not in harnesses.enabled_actions(harness, self.restricted):
            raise ValueError(f"{action} is not enabled by the {harness.name} harness")
        execution = self.db.one(
            "SELECT stop_requested,finished_at,rowid AS queue_position FROM executions WHERE id=?", (params.get("manager_execution_id"),)
        )
        if execution and (execution["stop_requested"] or execution["finished_at"] is not None):
            raise ValueError("This manager execution has stopped")
        if self.db.setting(project_messaging.TURN + str(params.get("manager_execution_id"))):
            raise ValueError("Project messages have no ordinary manager actions")
        internal = params.get('internal', False)
        # RULES.md rule 15: a turn started by an untrusted result notice only reads; the owner decides what is next.
        if reason := taint.refusal(self.db, action, params):
            raise ValueError(reason)
        if action == "autopilot_goal":  # offered only where the config lock is set (autopilot.extend_tool)
            from .autopilot import chat_action
            if self.restricted or not self.autopilot:
                raise ValueError("Autopilot is off on this machine")
            return chat_action(self.autopilot.goals, self.autopilot.locks, args, selected_project, internal,
                               self.db.setting('execution_attachments:' + str(params.get('manager_execution_id')), []),
                               conversation_id=params.get('conversation_id'))
        # A change that runs at once needs the owner's own page: one the Browser harness opened is not the owner.
        automatic = internal or confirm.not_owner_page(self.db, params.get("manager_execution_id"))
        if action == admin_api.ACTION:  # offered only under the Admin harness on Main (admin_api.extend_tool)
            if not admin_api.available(self.restricted) or harness.id != admin_api.HARNESS:
                raise ValueError(admin_api.MAIN_ONLY + " under the Admin harness")
            return await admin_api.manager_action(self.db, args, params["conversation_id"], automatic,
                                                  params.get("manager_execution_id"))
        if action == cloud_access.ACTION:  # Main with the root cloud approver: Admin, or a project the owner switched on
            return await cloud_access.manager_action(self.db, args, selected_project, params["conversation_id"], harness.id,
                                                        internal, params.get("manager_execution_id"), self.restricted)
        if action == host_helper.ACTION:  # offered only where the root helper is installed (host_helper.extend_tool)
            if self.restricted or not host_helper.available():
                raise ValueError("The root host helper is not installed on this machine")
            incidents = getattr(self.chat, "host_incidents", None)
            return await host_helper.manager_action(self.db, args, params["conversation_id"], automatic,
                                                    incidents.record_action if incidents and incidents.enabled() else None)
        if not internal and action in {'delegate', 'continue'} and not args.get('todos'):
            sources = self.db.setting('execution_todo_sources:' + str(params.get('manager_execution_id')))
            if sources:
                args = {**args, 'todos': sources}
        if internal and action in {"delegate", "continue", "release", "deploy", "emergency_repair"} and (autonomy or harnesses.DEFAULT_AUTONOMY) == "ask":
            raise refuse("the manager harness autonomy is 'ask': report the result to the owner and wait")
        if fast := args.get("fast", False):
            if fast is not True or action != "delegate":
                raise ValueError("fast is true or omitted, and goes only with delegate")
            if self.restricted:
                raise ValueError(RESTRICTED)
            if internal:
                raise refuse("the fast lane needs the owner's own typed message")
        partners = args.get("parallel_with")
        if partners is not None and args.get("parallel") is not True:
            raise ValueError("parallel_with requires parallel:true")
        if parallel := args.get("parallel") or False:  # the manager's own judgement; the button's flag is read below
            if parallel is not True or action not in {"delegate", "release"} or fast:
                raise ValueError("parallel is true or false, and goes only with delegate or release, not with fast")
            if self.restricted:
                raise ValueError(RESTRICTED)
            if not internal and not self.owner_turn(params):  # a notice turn: followups.authorize and taint.refusal decide
                raise ValueError("Parallel work needs a turn of the owner's own typed message or of a trusted worker result")
        if args.get("dependencies") is not None:
            if action not in {"delegate", "continue"} or fast:
                raise ValueError("dependencies goes only with delegate or continue, not with fast")
            if action == "delegate" and args["dependencies"] and (autonomy or harnesses.DEFAULT_AUTONOMY) == "ask":
                raise ValueError("Autonomy is Ask, so later stages do not start on their own: queue the first one, report its "
                                 "result and wait for the owner")
            if action == "continue" and not internal and not self.owner_turn(params):
                raise ValueError("Only the owner's own typed message changes what a task waits for")
        if hold := args.get("hold") or False:
            if hold is not True or action != "delegate" or fast:
                raise ValueError("hold is true or false, and goes only with delegate, not with fast")
        if args.get("whole_request") and action != "cancel":
            raise ValueError("whole_request goes only with cancel")
        moving = action == "continue" and (args.get("model") is not None or args.get("effort") is not None)
        if moving and (internal or not self.owner_turn(params)):
            raise ValueError("Moving a task to another model needs the owner's own typed message")
        if action == "archive_todo" and not internal and not self.owner_turn(params):
            raise ValueError("Only the owner's own typed message can remove a To-Do")
        # A result notice is not the owner: only reads, idea To-Dos, bounded steps of the owner's request
        # and a parallel start of independent queued work get through.
        followup = self.followups.authorize(action, args, selected_project, params) if internal else None
        chain_root = followup.get("root") if followup else params.get("manager_execution_id")
        # A deploy retry or host repair is counted right before it starts, in the same transaction.
        reserve = (lambda conn: self.followups.recovery.reserve(conn, followup, params)) if followup and "project" in followup else None
        if action == "set_auto_mode":  # owner-typed only: followups.authorize rejects it in a notice turn
            return self.followups.auto.set(args.get("enabled"))
        if action == "auto_summary":
            return self.followups.auto.summary()
        if args.get("todos") and action not in {"delegate", "continue"}:
            raise ValueError("To-Do ids go only with delegate or continue, when the owner asks to start them")
        for entry_id in args.get("todos", []):
            entry = self.db.one("SELECT title,kind FROM todos WHERE id=? AND archived_at IS NULL", (entry_id,))
            if entry:
                Todos.require_ready(entry)
        if action in {'emergency_repair', 'repair_status'}:
            from scripts.emergency_repair import Repair

            repair = Repair(self.settings.data_dir)
            if action == 'repair_status':
                from .repair_agent import compact_summary
                return compact_summary(self.settings.data_dir)  # bounded: the full receipts overflowed the tool output
            from .model_settings import submit_repair
            if followup:  # a step of the owner's earlier request (routine_recovery.py); a repeated call gets its receipt
                args = {**args, 'objective': '' if followup.get('replay') else self.followups.recovery.order(
                    args['objective'], followup)}
            return await submit_repair(self.db, self.chat.server, repair,
                                       'manager:' + str(params.get('manager_execution_id')), args.get('objective', ''),
                                       params['conversation_id'], args, followup['project'] if reserve else selected_project,
                                       owner_typed=not internal, reserve=reserve)
        if action == 'cancel':  # the owner's own typed message only
            return await self.core.stops.from_chat(args, selected_project, params, self.restricted)
        if action in {'deployment_status', 'save_deploy_setup'}:
            project_id = args.get('project_id') or selected_project
            if selected_project and project_id != selected_project:
                raise ValueError('Deploy setup belongs to another project')
            if action == 'deployment_status':
                return self.pipeline.status(project_id)
            if not project_id or 'setup' not in args:
                raise ValueError('Select a project and provide setup (or null to remove)')
            return self.pipeline.save_setup(project_id, args['setup'])
        if action == 'deploy' and followup:
            if followup.get('replay'):
                return {'status': 'already requested by this result', **self.pipeline.status(selected_project)}
            return self.pipeline.request(followup['project'], 'auto', followup['parent'], params['conversation_id'],
                                         'automatic follow-up: ' + followup['reason'], reserve=reserve)
        if action == 'deploy':
            project_id = args.get('project_id') or selected_project
            if not project_id or (selected_project and project_id != selected_project):
                raise ValueError('Select the project to deploy')
            if args.get('task_id'):
                task = self.tasks.get(args['task_id'])
                if task['project_id'] != project_id:
                    raise ValueError('Task belongs to another project')
                self.tasks.request_merge(task['id'])
                return {'merge': 'requested', 'task_id': task['id'],
                        'next': ('the worker merges it and requests deploy' if self.pipeline.deployable(project_id)
                                 else self.pipeline.no_setup(project_id))}
            return self.pipeline.request(project_id, 'owner', args.get('task_id'), params['conversation_id'],
                                         args.get('reason', 'owner requested deploy'))
        offset = args.get("offset", 0)
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("Offset must be a nonnegative integer")
        if action == "list_history":
            project_id = args.get("project_id") or selected_project
            if selected_project and selected_project != project_id:
                raise ValueError("History belongs to another project")
            return self.chat.search_history(project_id, args.get("query", ""), offset,
                                            hide_browser=harness.id == admin_api.HARNESS)
        if action == "read_history":
            # A running turn must not consume future queued owner instructions.
            cutoff = execution["queue_position"] if execution else None
            visible = """ AND (? IS NULL OR execution_id IS NULL OR execution_id IN
                (SELECT id FROM executions WHERE rowid<=?))"""
            if harness.id == admin_api.HARNESS:  # one way: Admin never reads anything of a Browser turn
                visible += " AND NOT " + taint.browser_sql()
            history_project = args.get("project_id") or selected_project
            if selected_project and selected_project != history_project:
                raise ValueError("History belongs to another project")
            conversation = self.db.one(
                "SELECT id FROM conversations WHERE id=? AND project_id IS ?",
                (args.get("conversation_id") or params["conversation_id"], history_project),
            )
            if not conversation:
                raise ValueError("Unknown conversation")
            if args.get("message_id"):
                message = self.db.one(
                    "SELECT id,role,content,execution_id FROM messages WHERE id=? AND conversation_id=?" + visible,
                    (args["message_id"], conversation["id"], cutoff, cutoff),
                )
                if not message:
                    raise ValueError("Unknown message in this conversation")
                content = taint.shown(self.db, message, message.pop("content"))
                label = taint.label(self.db, message)
                message.pop("execution_id")
                return {
                    **message,
                    **label,
                    "content": content[offset : offset + 12000],
                    "next_offset": offset + 12000 if len(content) > offset + 12000 else None,
                }
            rows = self.db.all(
                """SELECT id,role,content,execution_id FROM messages WHERE NOT """ + internal_result() + """ AND role!='wiki' AND conversation_id=? AND status='completed'
                AND (?='' OR instr(lower(history_text(content)),lower(?))>0)""" + visible + " ORDER BY rowid DESC LIMIT 6 OFFSET ?",
                (conversation["id"], args.get("query", ""), args.get("query", ""), cutoff, cutoff, offset),
            )
            return {
                "messages": [
                    {"id": r["id"], "role": r["role"], **taint.label(self.db, r),
                     "content": taint.shown(self.db, r, r["content"])[:2000],
                     "content_truncated": len(r["content"]) > 2000}
                    for r in rows[:5]
                ],
                "next_offset": offset + 5 if len(rows) > 5 else None,
            }
        if action == "list_todos":
            project_id = args.get("project_id") or selected_project
            if selected_project and selected_project != project_id:
                raise ValueError("To-Do belongs to another project")
            if args.get("todo_id"):
                row = self.db.one("SELECT * FROM todos WHERE id=?", (args["todo_id"],))
                if not row or (project_id and row["project_id"] != project_id):
                    raise ValueError("To-Do belongs to another project or does not exist")
                return {"entry": row, "handoff": self.db.setting("todo_handoff:" + row["id"])}
            rows = Todos(self.db).list(project_id)
            rows = [r for r in rows if args.get("query", "").lower() in (r['title']+' '+r['details']).lower()
                    and (not args.get("kind") or r["kind"] == args["kind"])]
            return {"entries": rows[offset:offset+20], "next_offset": offset+20 if len(rows)>offset+20 else None}
        if action == "list_tasks":
            project_id = args.get('project_id') or selected_project
            if selected_project and selected_project != project_id:
                raise ValueError('Tasks belong to another project')
            if project_id:
                self.registry.get(project_id)
            page = self.tasks.page(project_id, limit=5, offset=offset, query=args.get('query', ''),
                                   status=args.get('status'))
            for row in page['tasks']:
                row.pop('usage_line', None)  # the task cards' line; the manager reads usage per result instead
            return {'assignments': page['tasks'], 'next_offset': page['next_offset']}
        project_id = args.get("project_id") or selected_project
        if (harness.id == admin_api.HARNESS and action in {"read_memory", "list_memory"}
                and harnesses.manager_turn(self.db, project_id)[0].id == browser_agent.HARNESS):
            raise ValueError("That chat's manager is Browser; Admin never reads it")
        if action in {"read_memory", "list_memory"} and not project_id:
            return self.global_memory(action, args, offset)  # All Projects chat memory (project_id NULL)
        if not project_id or (selected_project and selected_project != project_id):
            raise ValueError("Select the intended project; cross-project work requires All Projects context")
        project = self.registry.get(project_id)
        if action == 'screenshot':
            return await screenshot(args.get('url', ''), args.get('device', 'desktop'),
                                    args.get('tiles', ''), args.get('selector', ''))
        if action == "save_todo":
            # Recording a To-Do never calls Tasks.add/control.
            return Todos(self.db).save(project_id, args["title"], args.get("details", ""), args.get("todo_id"), args.get("kind"))
        if action == "archive_todo":
            return Todos(self.db).remove(args.get("todo_id"), project_id, args.get("task_id"), params.get("manager_execution_id"))
        if action == "list_memory":
            rows = self.db.all("SELECT name,updated_at FROM memory WHERE project_id=? AND instr(lower(name),lower(?))>0 ORDER BY name LIMIT 21 OFFSET ?", (project_id,args.get("query", ""),offset))
            return {"records":rows[:20], "next_offset":offset+20 if len(rows)>20 else None}
        if action == "read_project":
            return project
        selected = {k: args[k] for k in ("constraints", "selected_context") if args.get(k)}
        if action in {'delegate', 'continue'}:
            attachments = self.db.setting('execution_attachments:' + params['manager_execution_id'], [])
            if attachments:
                selected['attachments'] = attachments
        if len(json.dumps(selected)) > 12000:
            raise ValueError("Selected task context must be at most 12000 characters")
        opus = None  # a message marked with the O button: whatever the model asks for, its tasks run on this pair only
        if action in {"delegate", "continue"} and self.restricted and office_work.marked(
                self.db, params["manager_execution_id"]):
            from .model_settings import opus_route
            await start_for(self.chat.server, "claude")
            opus = {**opus_route(self.chat.server), "opus_only": True}
        if action == "delegate":
            if args.get("task_id"):
                raise ValueError("Use continue to add instructions to an existing task")
            from .model_settings import effective_worker_provider, fast_delegation, start_worker, task_delegation, tier_route
            await start_worker(self.db, self.chat.server, project_id)
            quick = fast and not (args.get("model") or args.get("effort"))
            writes = (self.restricted and not args.get("model")
                      and (args.get("harness") or harnesses.default_worker(self.db, project_id)) == "office"
                      and effective_worker_provider(self.db, project_id) == "claude")
            if opus:
                route = opus
            elif writes:  # office mode: the Office worker writes on Opus; its chunk reader is a cheaper model (Core.stream)
                route = tier_route(self.chat.server, "claude", args.get("effort") or "low", top=True)
            else:
                route = fast_delegation(self.db, self.chat.server, project_id) if quick else task_delegation(
                    self.db, self.chat.server, project_id, args["objective"], args.get("acceptance", ""),
                    harness_id=args.get("harness"), selected=selected, model=args.get("model"), effort=args.get("effort"))
            button = not internal and self.db.setting('execution_parallel:' + str(params.get('manager_execution_id')))
            if button:
                partners = None
            task = self.tasks.add(
                project_id, args["objective"], params["conversation_id"],
                f"{params['manager_execution_id']}:{project_id}:{hashlib.sha256(args['objective'].encode()).hexdigest()[:12]}",
                acceptance=args.get("acceptance", ""), selected=selected, model_route=route, todos=args.get("todos"),
                harness=fast_lane.HARNESS if fast else args.get("harness"), fast=fast, reuse_objective=not (fast or opus),
                parallel_with=partners, prerequisites=args.get("dependencies"), held=hold,
                # Never on an instance. The button's flag counts only for the owner's own message.
                parallel=not self.restricted and bool(parallel or button),
                # An auto task has no owner-typed root, so its own notices get no bounded follow-ups (only auto mode).
                chain_root=None if followup and followup.get("auto") else chain_root,
                chain_parent=followup and followup["parent"],
                on_create=followup and (lambda conn, task_id: self.followups.reserve(
                    conn, followup, task_id, params, args["objective"])),
            )
            if parallel and not hold and not task["fast"] and task["state"] == "queued" and (
                    not task["parallel"] or json.loads(task["parallel_with"] or "null") != partners):
                task = self.tasks.run_beside(task["id"], held=not internal, parallel_with=partners)  # the same objective was already waiting: that task starts beside
            # RULES.md rule 13: an untrusted / outside-content task never runs on Haiku; upgrade now and say so.
            chosen = harnesses.task_choice(self.db, task["id"]) or {}
            if fast:
                return {**self.tasks.context(task), "note": "Fast lane: the app writes the result in this chat itself; just say it was sent."}
            try:
                safe = route if not taint.haiku(route.get("model")) else await asyncio.to_thread(taint.safe_route, self.db, self.chat.server, task, chosen.get("id"), route)
            except ValueError as error:  # the task waits (RouteBlocked at dispatch) until a non-Haiku model exists
                return {**self.tasks.context(task), "model_note": str(error)}
            if safe["model"] != route["model"]:
                return {**self.tasks.context(task), "model_note": taint.upgrade_note(self.db, task["id"])}
            return self.tasks.context(task)
        if action in {"hold", "release", "continue"}:
            task = self.tasks.get(args["task_id"])
            if task["project_id"] != project_id:
                raise ValueError("Task belongs to another project")
            if action == "continue":
                from .model_settings import record_move, request_move
                # Both fields are accepted by the tool. Preserve distinct details
                # even when an objective is supplied, without repeating identical text.
                additions = "\n\n".join(dict.fromkeys(
                    text.strip() for text in (args.get("objective", ""), args.get("details", "")) if text.strip()))
                move = None
                if moving and not opus:
                    from .model_settings import chosen_move
                    if task["id"] in self.db.setting("archived_tasks", {}):
                        raise ValueError("Task was archived; its history is preserved")
                    if task["state"] == "running" and (additions or args.get("acceptance")):
                        raise ValueError("Task is running: it can move from its next round, but takes no new instructions now")
                    move = await chosen_move(self.db, self.chat.server, task, args.get("model"), args.get("effort"))
                with self.db.transaction() as conn:
                    previous = conn.execute(
                        "SELECT 1 FROM events WHERE kind='manager.continued' AND execution_id=? AND task_id=?",
                        (params["manager_execution_id"], task["id"])).fetchone()
                    if previous:
                        return self.tasks.context(task)  # replayed call
                    if args.get("dependencies") is not None:
                        self.tasks.set_prerequisites(conn, task["id"], args["dependencies"])
                    if followup:
                        self.followups.reserve(conn, followup, task["id"], params, additions or args.get("reason", ""))
                    if args.get("todos"):
                        Todos(self.db).consume(conn, args["todos"], project_id, task["id"])
                    if selected:
                        old = conn.execute("SELECT payload FROM events WHERE task_id=? AND kind='task.context' ORDER BY seq DESC LIMIT 1", (task["id"],)).fetchone()
                        context = json.loads(old["payload"]) if old else {}
                        for key, values in selected.items():
                            context[key] = list(context.get(key, [])) + [v for v in values if v not in context.get(key, [])]
                        self.db.event(conn, "task.context", context, project_id, task["id"])
                    if opus and conn.execute("SELECT 1 FROM tasks WHERE id=? AND state!='running'", (task["id"],)).fetchone():
                        record_move(self.db, conn, task, opus)
                    if move:
                        request_move(conn, move, "id", task["id"])
                        self.db.event(conn, "task.move_requested", move, project_id, task["id"], params["manager_execution_id"])
                        state = conn.execute("SELECT state FROM tasks WHERE id=?", (task["id"],)).fetchone()["state"]
                    self.db.event(conn, "manager.continued", {"call_id": params["callId"]}, project_id, task["id"], params["manager_execution_id"])
                if (args.get("dependencies") is not None and not move and task["state"] == "queued"
                        and not (additions or args.get("acceptance"))):
                    return self.tasks.context(self.tasks.get(task["id"]))  # only what it waits for changed: a hold stays
                if move and state in {"queued", "running"} and not (additions or args.get("acceptance")):
                    return self.tasks.context(self.tasks.get(task["id"]))  # it keeps its place, or its hold, and moves at its next run
                task = await self.core.control(task["id"], "continue", None, additions, args.get("acceptance", ""))
            elif parallel:
                task = self.tasks.run_beside(task["id"], held=not internal, parallel_with=partners)
            else:
                task = await self.core.control(task["id"], action)
            return self.tasks.context(task)
        if action in {"pause_project", "resume_project"}:
            updated = self.registry.update(
                project_id, project["revision"], {"status": "paused" if action == "pause_project" else "active"}
            )
            return {k: updated[k] for k in ("id", "status")}
        if action == "read_result":
            columns = "id,task_id,project_id,status,output,error,input,delivery"
            if args.get("execution_id"):
                result = self.db.one(f"SELECT {columns} FROM executions WHERE id=? AND task_id IS NOT NULL", (args["execution_id"],))
            elif args.get("task_id"):
                result = self.db.one(f"SELECT {columns} FROM executions WHERE task_id=? ORDER BY started_at DESC, rowid DESC LIMIT 1", (args["task_id"],))
                if not result:
                    task = self.db.one("SELECT project_id FROM tasks WHERE id=?", (args["task_id"],))
                    if task and task["project_id"] == project_id:
                        raise ValueError("This task has no execution yet, so there is no result to read")
            else:
                raise ValueError("read_result needs task_id or execution_id")
            if not result or result["project_id"] != project_id:
                raise ValueError("Result belongs to another project or does not exist")
            output = result.pop("output")
            return {**result, "output": output[offset:offset + 12000],
                    "next_offset": offset + 12000 if len(output) > offset + 12000 else None,
                    "checks": self.db.all("SELECT seq,payload FROM events WHERE execution_id=? AND kind IN ('task.check','task.round') ORDER BY seq", (result["id"],)),
                    "evidence": self.db.all("SELECT seq,payload FROM events WHERE execution_id=? AND kind='task.evidence' ORDER BY seq", (result["id"],))}
        if action == "read_task":
            task = self.tasks.get(args["task_id"])
            if task["project_id"] != project_id:
                raise ValueError("Task belongs to another project")
            result = self.db.one(
                "SELECT status,output,error FROM executions WHERE task_id=? ORDER BY started_at DESC LIMIT 1",
                (task["id"],),
            )
            if result:
                output = result["output"]
                result["output"] = output[offset : offset + 12000]
                result["next_offset"] = offset + 12000 if len(output) > offset + 12000 else None
            def events(*kinds):
                rows = self.db.all(f"SELECT payload FROM events WHERE task_id=? AND kind IN ({','.join('?' * len(kinds))}) ORDER BY seq DESC LIMIT 5",
                                   (task["id"], *kinds))
                return [json.loads(e["payload"]) for e in rows]
            changed = {}
            if task["state"] == "running":
                changed = {"changed_files": await asyncio.to_thread(self.core.changed_so_far, task, project)}
            return {**self.tasks.context(task), **changed, "result": result, "checks": events("task.check", "task.round"),
                    "evidence": events("task.evidence")}
        if action == "read_memory":
            if args.get("path") in CHAT_MEMORY and args.get("query", "").strip():
                return chat_memory.search(self.db, project_id, args["path"], args["query"], offset)
            if not args.get("path"):
                return ProjectMemory(self.db, self.registry).snapshot(project_id)
            row = self.db.one("SELECT content FROM memory WHERE project_id=? AND name=?", (project_id, args["path"]))
            if not row:
                raise ValueError("Unknown saved memory")
            content = row["content"]
            return {
                "path": args["path"],
                "content": content[offset : offset + 12000],
                "next_offset": offset + 12000 if len(content) > offset + 12000 else None,
            }
        if action in {"read_document", "list_files", "search_code"}:
            root = self.registry.allowed_path(project["path"])
            if args.get('task_id'):
                task = self.tasks.get(args['task_id'])
                if task['project_id'] != project_id:
                    raise ValueError('Task document belongs to another project')
                if task['workspace']:
                    root = self.core.workspace(task, project)
            path, query = args.get("path", "."), args.get("query", "")

            def read():
                return inspect_repository(root, action, path, query, offset)
            if not (params.get("reads") and params.get("turnId")):
                return read()
            return params["reads"].reply(
                [params["turnId"], project_id, args.get("task_id"), str(root), action, path, query, offset], read)
        raise ValueError("Unsupported action")

    def owner_turn(self, params):
        """This turn was started by the owner's own message: no notice, no page the Browser opened, no outside content."""
        execution = str(params.get("manager_execution_id"))
        return not (params.get("internal") or confirm.not_owner_page(self.db, execution)
                    or taint.turn_untrusted(self.db, execution) or self.db.setting(taint.HANDOFF_KEY + execution))

    def global_memory(self, action, args, offset):
        if action == "list_memory":
            rows = self.db.all("SELECT name,updated_at FROM memory WHERE project_id IS NULL AND name IN (?,?) "
                               "AND instr(lower(name),lower(?))>0 ORDER BY name", (*CHAT_MEMORY, args.get("query", "")))
            return {"records": rows, "next_offset": None}
        if args.get("path") not in CHAT_MEMORY:
            raise ValueError(f"All Projects memory has only {' and '.join(CHAT_MEMORY)}; select a project for its brief")
        if args.get("query", "").strip():
            return chat_memory.search(self.db, None, args["path"], args["query"], offset)
        row = self.db.one("SELECT content FROM memory WHERE project_id IS NULL AND name=?", (args["path"],))
        content = row["content"] if row else '{"items":[]}'
        return {"path": args["path"], "content": content[offset:offset + 12000],
                "next_offset": offset + 12000 if len(content) > offset + 12000 else None}

    def clean_scratch(self, now=None):
        """Hourly (and at start): drop scratch entries older than 2 days that belong to no running execution."""
        now = now or time.time()
        if now - self.scratch_at < scratch.INTERVAL:
            return []
        self.scratch_at = now
        active = [row["id"] for row in self.db.all("SELECT id FROM executions WHERE finished_at IS NULL")]
        return scratch.cleanup(active, now=now)

    def flaky_todos(self):
        """Main only: keep the To-Dos about flaky tests in this application's own project (flaky.sync_todos)."""
        journal = self.db.path.parent / flaky.JOURNAL_NAME
        try:
            stamp = journal.stat().st_mtime_ns
        except OSError:
            return []
        if self.restricted or stamp == getattr(self, "flaky_stamp", None):
            return []
        self.flaky_stamp = stamp
        try:
            project = self.db.one("SELECT id FROM projects WHERE path=? AND status!='removed'",
                                  (str(Path(__file__).resolve().parents[1]),))
            return flaky.sync_todos(self.db, Todos(self.db), project["id"]) if project else []
        except (ValueError, OSError, sqlite3.Error) as error:
            log.warning("flaky To-Do sync failed: %s", error)
            return []

    async def tick(self):
        async with self.lock:
            await asyncio.to_thread(self.clean_scratch)
            await asyncio.to_thread(self.flaky_todos)
            await asyncio.to_thread(Todos(self.db).reconcile)
            if receipt := self.pipeline.report():
                if not await asyncio.to_thread(self.core.repair_deploy, receipt):
                    await asyncio.to_thread(self.followups.recovery.deploy_failed, receipt)
            await asyncio.to_thread(self.followups.recovery.tick)  # a finished host repair: the manager finishes the request
            await asyncio.to_thread(self.fast_lane.tick)  # results of the fast lane; a failed deploy is taken back
            await self.core.runner.tick()  # first: no chat state can keep queued work from starting
            await self.core.stops.tick()  # carry on every requested stop, also after a restart
            self.followups.auto.check_pause()
            await asyncio.to_thread(self.followups.check_loops)  # same failure twice in a row: stop that chain
            await self.observer.observe({key: self.chat.server for key in self.chat.jobs})
            await self.chat.recover()
            if self.chat.messaging:
                await self.chat.messaging.tick()
            await self.chat.deliver_results()
            self.chat.compactor.check()  # between turns only; at most one automatic attempt per threshold crossing
            if self.autopilot:
                await self.autopilot.tick()  # returns at once unless this machine's config lock is set
            if self.level:
                await asyncio.to_thread(self.level.report_tick)  # the daily autonomy report (once a minute check)

    async def run(self):
        while True:
            try:
                await self.tick()
                self.error = ""
            except Exception as error:
                self.error = str(error)[:1000]
                log.exception("queue failed")
            await asyncio.sleep(1)

    def start(self):
        self.maintenance.start()
        self.job = asyncio.create_task(self.run())

    async def close(self):
        await self.maintenance.close()
        if self.autopilot:
            await self.autopilot.close()
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
