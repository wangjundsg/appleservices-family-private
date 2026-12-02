"""Durable, read-only candidate checks followed by atomic family reservations."""
import json
import time
from workbench_store import encode

SCHEMA = '''
CREATE TABLE IF NOT EXISTS family_candidate_checks (
 task_id TEXT NOT NULL REFERENCES tasks(id), account_id TEXT NOT NULL REFERENCES accounts(id),
 eligible INTEGER NOT NULL, reason TEXT NOT NULL, checked_at REAL NOT NULL,
 PRIMARY KEY(task_id,account_id));
'''


def candidates(store):
    with store.connection() as db:
        return [dict(r) for r in db.execute("SELECT a.id FROM accounts a WHERE region='US' "
            "AND password!='' AND COALESCE(json_extract(metadata,'$.archived'),0)=0 "
            "AND COALESCE(json_extract(metadata,'$.accountState'),'normal')='normal' "
            "AND NOT EXISTS(SELECT 1 FROM family_members m WHERE m.account_id=a.id) "
            "AND NOT EXISTS(SELECT 1 FROM tasks t WHERE t.account_id=a.id AND t.state IN ('queued','running','needs_review')) "
            "ORDER BY created_at,id")]


def summary(store):
    count = len(candidates(store))
    with store.connection() as db:
        cards = db.execute("SELECT count(*) FROM gift_cards WHERE state='available'").fetchone()[0]
    return {'candidates': count, 'cards': cards, 'estimatedGroups': count//6}


def record(store, task, account, eligible, reason):
    if type(eligible) is not bool or reason not in ('eligible','account_not_activated','worker_unavailable','family_existing_membership','family_not_eligible','family_preflight_required','account_region_requires_verification'):
        raise ValueError('family_check_invalid')
    with store.transaction() as db:
        row = db.execute("SELECT b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=? AND t.state='running'", (task,)).fetchone()
        if not row or not json.loads(row[0]).get('_familyAuto'):
            raise ValueError('family_check_invalid')
        db.execute('INSERT INTO family_candidate_checks VALUES(?,?,?,?,?) ON CONFLICT(task_id,account_id) DO UPDATE SET eligible=excluded.eligible,reason=excluded.reason,checked_at=excluded.checked_at',
                   (task, account, int(eligible), reason, time.time()))


def finalize(store, task):
    with store.transaction() as db:
        parent = db.execute('SELECT b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=? AND t.state=\'running\' AND b.stopped=0', (task,)).fetchone()
        if not parent:
            raise ValueError('family_planner_stopped')
        profile = json.loads(parent[0]); groups = profile.get('_familyAuto')
        if type(groups) is not int or not 1 <= groups <= 100:
            raise ValueError('family_check_invalid')
        formed = db.execute("SELECT count(*) FROM batches WHERE json_extract(snapshot,'$._familyParent')=?", (task,)).fetchone()[0]
        if formed >= groups:
            return {'id': '', 'groups': 0, 'totalGroups': formed}
        key = 'auto-family-' + task + '-' + str(formed)
        ids = [r[0] for r in db.execute("SELECT c.account_id FROM family_candidate_checks c JOIN accounts a ON a.id=c.account_id "
            "WHERE c.task_id=? AND c.eligible=1 AND c.checked_at>? AND a.region='US' "
            "AND COALESCE(json_extract(a.metadata,'$.accountState'),'normal')='normal' "
            "AND NOT EXISTS(SELECT 1 FROM family_members m WHERE m.account_id=c.account_id) "
            "AND NOT EXISTS(SELECT 1 FROM tasks t WHERE t.account_id=c.account_id AND t.state IN ('queued','running','needs_review')) "
            "ORDER BY a.created_at,a.id LIMIT ?", (task,time.time()-300,6))]
        ids = ids[:len(ids)//6*6]
        if not ids:
            return {'id': '', 'groups': 0, 'totalGroups': formed}
        profile.pop('_familyAuto')
        profile['_familyParent'] = task
        batch = store.create_batch(key,'family',len(ids),profile,ids,_db=db)
        return {'id': batch, 'groups': len(ids)//6, 'totalGroups': formed+1}
