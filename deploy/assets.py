"""Portable release assets. Extraction never writes outside a fresh staging tree."""
import hashlib
import json
import re
import stat
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ASSET = 'foxoe-frontend.zip'
MANIFEST = 'foxoe-build.json'
MAX_DOWNLOAD = 64 * 1024 * 1024
MAX_UNPACKED = 256 * 1024 * 1024
MAX_FILES = 5000


class AssetError(ValueError):
    """Internal error codes are translated at the deployment boundary."""


def allowed(name):
    """Accept only normalized relative paths and file types in the public asset contract."""
    path = PurePosixPath(name)
    return (not path.is_absolute() and '\\' not in name and str(path) == name
            and all(part not in ('.', '..') and not part.startswith('.') for part in path.parts)
            and ((name.startswith('dist/') and (path.suffix in ('.html', '.js', '.css', '.svg', '.png', '.ico', '.jpg', '.jpeg', '.webp', '.woff', '.woff2')
                                               or name in ('dist/LICENSE', 'dist/THIRD_PARTY_NOTICES.txt')))
                 or (name.startswith('extension/') and path.suffix in ('.js', '.json', '.css', '.html', '.png'))
                 or re.fullmatch(r'foxoe/assets/icons/[a-z0-9-]+\.png', name)))


def unique(items):
    """Build a JSON object while rejecting duplicate keys that could hide manifest entries."""
    result = {}
    for key, value in items:
        if key in result:
            raise AssetError('invalid')
        result[key] = value
    return result


def asset_metadata(release):
    """Require one published asset with a bounded size, HTTPS GitHub URL and SHA-256."""
    if not isinstance(release, dict) or not isinstance(release.get('assets'), list):
        raise AssetError('invalid')
    if any(not isinstance(item, dict) for item in release['assets']):
        raise AssetError('invalid')
    matches = [item for item in release['assets'] if item.get('name') == ASSET]
    if len(matches) != 1:
        raise AssetError('missing')
    asset = matches[0]
    digest = asset.get('digest', '')
    if not isinstance(digest, str) or not isinstance(asset.get('browser_download_url'), str):
        raise AssetError('invalid')
    try:
        url = urllib.parse.urlsplit(asset['browser_download_url'])
        port = url.port
    except ValueError as error:
        raise AssetError('invalid') from error
    if (not re.fullmatch(r'sha256:[a-f0-9]{64}', digest)
            or type(asset.get('size')) is not int or not 0 < asset['size'] <= MAX_DOWNLOAD
            or url.scheme != 'https' or url.hostname != 'github.com' or url.username
            or url.password or port not in (None, 443) or url.fragment):
        raise AssetError('invalid')
    return asset


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    """Allow asset redirects only while the transport remains HTTPS."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Reject a redirect that would downgrade an asset download to cleartext HTTP."""
        if urllib.parse.urlsplit(newurl).scheme != 'https':
            raise AssetError('invalid')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(release, destination):
    """Exclusively create and verify an asset download, deleting only its own partial file."""
    asset = asset_metadata(release)
    digest = hashlib.sha256()
    size = 0
    created = False
    try:
        opener = urllib.request.build_opener(HTTPSRedirect())
        with opener.open(asset['browser_download_url'], timeout=60) as response, destination.open('xb') as output:
            created = True
            while chunk := response.read(128 * 1024):
                size += len(chunk)
                if size > asset['size']:
                    raise AssetError('invalid')
                digest.update(chunk)
                output.write(chunk)
        if size != asset['size'] or 'sha256:' + digest.hexdigest() != asset['digest']:
            raise AssetError('invalid')
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def validate_files(files, manifest, commit, version):
    """Bind the complete file set and extension fingerprint to the expected release.

    Every file must be allowlisted and hash-matched; the generated extension
    markers must describe the same source bytes bundled in the archive.
    """
    if (not isinstance(manifest, dict) or manifest.get('schema') != 1
            or manifest.get('commit') != commit or manifest.get('version') != version
            or not isinstance(manifest.get('files'), dict)
            or set(manifest['files']) != set(files)):
        raise AssetError('invalid')
    required = {'dist/index.html', 'dist/LICENSE', 'dist/THIRD_PARTY_NOTICES.txt',
                'dist/heroicons.svg', 'extension/manifest.json', 'extension/background.js',
                'extension/build.json', 'extension/build.js', 'extension/build-content.js',
                'foxoe/assets/icons/foxoe.png', 'foxoe/assets/icons/home.png'}
    if not required <= files.keys():
        raise AssetError('invalid')
    for name, data in files.items():
        if not allowed(name) or hashlib.sha256(data).hexdigest() != manifest['files'][name]:
            raise AssetError('invalid')
    fingerprint = hashlib.sha256()
    for name in sorted(files):
        if name.startswith('extension/'):
            relative = name.removeprefix('extension/')
            if relative not in ('build.js', 'build.json', 'build-content.js'):
                fingerprint.update((relative + '\0').encode())
                fingerprint.update(files[name])
    build = fingerprint.hexdigest()
    if (json.loads(files['extension/build.json']) != {'build': build}
            or files['extension/build.js'] != f'export const BUILD = "{build}";\n'.encode()
            or files['extension/build-content.js'] != f'globalThis.__foxoeBuild = "{build}";\n'.encode()):
        raise AssetError('invalid')


