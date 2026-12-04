"""Forge configuration and task-owned browser receipts (no fingerprint overrides)."""
import copy
import re
import socket
import sqlite3
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS forge_leases (
 task_id TEXT NOT NULL REFERENCES tasks(id), attempt_id TEXT NOT NULL,
 api TEXT NOT NULL, workspace TEXT NOT NULL, dir_id TEXT NOT NULL, port INTEGER,
 state TEXT NOT NULL, PRIMARY KEY(task_id,attempt_id));
CREATE UNIQUE INDEX IF NOT EXISTS forge_directory_owner ON forge_leases(api,workspace,dir_id) WHERE state!='released';
CREATE UNIQUE INDEX IF NOT EXISTS forge_port_owner ON forge_leases(api,port) WHERE port IS NOT NULL AND state!='released';
"""


def lease_error(reason):
    from pipeline import PipelineError
    return PipelineError(reason, 'needs_review')


def ledger(job):
    from workbench_store import Store
    return Store(job.cfg['workbench_store'])


def begin_create(job):
    store = ledger(job)
    task, attempt = job.cfg['workbench_task'], job.cfg['workbench_attempt']
    with store.connection() as db:
        if db.execute("SELECT 1 FROM forge_leases WHERE task_id=? AND state!='released'", (task,)).fetchone():
            raise lease_error('forge_previous_browser_requires_readback')
        if db.execute("SELECT 1 FROM operations WHERE task_id=? AND step LIKE 'forge-create:%' AND state='unknown'", (task,)).fetchone():
            raise lease_error('forge_create_requires_readback')
    if store.begin_operation(task, 'forge-create:' + attempt)['existing']:
        raise lease_error('forge_create_requires_readback')


def created(job, identity):
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', identity):
        raise lease_error('forge_identity_invalid')
    store, cfg = ledger(job), job.cfg
    try:
        with store.transaction() as db:
            db.execute('INSERT INTO forge_leases VALUES(?,?,?,?,?,NULL,?)',
                       (cfg['workbench_task'], cfg['workbench_attempt'], cfg['roxy']['api'], cfg['roxy']['workspaceId'], identity, 'owned'))
    except sqlite3.IntegrityError:
        raise lease_error('forge_directory_ownership_conflict') from None
    store.finish_operation(cfg['workbench_task'], 'forge-create:' + cfg['workbench_attempt'], {'dirId': identity})


def opened(job, identity, port):
    store, cfg = ledger(job), job.cfg
    try:
        with store.transaction() as db:
            changed = db.execute("UPDATE forge_leases SET port=?,state='open' WHERE task_id=? AND attempt_id=? AND dir_id=? AND state='owned'",
                                 (port, cfg['workbench_task'], cfg['workbench_attempt'], identity)).rowcount
            if changed != 1:
                raise lease_error('forge_directory_ownership_conflict')
    except sqlite3.IntegrityError:
        with store.transaction() as db:
            db.execute("UPDATE forge_leases SET state='quarantined' WHERE task_id=? AND attempt_id=?", (cfg['workbench_task'], cfg['workbench_attempt']))
        raise lease_error('forge_port_ownership_conflict') from None


def owns(job, identity):
    cfg = job.cfg
    with ledger(job).connection() as db:
        return bool(db.execute("SELECT 1 FROM forge_leases WHERE task_id=? AND attempt_id=? AND dir_id=? AND api=? AND workspace=? AND state IN ('owned','open')",
                               (cfg['workbench_task'], cfg['workbench_attempt'], identity, cfg['roxy']['api'], cfg['roxy']['workspaceId'])).fetchone())


def released(job, identity):
    with ledger(job).transaction() as db:
        db.execute("UPDATE forge_leases SET state='released' WHERE task_id=? AND attempt_id=? AND dir_id=? AND state IN ('owned','open')", (job.cfg['workbench_task'], job.cfg['workbench_attempt'], identity))


def settings(value, required=False):
    if not isinstance(value, dict):
        raise ValueError('forge_settings_invalid')
    cfg = {k: value[k] for k in ('api', 'workspaceId', 'projectId', 'locale', 'timeZone', 'token') if k in value}
    cfg.setdefault('api', 'http://127.0.0.1:50100')
    cfg.setdefault('locale', 'en-US')
    cfg.setdefault('timeZone', 'America/New_York')
    try:
        url = urlsplit(cfg['api'])
        valid = (url.scheme == 'http' and url.hostname in ('127.0.0.1', 'localhost') and url.port
                 and not (url.username or url.password or url.path or url.query or url.fragment))
    except (ValueError, TypeError):
        valid = False
    if (not valid or not re.fullmatch(r'[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*', str(cfg['locale']))
            or not re.fullmatch(r'UTC|[A-Za-z_]+(?:/[A-Za-z_0-9+-]+)+', str(cfg['timeZone']))):
        raise ValueError('forge_settings_invalid')
    cfg['api'] = 'http://127.0.0.1:' + str(url.port)
    for key in ('workspaceId', 'projectId', 'token'):
        if key in cfg and (not isinstance(cfg[key], str) or len(cfg[key]) > 512 or any(c in cfg[key] for c in '\r\n')):
            raise ValueError('forge_settings_invalid')
        if required and not cfg.get(key):
            raise ValueError('forge_settings_required')
    return cfg


def preflight(profile):
    cfg = settings(profile.get('forge', {}), required=True)
    url = urlsplit(cfg['api'])
    try:
        with socket.create_connection((url.hostname, url.port), timeout=3):
            pass
    except OSError:
        raise ValueError('forge_unavailable') from None


def runtime_settings(task):
    cfg = copy.deepcopy(settings(task['snapshot'].get('forge', {}), required=True))
    proxy = urlsplit(task['runtime_proxy'])
    auth = task.get('runtime_proxy_auth') or {}
    if proxy.scheme != 'socks5' or proxy.hostname != '127.0.0.1' or not proxy.port or not auth.get('password'):
        raise ValueError('forge_proxy_lease_required')
    cfg['proxyInfo'] = {'proxyMethod': 'custom', 'proxyCategory': 'SOCKS5', 'protocol': 'SOCKS5',
                        'host': proxy.hostname, 'port': proxy.port,
                        'proxyUserName': auth['username'], 'proxyPassword': auth['password']}
    return cfg
