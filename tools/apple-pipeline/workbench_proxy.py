"""Immutable Clash nodes and task-owned Mihomo processes; no global selector API."""
from contextlib import contextmanager
import copy
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from workbench_store import encode, identifier


def core_path():
    configured = os.environ.get('APPLESERVICES_MIHOMO', '')
    candidates = [configured, str(Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Clash Verge/verge-mihomo.exe'), shutil.which('mihomo')]
    return next((str(Path(path).resolve()) for path in candidates if path and Path(path).is_file()), None)


def validate_node(node):
    if not isinstance(node, dict) or not node.get('name') or not node.get('type') or not node.get('server') or type(node.get('port')) is not int or not 1 <= node['port'] <= 65535:
        raise ValueError('proxy_node_invalid')
    # Cross-node dependencies and local file references cannot be transplanted
    # into an isolated lease. Keep the subscription untouched on such an error.
    forbidden = {'dialer-proxy', 'interface-name', 'routing-mark', 'private-key',
                 'certificate', 'client-key', 'client-cert', 'path-to-key', 'script'}
    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in forbidden:
                    raise ValueError('proxy_node_requires_external_dependency')
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)
    inspect(node)
    return node


def save_subscription(store, name, url, nodes, subscription=None):
    if not nodes or len(nodes) > 2000:
        raise ValueError('clash_yaml_subscription_required')
    for node in nodes:
        validate_node(node)
    version = hashlib.sha256(encode(nodes).encode()).hexdigest()
    subscription = subscription or identifier('subscription')
    with store.transaction() as db:
        db.execute('INSERT INTO proxy_subscriptions VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,url=excluded.url,updated_at=excluded.updated_at',
                   (subscription, name, url, time.time()))
        db.execute('DELETE FROM proxy_current WHERE subscription_id=?', (subscription,))
        db.execute('DELETE FROM proxy_subscription_archives WHERE id=?', (subscription,))
        for node in nodes:
            key = 'node-' + hashlib.sha256(encode([subscription, node]).encode()).hexdigest()
            db.execute('INSERT OR IGNORE INTO proxy_nodes VALUES(?,?,?,?,?,?)',
                       (key, subscription, node['name'], node['type'], encode(node), version))
            db.execute('INSERT OR IGNORE INTO proxy_current VALUES(?,?)', (subscription, key))
    return catalog(store)


def catalog(store):
    with store.connection() as db:
        subscriptions = [dict(row) for row in db.execute('SELECT id,name,updated_at FROM proxy_subscriptions WHERE id NOT IN (SELECT id FROM proxy_subscription_archives) ORDER BY name,id')]
        nodes = [dict(row) for row in db.execute('SELECT n.id,n.subscription_id,n.name,n.protocol FROM proxy_nodes n JOIN proxy_current c ON c.node_id=n.id ORDER BY n.name,n.id')]
        for node in nodes:
            node['check'] = store.maintenance('proxy:' + node['id'])
        leases = [dict(row) for row in db.execute('SELECT task_id,node_id,port FROM proxy_leases WHERE released_at IS NULL')]
    return {'subscriptions': subscriptions, 'nodes': nodes, 'leases': leases, 'coreAvailable': bool(core_path())}


def archive_subscription(store, subscription):
    with store.transaction() as db:
        db.execute('DELETE FROM proxy_current WHERE subscription_id=?', (subscription,))
        db.execute('INSERT OR IGNORE INTO proxy_subscription_archives VALUES(?)', (subscription,))
    return catalog(store)


def freeze_proxy(store, profile):
    profile = copy.deepcopy(profile)
    node = profile.get('proxy', {}).get('nodeId')
    if node:
        with store.connection() as db:
            row = db.execute('SELECT n.* FROM proxy_nodes n JOIN proxy_current c ON c.node_id=n.id WHERE n.id=?', (node,)).fetchone()
            if not row:
                raise ValueError('proxy_node_not_available')
            profile['proxyNode'] = {**dict(row), 'configuration': json.loads(row['configuration'])}
    return profile


def mihomo_config(node, port, password):
    node = copy.deepcopy(validate_node(node))
    node['name'] = 'workbench-node'
    return {'mixed-port': port, 'allow-lan': False, 'bind-address': '127.0.0.1',
            'authentication': ['workbench:' + password], 'skip-auth-prefixes': [],
            'mode': 'rule', 'log-level': 'silent', 'external-controller': '',
            'tun': {'enable': False}, 'dns': {'enable': False},
            'profile': {'store-selected': False, 'store-fake-ip': False},
            'proxies': [node], 'rules': ['MATCH,workbench-node']}


def observe_exit(proxy):
    # curl supports the existing HTTP/HTTPS/SOCKS5 local routes. Explicitly
    # clear no_proxy for this one probe so an inherited bypass cannot be
    # misreported as this task's proxy exit. Credentials travel over stdin.
    escaped = proxy.replace('\\', '\\\\').replace('"', '\\"')
    if '\n' in escaped or '\r' in escaped:
        raise ValueError('proxy_address_invalid')
    config = 'proxy = "' + escaped + '"\nnoproxy = ""\nurl = "https://api.ipify.org?format=json"\n'
    result = subprocess.run(['curl', '-q', '--config', '-', '--silent', '--fail', '--max-time', '15', '--max-filesize', '2048'],
                            input=config, capture_output=True, text=True, timeout=20,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise ValueError('proxy_exit_check_failed')
    data = json.loads(result.stdout)
    return str(ipaddress.ip_address(data['ip']))


@contextmanager
def task_proxy(store, task, *, observe=observe_exit, popen=subprocess.Popen):
    selected = task['snapshot'].get('proxyNode')
    forge = task['snapshot']['registration'].get('browser_mode') == 'forge'
    node_id = selected['id'] if selected else None
    if forge and not selected:
        value = task['snapshot']['registration'].get('local_browser_proxy', '')
        from pipeline import local_browser_proxy
        local_browser_proxy({'browser_mode': 'local', 'egress_mode': 'local', 'local_browser_proxy': value})
        upstream = urlsplit(value)
        node = {'name': '本机 Clash', 'type': 'socks5' if upstream.scheme == 'socks5' else 'http',
                'server': upstream.hostname, 'port': upstream.port}
        if upstream.scheme == 'https':
            node['tls'] = True
        selected = {'id': None, 'name': '本机 Clash', 'configuration': node}
    process = None
    directory = None
    leased = False
    snapshot = {'nodeId': node_id, 'name': selected['name'] if selected else '本机 Clash',
                'configuration': selected['configuration'] if selected else None}
    proxy = task['snapshot']['registration']['local_browser_proxy']
    auth = None
    try:
        if selected:
            core = core_path()
            if not core:
                raise ValueError('mihomo_unavailable')
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
                with store.transaction() as db:
                    old = db.execute('SELECT released_at FROM proxy_leases WHERE task_id=?', (task['id'],)).fetchone()
                    if old and old['released_at'] is None:
                        raise ValueError('proxy_lease_requires_readback')
                    db.execute('INSERT INTO proxy_leases VALUES(?,?,?,?,NULL) ON CONFLICT(task_id) DO UPDATE SET node_id=excluded.node_id,snapshot=excluded.snapshot,port=excluded.port,released_at=NULL',
                               (task['id'], node_id, encode(snapshot), port))
                    leased = True
                directory = tempfile.TemporaryDirectory(prefix='proxy-', dir=store.root)
                config = Path(directory.name) / 'config.json'
                password = identifier('lease')
                auth = {'username': 'workbench', 'password': password}
                config.write_text(encode(mihomo_config(selected['configuration'], port, password)), encoding='utf-8')
                proxy = ('socks5h' if forge else 'http') + '://workbench:' + password + '@127.0.0.1:' + str(port)
            process = popen([core, '-d', directory.name, '-f', str(config)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            snapshot.update(pid=process.pid, directory=directory.name)
            with store.transaction() as db:
                db.execute('UPDATE proxy_leases SET snapshot=? WHERE task_id=?', (encode(snapshot), task['id']))
            deadline = time.monotonic() + 10
            while True:
                if process.poll() is not None:
                    raise ValueError('proxy_core_start_failed')
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ValueError('proxy_core_start_timeout')
                    time.sleep(.1)
        else:
            if not proxy:
                raise ValueError('registration_baseline_not_configured')
            with store.transaction() as db:
                db.execute('INSERT INTO proxy_leases VALUES(?,NULL,?,NULL,NULL) ON CONFLICT(task_id) DO UPDATE SET snapshot=excluded.snapshot,released_at=NULL',
                           (task['id'], encode({**snapshot, 'address': proxy})))
                leased = True
        try:
            observed = observe(proxy)
        except Exception:
            raise ValueError('proxy_exit_check_failed') from None
        snapshot.update(observedExit=observed, observedAt=time.time())
        with store.transaction() as db:
            db.execute('UPDATE proxy_leases SET snapshot=? WHERE task_id=?', (encode(snapshot), task['id']))
        store.maintenance('proxy:' + (node_id or 'local'), {'ok': True, 'exit': observed, 'at': time.time()})
        public_proxy = ('socks5' if forge else 'http') + '://127.0.0.1:' + str(port) if selected else proxy
        yield public_proxy, snapshot, auth
    except Exception as error:
        known = str(error) if str(error).startswith(('proxy_', 'mihomo_')) else 'proxy_check_failed'
        store.maintenance('proxy:' + (node_id or 'local'), {'ok': False, 'reason': known, 'at': time.time()})
        raise
    finally:
        stopped = True
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Do not release a live port or remove a live process's files.
                stopped = False
        if leased and stopped:
            with store.transaction() as db:
                db.execute('UPDATE proxy_leases SET released_at=? WHERE task_id=?', (time.time(), task['id']))
        if directory:
            if stopped:
                directory.cleanup()
            else:
                directory._finalizer.detach()
