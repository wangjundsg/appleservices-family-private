"""The one workbench creation path: resources, existing pipeline, final receipt."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import time

from workbench_store import Store
from workbench_supply import Acquisition, ResourceError, provider_call
from workbench_concurrency import runner_lock


def classify(receipt):
    if receipt.get('status') == 'ready' and receipt.get('handoff_complete') and receipt.get('account_created'):
        return 'succeeded', False
    if receipt.get('status') in ('cancelled', 'stopped'):
        return 'stopped', False
    if receipt.get('verification_unfinished') is True and receipt.get('reason') in ('registration_email_code_timeout', 'registration_phone_code_timeout', 'registration_phone_unavailable') and not receipt.get('account_created'):
        return 'failed', False
    if receipt.get('creation_rejected') is True and not receipt.get('account_created'):
        return 'failed', False
    if receipt.get('account_created') or receipt.get('registration_started') is not False:
        return 'needs_review', False
    safe = receipt.get('reason') in ('registration_page_load_failed', 'registration_input_invalid', 'registration_execution_failed')
    return ('failed', True) if safe else ('needs_review', False)


def phone_settings(phone, key):
    order = phone['receipt']
    if phone['provider'] == 'hero':
        dial = str(order.get('countryPhoneCode', ''))
        number = str(order.get('phoneNumber', '')).lstrip('+')
        if not dial.isdigit() or not number.startswith(dial):
            raise ResourceError('phone_receipt_dial_code_invalid')
        national = number[len(dial):]
        expiry = order['activationEndTime']
    else:
        national = str(order['phoneNational'])
        if not re.fullmatch(r'\+[0-9]{6,15}', str(order.get('phone', ''))) or not order['phone'].endswith(national):
            raise ResourceError('phone_receipt_number_invalid')
        expiry = dt.datetime.fromtimestamp(order['expiresAt'], dt.timezone.utc).isoformat()
    if not national.isdigit() or not 5 <= len(national) <= 15:
        raise ResourceError('phone_receipt_number_invalid')
    return {'provider': phone['provider'], 'key': key,
            'api': 'https://otpgmail.net/v1/phone' if phone['provider'] == 'otpgmail' else 'https://hero-sms.com/stubs/handler_api.php',
            'activation': phone['order_id'], 'phone': national, 'phonecc': phone['request']['iso'],
            'full_phone': str(order.get('phone') or '+' + str(order.get('phoneNumber', '')).lstrip('+')),
            'expires_at': expiry, 'can_get_another_sms': True}


def build_manifest(task, seed, mail, phone, settings, panel_root, bridge, keys):
    job_id = seed['executor']
    folder = panel_root / job_id
    registration = task['snapshot']['registration']
    forge = registration.get('browser_mode') == 'forge'
    from workbench_forge import runtime_settings
    mail_receipt = mail['receipt']
    return {
        'job_id': job_id, 'workbench_task': task['id'], 'workbench_attempt': task['attempt_id'],
        'email': mail_receipt['email'], 'password': seed['password'],
        'first': seed['first'], 'last': seed['last'], 'birthday': seed['birthday'],
        'accept_terms': True, 'family': {'role': 'none'}, 'handoff': 'dashboard',
        'panel_bridge': bridge, 'account_country': 'US', 'registration_method': 'browser',
        'browser_mode': 'forge' if forge else 'local',
        'page_locale': registration['page_locale'], 'captcha_solver': 'yes',
        'yescaptcha_key': seed['captchaKey'], 'otpgmail_key': keys['otpgmail'],
        'egress_mode': 'roxy' if forge else 'local', 'local_browser_proxy': task.get('runtime_proxy', registration['local_browser_proxy']),
        'roxy': runtime_settings(task) if forge else {},
        'workbench_proxy': task.get('runtime_proxy_snapshot', {}), 'workbench_proxy_auth': task.get('runtime_proxy_auth'),
        'otpgmail_order_file': str(folder / 'otpgmail-order.json'),
        'sms': phone_settings(phone, keys[phone['provider']]),
    }


def run_create(store, task, seed, panel_root, bridge, *, call=provider_call, execute=None, verify=None):
    # Imported only at execution time, preserving module import's no-side-effects contract.
    import pipeline
    panel_root = Path(panel_root).resolve()
    seed = store.task_input(task['id'], seed)
    if not re.fullmatch(r'reg-[0-9]{8}-[a-f0-9]{16}', seed.get('executor', '')):
        raise ValueError('invalid_executor_id')
    store.bind_task(task['id'], seed['executor'])
    folder = panel_root / seed['executor']
    bridge = {**bridge, 'url': bridge['url'].split('/api/register/')[0] + '/api/register/' + seed['executor'] + '/handoff'}
    profile = task['snapshot']
    registration = profile['registration']
    if registration.get('browser_mode') == 'forge':
        from workbench_forge import preflight
        preflight(profile)
    if not task.get('runtime_proxy', registration.get('local_browser_proxy')) or not seed.get('captchaKey'):
        raise ResourceError('registration_baseline_not_configured')
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest_path = folder / 'request.json'
    result_path = folder / 'result.json'
    if manifest_path.exists():
        manifest = pipeline.read(manifest_path)
        if manifest.get('workbench_task') != task['id']:
            raise ResourceError('executor_ownership_conflict')
        receipt = pipeline.read(result_path) if result_path.exists() else {}
        state, retryable = classify(receipt)
        if not retryable or receipt.get('account_created'):
            raise ResourceError('existing_execution_requires_readback')
        # Only a proven pre-submit failure can resume the original registration.
        # Registered accounts always use the separate fresh activation entry.
        manifest['panel_bridge'] = bridge
        manifest['workbench_attempt'] = task['attempt_id']
        if task.get('runtime_proxy'):
            manifest.update(local_browser_proxy=task['runtime_proxy'], workbench_proxy_auth=task.get('runtime_proxy_auth'), workbench_proxy=task.get('runtime_proxy_snapshot', {}))
            if manifest.get('browser_mode') == 'forge':
                from workbench_forge import runtime_settings
                manifest['roxy'] = runtime_settings(task)
        pipeline.atomic(manifest_path, manifest)
        live_input = pipeline.read(folder / 'input.json')
        live_input['panel_bridge'] = bridge
        live_input['workbench_attempt'] = task['attempt_id']
        if task.get('runtime_proxy'):
            live_input.update(local_browser_proxy=task['runtime_proxy'], workbench_proxy_auth=task.get('runtime_proxy_auth'), workbench_proxy=task.get('runtime_proxy_snapshot', {}))
            if manifest.get('browser_mode') == 'forge':
                live_input['roxy'] = manifest['roxy']
        pipeline.atomic(folder / 'input.json', live_input)
        action = 'resume'
    else:
        settings = profile['resources']
        supply = Acquisition(store, task['id'], settings, call)
        store.progress(task['id'], task['attempt_id'], 'mailbox')
        from workbench_mailbox_pool import acquire as reuse_mailbox
        mail = reuse_mailbox(store, task['id'], panel_root, call) or supply.acquire_mail(profile['mailWarehouses'])
        if mail.get('reuse'):
            seed.update(mail['identity'])
            with store.transaction() as db:
                db.execute('UPDATE task_inputs SET input=? WHERE task_id=?', (json.dumps(seed), task['id']))
        store.progress(task['id'], task['attempt_id'], 'phone')
        phone = supply.acquire_phone(profile['phoneCountries'])
        keys = {}
        for provider in {'otpgmail', phone['provider']}:
            keys[provider] = call(settings, action='credentials', provider=provider)['key']
        manifest = build_manifest(task, seed, mail, phone, settings, panel_root, bridge, keys)
        manifest['workbench_store'] = str(store.root)
        if mail.get('reuse'):
            manifest.update(workbench_mailbox_reuse=mail['reuse'], retry_of=mail['reuse']['executor'], otpgmail_key=mail['key'])
        mail_order = {'provider': 'otpgmail', 'orderId': mail['order_id'], 'email': mail['receipt']['email'],
                      'warehouse': mail['receipt']['warehouse'], 'credentialFile': mail.get('credentialFile', settings.get('credentialFile', ''))}
        pipeline.atomic(folder / 'otpgmail-order.json', mail_order)
        pipeline.atomic(manifest_path, manifest)
        action = 'run'
    store.progress(task['id'], task['attempt_id'], 'create')
    pipeline.atomic(folder / 'panel.json', {'startedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'exitCode': None, 'imported': False})
    execute = execute or pipeline.execute
    def replace_phone(job, index, is_live=None, kind='phone'):
        if kind == 'mail':
            if (job.cfg.get('workbench_task') != task['id'] or job.status.get('account_created')
                    or type(index) is not int or not 1 <= index <= 3 or is_live is None or not is_live()):
                raise pipeline.PipelineError('replacement_binding_invalid', 'needs_review')
            current = pipeline.read(job.cfg['otpgmail_order_file'])
            previous = [r for r in store.orders(task['id'], 'mail') if r['provider_order_id'] == current['orderId'] and r['state'] == 'ready']
            if len(previous) != 1 or current['email'] != job.cfg['email']:
                raise pipeline.PipelineError('replacement_binding_invalid', 'needs_review')
            original = previous[0]
            store.record_order(original['intent_key'], 'discarded', json.loads(original['receipt'])['response'])
            with store.transaction() as db:
                db.execute("UPDATE mailbox_pool SET state='discarded' WHERE order_id=? AND leased_task_id=?", (original['id'], task['id']))
            def live_mail_call(settings, **request):
                if not is_live():
                    raise ResourceError('replacement_browser_closed')
                job.check_cancel()
                return call(settings, **request)
            acquisition = Acquisition(store, task['id'], profile['resources'], live_mail_call)
            acquisition.deadline = time.monotonic() + 50
            mail = acquisition.acquire_mail(profile['mailWarehouses'])
            if not is_live():
                raise ResourceError('replacement_browser_closed')
            key = live_mail_call(profile['resources'], action='credentials', provider='otpgmail')['key']
            job.cfg['otpgmail_key'] = key
            # A newly purchased mailbox no longer transfers the old reservation.
            job.cfg.pop('workbench_mailbox_reuse', None)
            job.cfg.pop('retry_of', None)
            return {'orderId': mail['order_id'], 'email': mail['receipt']['email'], 'provider': 'otpgmail',
                    'warehouse': mail['receipt']['warehouse'], 'credentialFile': profile['resources'].get('credentialFile', '')}
        # Only the live browser's confirmed change-number form invokes this
        # callback. All purchases still belong to the original SQLite task.
        if (job.cfg.get('workbench_task') != task['id'] or job.cfg.get('job_id') != seed['executor']
                or job.status.get('account_created') or type(index) is not int or not 1 <= index <= 2):
            raise pipeline.PipelineError('replacement_binding_invalid', 'needs_review')
        sms = job.cfg['sms']
        previous = [row for row in store.orders(task['id'], 'phone')
                    if row['provider_order_id'] == str(sms['activation']) and row['state'] == 'ready'
                    and json.loads(row['receipt'])['request'].get('replacement', 0) == index-1]
        if len(previous) != 1 or previous[0]['provider'] != sms['provider']:
            raise pipeline.PipelineError('replacement_binding_invalid', 'needs_review')
        request = json.loads(previous[0]['receipt'])['request']
        selection = {'provider': sms['provider'], 'service': request['offer']['service'],
                     'id': request['offer']['country'], 'iso': request['iso']}
        if selection['iso'] != sms['phonecc']:
            raise pipeline.PipelineError('replacement_binding_invalid', 'needs_review')
        def live_call(settings, **request):
            if is_live is None or not is_live():
                raise ResourceError('replacement_browser_closed')
            job.check_cancel()
            return call(settings, **request)
        store.progress(task['id'], task['attempt_id'], 'phone', 'replacement_number_acquiring')
        acquisition = Acquisition(store, task['id'], profile['resources'], live_call)
        deadline = time.monotonic() + 180
        while True:
            try:
                phone = acquisition.acquire_phone([selection], replacement=index, deadline=deadline)
                replacement = phone_settings(phone, sms['key'])
                if is_live is None or not is_live():
                    raise ResourceError('replacement_browser_closed')
                if replacement['activation'] == sms['activation'] or replacement['phone'] == sms['phone']:
                    raise ResourceError('replacement_number_invalid')
                return replacement
            except (ResourceError, ValueError) as error:
                remaining = deadline-time.monotonic()
                code = error.code if isinstance(error, ResourceError) else str(error)
                if code == 'phone_order_pending' and remaining > 0:
                    time.sleep(min(2, remaining))
                    continue
                raise pipeline.PipelineError(code, 'needs_review') from None
    result = execute(action, seed['executor'], str(manifest_path) if action == 'run' else None,
                     allow_purchase=False, resource_replacer=replace_phone)
    if result.get('status') == 'ready':
        # The older pipeline's handoff flag proves online activation, but does
        # not prove that this installation appears in Apple's device list.
        observe = verify or (lambda: pipeline.Job(folder, manifest, result).panel_call('observe'))
        live = observe()
        confirmed = live.get('activated') and live.get('online') and live.get('installation_visible')
        result['device_registration_confirmed'] = bool(live.get('installation_visible'))
        if not confirmed:
            result.update(status='needs_review', handoff_complete=False,
                          stage='device' if live.get('activated') and live.get('online') else 'keepalive',
                          reason='device_registration_unconfirmed' if live.get('activated') and live.get('online') else 'online_not_confirmed')
        pipeline.atomic(result_path, result)
    state, retryable = classify(result)
    store.finish(task['id'], task['attempt_id'], state, result.get('stage', ''), result.get('reason', ''), retryable)
    from workbench_mailbox_pool import retain
    if retain(store, task['id'], panel_root):
        state = 'failed'
    elif state == 'succeeded' or result.get('reason') == 'registration_email_code_timeout':
        with store.transaction() as db:
            db.execute("UPDATE mailbox_pool SET state=? WHERE leased_task_id=?", ('consumed' if state == 'succeeded' else 'discarded', task['id']))
        if result.get('reason') == 'registration_email_code_timeout':
            for order in store.orders(task['id']):
                if order['state'] == 'ready':
                    store.record_order(order['intent_key'], 'discarded', json.loads(order['receipt'])['response'])
    pipeline.atomic(folder / 'panel.json', {'startedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
                    'finishedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'exitCode': 0 if state == 'succeeded' else 3,
                    'imported': result.get('handoff_complete') is True})
    return {'state': state, 'reason': result.get('reason', '')}


def run_activation(store, task, executor, panel_root, bridge, execute=None):
    import pipeline
    execute = execute or pipeline.execute
    if not re.fullmatch(r'reg-[0-9]{8}-[a-f0-9]{16}', executor or ''):
        raise ResourceError('activation_binding_invalid')
    with store.connection() as db:
        origin = db.execute('SELECT * FROM tasks WHERE executor_id=? AND account_id=?', (executor, task['account_id'])).fetchone()
    if not origin or origin['state'] in ('queued','running'):
        raise ResourceError('registration_task_active')
    folder = Path(panel_root) / executor
    manifest, receipt = pipeline.read(folder / 'input.json'), pipeline.read(folder / 'result.json')
    if (manifest.get('workbench_task') != origin['id'] or manifest.get('job_id') != executor
            or receipt.get('account_created') is not True or receipt.get('active')):
        raise ResourceError('activation_binding_invalid')
    intent = store.begin_operation(task['id'], 'fresh-authentication')
    if intent['existing']:
        raise ResourceError('activation_start_requires_readback')
    result = execute('recover-activation', executor, allow_purchase=False, panel_bridge=bridge)
    manifest['panel_bridge'] = bridge
    live = pipeline.Job(folder, manifest, result).panel_call('observe') if result.get('status') == 'ready' else {}
    success = live.get('activated') and live.get('online') and live.get('installation_visible')
    reason = 'online_confirmed' if success else result.get('reason') or 'activation_requires_readback'
    if result.get('status') == 'ready' and not success:
        reason = 'device_registration_unconfirmed'
    store.finish_operation(task['id'], 'fresh-authentication', {'state': result.get('status'), 'reason': reason})
    store.finish(task['id'], task['attempt_id'], 'succeeded' if success else 'needs_review',
                 'verify' if success else result.get('stage') or 'authenticate', reason)


def main():
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--panel-root', required=True)
    args = parser.parse_args()
    request = json.loads(sys.stdin.read(2 << 20))
    os.environ['APPLESERVICES_PIPELINE_STATE'] = args.panel_root
    store = Store(args.root)
    task = request['task']
    try:
        if task['kind'] == 'create' and request.get('allowPurchase') is not True:
            raise ResourceError('purchase_disabled')
        with runner_lock(store, task):
            if task['kind'] == 'activate':
                run_activation(store, task, request['executor'], args.panel_root, request['bridge'])
                return 0
            from workbench_proxy import task_proxy
            with task_proxy(store, task) as (proxy, snapshot, auth):
                if task['kind'] == 'proxy_check':
                    store.finish(task['id'], task['attempt_id'], 'succeeded', 'proxy_check', 'proxy_exit_confirmed')
                else:
                    task.update(runtime_proxy=proxy, runtime_proxy_snapshot=snapshot, runtime_proxy_auth=auth)
                    run_create(store, task, request['seed'], args.panel_root, request['bridge'])
    except Exception as error:
        reason = str(error)
        if not re.fullmatch(r'[a-zA-Z_0-9]{1,100}', reason):
            reason = 'workbench_execution_requires_readback'
        pending = reason in ('phone_order_pending', 'mailbox_order_pending')
        harmless = reason in ('mailbox_stock_unavailable', 'number_unavailable_after_180_seconds', 'registration_baseline_not_configured', 'proxy_exit_check_failed', 'mihomo_unavailable', 'proxy_core_start_failed', 'proxy_core_start_timeout', 'forge_unavailable', 'forge_settings_required')
        state = 'waiting' if pending else 'failed' if harmless else 'needs_review'
        store.finish(task['id'], task['attempt_id'], state, 'resources', reason, harmless)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
