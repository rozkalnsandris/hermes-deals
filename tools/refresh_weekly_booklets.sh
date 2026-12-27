#!/bin/bash
# Weekly Lidl + EDEKA + Kaufland + ALDI booklet refresh for Hermes Deals.
#
# For each retailer: capture the current weekly booklet with the repo's
# candidate-only capture tool, and if it is a different edition than the
# one installed, install it under the production raw dir, update the
# registered manifest SHA in the API env file, recreate the API and
# verify the booklet at the origin. Any verification failure rolls the
# changed retailers back to the previously installed captures. A
# capture failure for one retailer (e.g. its next edition is not
# published yet) does NOT roll back the others: that retailer keeps its
# installed edition, the rest proceed, and the run exits non-zero so
# the partial failure stays visible.
#
# Idempotent: re-running while the installed editions are current is a
# no-op (same validity window and identical page hashes => skip).
set -euo pipefail

RUNTIME=/home/andris/hermes-deals-booklet-runtime
CAPTURES=/home/andris/hermes-deals-booklet-captures
RAW_BASE=/var/lib/rozkalns-simple-deployer/hermes-deals/data/raw
ENV_FILE=/etc/rozkalns-simple-deployer/private/hermes-deals-api.env
COMPOSE_DIR=/etc/rozkalns-simple-deployer/compose
ORIGIN=http://127.0.0.1:9128
STAMP=$(date +%Y%m%d-%H%M%S)
TODAY=$(TZ=Europe/Berlin date +%F)

log() { echo "[booklet-refresh] $*"; }

envvar_for() {
    case "$1" in
        lidl) echo LIDL_FAMILY_BOOKLET_CAPTURE_SHA256 ;;
        edeka) echo EDEKA_PATZER_CAPTURE_SHA256 ;;
        kaufland) echo KAUFLAND_APLERBECK_CAPTURE_SHA256 ;;
        aldi) echo ALDI_NORD_BOOKLET_MANIFEST_SHA256 ;;
    esac
}

# The deployer rolls out new app images by ID and never moves the
# compose :production tag, so a plain compose recreate would silently
# revert the API to a stale image. Retag the currently running image
# first; the recreate then reuses exactly the deployed code.
recreate_api() {
    local current
    current=$(sudo docker inspect hermes-deals-api-1 --format "{{.Image}}")
    sudo docker tag "$current" ghcr.io/rozkalnsandris/hermes-deals:production
    (cd "$COMPOSE_DIR" && sudo docker compose -f hermes-deals-household-enabled-api.yml up -d --force-recreate api >/dev/null 2>&1)
}

# The runtime checkout is synced to origin/main by the systemd unit's
# ExecStartPre before this script starts. Do NOT sync from inside the
# script: bash reads the script file incrementally, so replacing it
# mid-run corrupts execution (observed 2026-12-23: the Kaufland section
# was silently skipped after an in-script reset to a longer file).
cd "$RUNTIME"
log "runtime code: $(git log -1 --format=%h)"

declare -A OLD_SHA NEW_SHA ARCHIVE CHANGED
CHANGED_LIST=()

