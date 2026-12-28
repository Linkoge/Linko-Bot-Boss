"""One question in the chat before the four things only the owner decides (RULES.md rule 14): who can get in, spending money,
sending something as the owner, deleting for good. Tailscale and Cloudflare, GitHub, machine access and the Browser harness all
use this one path.

The first call for such an action does nothing: ``ask`` keeps the exact request, one per chat (a newer one replaces it), and tells
the manager what to ask. ``agreed`` hands that request out once, when the same call comes again in a later turn of the same chat
which the owner started with a message they typed after the question. What that message says is the manager's to judge; that it is
the owner's, that it is later and that the request is the same is decided here. A worker result, a notice, an automatic turn, a
page the Browser harness opened, a job handed over by Admin and a message that looks pasted never qualify.
"""
import json

from . import risk, taint

WAITING = 'waiting_request:'  # + conversation id
TYPED = 'owner_typed:'  # + execution id: true for a message from the owner's own page, false for one the Browser harness opened
UNCLEAR = 'It stopped unexpectedly, so it is not known whether it was done. Look before repeating it. '
NEXT = ('Nothing was done yet. End your reply with one short question to the owner, in their language: what will change, on which machine '
        'or account, and what it opens or loses. If their next message agrees, make this same call again, unchanged. If it does not '
        'clearly agree, do nothing. A different target or permission is a new question.')
OLD_ROWS = ('admin_action:', 'machine_action:', 'host_action:', 'cards_hidden', 'cards_attention_since', 'cloud_origin:')


def not_owner_page(db, execution_id):
    """The message of this turn came from a page the Browser harness opened, so not from the owner."""
    return bool(execution_id) and db.setting(TYPED + str(execution_id)) is False


def _answer(db, conversation_id, execution_id):
    """When the owner's own typed message that started this turn was sent; None for any other turn."""
    from .chat import owner_authored
    if not execution_id or db.setting(TYPED + execution_id) is not True or db.setting(taint.HANDOFF_KEY + execution_id) \
            or not owner_authored(db, execution_id):
        return None
    row = db.one("SELECT m.content,m.created_at FROM messages m JOIN executions e ON e.id=m.execution_id WHERE m.execution_id=? "
                 "AND m.role='user' AND m.conversation_id=? AND e.finished_at IS NULL", (execution_id, conversation_id))
    return None if not row or risk.looks_pasted(row['content']) else row['created_at']


def waiting(db, conversation_id):
    return db.setting(WAITING + str(conversation_id))


def agreed(db, ctx, request):
    """The waiting row when this turn may run `request`, and then never again; else None: ask."""
    sent = _answer(db, ctx.get('conversation_id'), ctx.get('execution_id'))
    if sent is None:
        return None
    key = WAITING + ctx['conversation_id']
    with db.transaction() as conn:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        found = json.loads(row['value']) if row else None
        # The turn that asked must have ended properly, before this message: only then the owner had the question in front of them.
        if not found or found['request'] != json.loads(json.dumps(request)) or not conn.execute(
                "SELECT 1 FROM executions WHERE id=? AND id!=? AND conversation_id=? AND status='completed' AND finished_at<=?",
                (found['execution_id'], ctx['execution_id'], ctx['conversation_id'], sent)).fetchone():
            return None
        conn.execute('DELETE FROM settings WHERE key=?', (key,))
        db.event(conn, 'confirm.agreed', {'what': found['what'], 'conversation_id': ctx['conversation_id']}, ctx.get('project_id'),
                 execution_id=ctx['execution_id'])
    return found


def ask(db, ctx, request, what, facts, **more):
    """Keeps `request` as the one this chat is asked about. `facts`: what the manager needs for the question. `more` is kept with
    the request for the run and shown to nobody."""
    conversation_id, execution_id = ctx.get('conversation_id'), ctx.get('execution_id')
    if not conversation_id or not execution_id:
        raise ValueError('Not run: this needs a question to the owner in their chat first (RULES.md rule 14)')
    with db.transaction() as conn:
        conn.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (
            WAITING + conversation_id, json.dumps({'request': request, 'what': what, 'execution_id': execution_id, **more})))
        db.event(conn, 'confirm.asked', {'what': what, 'conversation_id': conversation_id}, ctx.get('project_id'), execution_id=execution_id)
    return {'status': 'ask_the_owner', 'ran': False, **facts, 'next': NEXT}


def start(db):
    """At start: what earlier versions kept waiting on approval cards is dropped and never runs. Its events stay."""
    with db.transaction() as conn:
        for prefix in OLD_ROWS:
            conn.execute('DELETE FROM settings WHERE substr(key,1,?)=?', (len(prefix), prefix))
        # Of turns that are over, except the requests tasks came from: routine_recovery.py checks who typed them.
        conn.execute('DELETE FROM settings WHERE substr(key,1,?)=? AND substr(key,?) NOT IN (SELECT id FROM executions WHERE finished_at IS NULL '
                     'UNION SELECT chain_root FROM tasks WHERE chain_root IS NOT NULL)', (len(TYPED), TYPED, len(TYPED) + 1))
