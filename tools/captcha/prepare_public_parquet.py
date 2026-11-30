"""Validate a public image/text Parquet dataset and materialize fixed OCR splits."""
import argparse
import csv
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re

from PIL import Image


PUBLIC_LABEL = re.compile(r'[A-Za-z0-9]{4,7}')
IMAGE_SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp'}


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_rows(rows, expected, split):
    samples, seen = [], set()
    for index, row in enumerate(rows):
        image, label = row.get('image'), row.get('text')
        if not isinstance(image, dict) or not isinstance(image.get('bytes'), bytes):
            raise ValueError(f'{split}_image_invalid_at_{index}')
        if not isinstance(label, str) or not PUBLIC_LABEL.fullmatch(label):
            raise ValueError(f'{split}_label_invalid_at_{index}')
        data, source_path = image['bytes'], image.get('path', '')
        suffix = Path(source_path).suffix.lower()
        if suffix not in IMAGE_SUFFIXES:
            raise ValueError(f'{split}_image_suffix_invalid_at_{index}')
        try:
            with Image.open(BytesIO(data)) as picture:
                picture.verify()
        except Exception as error:
            raise ValueError(f'{split}_image_decode_invalid_at_{index}') from error
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            raise ValueError(f'{split}_image_duplicate')
        seen.add(digest)
        samples.append({'bytes': data, 'file': f'{split}/{digest}{suffix}',
                        'label': label.upper(), 'sha256': digest})
    if len(samples) != expected:
        raise ValueError(f'{split}_row_count_expected_{expected}_got_{len(samples)}')
    return samples


def load_parquet(path, expected, split):
    import pyarrow.parquet as parquet
    parquet_file = parquet.ParquetFile(path)
    if not {'image', 'text'} <= set(parquet_file.schema_arrow.names):
        raise ValueError(f'{split}_columns_missing')
    return validate_rows(parquet.read_table(path, columns=['image', 'text']).to_pylist(), expected, split)


def prepare(train_parquet, test_parquet, out, train_count=10000, test_count=2000):
    train_parquet, test_parquet = Path(train_parquet).resolve(), Path(test_parquet).resolve()
    if not train_parquet.is_file() or not test_parquet.is_file():
        raise ValueError('parquet_file_missing')
    train = load_parquet(train_parquet, train_count, 'train')
    test = load_parquet(test_parquet, test_count, 'test')
    overlap = {row['sha256'] for row in train} & {row['sha256'] for row in test}
    if overlap:
        raise ValueError('public_split_hash_overlap')
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    for split, rows in [('train', train), ('test', test)]:
        (out / split).mkdir()
        for row in rows:
            (out / row['file']).write_bytes(row['bytes'])
        with (out / f'public-{split}.csv').open('w', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=['file', 'label', 'label_verified', 'sha256', 'status'])
            writer.writeheader()
            writer.writerows({key: value for key, value in {
                'file': row['file'], 'label': row['label'], 'label_verified': 'true',
                'sha256': row['sha256'], 'status': 'accepted'}.items()} for row in rows)
    inventory = {'train_images': len(train), 'test_images': len(test), 'split_hash_overlap': 0,
        'labels_uppercase': True, 'case_sensitive_metrics': False,
        'characters': ''.join(sorted(set(''.join(row['label'] for row in train + test)))),
        'label_lengths': sorted(set(map(len, (row['label'] for row in train + test)))),
        'train_parquet_sha256': file_sha(train_parquet), 'test_parquet_sha256': file_sha(test_parquet)}
    (out / 'inventory.json').write_text(json.dumps(inventory, indent=2), encoding='utf-8')
    return inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--train-parquet', required=True)
    parser.add_argument('--test-parquet', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--train-count', type=int, default=10000)
    parser.add_argument('--test-count', type=int, default=2000)
    args = parser.parse_args()
    print(json.dumps(prepare(args.train_parquet, args.test_parquet, args.out,
                             args.train_count, args.test_count)))


if __name__ == '__main__':
    main()
