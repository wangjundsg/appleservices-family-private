"""Retry family reads through the same executor; pending intents forbid replay."""
import json
import time

RECOVERABLE = {'family_readback_required', 'family_preflight_required',
               'subscription_readback_required', 'subscription_auth_required',
               'subscription_balance_unconfirmed', 'subscription_renewal_unconfirmed',
               'gift_redemption_requires_readback', 'interrupted_requires_readback',
               'restored_requires_readback', 'family_receipt_save_failed'}


def recover(store, now=None):
    now = time.time() if now is None else now
    with store.transaction() as db:
        rows = db.execute("SELECT t.*,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id "
                          "WHERE b.kind='family' AND b.stopped=0 AND t.state IN ('needs_review','waiting')").fetchall()
        for row in rows:
            # Historical jobs are never silently opted into new consumption.
            if not json.loads(row['snapshot']).get('_systemRecovery') or row['reason'] not in RECOVERABLE:
                continue
            attempts = db.execute("SELECT count(*) FROM events WHERE task_id=? AND reason='automatic_family_recovery'", (row['id'],)).fetchone()[0]
            if now-row['updated_at'] < 30*(attempts+1):
                continue
            disabled = db.execute("SELECT 1 FROM accounts WHERE id=? AND json_extract(metadata,'$.accountState')='disabled'", (row['account_id'],)).fetchone()
            state = 'failed' if disabled or attempts >= 2 else 'queued'
            reason = 'account_protected' if disabled else row['reason'] if state == 'failed' else 'automatic_family_recovery'
            db.execute('UPDATE tasks SET state=?,reason=?,retryable=0,updated_at=? WHERE id=?', (state,reason,now,row['id']))
            store._event(db,row['id'],None,state,row['stage'],reason,now)
        # A terminal mother failure must not leave her children waiting forever.
        for row in db.execute("SELECT t.id FROM tasks t JOIN family_members m ON m.task_id=t.id "
                              "WHERE t.state='waiting' AND t.reason='family_organizer_not_ready' AND EXISTS("
                              "SELECT 1 FROM family_members p JOIN tasks mother ON mother.id=p.task_id "
                              "WHERE p.family_id=m.family_id AND p.role='organizer' AND mother.state IN ('failed','stopped'))").fetchall():
            db.execute("UPDATE tasks SET state='failed',reason='family_organizer_failed',updated_at=? WHERE id=?", (now,row['id']))
            store._event(db,row['id'],None,'failed','family','family_organizer_failed',now)
