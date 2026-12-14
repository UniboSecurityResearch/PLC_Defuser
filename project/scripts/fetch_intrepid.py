#!/usr/bin/env python3
"""Download the native library of the Intrepid model checker.

The library ``_api.so`` (CPython 3.9, Linux x86-64) used by the intrepyd back
end is the one of intrepyd 0.11.0, the last release whose sdist on PyPI
carries the Linux build. It is
distributed under the BSD 3-Clause license (Copyright (c) 2016, Roberto
Bruttomesso) and links Z3 (MIT): see libs/linux/LICENSE.intrepyd and
libs/linux/CREDITS.intrepyd.md.

    python3 scripts/fetch_intrepid.py [destination]   # default: libs/linux/_api.so

Both the archive and the extracted library are checked against their SHA-256.
"""
import hashlib
import os
import sys
import tarfile
import tempfile
import urllib.request

URL = ('https://files.pythonhosted.org/packages/6c/f0/'
       'fc778ee7c8d7a9dd9a266c44fcffa05a5ae201d4dbf348a5e620560ae59f/intrepyd-0.11.0.tar.gz')
ARCHIVE_SHA256 = '73f7d71269c59be251254c0ddfba812e46ecec3f8c00956f868e00796b7b3f06'
MEMBER = 'intrepyd-0.11.0/libs/linux64/_api.so'
LIBRARY_SHA256 = '22ccea148d63959fa1f7aed191d8b3830fc39e25caed35a65a37755b50c412df'
DEFAULT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'libs', 'linux', '_api.so')


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def fetch(dest=DEFAULT):
    if os.path.exists(dest) and sha256(dest) == LIBRARY_SHA256:
        print('%s is already the Intrepid library of intrepyd 0.11.0' % dest)
        return dest
    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, 'intrepyd-0.11.0.tar.gz')
        print('downloading %s' % URL)
        urllib.request.urlretrieve(URL, archive)
        if sha256(archive) != ARCHIVE_SHA256:
            raise SystemExit('checksum mismatch for the downloaded archive')
        with tarfile.open(archive) as tar:
            src = tar.extractfile(tar.getmember(MEMBER))
            part = os.path.join(tmp, '_api.so')
            with open(part, 'wb') as out:
                out.write(src.read())
        if sha256(part) != LIBRARY_SHA256:
            raise SystemExit('checksum mismatch for %s' % MEMBER)
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        with open(part, 'rb') as i, open(dest, 'wb') as o:
            o.write(i.read())
        os.chmod(dest, 0o755)
    print('written %s' % dest)
    return dest


if __name__ == '__main__':
    fetch(sys.argv[1] if len(sys.argv) > 1 else DEFAULT)
