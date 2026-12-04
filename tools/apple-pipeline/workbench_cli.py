"""Authenticated dashboard's private JSON IPC; never expose this as a network service."""
import argparse
import json
import re
import sys

from workbench_store import Store, encode
from workbench_supply import provider_call, ResourceError


def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError('invalid_profile')
    registration = profile.get('registration', {})
    concurrency = profile.get('concurrency', 1)
    if type(concurrency) is not int or not 1 <= concurrency <= 4:
        raise ValueError('invalid_concurrency')
    mode = registration.get('browser_mode')
    if (mode not in ('local', 'forge') or registration.get('account_country') != 'US'
            or registration.get('captcha_solver') != 'yes' or registration.get('egress_mode') != ('roxy' if mode == 'forge' else 'local')
            or registration.get('page_locale') not in ('en-US', 'zh-CN')):
        raise ValueError('registration_baseline_required')
    if 'forge' in profile or mode == 'forge':
        from workbench_forge import settings
        profile['forge'] = settings(profile.get('forge', {}))
    countries = profile.get('phoneCountries', [])
    if not isinstance(countries, list) or len(countries) > 250:
        raise ValueError('invalid_country_queue')
    seen = set()
    for country in countries:
        if not isinstance(country, dict) or country.get('provider') not in ('hero', 'otpgmail'):
            raise ValueError('invalid_country_queue')
        if not all(re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(country.get(k, ''))) for k in ('service', 'id')) or not re.fullmatch(r'[A-Z]{2}', str(country.get('iso', ''))):
            raise ValueError('invalid_country_queue')
        key = (country['provider'], country['id'])
        if key in seen:
            raise ValueError('duplicate_country')
        seen.add(key)
    warehouses = profile.get('mailWarehouses', [])
    if not isinstance(warehouses, list) or any(type(w) is not int or w < 1 for w in warehouses) or len(set(warehouses)) != len(warehouses):
        raise ValueError('invalid_mail_warehouses')
    if profile.get('backup', {}) != {'retention': 2, 'intervalMinutes': 60}:
        raise ValueError('two_backup_generations_required')
    if not isinstance(profile.get('resources', {}), dict):
        raise ValueError('invalid_resources')
    proxy = profile.get('proxy', {})
    if not isinstance(proxy, dict) or (proxy.get('nodeId') and not re.fullmatch(r'node-[a-f0-9]{64}', proxy['nodeId'])):
        raise ValueError('proxy_node_invalid')
    return profile


def public_profile(profile):
    if profile is None:
        return None
    resources = profile.get('resources', {})
    return {k: profile.get(k) for k in ('version', 'registration', 'phoneCountries', 'mailWarehouses', 'backup')} | {
        'concurrency': profile.get('concurrency', 1),
        'proxy': profile.get('proxy') or {},
        'forge': {k: v for k, v in profile.get('forge', {}).items() if k != 'token'} | {'tokenConfigured': bool(profile.get('forge', {}).get('token'))},
        'resources': {'credentialFile': resources.get('credentialFile', ''),
                      'heroConfigured': bool(resources.get('heroKey')),
                      'captchaConfigured': bool(resources.get('captchaKey')),
                      'otpgmailConfigured': bool(resources.get('otpGmailKey') or resources.get('credentialFile'))}}


