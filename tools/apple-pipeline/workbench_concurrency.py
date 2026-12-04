"""Bounded runner locks shared by execution, crash recovery and offline restore."""
from contextlib import contextmanager, ExitStack
import time

from workbench_backup import exclusive_file


def slot_path(store, slot):
    suffix = '' if slot == 0 else '-' + str(slot)
    return store.root.parent / ('.' + store.root.name + '-runner' + suffix + '.lock')


@contextmanager
def runner_lock(store, task):
    slot = task.get('runner_slot', 0)
    if type(slot) is not int or not 0 <= slot < 4:
        raise ValueError('invalid_runner_slot')
    # A completed receipt can precede the previous process closing its handle.
    deadline = time.monotonic() + 10
    while True:
        stack = ExitStack()
        try:
            stack.enter_context(exclusive_file(slot_path(store, slot)))
            break
        except OSError:
            stack.close()
            if time.monotonic() >= deadline:
                raise
            time.sleep(.05)
    with stack:
        with store.connection() as db:
            owner = db.execute("SELECT 1 FROM attempts WHERE id=? AND task_id=? AND state='running'",
                               (task['attempt_id'], task['id'])).fetchone()
            if not owner:
                raise ValueError('attempt_not_running')
            reservation = db.execute('SELECT slot FROM execution_slots WHERE task_id=?', (task['id'],)).fetchone()
            if reservation is None or reservation['slot'] != slot:
                raise ValueError('runner_slot_mismatch')
        yield


@contextmanager
def idle_runners(store):
    with ExitStack() as locks:
        for slot in range(4):
            locks.enter_context(exclusive_file(slot_path(store, slot)))
        yield
