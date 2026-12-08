"""Integrity and completeness checks for Sentinel-2 products (.zip archives or .SAFE folders).

A product passes only if
  * (zip) every archive member can be decompressed and matches its CRC-32,
  * it contains exactly one '<name>.SAFE' folder with a 'manifest.safe',
  * every file listed in the manifest is present, has the listed size and
    (when the manifest gives one) the listed checksum,
  * the product metadata (MTD_MSIL1C.xml / MTD_MSIL2A.xml) and the image bands
    expected for the processing level are present.
"""
import argparse
import hashlib
import os
import posixpath
import re
import shutil
import sys
import zipfile
import zlib
import xml.etree.ElementTree as ET

CHUNK_SIZE = 1024 * 1024

# Bands that every complete product must contain (L2A has no B10).
REQUIRED_BANDS = {
    'MSIL1C': {'B01', 'B02', 'B03', 'B04', 'B05', 'B06', 'B07', 'B08', 'B8A', 'B09', 'B10', 'B11', 'B12'},
    'MSIL2A': {'B01', 'B02', 'B03', 'B04', 'B05', 'B06', 'B07', 'B08', 'B8A', 'B09', 'B11', 'B12'},
}
BAND_RE = re.compile(r'_(B\d[\dA])(?:_\d+m)?\.jp2$', re.IGNORECASE)

# manifest checksumName -> hashlib name
HASHES = {'MD5': 'md5', 'SHA1': 'sha1', 'SHA256': 'sha256', 'SHA512': 'sha512',
          'SHA3256': 'sha3_256', 'SHA3512': 'sha3_512'}


class VerificationError(Exception):
    pass


def _local(tag):
    return tag.rsplit('}', 1)[-1]


