"""Import the owner's selected, pinned public sample into the private local pool.

Phone format adapted from MockAddress (MIT); see docs/licenses/mockaddress.txt.
Generated numbers are not verified or SMS-capable contacts.
"""
import argparse
import hashlib
import json
from pathlib import Path

import workbench_billing as billing
from workbench_store import Store, encode

SOURCE = 'https://github.com/hotbob011/real-random-taxfree-address'
COMMIT = '06dc76d8486db0cd1e5e7c5e9d263903b329aaa2'
SHA256 = '8b95aeb09a124a7a79aff34967d0ea1559ea08fe42f1239520ca441ad78be4dc'
AREA_CODES = {'AK': ('907',), 'DE': ('302',), 'MT': ('406',), 'OR': ('503', '541', '458', '971')}


def build_templates(pack):
    if not isinstance(pack, dict) or not isinstance(pack.get('byState'), dict):
        raise ValueError('billing_template_format_invalid')
    addresses = {}
    for state, rows in pack['byState'].items():
        if state not in AREA_CODES or not isinstance(rows, list):
            raise ValueError('billing_template_state_invalid')
        for row in rows:
            if not isinstance(row, dict) or row.get('stateCode') != state:
                raise ValueError('billing_template_row_invalid')
            fields = [row.get(k) for k in ('street', 'city', 'stateCode', 'zip')]
            if any(not isinstance(v, str) or any(c in v for c in '|\r\n') for v in fields):
                raise ValueError('billing_template_row_invalid')
            fields = [billing.normalize(v) for v in fields]
            key = encode([fields[0].casefold(), fields[1].casefold(), state, fields[3]])
            addresses.setdefault(key, fields)
    phones, lines = set(), []
    for key, fields in sorted(addresses.items()):
        # Stable across reimports: a bound address never gets a replacement phone.
        seed = int(hashlib.sha256((COMMIT + key).encode()).hexdigest(), 16)
        areas = AREA_CODES[fields[2]]
        phone = f'{areas[seed % len(areas)]}{200 + (seed // 7) % 800:03d}{1000 + (seed // 5600) % 9000:04d}'
        if phone in phones:
            raise ValueError('billing_template_phone_collision')
        phones.add(phone)
        lines.append('|'.join(fields + [phone]))
    return '\n'.join(lines)


def import_pack(store, path):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError('billing_template_checksum_mismatch')
    return billing.import_profiles(store, build_templates(json.loads(raw)), provenance={
        'source': SOURCE, 'commit': COMMIT, 'sha256': SHA256,
        'demoAddress': True, 'generatedPhone': True,
    })


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--pack', required=True)
    args = parser.parse_args()
    print(json.dumps(import_pack(Store(args.root), args.pack)))
