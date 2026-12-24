#!/bin/sh
# Build the installable QGIS plugin zip (surveygis/ at the archive root).
# The same sources always give the same bytes.
set -eu
cd "$(dirname "$0")"
python3 - <<'PY'
# zip(1) is not always installed; python3 already is, because the plugin is python.
import hashlib, pathlib, re, zipfile

root = pathlib.Path(".")
version = re.search(r"^version=(.+)$", (root / "surveygis/metadata.txt").read_text(), re.M).group(1).strip()
for old in root.glob("surveygis-qgis*.zip"):
    old.unlink()
out = root / f"surveygis-qgis-{version}.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted(root.glob("surveygis/**/*")):
        if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
            info = zipfile.ZipInfo(f.as_posix(), (2026, 1, 1, 0, 0, 0))
            info.external_attr, info.compress_type = 0o644 << 16, zipfile.ZIP_DEFLATED
            z.writestr(info, f.read_bytes())
print(out, out.stat().st_size, hashlib.sha256(out.read_bytes()).hexdigest())
PY