def parse_manifest(data: bytes) -> dict:
    """Return {relative path: (size or None, hash name or None, hex digest or None)}
    for every file listed in a SAFE manifest."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise VerificationError(f"manifest.safe is not valid XML: {e}")
    entries = {}
    for bs in root.iter():
        if _local(bs.tag) != 'byteStream':
            continue
        size = bs.get('size')
        href = algo = digest = None
        for child in bs:
            tag = _local(child.tag)
            if tag == 'fileLocation':
                href = child.get('href')
            elif tag == 'checksum' and child.text:
                algo = HASHES.get(re.sub(r'[^A-Z0-9]', '', (child.get('checksumName') or '').upper()))
                digest = child.text.strip().lower()
        if not href:
            continue
        rel = posixpath.normpath(href.replace('\\', '/')).lstrip('/')
        if rel.startswith('..'):
            raise VerificationError(f"manifest.safe references a file outside the product: {href}")
        entries[rel] = (int(size) if size and size.isdigit() else None,
                        algo if digest else None, digest if algo else None)
    if not entries:
        raise VerificationError("manifest.safe lists no files")
    return entries


def _check_structure(safe_name, files):
    """Check product metadata and image bands; `files` are paths relative to the .SAFE folder."""
    level = next((lvl for lvl in REQUIRED_BANDS if lvl in safe_name.upper()), None)
    if level is None:
        return  # unknown product type: rely on the manifest alone
    mtd = f'MTD_{level}.xml'
    if mtd not in files:
        raise VerificationError(f"missing product metadata {mtd}")
    granules = {f.split('/')[1] for f in files if f.startswith('GRANULE/') and f.count('/') >= 2}
    if not granules:
        raise VerificationError("no GRANULE folder")
    bands = {m.group(1).upper() for f in files if '/IMG_DATA/' in f
             for m in [BAND_RE.search(f)] if m}
    missing = REQUIRED_BANDS[level] - bands
    if missing:
        raise VerificationError(f"missing band(s): {', '.join(sorted(missing))}")


def _manifest_problem(safe_name, manifest, sizes):
    """Return why a manifest cannot be trusted as a whole, or None.

    Some legacy products (e.g. early L2A from 2017/2018) ship a manifest copied from
    the L1C input or with bogus sizes for every file. Such systematic disagreement is a
    manifest defect, not data damage (which affects a few files), so those manifests
    are ignored and the product is judged on its CRCs, metadata and bands instead."""
    name = safe_name.upper()
    for level in REQUIRED_BANDS:
        if level not in name and f'MTD_{level}.xml' in manifest:
            return f"manifest describes a {level} product"
    present = [r for r, (size, _, _) in manifest.items() if r in sizes and size is not None]
    wrong = sum(sizes[r] != manifest[r][0] for r in present)
    if len(present) >= 10 and wrong > len(present) // 2:
        return f"manifest sizes are wrong for {wrong} of {len(present)} files"
    return None


def _check_manifest_listing(manifest, sizes):
    """`sizes`: {relative path: size} of the files actually present."""
    for rel, (size, _, _) in manifest.items():
        if rel not in sizes:
            raise VerificationError(f"missing file listed in manifest: {rel}")
        if size is not None and sizes[rel] != size:
            raise VerificationError(f"wrong size for {rel}: {sizes[rel]} instead of {size} bytes")


def _load_manifest(safe_name, data, sizes, warnings):
    """Parse and check the manifest; returns it, or None if it is unusable (see above)."""
    manifest = parse_manifest(data)
    problem = _manifest_problem(safe_name, manifest, sizes)
    if problem:
        warnings.append(f"{problem}; manifest ignored")
        return None
    _check_manifest_listing(manifest, sizes)
    return manifest


def _read_and_hash(fileobj, algo, stop_event):
    h = hashlib.new(algo) if algo else None
    while True:
        if stop_event is not None and stop_event.is_set():
            raise KeyboardInterrupt
        chunk = fileobj.read(CHUNK_SIZE)
        if not chunk:
            break
        if h:
            h.update(chunk)
    return h.hexdigest() if h else None


def verify_zip(path, expected_name=None, check_safe=True, stop_event=None):
    """Verify a downloaded product archive. Raises VerificationError if it is corrupt
    or incomplete, otherwise returns a (usually empty) list of warnings.
    `expected_name` is the product name without extension."""
    warnings = []
    try:
        with zipfile.ZipFile(path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if not infos:
                raise VerificationError("archive is empty")
            manifest = None
            sizes = {}
            if check_safe:
                roots = {i.filename.split('/')[0] for i in zf.infolist()}
                if len(roots) != 1 or not next(iter(roots)).upper().endswith('.SAFE'):
                    raise VerificationError(f"expected a single .SAFE folder, found: {sorted(roots)[:5]}")
                safe_name = roots.pop()
                if expected_name and safe_name.split('.')[0] != expected_name:
                    raise VerificationError(f"archive contains {safe_name}, expected {expected_name}.SAFE")
                prefix = safe_name + '/'
                sizes = {i.filename[len(prefix):]: i.file_size for i in infos}
                if 'manifest.safe' not in sizes:
                    raise VerificationError("manifest.safe not found")
                manifest = _load_manifest(safe_name, zf.read(prefix + 'manifest.safe'), sizes, warnings)
                _check_structure(safe_name, sizes)

            # Decompress every member: zipfile checks each CRC-32 and the sizes; the
            # manifest checksums are verified on the way.
            for info in infos:
                rel = info.filename.split('/', 1)[-1]
                _, algo, digest = manifest.get(rel, (None, None, None)) if manifest else (None, None, None)
                with zf.open(info) as f:
                    got = _read_and_hash(f, algo, stop_event)
                if digest and got != digest:
                    raise VerificationError(f"checksum mismatch for {rel}")
        return warnings
    except VerificationError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError, ValueError) as e:
        raise VerificationError(f"corrupt archive: {e}")


def verify_safe_dir(path, check_hashes=True, stop_event=None):
    """Verify an extracted '<name>.SAFE' folder against its manifest. Raises
    VerificationError if it is incomplete, otherwise returns a list of warnings."""
    warnings = []
    safe_name = os.path.basename(os.path.normpath(path))
    manifest_path = os.path.join(path, 'manifest.safe')
    if not os.path.isfile(manifest_path):
        raise VerificationError("manifest.safe not found")
    sizes = {}
    for dirpath, _, filenames in os.walk(path):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            sizes[os.path.relpath(full, path).replace(os.sep, '/')] = os.path.getsize(full)
    with open(manifest_path, 'rb') as f:
        manifest = _load_manifest(safe_name, f.read(), sizes, warnings)
    _check_structure(safe_name, sizes)
    if check_hashes and manifest:
        for rel, (_, algo, digest) in manifest.items():
            if not digest:
                continue
            with open(os.path.join(path, *rel.split('/')), 'rb') as f:
                if _read_and_hash(f, algo, stop_event) != digest:
                    raise VerificationError(f"checksum mismatch for {rel}")
    return warnings


def verify_product(path, **kwargs):
    """Verify a product given as a .zip archive or an extracted .SAFE folder."""
    if os.path.isdir(path):
        kwargs.pop('expected_name', None)
        kwargs.pop('check_safe', None)
        return verify_safe_dir(path, **kwargs)
    return verify_zip(path, **kwargs)


# ---------------------------------------------------------------------------
# cdse-verify command
# ---------------------------------------------------------------------------
def _find_products(paths):
    for p in paths:
        if os.path.isdir(p) and not p.rstrip('/\\').upper().endswith('.SAFE'):
            for entry in sorted(os.listdir(p)):
                full = os.path.join(p, entry)
                if (entry.lower().endswith('.zip') and os.path.isfile(full)) or \
                        (entry.upper().endswith('.SAFE') and os.path.isdir(full)):
                    yield full
        else:
            yield p


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='cdse-verify',
        description='Check that Sentinel-2 .zip archives / .SAFE folders are intact and complete.')
    parser.add_argument('paths', nargs='+',
                        help='.zip files, .SAFE folders, or directories containing them')
    parser.add_argument('--delete', action='store_true',
                        help='Delete every corrupt or incomplete product (.zip file or whole .SAFE folder), '
                             'so that cdse-download fetches it again')
    parser.add_argument('--fast', action='store_true',
                        help='.SAFE folders only: check file list and sizes but skip checksums')
    args = parser.parse_args(argv)

    bad = 0
    products = list(_find_products(args.paths))
    if not products:
        sys.exit('No .zip or .SAFE products found')
    for i, path in enumerate(products, 1):
        try:
            if os.path.isdir(path):
                warnings = verify_safe_dir(path, check_hashes=not args.fast)
            else:
                warnings = verify_zip(path)
            note = f" (warning: {'; '.join(warnings)})" if warnings else ''
            print(f'OK      {i} / {len(products)} : {path}{note}', flush=True)
        except VerificationError as e:
            bad += 1
            action = ''
            if args.delete:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                action = ' -> deleted'
            print(f'BAD     {i} / {len(products)} : {path}: {e}{action}', flush=True)
    print(f'{len(products) - bad} OK, {bad} corrupt or incomplete')
    if bad:
        sys.exit(1)


if __name__ == '__main__':
    main()