def unpack(archive, destination, commit, version):
    """Validate every entry before creating the destination."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            entries = bundle.infolist()
            if len(entries) > MAX_FILES or sum(i.file_size for i in entries) > MAX_UNPACKED:
                raise AssetError('invalid')
            if len({i.filename for i in entries}) != len(entries):
                raise AssetError('invalid')
            for item in entries:
                mode = item.external_attr >> 16
                if (item.is_dir() or item.flag_bits & 1
                        or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                        or (item.filename != MANIFEST and not allowed(item.filename))):
                    raise AssetError('invalid')
            manifest = json.loads(bundle.read(MANIFEST), object_pairs_hook=unique)
            files = {i.filename: bundle.read(i) for i in entries if i.filename != MANIFEST}
        validate_files(files, manifest, commit, version)
    except (KeyError, TypeError, ValueError, zipfile.BadZipFile, UnicodeError, NotImplementedError, RuntimeError) as error:
        raise AssetError('invalid') from error
    destination.mkdir()
    for name, data in files.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def validate_source(staged, source):
    """Bind portable artifacts to the fetched extension source and icon catalog."""
    try:
        catalog = json.loads((source / 'foxoe/icon_catalog.json').read_text())
        required = {'foxoe', *catalog}
        actual = {path.stem for path in (staged / 'foxoe/assets/icons').iterdir()}
        if actual != required:
            raise AssetError('invalid')
        generated = {'build.js', 'build.json', 'build-content.js'}
        expected = {}
        for path in (source / 'extension').rglob('*'):
            name = path.relative_to(source / 'extension').as_posix()
            if path.name == '.DS_Store':
                continue
            if path.is_symlink():
                raise AssetError('invalid')
            if path.is_file() and name not in generated and not name.startswith('icons/'):
                expected[name] = path.read_bytes()
        actual = {path.relative_to(staged / 'extension').as_posix(): path.read_bytes()
                  for path in (staged / 'extension').rglob('*') if path.is_file()
                  and path.name not in generated
                  and not path.relative_to(staged / 'extension').as_posix().startswith('icons/')}
        if not expected or actual != expected:
            raise AssetError('invalid')
        for size in (16, 32, 48, 128):
            if not (staged / f'extension/icons/foxoe-{size}.png').is_file():
                raise AssetError('invalid')
    except (OSError, ValueError, TypeError) as error:
        raise AssetError('invalid') from error