install_retailer() {
    local retailer=$1 tool=$2 pyextra=$3
    local envvar
    envvar=$(envvar_for "$retailer")
    local rawdir="$RAW_BASE/${retailer}-booklets"
    local outdir="$CAPTURES/${retailer}-$STAMP"
    mkdir -p "$CAPTURES"
    log "$retailer: capturing current edition"
    local output
    if ! output=$(cd "$RUNTIME" && PYTHONPATH="$pyextra" python3 "$tool" --output-dir "$outdir" 2>&1); then
        log "$retailer: CAPTURE FAILED"; echo "$output" | tail -3
        return 1
    fi
    local sha
    sha=$(echo "$output" | grep -oE "${retailer^^}_CAPTURE_MANIFEST_SHA256=[0-9a-f]{64}" | cut -d= -f2 || true)
    if [ -z "$sha" ]; then
        sha=$(echo "$output" | grep -oE "SHA256=[0-9a-f]{64}" | head -1 | cut -d= -f2 || true)
    fi
    [ -n "$sha" ] || { log "$retailer: no manifest SHA in tool output"; return 1; }

    # Skip when the installed capture is the same edition. Edition
    # identity is the validity window, page count and flyer id: the
    # Schwarz publisher re-exports flyers under rotating signed URLs and
    # changing per-page content hashes even within one edition, so byte
    # or URL comparison would reinstall the same booklet every run.
    if sudo test -f "$rawdir/capture.json" && python3 - "$outdir/capture.json" "$rawdir" <<'PYEOF'
import json, subprocess, sys
candidate = json.load(open(sys.argv[1]))
raw = subprocess.run(["sudo", "cat", sys.argv[2] + "/capture.json"],
                     capture_output=True, text=True)
installed = json.loads(raw.stdout)
same_edition = (
    (candidate["valid_from"], candidate["valid_until"])
    == (installed["valid_from"], installed["valid_until"])
    and candidate["page_count"] == installed["page_count"]
    and candidate.get("source_flyer_id") == installed.get("source_flyer_id")
)
sys.exit(0 if same_edition else 1)
PYEOF
    then
        log "$retailer: installed edition already current (${outdir##*/} matches)"
        rm -rf "$outdir"
        return 0
    fi

    local old_from
    old_from=$(sudo python3 -c "import json;print(json.load(open('$rawdir/capture.json'))['valid_from'])" 2>/dev/null || echo unknown)
    local archive="/home/andris/hermes-deals-${retailer}-booklets-archive-${old_from}"
    OLD_SHA[$retailer]=$(sudo grep "^${envvar}=" "$ENV_FILE" | cut -d= -f2)
    NEW_SHA[$retailer]=$sha
    ARCHIVE[$retailer]=$archive
    mkdir -p "$archive"
    sudo cp -a "$rawdir/capture.json" "$archive/" 2>/dev/null || true
    sudo cp -a "$rawdir/pages" "$archive/" 2>/dev/null || true
    if [ "$retailer" = aldi ]; then
        sudo cp -a "$rawdir/verified-manifest.json" "$archive/" 2>/dev/null || true
    fi
    if [ "$retailer" = lidl ]; then
        sudo cp -a "$rawdir/api.json" "$rawdir/hub.html" "$archive/" 2>/dev/null || true
    fi
    sudo rm -rf "$rawdir/pages" "$rawdir/capture.json"
    [ "$retailer" = lidl ] && sudo rm -f "$rawdir/api.json" "$rawdir/hub.html"
    sudo cp -a "$outdir/capture.json" "$rawdir/"
    [ "$retailer" = lidl ] && sudo cp -a "$outdir/api.json" "$outdir/hub.html" "$rawdir/"
    if [ "$retailer" = aldi ]; then
        # ALDI serves pages from publisher iPaper URLs; the installed
        # artifact is the verified manifest itself, not local pages.
        sudo rm -f "$rawdir/verified-manifest.json"
        sudo cp -a "$outdir/verified-manifest.json" "$rawdir/"
    else
        sudo cp -a "$outdir/pages" "$rawdir/"
    fi
    sudo chown -R root:1000 "$rawdir"
    sudo find "$rawdir" -type f -exec chmod 400 {} +
    sudo find "$rawdir" -type d -exec chmod 755 {} +
    sudo sed -i "s|^${envvar}=.*|${envvar}=${sha}|" "$ENV_FILE"
    CHANGED[$retailer]=1
    CHANGED_LIST+=("$retailer")
    log "$retailer: installed edition from $outdir (manifest ${sha:0:12}...)"
}

verify_retailer() {
    local retailer=$1
    local meta="$CAPTURES/${retailer}-$STAMP/capture.json"
    local from until count label page asset
    from=$(python3 -c "import json;m=json.load(open('$meta'));print(m['valid_from'])")
    until=$(python3 -c "import json;m=json.load(open('$meta'));print(m['valid_until'])")
    count=$(python3 -c "import json;m=json.load(open('$meta'));print(m['page_count'])")
    label=$(python3 -c "import json;m=json.load(open('$meta'));print(f\"{m['valid_from'][8:10]}.{m['valid_from'][5:7]}.{m['valid_from'][:4]}–{m['valid_until'][8:10]}.{m['valid_until'][5:7]}.{m['valid_until'][:4]}\")")
    local param=$retailer
    [ "$retailer" = aldi ] && param=aldi_nord
    page=$(curl -s "http://127.0.0.1:9128/ui/home/?view=booklets&date=$from&retailer=$param")
    echo "$page" | grep -qF "$label" || { log "$retailer: verify FAIL label"; return 1; }
    echo "$page" | grep -qF "1 / $count" || { log "$retailer: verify FAIL count"; return 1; }
    if [ "$retailer" = aldi ]; then
        # No booklet-assets proxy route exists for aldi_nord: the view
        # embeds the publisher iPaper URL directly, so verify that.
        local img
        img=$(echo "$page" | sed 's/&amp;/\&/g' | grep -oE "https://magazine\.aldi-nord\.de[^\"]*Image\.ashx\?PageNumber=1&ImageType=Normal" | head -1)
        [ -n "$img" ] || { log "$retailer: verify FAIL asset (no page image in view)"; return 1; }
        asset=$(curl -sL -o /dev/null -w "%{http_code} %{content_type}" "$img")
    else
        asset=$(curl -s -o /dev/null -w "%{http_code} %{content_type}" "http://127.0.0.1:9128/ui/home/booklet-assets/$retailer/normal/1")
    fi
    [ "$asset" = "200 image/jpeg" ] || { log "$retailer: verify FAIL asset ($asset)"; return 1; }
    log "$retailer: verified live ($label, $count pages)"
}

