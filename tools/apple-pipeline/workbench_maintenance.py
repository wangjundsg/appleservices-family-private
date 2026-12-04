"""Private backup maintenance. Restore never stops or kills a process itself."""
import argparse
from contextlib import ExitStack
import ctypes
import json
import os
from pathlib import Path
import re
import sys
import time
import zipfile

from workbench_backup import Backups, exclusive_file
from workbench_store import Store


def backup_status(store):
    backups = Backups(store, store.root.parent / 'workbench-backups')
    rows = []
    for name in backups.list():
        with zipfile.ZipFile(backups.directory / name) as bundle:
            manifest = json.loads(bundle.read('manifest.json'))
        rows.append({'id': name, 'createdAt': manifest.get('created_at'),
                     'completeAssets': manifest.get('live_assets', False),
                     'size': (backups.directory / name).stat().st_size})
    return {'retention': 2, 'intervalMinutes': 60, 'backups': rows,
            'lastAttempt': store.maintenance('backup')}


def create_backup(store, panel_root=None):
    backups = Backups(store, store.root.parent / 'workbench-backups')
    try:
        name = backups.create(live_assets=True, panel_root=panel_root)
    except Exception as error:
        code = str(error) if re.fullmatch(r'[a-z_]{1,100}', str(error)) else 'backup_failed_previous_preserved'
        store.maintenance('backup', {'at': time.time(), 'ok': False, 'reason': code})
        raise ValueError(code) from None
    store.maintenance('backup', {'at': time.time(), 'ok': True, 'id': name})
    return backup_status(store)


def pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'nt':
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # invalid PID; deny access is busy
        try:
            status = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(status)) or status.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def require_workers_stopped(store):
    with store.connection() as db:
        leases = db.execute('SELECT snapshot FROM proxy_leases WHERE released_at IS NULL').fetchall()
        if (db.execute("SELECT 1 FROM forge_leases WHERE state!='released'").fetchone()
                or db.execute("SELECT 1 FROM operations WHERE step LIKE 'forge-create:%' AND state='unknown'").fetchone()):
            raise ValueError('forge_cleanup_required_before_restore')
        accounts = db.execute('SELECT device_dir FROM accounts').fetchall()
    for lease in leases:
        if pid_alive(json.loads(lease['snapshot']).get('pid')):
            raise ValueError('stop_proxy_workers_before_restore')
    for account in accounts:
        for name in ('runtime.json', 'control.json'):
            path = Path(account['device_dir']) / name
            if path.exists():
                try:
                    value = json.loads(path.read_text(encoding='utf-8'))
                except (ValueError, OSError):
                    raise ValueError('worker_state_requires_review') from None
                if pid_alive(value.get('pid')):
                    raise ValueError('stop_account_workers_before_restore')


def restore_backup(store, name, panel_root=None):
    # Sibling lock files remain open throughout the directory swap on Windows.
    with ExitStack() as locks:
        from workbench_concurrency import idle_runners
        locks.enter_context(exclusive_file(store.root.parent / ('.' + store.root.name + '-scheduler.lock')))
        locks.enter_context(idle_runners(store))
        require_workers_stopped(store)
        return Backups(store, store.root.parent / 'workbench-backups').restore(
            name, offline=True, registry_path=store.root.parent / 'accounts.json', panel_root=panel_root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--panel-root')
    parser.add_argument('--restore', help='Exact backup id from the authenticated settings page')
    args = parser.parse_args()
    try:
        store = Store(args.root)
        result = restore_backup(store, args.restore, args.panel_root) if args.restore else create_backup(store, args.panel_root)
        print(json.dumps({'ok': True, 'data': result}))
        return 0
    except Exception as error:
        code = str(error) if re.fullmatch(r'[a-z_]{1,100}', str(error)) else 'maintenance_unavailable_or_busy'
        print(json.dumps({'ok': False, 'reason': code}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
