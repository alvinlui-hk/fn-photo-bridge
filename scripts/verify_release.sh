#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "${ROOT_DIR}"

echo "=== [1/5] Verifying Version Parity (manifest vs __version__ vs optional tag) ==="
python3 - <<'PY'
import os, pathlib, re, sys

root = pathlib.Path(".")
mf_txt = (root / "fn-photo-bridge" / "manifest").read_text("utf-8")
m_ver = re.search(r"^version\s*=\s*([^\s]+)", mf_txt, re.M)
assert m_ver, "Could not parse version from fn-photo-bridge/manifest"
manifest_ver = m_ver.group(1).strip()

init_txt = (root / "fn-photo-bridge" / "app" / "server" / "photobridge" / "__init__.py").read_text("utf-8")
p_ver = re.search(r'^__version__\s*=\s*"([^"]+)"', init_txt, re.M)
assert p_ver, "Could not parse __version__ from photobridge/__init__.py"
py_ver = p_ver.group(1).strip()

if manifest_ver != py_ver:
    sys.exit(f"ERROR: manifest version ({manifest_ver}) != Python __version__ ({py_ver})")

expected_tag = os.environ.get("EXPECTED_TAG_VERSION", "").strip().lstrip("v")
if expected_tag and expected_tag != manifest_ver:
    sys.exit(f"ERROR: Git tag version ({expected_tag}) != manifest version ({manifest_ver})")

changelog_txt = (root / "CHANGELOG.md").read_text("utf-8")
if f"## [{manifest_ver}]" not in changelog_txt:
    sys.exit(f"ERROR: CHANGELOG.md is missing section '## [{manifest_ver}]'")

print(f"  Version check OK: v{manifest_ver}")
PY

echo "=== [2/5] Running Automated Python Test Suites ==="
python3 -m unittest discover -s tests -v

echo "=== [3/5] Compiling Python Sources & Cleaning Bytecode ==="
python3 -m py_compile fn-photo-bridge/app/server/main.py fn-photo-bridge/app/server/photobridge/*.py tests/*.py
find fn-photo-bridge tests -name "__pycache__" -o -name "*.pyc" | xargs rm -rf 2>/dev/null || true

echo "=== [4/5] Checking Shell Lifecycle Scripts (bash -n) ==="
for shf in build_fpk.sh scripts/verify_release.sh fn-photo-bridge/cmd/*; do
    bash -n "${shf}"
    echo "  Shell OK: ${shf}"
done

echo "=== [5/5] Checking ES Modules Syntax, Zero-CDN & DOM ID Alignment ==="
JSC_BIN="/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
if [ -x "${JSC_BIN}" ]; then
    for jsf in fn-photo-bridge/app/www/app.js fn-photo-bridge/app/www/js/*.js; do
        "${JSC_BIN}" -e "checkModuleSyntax(readFile('${jsf}')); print('  JSC Module OK: ${jsf}');"
    done
elif command -v node >/dev/null 2>&1; then
    for jsf in fn-photo-bridge/app/www/app.js fn-photo-bridge/app/www/js/*.js; do
        node --input-type=module --check < "${jsf}"
        echo "  Node Module OK: ${jsf}"
    done
else
    echo "  WARN: Neither WebKit jsc nor node found; skipping external JS parser step."
fi

python3 - <<'PY'
import pathlib, re, sys

www = pathlib.Path("fn-photo-bridge/app/www")
html = (www / "index.html").read_text("utf-8")
css = (www / "styles.css").read_text("utf-8")

if re.search(r"<(?:script|link)\b[^>]+https?://", html, re.I) or re.search(r"https?://", css, re.I):
    sys.exit("ERROR: External CDN URL detected in index.html or styles.css!")

html_ids = set(re.findall(r'\bid="([^"]+)"', html))
label_fors = set(re.findall(r'\bfor="([^"]+)"', html))
missing_labels = sorted(label_fors - html_ids)
if missing_labels:
    sys.exit(f"ERROR: label[for] targets missing in index.html: {missing_labels}")

patterns = (
    r'\$\(\s*"([^"]+)"\s*\)',
    r'getElementById\(\s*"([^"]+)"\s*\)',
    r'onClick\(\s*"([^"]+)"',
    r'numInput\(\s*"([^"]+)"',
    r'setDonutProgress\(\s*"([^"]+)"',
)
missing = {}
for jf in sorted((www / "js").glob("*.js")):
    txt = jf.read_text("utf-8")
    for pat in patterns:
        for ref in re.findall(pat, txt):
            if ref not in html_ids:
                missing.setdefault(ref, []).append(jf.name)
if missing:
    sys.exit(f"ERROR: JS references missing DOM IDs: {missing}")

print(f"  Frontend Contract OK: {len(html_ids)} HTML IDs aligned, 0 external CDNs.")
PY

echo "✅ All pre-release checks passed!"
