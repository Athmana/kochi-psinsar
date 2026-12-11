#!/usr/bin/env bash
# Stages the Kochi PS-InSAR inputs (SLCs, precise orbits, DEM) to $ROOT (default ~/PSI_Kochi).
# Keep this file in the same folder as stage_s1.py. Needs Python 3.9 or newer.
#
#   ./run_kochi.sh --reference 2020-02-12
#   ./run_kochi.sh --root /data/PSI_Kochi --exclude 2020-01-07 --exclude 2020-02-24
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$HOME/PSI_Kochi"
START="2019-12-02"
END="2020-05-30"
REFERENCE=""          # e.g. 2020-02-12 (the original study); empty = automatic
EXCLUDE=()            # repeat --exclude for several dates

usage() { sed -n '2,7p' "$0"; exit "${1:-0}"; }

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

read_secret() {   # read_secret "prompt" VARNAME
    local v
    read -r -s -p "$1: " v; echo
    printf -v "$2" '%s' "$v"
}

mkdir -p "$ROOT/staged" "$ROOT/tmp"

# One-time setup of a private Python environment inside $ROOT
PY="$ROOT/venv/bin/python"
if [[ ! -x "$PY" ]]; then
    python3 -m venv "$ROOT/venv" || { echo "Creating the Python environment failed" >&2; exit 1; }
fi
"$PY" -m pip install --quiet requests boto3 shapely fsspec asf_search \
    || { echo "Installing packages failed" >&2; exit 1; }

RUN=(
    "$SCRIPT_DIR/stage_s1.py"
    --bbox 75.85 9.80 76.45 10.20
    --start "$START" --end "$END"
    --mission S1A                 # the original study used Sentinel-1A only
    --dest "$ROOT/staged"
    --workdir "$ROOT/tmp"
)
[[ -n "$REFERENCE" ]] && RUN+=(--reference "$REFERENCE")
for d in "${EXCLUDE[@]+"${EXCLUDE[@]}"}"; do RUN+=(--exclude-date "$d"); done
[[ -f "$SCRIPT_DIR/date.txt" ]] && RUN+=(--expect "$SCRIPT_DIR/date.txt")

# Search first (no login needed), so you can check the list before downloading
"$PY" "${RUN[@]}" --dry-run || { echo "Search failed" >&2; exit 1; }

FREE_GB=$(df -BG --output=avail "$ROOT" | tail -1 | tr -dc '0-9')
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
