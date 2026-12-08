import hashlib
import io
import os
import random
import tempfile
import unittest
import zipfile

from cdse import verify
from cdse.verify import VerificationError, verify_safe_dir, verify_zip

L1C_BANDS = ['B01', 'B02', 'B03', 'B04', 'B05', 'B06', 'B07', 'B08', 'B8A', 'B09', 'B10', 'B11', 'B12']


def make_safe_files(name='S2A_MSIL1C_TEST1', level='MSIL1C'):
    """Files of a minimal but complete fake product, relative to the .SAFE folder."""
    rng = random.Random(name)
    files = {f'MTD_{level}.xml': b'<metadata/>', 'INSPIRE.xml': b'<inspire/>'}
    granule = 'GRANULE/L1C_T32UQD_A000001_20240101T100000'
    files[f'{granule}/MTD_TL.xml'] = b'<tile/>'
    for b in L1C_BANDS:
        files[f'{granule}/IMG_DATA/T32UQD_20240101T100000_{b}.jp2'] = rng.getrandbits(8 * 20000).to_bytes(20000, 'little')
    return files


def make_manifest(files, size_override=None, md5_override=None):
    objs = []
    for i, (rel, data) in enumerate(files.items()):
        size = (size_override or {}).get(rel, len(data))
        md5 = (md5_override or {}).get(rel, hashlib.md5(data).hexdigest())
        objs.append(f'<dataObject ID="o{i}"><byteStream mimeType="x" size="{size}">'
                    f'<fileLocation locatorType="URL" href="./{rel}"/>'
                    f'<checksum checksumName="MD5">{md5}</checksum></byteStream></dataObject>')
    return ('<?xml version="1.0"?><xfdu:XFDU xmlns:xfdu="urn:ccsds:schema:xfdu:1">'
            f'<dataObjectSection>{"".join(objs)}</dataObjectSection></xfdu:XFDU>').encode()


def make_safe_zip(name='S2A_MSIL1C_TEST1', level='MSIL1C', drop=(), manifest_files=None,
                  extra_manifest=None, **manifest_kw) -> bytes:
    files = make_safe_files(name, level)
    manifest = make_manifest(manifest_files or files, **manifest_kw)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED) as zf:
        zf.writestr(f'{name}.SAFE/', b'')
        zf.writestr(f'{name}.SAFE/manifest.safe', extra_manifest or manifest)
        for rel, data in files.items():
            if rel not in drop:
                zf.writestr(f'{name}.SAFE/{rel}', data)
    return buf.getvalue()


class VerifyZipTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, data, fn='S2A_MSIL1C_TEST1.zip'):
        path = os.path.join(self.tmp.name, fn)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def test_valid_product(self):
        self.assertEqual(verify_zip(self.write(make_safe_zip()), expected_name='S2A_MSIL1C_TEST1'), [])

    def test_not_a_zip(self):
        with self.assertRaisesRegex(VerificationError, 'corrupt'):
            verify_zip(self.write(os.urandom(5000)))

    def test_truncated_zip(self):
        with self.assertRaises(VerificationError):
            verify_zip(self.write(make_safe_zip()[:-5000]))

    def test_crc_error(self):
        data = bytearray(make_safe_zip())
        band = make_safe_files()['GRANULE/L1C_T32UQD_A000001_20240101T100000/IMG_DATA/T32UQD_20240101T100000_B04.jp2']
        pos = bytes(data).index(band[:64]) + 1000
        data[pos] ^= 0xFF  # flip one byte of stored data: same size, wrong CRC
        with self.assertRaisesRegex(VerificationError, 'corrupt'):
            verify_zip(self.write(bytes(data)), check_safe=False)

    def test_missing_file_in_manifest(self):
        with self.assertRaisesRegex(VerificationError, 'missing file'):
            verify_zip(self.write(make_safe_zip(drop=['INSPIRE.xml'])))

    def test_missing_band(self):
        files = make_safe_files()
        rel = next(r for r in files if r.endswith('_B10.jp2'))
        del files[rel]
        data = make_safe_zip(drop=[rel], manifest_files=files)
        with self.assertRaisesRegex(VerificationError, 'missing band'):
            verify_zip(self.write(data))

    def test_manifest_checksum_mismatch(self):
        data = make_safe_zip(md5_override={'INSPIRE.xml': '0' * 32})
        with self.assertRaisesRegex(VerificationError, 'checksum mismatch'):
            verify_zip(self.write(data))

    def test_wrong_product_name(self):
        with self.assertRaisesRegex(VerificationError, 'expected'):
            verify_zip(self.write(make_safe_zip()), expected_name='S2A_MSIL1C_OTHER')

    def test_no_manifest(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('S2A_MSIL1C_TEST1.SAFE/MTD_MSIL1C.xml', b'x')
        with self.assertRaisesRegex(VerificationError, 'manifest.safe not found'):
            verify_zip(self.write(buf.getvalue()))

    def test_legacy_manifest_with_bogus_sizes_is_ignored(self):
        files = make_safe_files()
        data = make_safe_zip(size_override={r: 708 for r in files})
        warnings = verify_zip(self.write(data))
        self.assertTrue(warnings and 'manifest ignored' in warnings[0])

    def test_legacy_manifest_of_other_level_is_ignored(self):
        name = 'S2A_MSIL2A_TEST1'
        files = make_safe_files(name, 'MSIL2A')
        # L2A has no B10; the manifest is the one of the L1C input product
        l1c = make_safe_files(name, 'MSIL1C')
        data = make_safe_zip(name, 'MSIL2A', manifest_files=l1c)
        self.assertTrue(verify_zip(self.write(data, name + '.zip')))
        self.assertIn('MTD_MSIL2A.xml', files)


class VerifySafeDirTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with zipfile.ZipFile(io.BytesIO(make_safe_zip())) as zf:
            zf.extractall(self.tmp.name)
        self.safe = os.path.join(self.tmp.name, 'S2A_MSIL1C_TEST1.SAFE')

    def test_complete(self):
        self.assertEqual(verify_safe_dir(self.safe), [])

    def test_missing_file(self):
        os.remove(os.path.join(self.safe, 'INSPIRE.xml'))
        with self.assertRaisesRegex(VerificationError, 'missing file'):
            verify_safe_dir(self.safe)

    def test_modified_file(self):
        with open(os.path.join(self.safe, 'INSPIRE.xml'), 'r+b') as f:
            f.write(b'X')
        with self.assertRaisesRegex(VerificationError, 'checksum mismatch'):
            verify_safe_dir(self.safe)
        verify_safe_dir(self.safe, check_hashes=False)  # --fast only checks names and sizes

    def test_cli_delete(self):
        bad = os.path.join(self.tmp.name, 'S2A_MSIL1C_BAD.zip')
        with open(bad, 'wb') as f:
            f.write(b'not a zip')
        with self.assertRaises(SystemExit) as cm:
            verify.main([self.tmp.name, '--delete'])
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse(os.path.exists(bad))
        self.assertTrue(os.path.isdir(self.safe))  # the good product is kept


if __name__ == '__main__':
    unittest.main()
