"""Private billing contacts with exclusive, durable account bindings."""
import hashlib
import re
import time
import unicodedata
from workbench_store import encode, identifier

SCHEMA = '''
CREATE TABLE IF NOT EXISTS billing_profiles (
 id TEXT PRIMARY KEY, address_key TEXT NOT NULL UNIQUE, phone TEXT NOT NULL UNIQUE,
 profile TEXT NOT NULL, account_id TEXT UNIQUE REFERENCES accounts(id),
 created_at REAL NOT NULL, bound_at REAL);
CREATE TABLE IF NOT EXISTS billing_generated (
 account_id TEXT PRIMARY KEY REFERENCES accounts(id), profile TEXT NOT NULL,
 created_at REAL NOT NULL);
'''
STATES = set('AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY'.split())


def normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', value).strip().split())


def import_profiles(store, text, *, provenance=None):
    if not isinstance(text,str) or len(text)>200000:
        raise ValueError('billing_profiles_invalid')
    profiles=[]
    for line in text.splitlines():
        if not line.strip(): continue
        fields=[normalize(v) for v in line.split('|')]
        if len(fields)!=5: raise ValueError('billing_profiles_invalid')
        street,city,state,postal,phone=fields; state=state.upper()
        phone=re.sub(r'[\s()+.-]', '', phone)
        if len(phone)==11 and phone.startswith('1'): phone=phone[1:]
        if not (1<=len(street)<=150 and 1<=len(city)<=80 and state in STATES and re.fullmatch(r'\d{5}(?:-\d{4})?',postal) and re.fullmatch(r'[2-9]\d{2}[2-9]\d{6}',phone)):
            raise ValueError('billing_profiles_invalid')
        profile={'country':'US','street1':street,'city':city,'state':state,'postalCode':postal,'phoneArea':phone[:3],'phoneNumber':phone[3:]}
        if provenance is not None: profile['provenance']=provenance
        key=hashlib.sha256(encode([street.casefold(),city.casefold(),state,postal]).encode()).hexdigest()
        profiles.append((identifier('billing'),key,phone,encode(profile),time.time()))
    if not profiles or len(profiles)>1000: raise ValueError('billing_profiles_invalid')
    added=0
    with store.transaction() as db:
        for row in profiles:
            added+=db.execute('INSERT OR IGNORE INTO billing_profiles(id,address_key,phone,profile,created_at) VALUES(?,?,?,?,?)',row).rowcount
    return {'added':added,'duplicates':len(profiles)-added}


def summary(store):
    with store.connection() as db:
        return dict(db.execute('SELECT count(*) AS total,coalesce(sum(account_id IS NULL),0) AS available FROM billing_profiles').fetchone())


def bind(store, task):
    import json
    with store.transaction() as db:
        member=db.execute("SELECT m.account_id FROM family_members m JOIN families f ON f.id=m.family_id WHERE m.task_id=? AND m.role='organizer' AND f.region='US'",(task,)).fetchone()
        if not member: raise ValueError('billing_binding_invalid')
        generated=db.execute('SELECT profile FROM billing_generated WHERE account_id=?',(member[0],)).fetchone()
        if generated: return {'accountId':member[0],**json.loads(generated[0])}
        row=db.execute('SELECT * FROM billing_profiles WHERE account_id=?',(member[0],)).fetchone()
        if row is None:
            row=db.execute('SELECT * FROM billing_profiles WHERE account_id IS NULL ORDER BY created_at,id LIMIT 1').fetchone()
            if row is None: return None
            db.execute('UPDATE billing_profiles SET account_id=?,bound_at=? WHERE id=?',(member[0],time.time(),row['id']))
        return {'id':row['id'],'accountId':member[0],**json.loads(row['profile'])}
