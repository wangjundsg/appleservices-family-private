"""One SQL filter for page data, totals, and frozen cross-page selection."""
import json
import re


def query(store, options):
    page, size = int(options.get('page', 1)), int(options.get('size', 20))
    if page < 1 or size not in (10, 20, 30, 50, 100):
        raise ValueError('invalid_account_page')
    where = ["COALESCE(json_extract(a.metadata,'$.archived'),0)=0"]
    args = []
    filters = {
        'accountState': {k: "COALESCE(json_extract(a.metadata,'$.accountState'),'normal')='"+k+"'" for k in ('normal','disabled')},
        'region': {'US': "a.region='US'", 'CN': "a.region='CN'", 'other': "a.region NOT IN ('','US','CN')", 'unknown': "a.region=''"},
        'activation': {k: "COALESCE(json_extract(a.metadata,'$.activationResult'),'needs_review')='"+k+"'" for k in ('activated','inactive','failed','needs_review')},
        'family': {k: "COALESCE(json_extract(a.metadata,'$.familyRole'),'none')='"+k+"'" for k in ('none','organizer','member')},
        'handoff': {'none': 'h.account_id IS NULL', 'imported': "h.state='imported'", 'failed': "h.state='failed'", 'needs_review': "h.state IN ('pending','needs_review')"},
    }
    filters['activation']['inactive'] = "COALESCE(json_extract(a.metadata,'$.activationResult'),'inactive') IN ('inactive','needs_review')"
    filters['handoff']['none'] = "(h.account_id IS NULL OR h.state IN ('pending','needs_review'))"
    for key, choices in filters.items():
        value = options.get(key, '')
        if value:
            if value not in choices:
                raise ValueError('invalid_account_filter')
            where.append(choices[value])
    search = str(options.get('q', '')).strip().lower()
    if len(search) > 100000:
        raise ValueError('invalid_account_search')
    tokens = [s for s in re.split(r'[\s,;\uFF0C\uFF1B]+', search) if s]
    if len(tokens) > 1:
        if len(tokens) > 1000 or any('@' not in s for s in tokens):
            raise ValueError('invalid_account_search')
        where.append('a.email COLLATE NOCASE IN ('+','.join('?' for _ in tokens)+')')
        args += tokens
    elif search:
        where.append("(instr(lower(a.email),?)>0 OR instr(COALESCE(json_extract(a.metadata,'$.phone'),''),?)>0)")
        args += [search, search]
    source = ' FROM accounts a LEFT JOIN mail_handoffs h ON h.account_id=a.id WHERE '+' AND '.join(where)
    order = ' ORDER BY a.created_at DESC,a.id'
    with store.connection() as db:
        db.execute('BEGIN')
        total = db.execute('SELECT count(*)'+source, args).fetchone()[0]
        pages = max(1, (total+size-1)//size)
        page = min(page, pages)
        if options.get('ids'):
            start, end = int(options.get('from', 1)), int(options.get('to', pages))
            if start < 1 or end < start or end > pages:
                raise ValueError('invalid_account_page')
            ids = [r[0] for r in db.execute('SELECT a.id'+source+order+' LIMIT ? OFFSET ?', args+[(end-start+1)*size, (start-1)*size])]
            return {'ids': ids, 'total': total}
        rows = []
        for r in db.execute('SELECT a.*,h.state AS handoff_state,h.reason AS handoff_reason,h.checked_at AS handoff_checked_at'+source+order+' LIMIT ? OFFSET ?', args+[size, (page-1)*size]):
            rows.append({**dict(r), 'metadata': json.loads(r['metadata'])})
        return {'items': rows, 'page': page, 'size': size, 'total': total, 'pages': pages}