def dispatch(store, request):
    operation = request['operation']

    if operation == 'ensure_account_credentials':
        store.account(request['id'], request['email'], request.get('password', ''), '',
                      request['device_dir'], fill_password=True)
        return {'ok': True}

    if operation == 'ensure_account_busy':
        with store.connection() as db:
            return {'busy': db.execute("SELECT 1 FROM tasks WHERE account_id=? AND state IN ('queued','running','waiting') LIMIT 1", (request['id'],)).fetchone() is not None}

    if operation == 'production_credentials':
        with store.connection() as db:
            row = db.execute('SELECT email,password FROM accounts WHERE id=?', (request['id'],)).fetchone()
            if row is None:
                raise ValueError('account_not_found')
            return dict(row)

    if operation == 'family_preview_unavailable':
        with store.connection() as db:
            unavailable = {r[0]: 'account_task_active' for r in db.execute("SELECT DISTINCT account_id FROM tasks WHERE account_id IS NOT NULL AND state IN ('queued','running','waiting')")}
            unavailable.update({r[0]: 'family_existing_reservation' for r in db.execute('SELECT account_id FROM family_members')})
        return unavailable

    if operation.startswith('forward_'):
        from workbench_forwarding import dispatch as forward_dispatch
        return forward_dispatch(store, request)

    if operation == 'pending_operations':
        with store.connection() as db:
            return [dict(r) for r in db.execute("SELECT step FROM operations WHERE task_id=? AND state='unknown' ORDER BY rowid", (request['id'],))]
    if operation == 'bridge_entitlement':
        from datetime import datetime, timezone
        with store.connection() as db:
            row = db.execute('SELECT c.expires_at FROM family_commerce c JOIN family_members m ON m.family_id=c.family_id WHERE m.account_id=?', (request['id'],)).fetchone()
        try:
            expiry = datetime.fromisoformat(row[0].replace('Z','+00:00')) if row and row[0] else None
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            expiry = None
        return {'expired': bool(expiry and expiry <= datetime.now(timezone.utc))}

    if operation == 'automatic_recovery':
        from workbench_recovery import recover
        return recover(store)
    if operation == 'billing_ensure':
        from workbench_billing_web import ensure
        return ensure(store, request['id'])
    if operation == 'commerce_billing_rejected':
        with store.transaction() as db:
            changed = db.execute("UPDATE operations SET state='rejected',result=? WHERE task_id=? AND step='subscription-buy' AND state='unknown'",(encode({'appleCode':'3017','subscriptionAbsent':True}),request['id'])).rowcount
            if changed != 1: raise ValueError('operation_requires_readback')
        return {'ok':True}
    if operation in ('billing_summary','billing_import','billing_bind'):
        import workbench_billing as billing
        if operation == 'billing_import': return billing.import_profiles(store,request.get('profiles'))
        if operation == 'billing_bind': return billing.bind(store,request['id'])
        return billing.summary(store)
    if operation.startswith('family_auto_'):
        import workbench_family_auto as auto
        if operation == 'family_auto_summary':
            return auto.summary(store)
        if operation == 'family_auto_candidates':
            return auto.candidates(store)
        if operation == 'family_auto_record':
            auto.record(store, request['id'], request['account'], request['eligible'], request['reason'])
            return {'ok': True}
        if operation == 'family_auto_finalize':
            return auto.finalize(store, request['id'])
        if operation == 'family_auto_start':
            groups = request.get('groups')
            if type(groups) is not int or not 1 <= groups <= 100:
                raise ValueError('invalid_batch')
            profile = store.profile()
            if profile is None:
                raise ValueError('profile_required')
            with store.connection() as db:
                old = db.execute('SELECT snapshot FROM batches WHERE request_key=?', (request['requestKey'],)).fetchone()
            if old:
                profile = json.loads(old[0])
                if profile.get('_familyAuto') != groups:
                    raise ValueError('idempotency_conflict')
            profile['_familyAuto'] = groups
            return {'id': store.create_batch(request['requestKey'], 'family', 1, profile)}
    if operation == 'family_wake_members':
        member = store.family_task(request['id'])
        if not member or member['role'] != 'organizer':
            raise ValueError('family_binding_invalid')
        with store.transaction() as db:
            db.execute("UPDATE tasks SET state='queued' WHERE state='waiting' AND reason='family_organizer_not_ready' "
                "AND batch_id IN (SELECT id FROM batches WHERE stopped=0) AND id IN (SELECT task_id FROM family_members WHERE family_id=? AND role='member')", (member['family_id'],))
        return {'ok': True}
    if operation == 'gift_bind':
        from workbench_commerce import bind_card
        return bind_card(store, request['id'])
    if operation == 'gift_result':
        from workbench_commerce import gift_result
        gift_result(store, request['id'], request['state'], request.get('reason', ''), request.get('credit'), request.get('balance'))
        return {'ok': True}
    if operation == 'commerce_update':
        member = store.family_task(request['id'])
        if not member or member['role'] != 'organizer':
            raise ValueError('family_binding_invalid')
        import time
        with store.transaction() as db:
            db.execute('INSERT INTO family_commerce(family_id,account_id,state,balance_minor,paid_bytes,auto_renew,expires_at,checked_at,reason) '
                'VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(family_id) DO UPDATE SET state=excluded.state,'
                'balance_minor=COALESCE(excluded.balance_minor,family_commerce.balance_minor),'
                'paid_bytes=COALESCE(excluded.paid_bytes,family_commerce.paid_bytes),auto_renew=COALESCE(excluded.auto_renew,family_commerce.auto_renew),'
                'expires_at=COALESCE(excluded.expires_at,family_commerce.expires_at),checked_at=excluded.checked_at,reason=excluded.reason',
                (member['family_id'],member['account_id'],request['state'],request.get('balance'),request.get('paidBytes'),request.get('autoRenew'),request.get('expiresAt'),time.time(),request.get('reason','')))
        return {'ok': True}
    if operation == 'handoff_reconcile':
        from workbench_handoff import reconcile
        return reconcile(store)
    if operation == 'account_page':
        from workbench_account_query import query
        return query(store, request.get('query', {}))
    if operation in ('gift_cards', 'gift_import', 'handoff_authorize', 'handoffs', 'handoff_result'):
        import workbench_commerce as commerce
        if operation == 'gift_cards':
            return commerce.cards(store)
        if operation == 'gift_import':
            return commerce.import_cards(store, request.get('codes'))
        if operation == 'handoff_authorize':
            return commerce.authorize_handoff(store, request['requestKey'], request['accounts'])
        if operation == 'handoff_result':
            commerce.handoff_result(store, request['id'], request['state'], request.get('reason', ''), request.get('remote', ''))
            return {'ok': True}
        return commerce.handoffs(store)
    if operation in ('proxies', 'save_subscription', 'subscription_private', 'archive_subscription'):
        from workbench_proxy import catalog, save_subscription, archive_subscription
        if operation == 'proxies':
            return catalog(store)
        if operation == 'save_subscription':
            return save_subscription(store, request['name'], request['url'], request['nodes'], request.get('id'))
        if operation == 'archive_subscription':
            return archive_subscription(store, request['id'])
        with store.connection() as db:
            row = db.execute('SELECT url FROM proxy_subscriptions WHERE id=?', (request['id'],)).fetchone()
            if row is None:
                raise ValueError('subscription_not_found')
            return dict(row)
    if operation in ('registry_read', 'registry_write', 'registry_migrate'):
        from workbench_registry import read_registry, write_registry, migrate_registry
        if operation == 'registry_read':
            return read_registry(store)
        if operation == 'registry_write':
            return write_registry(store, request['accounts'])
        return migrate_registry(store, request['accounts'], request.get('panelRoot'))
    if operation == 'initialize':
        if store.profile() is None:
            from pipeline import resolve_captcha
            resources = request['profile'].setdefault('resources', {})
            _, key = resolve_captcha({'captcha_solver': 'yes', 'yescaptcha_key': resources.get('captchaKey')})
            resources['captchaKey'] = key
            store.save_profile(validate_profile(request['profile']))
        elif 'forge' not in store.profile() and request['profile'].get('forge'):
            # Add the existing engine's settings without rewriting saved defaults
            # or the immutable snapshots of earlier batches.
            from workbench_forge import settings
            profile = store.profile()
            profile['forge'] = settings(request['profile']['forge'])
            store.save_profile(profile)
        return public_profile(store.profile())
    if operation == 'profile':
        return public_profile(store.profile())
    if operation == 'save_profile':
        prior = store.profile() or {}
        profile = request['profile']
        profile.pop('version', None)
        # Empty password fields mean retain the saved key, not erase it.
        resources = {**prior.get('resources', {}), **profile.get('resources', {})}
        for key in ('heroKey', 'otpGmailKey', 'captchaKey'):
            if not resources.get(key) and prior.get('resources', {}).get(key):
                resources[key] = prior['resources'][key]
        profile['resources'] = resources
        forge = {**prior.get('forge', {}), **profile.get('forge', {})}
        if not forge.get('token') and prior.get('forge', {}).get('token'):
            forge['token'] = prior['forge']['token']
        if forge:
            profile['forge'] = forge
        profile['handoff'] = prior.get('handoff', {})
        store.save_profile(validate_profile(profile))
        return public_profile(store.profile())
    if operation == 'create_batch':
        selections = {k: request[k] for k in ('concurrency', 'phoneCountries', 'mailWarehouses', 'proxyNodeId', 'browserMode') if k in request}
        if selections and request['kind'] not in ('create', 'proxy_check'):
            raise ValueError('creation_selection_only')
        if request['kind'] == 'proxy_check' and set(selections) - {'proxyNodeId'}:
            raise ValueError('creation_selection_only')
        forward_after = request.get('forwardAfterActivation', True)
        if type(forward_after) is not bool:
            raise ValueError('forward_preference_invalid')
        with store.connection() as db:
            existing = db.execute('SELECT snapshot FROM batches WHERE request_key=?', (request['requestKey'],)).fetchone()
        if existing:
            original = json.loads(existing['snapshot'])
            legacy_selections = {'proxyNodeId': original['_proxy_request']} if '_proxy_request' in original else {}
            if original.get('_creationSelections', legacy_selections) != selections:
                raise ValueError('idempotency_conflict')
            if original.get('_proxy_request') != request.get('proxyNodeId'):
                raise ValueError('idempotency_conflict')
            if request['kind'] in ('create', 'activate') and original.get('forwardAfterActivation', True) != forward_after:
                raise ValueError('idempotency_conflict')
            return {'id': store.create_batch(request['requestKey'], request['kind'], request['count'], original, request.get('accounts'))}
        profile = store.profile()
        if profile is None:
            raise ValueError('profile_required')
        profile['_creationSelections'] = selections
        if 'browserMode' in selections:
            profile['registration']['browser_mode'] = selections['browserMode']
            profile['registration']['egress_mode'] = 'roxy' if selections['browserMode'] == 'forge' else 'local'
        for key in ('concurrency', 'phoneCountries', 'mailWarehouses'):
            if key in selections:
                profile[key] = selections[key]
        if selections and request['kind'] == 'create':
            validate_profile(profile)
        if request['kind'] in ('create', 'activate'):
            profile['forwardAfterActivation'] = forward_after
        if request['kind'] == 'create' and not profile['phoneCountries']:
            raise ValueError('phone_countries_required')
        if request['kind'] == 'create' and not profile.get('resources', {}).get('captchaKey'):
            raise ValueError('captcha_profile_required')
        if request['kind'] == 'create':
            if profile['registration'].get('browser_mode', 'local') == 'forge':
                from workbench_forge import settings
                profile['forge'] = settings(profile.get('forge', {}), required=True)
            # Freeze resolved credentials too: a file path or environment lookup
            # could otherwise switch provider accounts while a batch is queued.
            resources = profile['resources']
            for provider, key in (('otpgmail', 'otpGmailKey'), ('hero', 'heroKey')):
                if provider == 'hero' and not any(c['provider'] == 'hero' for c in profile['phoneCountries']):
                    continue
                if not resources.get(key):
                    resources[key] = provider_call(resources, action='credentials', provider=provider)['key']
        if 'proxyNodeId' in request:
            if request['kind'] not in ('proxy_check', 'create'):
                raise ValueError('proxy_override_only_check')
            profile['proxy'] = {'nodeId': request['proxyNodeId']}
            profile['_proxy_request'] = request['proxyNodeId']
        from workbench_proxy import freeze_proxy
        return {'id': store.create_batch(request['requestKey'], request['kind'], request['count'], freeze_proxy(store, profile), request.get('accounts'))}
    if operation == 'batches':
        batches = store.batches()
        from workbench_mailbox_pool import summary
        pool = summary(store)
        with store.connection() as db:
            reused = {r['task_id']: r['source_task_id'] for r in db.execute('SELECT task_id,source_task_id FROM mailbox_reuses')}
        for batch in batches:
            batch['familyPlanner'] = bool(batch['snapshot'].get('_familyAuto'))
            batch['parentTask'] = batch['snapshot'].get('_familyParent','')
            if batch['familyPlanner']:
                batch['requestedGroups'] = batch['snapshot']['_familyAuto']
                with store.connection() as db:
                    batch['plannedGroups'] = db.execute("SELECT count(*) FROM batches WHERE json_extract(snapshot,'$._familyParent') IN (SELECT id FROM tasks WHERE batch_id=?)",(batch['id'],)).fetchone()[0]
                    batch['candidateChecks'] = [dict(r) for r in db.execute('SELECT c.account_id,a.email,c.eligible,c.reason,c.checked_at FROM family_candidate_checks c JOIN accounts a ON a.id=c.account_id WHERE c.task_id IN (SELECT id FROM tasks WHERE batch_id=?) ORDER BY c.checked_at,c.account_id',(batch['id'],))]
            batch['snapshot'] = public_profile(batch['snapshot'])
            for task in batch['tasks']:
                item = next((r for r in pool if r['source_task_id'] == task['id']), None)
                task['mailboxState'] = item['state'] if item else ''
                task['mailboxReusedFrom'] = reused.get(task['id'])
        from workbench_commerce import handoff_batches
        return sorted(batches + handoff_batches(store), key=lambda b:b['created_at'], reverse=True)
    if operation == 'stop':
        store.stop(request['id'])
        return {'ok': True}
    if operation == 'retry':
        store.retry(request['id'])
        return {'ok': True}
    if operation == 'continue':
        store.continue_waiting(request['id'])
        return {'ok': True}
    if operation == 'claim':
        if request.get('panelRoot'):
            from workbench_mailbox_pool import retain
            for batch in store.batches():
                if batch['kind'] == 'create':
                    for task in batch['tasks']:
                        if task['state'] in ('failed', 'needs_review', 'waiting') and task['reason'] in ('replacement_number_requires_input', 'registration_phone_code_timeout'):
                            retain(store, task['id'], request['panelRoot'])
        return store.claim()
    if operation == 'running':
        return store.running()
    if operation == 'recover':
        from workbench_concurrency import idle_runners
        try:
            with idle_runners(store):
                store.recover_interrupted()
        except OSError:
            return {'busy': True}
        return {'busy': False}
    if operation in ('backup_status', 'backup'):
        from workbench_maintenance import backup_status, create_backup
        return backup_status(store) if operation == 'backup_status' else create_backup(store, request.get('panelRoot'))
    if operation == 'progress':
        store.progress(request['id'], request['attempt'], request['stage'], request.get('reason', ''))
        return {'ok': True}
    if operation == 'finish':
        store.finish(request['id'], request['attempt'], request['state'], request.get('stage', ''),
                     request.get('reason', ''), request.get('retryable', False))
        return {'ok': True}
    if operation == 'bind_task':
        store.bind_task(request['id'], request.get('executor'), request.get('account'))
        return {'ok': True}
    if operation == 'accounts':
        return store.accounts()
    if operation == 'account_details':
        from workbench_forwarding import details
        return {**store.account_details(request['id']), 'forwarding': details(store, request['id'])}
    if operation == 'families':
        rows = store.families()
        with store.connection() as db:
            for row in rows:
                commerce = db.execute('SELECT * FROM family_commerce WHERE family_id=?', (row['id'],)).fetchone()
                row['commerce'] = dict(commerce) if commerce else None
        return rows
    if operation == 'family_task':
        return store.family_task(request['id'])
    if operation == 'begin_operation':
        return store.begin_operation(request['id'], request['step'])
    if operation == 'finish_operation':
        store.finish_operation(request['id'], request['step'], request['result'])
        return {'ok': True}
    if operation == 'import_accounts':
        for row in request['accounts']:
            store.account(row['id'], row['email'], row.get('password', ''), row.get('region', ''),
                          row['device_dir'], row.get('metadata'), row.get('created_at'))
            executor = row.get('metadata', {}).get('registrationTask')
            if executor:
                with store.transaction() as db:
                    db.execute('UPDATE tasks SET account_id=? WHERE executor_id=? AND account_id IS NULL', (row['id'], executor))
        return {'ok': True}
    if operation == 'catalog':
        profile = store.profile()
        query = request['query']
        if query.get('action') not in ('countries', 'phoneOffers', 'mailboxOffers', 'displayRate', 'displayCatalog'):
            raise ValueError('read_only_catalog_required')
        return provider_call(profile['resources'], **query)
    raise ValueError('unknown_operation')


def main():
    # Go sends UTF-8 JSON regardless of the Windows console code page.
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    args = parser.parse_args()
    try:
        request = json.loads(sys.stdin.read(2 << 20))
        result = dispatch(Store(args.root), request)
        print(json.dumps({'ok': True, 'data': result}, ensure_ascii=False))
    except (ValueError, ResourceError) as error:
        code = str(error)
        if not re.fullmatch(r'[a-zA-Z_0-9]{1,100}', code):
            code = 'workbench_data_invalid'
        print(json.dumps({'ok': False, 'error': code}))
        return 1
    except Exception:
        # SQLite paths and upstream receipts can include private account data.
        print(json.dumps({'ok': False, 'error': 'workbench_storage_unavailable'}))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
