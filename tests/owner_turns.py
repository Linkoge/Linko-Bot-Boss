"""Owner messages and the manager turns they start, as rows, for tests of the one question before an action (ai_manager/confirm.py)."""
import itertools
import time

from ai_manager import confirm

numbers = itertools.count()


def finish(db, conversation='c1', status='completed'):
    db.run('UPDATE executions SET finished_at=?,status=? WHERE conversation_id=? AND finished_at IS NULL', (time.time(), status, conversation))


def owner_says(db, text='Yes, do it', conversation='c1', project=None, typed=True):
    """Ends the turn that ran in this chat and starts one with the owner's own message; returns its execution id."""
    finish(db, conversation)
    turn = f'turn-{next(numbers)}'
    db.run("INSERT INTO executions(id,project_id,agent_id,status,started_at,conversation_id) VALUES(?,?,'manager','running',?,?)",
           (turn, project, time.time(), conversation))
    db.run("INSERT INTO messages VALUES(?,?,'user',?,'completed',?,?)", (f'm-{turn}', conversation, text, turn, time.time()))
    if typed is not None:
        db.set_setting(confirm.TYPED + turn, typed)
    return turn
