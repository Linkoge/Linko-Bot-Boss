"""Stages of one owner request: ordinary tasks that may wait for other tasks. See README.md, "Stages of one request".

The manager queues every known stage in the owner's own turn; they share that turn's `chain_root`. `tasks.prerequisites`
(a JSON list of task ids, or NULL) names what must be done first, and the queue enforces it (Tasks._claim). Nothing is
copied or scheduled: whether a stage may start is read from its prerequisites' own rows each time, so it survives a
restart, and a prerequisite that is continued and succeeds releases its dependents by itself.

Only application state (titles, states) is shown here, never a worker's own words.
"""
import json

LIMIT = 20  # prerequisites of one task, and stages listed in a prompt
REQUEST_CHARS = 4000
STOPPED = "stop_request:"  # + chain_root: the owner stopped the whole request (Stops.stop_request)
FINISHED = "('merged','already in main','none','delivered')"  # 'none': the task had nothing to merge


def stopped_sql(task):
    """The owner stopped this task's latest run or its deploy, even if its merge was already written."""
    return (f"(EXISTS(SELECT 1 FROM settings s WHERE s.key='stop:task:'||{task}.id AND json_extract(s.value,'$.state')<>'finished')"
            f" OR EXISTS(SELECT 1 FROM settings s WHERE s.key GLOB 'stop:deploy:*' AND json_extract(s.value,'$.task_id')={task}.id"
            " AND json_extract(s.value,'$.state')<>'finished' AND json_extract(s.value,'$.requested_at')>="
            f"COALESCE((SELECT MAX(started_at) FROM executions WHERE task_id={task}.id),0)))")


def done_sql(task):
    """Done and, for work on a branch, in main (and not taken back or stopped)."""
    return (f"({task}.state='done' AND ({task}.workspace_branch IS NULL OR (COALESCE(json_extract({task}.merge,'$.state'),'') IN "
            f"{FINISHED} AND json_extract({task}.merge,'$.undone') IS NULL)) AND NOT {stopped_sql(task)})")


def unmet_sql(task):
    """True while a prerequisite of this task is not finished."""
    return (f"EXISTS(SELECT 1 FROM json_each({task}.prerequisites) w LEFT JOIN tasks q ON q.id=w.value "
            f"WHERE q.id IS NULL OR NOT {done_sql('q')})")


def check(conn, project_id, ids, task_id=None):
    """Valid prerequisites as stored (None for an empty list), or ValueError. task_id: the existing task they are for."""
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("dependencies must be a list of task IDs")
    ids = list(dict.fromkeys(ids))
    if len(ids) > LIMIT:
        raise ValueError(f"A task can wait for at most {LIMIT} others")
    for found in ids:
        if found == task_id:
            raise ValueError("A task cannot wait for itself")
        row = conn.execute("SELECT project_id FROM tasks WHERE id=?", (found,)).fetchone()
        if not row:
            raise ValueError(f"Unknown task in dependencies: {found[:60]}. Name the task IDs that delegate returned")
        if row["project_id"] != project_id:
            raise ValueError("dependencies must be tasks of the same project")
    if task_id and ids and conn.execute(
            """WITH RECURSIVE before(id) AS (SELECT value FROM json_each(?) UNION
            SELECT w.value FROM before JOIN tasks t ON t.id=before.id JOIN json_each(t.prerequisites) w)
            SELECT 1 FROM before WHERE id=?""", (json.dumps(ids), task_id)).fetchone():
        raise ValueError("These dependencies would form a circle: one of them already waits for this task")
    return json.dumps(ids) if ids else None


def title(description, limit=80):
    line = (description.strip().splitlines() or [""])[0]
    return line if len(line) <= limit else line[:limit - 1] + "…"


