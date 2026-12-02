"""Generate once per organizer through the public UI; preserve browser limits."""
import json
from pathlib import Path
import re
import subprocess
import time

from workbench_store import encode, identifier
from workbench_billing import STATES, normalize


def validate_profile(profile):
    if not isinstance(profile, dict): raise ValueError('billing_source_invalid')
    keys = ('street1', 'city', 'state', 'postalCode', 'phoneArea', 'phoneNumber')
    if any(not isinstance(profile.get(k), str) for k in keys): raise ValueError('billing_source_invalid')
    p = {k: normalize(profile[k]) for k in keys}
    if not (1 <= len(p['street1']) <= 150 and 1 <= len(p['city']) <= 80
            and p['state'] in STATES and re.fullmatch(r'\d{5}(?:-\d{4})?', p['postalCode'])
            and re.fullmatch(r'[2-9]\d{2}[2-9]\d{6}', p['phoneArea'] + p['phoneNumber'])):
        raise ValueError('billing_source_invalid')
    return dict(p, country='US', provenance={'source': 'https://mockaddress.com/', 'generatedPhone': True})


def fetch(state):
    script = Path(__file__).with_name('workbench_billing_web.cjs')
    try:
        result = subprocess.run(['node', str(script)], input=encode({'storageState': state}),
            capture_output=True, encoding='utf-8', timeout=50,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        data = json.loads(result.stdout)
        if not isinstance(data, dict): raise ValueError()
        return data
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ValueError('billing_source_unavailable') from None


def ensure(store, task, generate=fetch):
    # Serialize website calls, but never hold the SQLite write lock over network I/O.
    lease = identifier('billing-web')
    with store.transaction() as db:
        member = db.execute("SELECT m.account_id FROM family_members m JOIN families f ON f.id=m.family_id WHERE m.task_id=? AND m.role='organizer' AND f.region='US'", (task,)).fetchone()
        if not member: raise ValueError('billing_binding_invalid')
        account = member[0]
        for table in ('billing_generated', 'billing_profiles'):
            row = db.execute(f'SELECT profile FROM {table} WHERE account_id=?', (account,)).fetchone()
            if row: return {'accountId': account, **json.loads(row[0])}
        row = db.execute("SELECT value FROM maintenance WHERE name='billing_web_lease'").fetchone()
        if row and json.loads(row[0])['until'] > time.time(): raise ValueError('billing_source_busy')
        db.execute("INSERT OR REPLACE INTO maintenance VALUES('billing_web_lease',?)", (encode({'id': lease, 'until': time.time()+90}),))
        row = db.execute("SELECT value FROM maintenance WHERE name='billing_web_storage'").fetchone()
        state = json.loads(row[0]) if row else None
    try:
        result = generate(state)
        with store.transaction() as db:
            if isinstance(result.get('storageState'), dict):
                db.execute("INSERT OR REPLACE INTO maintenance VALUES('billing_web_storage',?)", (encode(result['storageState']),))
        error = result.get('error')
        if error: raise ValueError(error if error in ('billing_source_unavailable','billing_source_invalid','billing_source_limited') else 'billing_source_unavailable')
        profile = validate_profile(result.get('profile'))
        with store.transaction() as db:
            db.execute('INSERT INTO billing_generated VALUES(?,?,?)', (account, encode(profile), time.time()))
        return {'accountId': account, **profile}
    finally:
        with store.transaction() as db:
            row = db.execute("SELECT value FROM maintenance WHERE name='billing_web_lease'").fetchone()
            if row and json.loads(row[0])['id'] == lease:
                db.execute("DELETE FROM maintenance WHERE name='billing_web_lease'")