rollback() {
    log "rolling back: ${CHANGED_LIST[*]}"
    for retailer in "${CHANGED_LIST[@]}"; do
        local rawdir="$RAW_BASE/${retailer}-booklets"
        local envvar
        envvar=$(envvar_for "$retailer")
        sudo rm -rf "$rawdir/pages" "$rawdir/capture.json" "$rawdir/api.json" "$rawdir/hub.html"
        sudo cp -a "${ARCHIVE[$retailer]}/capture.json" "$rawdir/" 2>/dev/null || true
        sudo cp -a "${ARCHIVE[$retailer]}/pages" "$rawdir/" 2>/dev/null || true
        if [ "$retailer" = aldi ]; then
            sudo rm -f "$rawdir/verified-manifest.json"
            sudo cp -a "${ARCHIVE[$retailer]}/verified-manifest.json" "$rawdir/" 2>/dev/null || true
        fi
        if [ "$retailer" = lidl ]; then
            sudo cp -a "${ARCHIVE[$retailer]}/api.json" "${ARCHIVE[$retailer]}/hub.html" "$rawdir/" 2>/dev/null || true
        fi
        sudo chown -R root:1000 "$rawdir"
        sudo sed -i "s|^${envvar}=.*|${envvar}=${OLD_SHA[$retailer]}|" "$ENV_FILE"
    done
    recreate_api
    log "rollback complete"
}

# Capture failures are per-retailer: each booklet is installed and
# verified independently, so one retailer's unavailable source must not
# roll back the other retailers' freshly captured editions. Observed
# 2026-12-27: EDEKA redirected the prospekte page to the market page
# until the 28.12 edition was published, and the all-or-nothing
# rollback also reverted Lidl's valid new edition.
CAPTURE_FAILED_LIST=()
install_retailer lidl tools/lidl_family_booklet_capture.py backend || CAPTURE_FAILED_LIST+=(lidl)
install_retailer edeka tools/edeka_patzer_booklet_capture.py "" || CAPTURE_FAILED_LIST+=(edeka)
install_retailer kaufland tools/kaufland_aplerbeck_booklet_capture.py "" || CAPTURE_FAILED_LIST+=(kaufland)
install_retailer aldi tools/aldi_nord_booklet_capture.py "" || CAPTURE_FAILED_LIST+=(aldi)

if [ ${#CAPTURE_FAILED_LIST[@]} -gt 0 ]; then
    log "capture failed for: ${CAPTURE_FAILED_LIST[*]} (installed editions kept; continuing with the rest)"
fi

if [ ${#CHANGED_LIST[@]} -eq 0 ]; then
    if [ ${#CAPTURE_FAILED_LIST[@]} -gt 0 ]; then
        log "FAILED (no editions changed)"
        exit 1
    fi
    log "nothing to do: all editions current"
    exit 0
fi

recreate_api
for i in $(seq 1 20); do
    sleep 3
    curl -sf -o /dev/null "$ORIGIN/ui/home/" && break
done

VERIFY_FAILED=0
for retailer in "${CHANGED_LIST[@]}"; do
    verify_retailer "$retailer" || VERIFY_FAILED=1
done
if [ "$VERIFY_FAILED" = 1 ]; then
    rollback
    log "FAILED (rolled back)"
    exit 1
fi

# Prune capture evidence older than 35 days.
find "$CAPTURES" -maxdepth 1 -type d -mtime +35 -exec rm -rf {} + 2>/dev/null || true
if [ ${#CAPTURE_FAILED_LIST[@]} -gt 0 ]; then
    log "PARTIAL: refreshed ${CHANGED_LIST[*]}; capture failed for ${CAPTURE_FAILED_LIST[*]}"
    exit 1
fi
log "done: refreshed ${CHANGED_LIST[*]}"