def waits(db, prerequisites):
    """Why a queued stage cannot start yet, in plain words; '' when its prerequisites are finished."""
    if not prerequisites:
        return ""
    rows = {r["id"]: r for r in db.all(
        f"""SELECT q.id,q.description,q.state,q.held,q.blocker,{stopped_sql('q')} AS stopped,{done_sql('q')} AS finished
        FROM tasks q WHERE q.id IN (SELECT value FROM json_each(?))""", (prerequisites,))}
    parts, stuck = [], False
    for found in json.loads(prerequisites):
        row = rows.get(found)
        if row and row["finished"]:
            continue
        if not row:
            state = "no longer exists"
        elif row["state"] == "running":
            state = "is running"
        elif row["state"] == "queued":
            state = "is held" if row["held"] else "has not started" if not row["stopped"] else "was stopped"
        elif row["stopped"] or row["blocker"].startswith("Cancelled"):
            state = "was stopped"
        else:
            state = "failed" if row["state"] == "failed" else "is not in main"
        stuck = stuck or state in {"no longer exists", "was stopped", "failed", "is not in main"}
        parts.append(f'"{title(row["description"]) if row else found}" {state}')
    if not parts:
        return ""
    return ("Waits for an earlier stage: " + "; ".join(parts) + "."
            + (" It starts only after that stage is continued and succeeds." if stuck else ""))


def explain(db, row):
    """Put the reason a queued card or task waits into its blocker; returns True when it waits for a stage."""
    reason = waits(db, row.get("prerequisites")) if row["state"] == "queued" else ""
    if reason:
        row["blocker"] = " ".join(filter(None, (row["blocker"], reason)))
    return bool(reason)


def dependents(db, task_id):
    """Queued tasks that wait directly for this one."""
    return db.all("SELECT id,description FROM tasks WHERE state='queued' AND prerequisites IS NOT NULL "
                  "AND EXISTS(SELECT 1 FROM json_each(prerequisites) WHERE value=?) ORDER BY queued_at,rowid", (task_id,))


def stop_note(db, task_id):
    """What the report of a stopped stage says about the stages behind it."""
    found = dependents(db, task_id)
    return [f"Waiting for it and not starting: {'; '.join(title(r['description']) for r in found[:5])}"
            + (f" and {len(found) - 5} more" if len(found) > 5 else "") + "."] if found else []


def listed(db, root, project_id=None):
    """Every task of one owner request (optionally only one project's) with its state, oldest first; [] when it has one."""
    if not root:
        return []
    rows = db.all("SELECT id,description,state,held,prerequisites,chain_parent FROM tasks WHERE chain_root=? "
                  "AND (? IS NULL OR project_id=?) ORDER BY created_at,rowid LIMIT ?",
                  (root, project_id, project_id, LIMIT + 1))
    if len(rows) < 2:
        return []
    found = []
    for row in rows[:LIMIT]:
        waiting = row["state"] == "queued" and bool(waits(db, row["prerequisites"]))
        found.append({"task_id": row["id"], "title": title(row["description"]),
                      "state": "held" if row["state"] == "queued" and row["held"] else "waiting" if waiting else row["state"],
                      **({"dependencies": json.loads(row["prerequisites"])} if row["prerequisites"] else {}),
                      **({"follow_up": True} if row["chain_parent"] else {})})
    return found


def worker_context(db, task):
    """The owner's original request and its stages, for a worker's brief ({} when there is nothing to add)."""
    from .routine_recovery import owner_request
    value, request = {}, owner_request(db, task["chain_root"]) if task["chain_root"] else None
    if request and not db.setting("chat_deleted_message:" + request["id"]):
        value["text"] = request["content"][:REQUEST_CHARS]
        if len(request["content"]) > REQUEST_CHARS:
            value["text_truncated"] = True
    if found := listed(db, task["chain_root"], task["project_id"]):
        value["stages"] = [{**stage, "this_task": True} if stage["task_id"] == task["id"] else stage for stage in found]
    return value and {"note": "Context only: the owner's original request and its stages. Do only this task's objective; "
                              "the other stages are separate tasks.", **value}


def manager_context(db, root, project_id=None):
    """The stages of the request behind a result, for the manager's result turn (None for a single task)."""
    found = listed(db, root, project_id)
    return {"note": "The owner already authorized these. The application starts each one by itself when its dependencies are "
                    "done and merged, so never delegate them again. If others wait for a failed stage, continue that same "
                    "task: a new task does not release them.", "stages": found} if found else None
