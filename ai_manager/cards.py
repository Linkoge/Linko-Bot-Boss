"""Which cards of changes the chat page shows, waiting or finished. The cards themselves are settings rows of host_helper, admin_api (GitHub, Tailscale
and Cloudflare) and sensitive (machine access and Browser); static/host-helper.js draws them.

A finished card stays for an hour. One whose outcome needs the owner's attention stays until the owner closes it. Closing only
hides a card from the page: its row and its events are kept.
"""
import json
import time

OPEN = ('pending', 'running')
ATTENTION = ('failed', 'refused', 'partial', 'unknown')
RECENT_SECONDS, LATEST = 3600, 20
HIDDEN, SINCE = 'cards_hidden', 'cards_attention_since'
HIDDEN_KEPT = 1000  # ids; far more than the cards that are kept
PREFIXES = ('host_action:', 'admin_action:', 'machine_action:')
INTERRUPTED = 'Bot Boss stopped while this was running, so it is not known whether it was done. Look before repeating it.'
NO_CARD = 'This needs no approval, so the card can no longer be decided. Ask for it in the chat.'
UNCLEAR = 'It stopped unexpectedly, so it is not known whether it was done. Look before repeating it. '


def ended(card):
    return card.get('finished_at') or card.get('decided_at') or card['created_at']


def on_page(db, cards):
    """The cards of all chats, oldest first, for the page: open ones, those that need attention, and the latest others, of which the
    page shows the last hour."""
    hidden, since, latest = set(db.setting(HIDDEN, [])), db.setting(SINCE, 0), {c['id'] for c in cards[-LATEST:]}
    recent = time.time() - RECENT_SECONDS
    return [c for c in cards if c['id'] not in hidden and (
        c['status'] in OPEN or (ended(c) >= min(since, recent) if c['status'] in ATTENTION else c['id'] in latest))]


def surplus(cards, keep):
    """The rows to drop so that about `keep` remain: never an open card, and first those nobody has to look at."""
    final = sorted((c for c in cards if c['status'] not in OPEN), key=lambda c: c['status'] in ATTENTION)
    return final[:max(0, len(cards) - keep)]


def hide(db, card_id, status):
    """The owner's x on a finished card. `status`: what the card is now, as its own module knows it."""
    if status is None:
        raise ValueError('Unknown card')
    if status in OPEN:
        raise ValueError('This card is still open')
    with db.transaction() as conn:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (HIDDEN,)).fetchone()
        hidden = json.loads(row['value']) if row else []
        if card_id not in hidden:
            conn.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (HIDDEN, json.dumps([*hidden, card_id][-HIDDEN_KEPT:])))
            db.event(conn, 'card.hidden', {'id': card_id, 'status': status})
    return {'id': card_id, 'hidden': True}


def never_waits(prefix, card):
    return card['status'] == 'pending' and (prefix == 'host_action:' or 'lesson' in (card.get('categories') or ()))


def start(db):
    """At start: nothing of this app still runs, so a card left running has an unknown outcome, and one that waits although its kind
    needs no approval is over (`never_waits`). A Tailscale or Cloudflare card
    is left alone: its root service knows. Failures from before cards could be closed do not come back."""
    now = time.time()
    with db.transaction() as conn:
        conn.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', (SINCE, json.dumps(now - RECENT_SECONDS)))
        for prefix in PREFIXES:
            for row in conn.execute('SELECT key,value FROM settings WHERE substr(key,1,?)=?', (len(prefix), prefix)).fetchall():
                card = json.loads(row['value'])
                if never_waits(prefix, card):
                    card.update(status='expired', finished_at=now, error=NO_CARD)
                elif card['status'] != 'running' or card.get('plan_id'):
                    continue
                else:
                    card.update(status='unknown', finished_at=now, error=INTERRUPTED)
                conn.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(card), row['key']))
                db.event(conn, 'card.interrupted', {'id': card['id']})
