"""Owner chat command that queues ordinary work in this installation's own repository."""
import hashlib
import json
import re
import time

from . import risk

COMMAND = re.compile(r"^/bot-boss(?=\s|$)")
PREFIX = "sysadmin-handoff:"
SOURCE = """
    SELECT id FROM projects WHERE status IN ('active','paused')
    AND lower(COALESCE(display_name,name))='sysadmin'
"""


def order(chat, tasks, root, body):
    db = chat.db
    objective = COMMAND.sub("", body.content, count=1).strip(" ")
    if not objective or not objective.isprintable() or objective.startswith(('>', '"', "'", '`', '“', '‘')) \
            or risk.looks_pasted(objective):
        raise ValueError("Type a single plain request after /bot-boss")
    if not body.conversation_id or not body.request_id:
        raise ValueError("Open the SYSadmin chat before sending /bot-boss")
    if body.attachment_ids or body.todos or body.fast or body.parallel or body.opus:
        raise ValueError("Send /bot-boss as an ordinary chat message on its own")

    source = {"id": body.project_id}
    payload_hash = hashlib.sha256(json.dumps(
        [PREFIX, body.project_id, body.conversation_id, body.content], ensure_ascii=False
    ).encode()).hexdigest()

    def receipt():
        with db.transaction() as conn:
            return chat.request_receipt(conn, body.request_id, payload_hash)

    if db.all(SOURCE) != [source]:
        raise ValueError("Use /bot-boss in the SYSadmin project chat")
    if original := receipt():
        return original
    path = chat.registry.allowed_path(root)
    target = db.one("SELECT id FROM projects WHERE path=? AND status NOT IN ('removed','archived')", (str(path),))
    if not target or target == source:
        raise ValueError("The running Bot Boss checkout must be registered as a separate project")
    result = {"result": "accepted", "status": "queued"}

    def record(conn, task_id):
        chat.request_receipt(conn, body.request_id, payload_hash)
        if [dict(row) for row in conn.execute(SOURCE)] != [source] or not conn.execute(
                "SELECT 1 FROM conversations WHERE id=? AND project_id=? AND context=?",
                (body.conversation_id, body.project_id, body.project_id)).fetchone():
            raise ValueError("SYSadmin chat changed. Refresh before sending")
        if not conn.execute("SELECT 1 FROM projects WHERE id=? AND status!='archived'", (target["id"],)).fetchone():
            raise ValueError("The Bot Boss project was archived")
        now, message_id = time.time(), "handoff-" + task_id
        result.update(message_id=message_id, task_id=task_id)
        conn.executemany(
            "INSERT INTO messages(id,conversation_id,role,content,status,created_at) VALUES(?,?,?,?,'completed',?)",
            [(message_id, body.conversation_id, "user", body.content, now),
             ("queued-" + task_id, body.conversation_id, "assistant",
              "Queued in Bot Boss. The result will appear in this conversation.", now + 0.0001)],
        )
        conn.execute("INSERT INTO chat_requests VALUES(1,?,?,?,?)",
                     (body.request_id, payload_hash, json.dumps(result), now))

    tasks.add(target["id"], objective, origin_conversation=body.conversation_id,
              request_key=PREFIX + body.request_id, reuse_objective=False, on_create=record)
    return result if "task_id" in result else receipt()


def result_source(db, execution_id, conversation_id):
    """The exact worker execution the application is delivering to this conversation."""
    return db.one(
        """SELECT e.id,e.task_id,e.project_id FROM executions e JOIN tasks t ON t.id=e.task_id
        JOIN executions reply ON reply.id=e.delivery_execution
        WHERE reply.id=? AND reply.agent_id='manager' AND reply.conversation_id=?
        AND t.origin_conversation=reply.conversation_id AND t.request_key GLOB ?""",
        (execution_id, conversation_id, PREFIX + "*"),
    )
