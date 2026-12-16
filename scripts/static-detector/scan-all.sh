#!/usr/bin/env bash
#
# Scan every OpenShift component in the manifest with detect.py, then merge the
# per-component payloads into one rollup.
#
# detect.py stays single-repo on purpose; this is the only thing that knows
# there is a list of components. Nothing here uploads anything.
#
#   ./scan-all.sh                      # scan $HOME/workspace into ./openshift-scan-<runid>
#   ./scan-all.sh -r ~/src -o /tmp/out # explicit repo root and output directory
#
# A component whose directory is missing is reported and skipped rather than
# aborting the run, so a partial checkout still yields a usable rollup.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REPO_ROOT="${HOME}/workspace"
OUT_DIR=""
MANIFEST="${HERE}/openshift-components.txt"
CUSTOMER="RedHat"
REGIONS=""

usage() {
    sed -n '3,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    cat <<'EOF'

Options:
  -r DIR    directory holding the component checkouts (default: $HOME/workspace)
  -o DIR    output directory (default: ./openshift-scan-<runid>)
  -m FILE   manifest to read (default: openshift-components.txt beside this script)
  -c NAME   customer name to tag the payloads with (default: RedHat)
  -R LIST   comma-separated regions to tag detections with (default: region-less)
  -h        show this help
EOF
}

while getopts ":r:o:m:c:R:h" opt; do
    case "${opt}" in
        r) REPO_ROOT="${OPTARG}" ;;
        o) OUT_DIR="${OPTARG}" ;;
        m) MANIFEST="${OPTARG}" ;;
        c) CUSTOMER="${OPTARG}" ;;
        R) REGIONS="${OPTARG}" ;;
        h) usage; exit 0 ;;
        :) echo "Error: -${OPTARG} needs an argument" >&2; exit 2 ;;
        *) echo "Error: unknown option -${OPTARG}" >&2; usage >&2; exit 2 ;;
    esac
done

[ -f "${MANIFEST}" ] || { echo "Error: manifest not found: ${MANIFEST}" >&2; exit 2; }
[ -d "${REPO_ROOT}" ] || { echo "Error: repo root not found: ${REPO_ROOT}" >&2; exit 2; }

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
[ -n "${OUT_DIR}" ] || OUT_DIR="./openshift-scan-${RUN_ID}"
mkdir -p "${OUT_DIR}" || exit 1
OUT_DIR="$(cd "${OUT_DIR}" && pwd)"

INDEX="${OUT_DIR}/scan-index.tsv"
: > "${INDEX}"

printf 'Scanning OpenShift components\n'
printf '  manifest:  %s\n' "${MANIFEST}"
printf '  repo root: %s\n' "${REPO_ROOT}"
printf '  output:    %s\n\n' "${OUT_DIR}"

scanned=0
skipped=0
failed=0
declare -a MISSING=()

while IFS=$'\t' read -r app dir _rest; do
    # Skip blanks and comments. Guard against a manifest saved with CRLF.
    app="${app%$'\r'}"; dir="${dir%$'\r'}"
    [ -n "${app}" ] || continue
    case "${app}" in \#*) continue ;; esac
    [ -n "${dir}" ] || { echo "WARN  ${app}: no directory column, skipping" >&2; continue; }

    path="${REPO_ROOT}/${dir}"
    if [ ! -d "${path}" ]; then
        printf '  %-45s SKIP (not cloned)\n' "${app}"
        MISSING+=("${dir}")
        skipped=$((skipped + 1))
        continue
    fi

    args=(--quiet --out-dir "${OUT_DIR}" --customer "${CUSTOMER}" --application "${app}")
    [ -n "${REGIONS}" ] && args+=(--regions "${REGIONS}")

    # </dev/null keeps the payload writer non-interactive even from a terminal.
    if out="$(python3 "${HERE}/detect.py" "${path}" "${args[@]}" 2>&1 </dev/null)"; then
        n="$(printf '%s' "${out}" | sed -n 's/^Results payload: \([0-9]*\) detection.*/\1/p' | head -1)"
        printf '  %-45s %s detections\n' "${app}" "${n:-0}"
        printf '%s\t%s\t%s\n' "${app}" "${path}" "${n:-0}" >> "${INDEX}"
        scanned=$((scanned + 1))
    else
        printf '  %-45s FAILED\n' "${app}"
        printf '%s\n' "${out}" | tail -5 >&2
        failed=$((failed + 1))
    fi
done < "${MANIFEST}"

printf '\n%d scanned, %d skipped, %d failed\n' "${scanned}" "${skipped}" "${failed}"

if [ "${#MISSING[@]}" -gt 0 ]; then
    printf '\nNot cloned (get them with):\n'
    for dir in "${MISSING[@]}"; do
        printf '  git -C %s clone https://github.com/openshift/%s\n' \
            "${REPO_ROOT}" "${dir}"
    done
fi

if [ "${scanned}" -eq 0 ]; then
    echo "Nothing scanned, no rollup written." >&2
    exit 1
fi

printf '\n'
python3 "${HERE}/combine-payloads.py" "${OUT_DIR}" --index "${INDEX}" || exit 1

# Surface a failed component in the exit status; a skipped one is expected.
[ "${failed}" -eq 0 ] || exit 1
