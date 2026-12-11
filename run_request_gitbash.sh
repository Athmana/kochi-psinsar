#!/usr/bin/env bash
# Git Bash (Windows) version of run_request.ps1.
# Keep this file next to stage_s1.py. Needs Python 3.9 or newer installed on Windows.
#   ./run_request_gitbash.sh --request ./run_request.json
#   ./run_request_gitbash.sh --request ./run_request.json --track 5 --max-scenes 3
#   ./run_request_gitbash.sh ./run_request.json --source asf
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUEST=""
ROOT="/d/PSI_Kochi"
TRACK=0
MAX_SCENES=0
SOURCE="auto"            # auto | cdse | asf

usage() { sed -n '2,5p' "$0"; exit "${1:-0}"; }
while [[ $# -gt 0 ]]; do
    case "$1" in
        --request)     REQUEST="$2"; shift 2 ;;
        --root)        ROOT="$2"; shift 2 ;;
        --track)       TRACK="$2"; shift 2 ;;
        --max-scenes)  MAX_SCENES="$2"; shift 2 ;;
        --source)      SOURCE="$2"; shift 2 ;;
        -h|--help)     usage 0 ;;
        -*)            echo "Unknown option: $1" >&2; usage 1 ;;
        *)             REQUEST="$1"; shift ;;
    esac
done
[[ -n "$REQUEST" ]] || { echo "Missing --request" >&2; usage 1; }
[[ "$SOURCE" =~ ^(auto|cdse|asf)$ ]] || { echo "--source must be auto, cdse or asf" >&2; exit 1; }

winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
read_secret() { local v; read -r -s -p "$1: " v; echo; printf -v "$2" '%s' "$v"; }
find_python() {
    for c in python python3 py; do
        if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >/dev/null 2>&1; then
            echo "$c"; return 0
        fi
    done
    return 1
}

REQUEST="$(realpath "$REQUEST")"
[[ -f "$REQUEST" ]] || { echo "Request file not found: $REQUEST" >&2; exit 1; }
REQUEST_W="$(winpath "$REQUEST")"
mkdir -p "$ROOT"
ROOT_W="$(winpath "$ROOT")"

if [[ -x "$ROOT/venv/Scripts/python.exe" ]]; then PY="$ROOT/venv/Scripts/python.exe"
elif [[ -x "$ROOT/venv/bin/python" ]]; then PY="$ROOT/venv/bin/python"
else
    BASEPY="$(find_python)" || { echo "Python 3.9+ not found. Install it from python.org (tick 'Add Python to PATH')." >&2; exit 1; }
    "$BASEPY" -m venv "$ROOT_W/venv" || { echo "Creating the Python environment failed" >&2; exit 1; }
    if [[ -x "$ROOT/venv/Scripts/python.exe" ]]; then PY="$ROOT/venv/Scripts/python.exe"; else PY="$ROOT/venv/bin/python"; fi
fi
"$PY" -m pip install --quiet requests boto3 shapely fsspec asf_search \
    || { echo "Installing packages failed" >&2; exit 1; }

# Create the folders named in the request (skips URLs such as s3://...) and print dest
DEST="$("$PY" - "$REQUEST_W" <<'PYEOF'
import json, os, re, sys
req = json.load(open(sys.argv[1]))
for p in (req.get("dest"), req.get("workdir")):
    if p and not re.match(r"^\w{2,}://", p):
        os.makedirs(p, exist_ok=True)
print(req.get("dest") or "")
PYEOF
)"

RUN=("$(winpath "$SCRIPT_DIR/stage_s1.py")" --request "$REQUEST_W" --source "$SOURCE")
(( TRACK > 0 ))      && RUN+=(--track "$TRACK")
(( MAX_SCENES > 0 )) && RUN+=(--max-scenes "$MAX_SCENES")

"$PY" "${RUN[@]}" --dry-run || { echo "Search failed" >&2; exit 1; }
read -r -p "Download these scenes? (y/n) " ans
[[ "$ans" == "y" ]] || exit 0

if [[ "$SOURCE" == "cdse" ]]; then
    printf '\033[33mNOTE: --source cdse means Copernicus only. ASF is NOT used as a fallback.\033[0m\n'
fi
if [[ "$SOURCE" != "asf" ]]; then
    if [[ -z "${CDSE_USER:-}" ]]; then read -r -p "Copernicus Data Space email: " CDSE_USER; fi
    if [[ -z "${CDSE_PASSWORD:-}" ]]; then read_secret "Copernicus password" CDSE_PASSWORD; fi
    export CDSE_USER CDSE_PASSWORD
fi
if [[ "$SOURCE" != "cdse" ]]; then
    if [[ -z "${EARTHDATA_USER:-}" ]]; then
        read -r -p "Earthdata (ASF fallback) username - press Enter to skip: " EARTHDATA_USER
    fi
    if [[ -n "${EARTHDATA_USER:-}" && -z "${EARTHDATA_PASSWORD:-}" ]]; then
        read_secret "Earthdata password" EARTHDATA_PASSWORD
    fi
    export EARTHDATA_USER="${EARTHDATA_USER:-}" EARTHDATA_PASSWORD="${EARTHDATA_PASSWORD:-}"
fi

"$PY" "${RUN[@]}" || { echo "Staging failed" >&2; exit 1; }
echo "Done. Files and manifest are in $DEST"
