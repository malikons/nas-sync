#!/usr/bin/env bash
# Builds dist/nas-sync: one file that needs only Python 3.10+ and Unison.
set -euo pipefail
cd "$(dirname "$0")"
rm -rf build dist; mkdir -p build dist
python3 -m pip install --quiet --no-compile --target build "textual==8.2.8"
rm -rf build/bin build/*/tests
cp -r nassync build/; find build -name __pycache__ -prune -exec rm -rf {} +
if find build -name '*.so' | grep -q .; then echo "A dependency has compiled parts; the single file wouldn't be portable." >&2; exit 1; fi
printf 'import sys\nif sys.version_info < (3, 10):\n    sys.exit("nas-sync needs Python 3.10 or newer.")\nfrom nassync.__main__ import main\nsys.exit(main())\n' > build/__main__.py
python3 -m zipapp build -c -p "/usr/bin/env python3" -o dist/nas-sync
chmod +x dist/nas-sync; ls -lh dist/nas-sync
