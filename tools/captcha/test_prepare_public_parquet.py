from io import BytesIO
from pathlib import Path
import tempfile
import unittest

from PIL import Image
from prepare_public_parquet import validate_rows


def image_bytes():
    data = BytesIO()
    Image.new('RGB', (16, 8), 'white').save(data, format='PNG')
    return data.getvalue()


class PublicParquetTests(unittest.TestCase):
    def test_validates_image_text_and_uppercases_seven_character_labels(self):
        rows = [{'image': {'bytes': image_bytes(), 'path': 'sample.png'}, 'text': 'aB3dE7x'}]
        samples = validate_rows(rows, 1, 'train')
        self.assertEqual(samples[0]['label'], 'AB3DE7X')
        with self.assertRaisesRegex(ValueError, 'row_count'):
            validate_rows(rows, 2, 'train')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            validate_rows(rows * 2, 2, 'train')


if __name__ == '__main__':
    unittest.main()
