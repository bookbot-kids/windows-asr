#!/usr/bin/env python3
"""Portable, streaming file splitting and checksum-verified reconstruction.

Python 3.8+, standard library only. Run with --help for examples/options.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

MIB = 1024 * 1024
BUFFER = MIB
MAX_PART_SIZE = 95 * MIB


def safe_name(name):
    """Accept one portable filename, never a path from a manifest."""
    if (not isinstance(name, str) or not name or name in ('.', '..')
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or name.endswith((' ', '.'))
            or name.split('.')[0].upper() in
            {'CON', 'PRN', 'AUX', 'NUL', *('COM%d' % i for i in range(1, 10)),
             *('LPT%d' % i for i in range(1, 10))}):
        raise ValueError('Unsafe or non-portable filename: %r' % name)
    return name


def digest_valid(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def split_file(source, destination=None, part_size=48 * MIB):
    source = Path(source).resolve(strict=True)
    safe_name(source.name)
    if not source.is_file():
        raise ValueError('Source must be a regular file')
    if type(part_size) is not int or not 1 <= part_size <= MAX_PART_SIZE:
        raise ValueError('Part size must be between 1 byte and 95 MiB')
    destination = Path(destination) if destination else source.with_name(source.name + '.parts')
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Parts directory already exists: %s. Use a new --output-dir.' % destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.split-', dir=str(destination.parent)))
    total_hash = hashlib.sha256()
    total = 0
    parts = []
    try:
        with source.open('rb') as src:
            initial = os.fstat(src.fileno())
            while True:
                block = src.read(min(BUFFER, part_size))
                if not block:
                    break
                name = 'part-%06d.bin' % (len(parts) + 1)
                size = 0
                part_hash = hashlib.sha256()
                with (staging / name).open('xb') as out:
                    while block:
                        out.write(block)
                        part_hash.update(block)
                        total_hash.update(block)
                        size += len(block)
                        total += len(block)
                        if size == part_size:
                            break
                        block = src.read(min(BUFFER, part_size - size))
                parts.append({'name': name, 'size': size, 'sha256': part_hash.hexdigest()})
            final = os.fstat(src.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns) or total != initial.st_size:
            raise ValueError('Source changed during splitting; retry with a stable file')
        manifest = {'format': 'file-parts-v1', 'filename': source.name, 'size': total,
                    'sha256': total_hash.hexdigest(), 'part_size': part_size, 'parts': parts}
        (staging / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        # Reserve the destination exclusively so another job cannot be overwritten.
        destination.mkdir()
        try:
            for file in staging.iterdir():
                file.rename(destination / file.name)
        except BaseException:
            shutil.rmtree(destination)
            raise
        return destination / 'manifest.json'
    finally:
        shutil.rmtree(staging)


def load_manifest(path):
    path = Path(path)
    if path.is_dir():
        path /= 'manifest.json'
    path = path.resolve(strict=True)
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('format') != 'file-parts-v1':
        raise ValueError('Unsupported manifest format')
    safe_name(data.get('filename'))
    if type(data.get('size')) is not int or data['size'] < 0 or not digest_valid(data.get('sha256')):
        raise ValueError('Invalid file size or SHA-256 in manifest')
    if type(data.get('part_size')) is not int or not 1 <= data['part_size'] <= MAX_PART_SIZE:
        raise ValueError('Invalid part size in manifest')
    parts = data.get('parts')
    if not isinstance(parts, list):
        raise ValueError('Invalid parts list')
    total = 0
    for index, part in enumerate(parts, 1):
        if not isinstance(part, dict) or part.get('name') != 'part-%06d.bin' % index:
            raise ValueError('Invalid part name or order in manifest')
        if (type(part.get('size')) is not int or not 1 <= part['size'] <= data['part_size']
                or not digest_valid(part.get('sha256'))):
            raise ValueError('Invalid part size or checksum')
        if index < len(parts) and part['size'] != data['part_size']:
            raise ValueError('Only the final part can be shorter than part_size')
        total += part['size']
    if total != data['size']:
        raise ValueError('Part sizes do not add up to the original size')
    return path, data


def stream_verified(path, data, output=None):
    total = 0
    full_hash = hashlib.sha256()
    for part in data['parts']:
        file = path.parent / part['name']
        if file.is_symlink() or not file.is_file():
            raise ValueError('Missing or unsafe part: %s' % file)
        part_hash = hashlib.sha256()
        size = 0
        with file.open('rb') as src:
            for block in iter(lambda: src.read(BUFFER), b''):
                size += len(block)
                if size > part['size']:
                    raise ValueError('Size mismatch: %s' % file)
                full_hash.update(block)
                part_hash.update(block)
                if output is not None:
                    output.write(block)
        if size != part['size'] or part_hash.hexdigest() != part['sha256']:
            raise ValueError('Size/checksum mismatch: %s' % file)
        total += size
    if total != data['size'] or full_hash.hexdigest() != data['sha256']:
        raise ValueError('Reconstructed file size/checksum mismatch')


def join_file(manifest, output=None, force=False):
    path, data = load_manifest(manifest)
    target = Path(output) if output else path.parent.parent / data['filename']
    target = target.absolute()
    if target.is_symlink():
        raise ValueError('Refusing to overwrite a symlink')
    if target.exists() and not force:
        raise FileExistsError('Output already exists: %s (use --force to replace)' % target)
    resolved = target.resolve()
    if resolved == path or path.parent in resolved.parents:
        raise ValueError('Output must be outside the parts directory')
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.join-', dir=str(target.parent))
    temporary = Path(temporary)
    reserved = False
    try:
        with os.fdopen(fd, 'wb') as out:
            stream_verified(path, data, out)
            out.flush()
            os.fsync(out.fileno())
        if not force:
            # Reserve only after validation; protects an existing file from races.
            with target.open('xb'):
                pass
            reserved = True
        os.replace(str(temporary), str(target))
        reserved = False
        return target
    finally:
        if temporary.exists():
            temporary.unlink()
        if reserved:
            target.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    split = commands.add_parser('split', help='Split a file into a new parts directory')
    split.add_argument('file', type=Path)
    split.add_argument('--output-dir', type=Path, help='Default: FILE.parts; must not exist')
    split.add_argument('--part-size-mib', type=int, default=48, choices=range(1, 96), metavar='1..95')
    join = commands.add_parser('join', help='Rebuild a file after verifying all checksums')
    join.add_argument('manifest', type=Path, help='Parts directory or manifest.json')
    join.add_argument('--output', type=Path, help='Default: original filename beside parts directory')
    join.add_argument('--force', action='store_true', help='Replace existing output only after verification')
    verify = commands.add_parser('verify', help='Verify parts without writing a joined file')
    verify.add_argument('manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'split':
            print(split_file(args.file, args.output_dir, args.part_size_mib * MIB))
        elif args.command == 'join':
            print(join_file(args.manifest, args.output, args.force))
        else:
            path, data = load_manifest(args.manifest)
            stream_verified(path, data)
            print('Verified %s: %d bytes, %d parts, SHA-256 %s' %
                  (data['filename'], data['size'], len(data['parts']), data['sha256']))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print('Error: %s' % error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
