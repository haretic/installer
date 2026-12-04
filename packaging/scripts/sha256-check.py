"""sha256-check.py FILE SHA256 [FILE SHA256 ...]: stop the build if a downloaded input changed."""
import hashlib
import sys

for path, want in zip(sys.argv[1::2], sys.argv[2::2]):
    with open(path, 'rb') as f:
        got = hashlib.sha256(f.read()).hexdigest()
    if got != want:
        raise SystemExit(f'{path}: sha256 {got}, expected {want}')
    print(f'{path}: ok')
