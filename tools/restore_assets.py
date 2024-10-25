"""Run with Python 3.8+ before building or using this checkout."""
from pathlib import Path
import hashlib
from file_parts import join_file

root = Path(__file__).resolve().parent.parent
assets = [('SpeechRecognizer/SpeechRecognizer/lib/sherpa-onnx-core.lib', '7293863c2faa45ef50873d6bbc0ee31413d6c86ebe913c562a1051d982907521')]

def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as src:
        for block in iter(lambda: src.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

for name, expected in assets:
    target = root / name
    if target.is_symlink() or root not in target.resolve().parents:
        raise ValueError('Unsafe output path ' + name)
    if not target.exists():
        join_file(root / 'asset_parts' / (target.name + '.parts'), target)
        target.chmod(0o644)
    if digest(target) != expected:
        raise ValueError('Checksum mismatch. Move the existing file aside and retry ' + name)
    print('Verified', name)
