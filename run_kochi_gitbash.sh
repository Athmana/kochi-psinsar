#!/usr/bin/env bash
# Git Bash (Windows) version of run_kochi.ps1.
# Keep this file in the same folder as stage_s1.py. Needs Python 3.9 or newer installed on Windows.
#
#   ./run_kochi_gitbash.sh --reference 2020-02-12
#   ./run_kochi_gitbash.sh --root /d/PSI_Kochi --exclude 2020-01-07 --exclude 2020-02-24
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="/d/PSI_Kochi"
START="2019-12-02"
END="2020-05-30"
REFERENCE=""
EXCLUDE=()

usage() { sed -n '2,6p' "$0"; exit "${1:-0}"; }
while [[ $# -gt 0 ]]; do
    case "$1" in
        --root)       ROOT="$2"; shift 2 ;;
        --start)      START="$2"; shift 2 ;;
        --end)        END="$2"; shift 2 ;;
        --reference)  REFERENCE="$2"; shift 2 ;;
        --exclude)    EXCLUDE+=("$2"); shift 2 ;;
        -h|--help)    usage 0 ;;
        *)            echo "Unknown option: $1" >&2; usage 1 ;;
    esac
done

# Convert /d/PSI_Kochi -> D:/PSI_Kochi for the Windows Python program
winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

read_secret() { local v; read -r -s -p "$1: " v; echo; printf -v "$2" '%s' "$v"; }

# Find a working Python (skips the Microsoft Store stub, which prints a message and fails)
find_python() {
    for c in python python3 py; do
        if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >/dev/null 2>&1; then
            echo "$c"; return 0
        fi
    done
    return 1
}

mkdir -p "$ROOT/staged" "$ROOT/tmp"
ROOT_W="$(winpath "$ROOT")"

# One-time setup of a private Python environment inside $ROOT
if [[ -x "$ROOT/venv/Scripts/python.exe" ]]; then PY="$ROOT/venv/Scripts/python.exe"
elif [[ -x "$ROOT/venv/bin/python" ]]; then PY="$ROOT/venv/bin/python"
else
    BASEPY="$(find_python)" || { echo "Python 3.9+ not found. Install it from python.org (tick 'Add Python to PATH')." >&2; exit 1; }
    "$BASEPY" -m venv "$ROOT_W/venv" || { echo "Creating the Python environment failed" >&2; exit 1; }
    if [[ -x "$ROOT/venv/Scripts/python.exe" ]]; then PY="$ROOT/venv/Scripts/python.exe"; else PY="$ROOT/venv/bin/python"; fi
fi
"$PY" -m pip install --quiet requests boto3 shapely fsspec asf_search \
    || { echo "Installing packages failed" >&2; exit 1; }

RUN=(
    "$(winpath "$SCRIPT_DIR/stage_s1.py")"
    --bbox 75.85 9.80 76.45 10.20
    --start "$START" --end "$END"
    --mission S1A
    --dest "$ROOT_W/staged"
    --workdir "$ROOT_W/tmp"
)
[[ -n "$REFERENCE" ]] && RUN+=(--reference "$REFERENCE")
for d in "${EXCLUDE[@]+"${EXCLUDE[@]}"}"; do RUN+=(--exclude-date "$d"); done
[[ -f "$SCRIPT_DIR/date.txt" ]] && RUN+=(--expect "$(winpath "$SCRIPT_DIR/date.txt")")

# Search first (no login needed), so you can check the list before downloading
"$PY" "${RUN[@]}" --dry-run || { echo "Search failed" >&2; exit 1; }

FREE_GB=$(df -k "$ROOT" | awk 'NR==2 {print int($4/1048576)}')
printf '\nFree space on %s: %s GB (allow about 130 GB for a first run)\n' "$ROOT" "$FREE_GB"
read -r -p "Download these scenes? (y/n) " ans
[[ "$ans" == "y" ]] || exit 0

if [[ -z "${CDSE_USER:-}" ]]; then read -r -p "Copernicus Data Space email: " CDSE_USER; fi
if [[ -z "${CDSE_PASSWORD:-}" ]]; then read_secret "Copernicus password" CDSE_PASSWORD; fi
if [[ -z "${EARTHDATA_USER:-}" ]]; then
    read -r -p "Earthdata username for ASF fallback (Enter to skip): " EARTHDATA_USER
fi
if [[ -n "${EARTHDATA_USER:-}" && -z "${EARTHDATA_PASSWORD:-}" ]]; then
    read_secret "Earthdata password" EARTHDATA_PASSWORD
fi
export CDSE_USER CDSE_PASSWORD EARTHDATA_USER="${EARTHDATA_USER:-}" EARTHDATA_PASSWORD="${EARTHDATA_PASSWORD:-}"

"$PY" "${RUN[@]}" || { echo "Staging failed" >&2; exit 1; }
echo "Done. Files and manifest are in $ROOT/staged"
