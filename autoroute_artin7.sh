#!/usr/bin/env bash
set -euo pipefail

BOARD="${1:-$HOME/Documents/kicad projects/XC735AT/Xilinx-Eval-Board/Xilinx-Eval-Board.kicad_pcb}"
WORK="."
FR="$WORK/freerouting"
VERSION="2.6.0"

mkdir -p "$WORK"

if [[ ! -f "$BOARD" ]]; then
    echo "ERROR: PCB not found:"
    echo "$BOARD"
    exit 1
fi

echo "=========================================="
echo " Artin 7 PCB Autorouting"
echo "=========================================="
echo
echo "PCB:"
echo "$BOARD"
echo

# ------------------------------------------------------------
# 1. Locate KiCad
# ------------------------------------------------------------

KICAD_CLI="$(command -v kicad-cli || true)"

if [[ -z "$KICAD_CLI" ]]; then
    echo "ERROR: kicad-cli was not found."
    echo "Install KiCad 10 first."
    exit 1
fi

echo "KiCad:"
"$KICAD_CLI" version || true
echo

# ------------------------------------------------------------
# 2. Locate/download FreeRouting
# ------------------------------------------------------------

mkdir -p "$FR"

FR_BIN="$FR/freerouting"

if [[ ! -x "$FR_BIN" ]]; then
    echo "FreeRouting not found."
    echo "Downloading FreeRouting ${VERSION} Linux x64..."

    URL="https://github.com/freerouting/freerouting/releases/download/v${VERSION}/freerouting-cli-${VERSION}-linux-x64.tar.gz"

    curl -L \
        --fail \
        --retry 3 \
        "$URL" \
        -o "$FR/freerouting.tar.gz"

    tar -xzf "$FR/freerouting.tar.gz" -C "$FR"

    FOUND="$(find "$FR" -type f -name 'freerouting' -perm -111 | head -n 1 || true)"

    if [[ -z "$FOUND" ]]; then
        echo "ERROR: FreeRouting executable was not found after extraction."
        exit 1
    fi

    cp "$FOUND" "$FR_BIN"
    chmod +x "$FR_BIN"
fi

echo "FreeRouting:"
"$FR_BIN" --version || true
echo

# ------------------------------------------------------------
# 3. Work on a copy
# ------------------------------------------------------------

BASE="$(basename "$BOARD" .kicad_pcb)"

COPY="$WORK/${BASE}-autoroute.kicad_pcb"

cp -f "$BOARD" "$COPY"

echo "Working copy:"
echo "$COPY"
echo

# ------------------------------------------------------------
# 4. DSN export
#
# KiCad 10 does not currently expose Specctra DSN export
# through kicad-cli. Export it once from PCB Editor:
#
# File -> Export -> Specctra DSN
#
# Save as:
#
#   $WORK/${BASE}.dsn
# ------------------------------------------------------------

DSN="$WORK/${BASE}.dsn"

if [[ ! -f "$DSN" ]]; then
    echo
    echo "======================================================"
    echo "ACTION REQUIRED"
    echo "======================================================"
    echo
    echo "Open this board in KiCad PCB Editor:"
    echo
    echo "  $COPY"
    echo
    echo "Then:"
    echo
    echo "  File"
    echo "    -> Export"
    echo "       -> Specctra DSN..."
    echo
    echo "Save the DSN as:"
    echo
    echo "  $DSN"
    echo
    echo "Then run this script again."
    echo
    exit 2
fi

# ------------------------------------------------------------
# 5. Optional KiCad custom rules
# ------------------------------------------------------------

RULES="$HOME/artin7/autoroute/artin7_custom.kicad_dru"

if [[ -f "$RULES" ]]; then
    echo "Using custom KiCad rules:"
    echo "$RULES"
    echo
    DESIGN_INPUT="${DSN}+${RULES}"
else
    DESIGN_INPUT="$DSN"
fi

# ------------------------------------------------------------
# 6. Run FreeRouting
# ------------------------------------------------------------

SES="$WORK/${BASE}.ses"
LOG="$WORK/freerouting.log"

rm -f "$SES"

echo "Starting FreeRouting..."
echo

"$FR_BIN" \
    -de "$DESIGN_INPUT" \
    -do "$SES" \
    -mp 100 \
    --router.copperToEdgeClearanceUm=500 \
    2>&1 | tee "$LOG"

if [[ ! -f "$SES" ]]; then
    echo
    echo "ERROR: FreeRouting did not produce:"
    echo "$SES"
    exit 3
fi

echo
echo "Routing session created:"
echo "$SES"
echo

# ------------------------------------------------------------
# 7. Import SES into KiCad
#
# KiCad 10 imports Specctra sessions through PCB Editor:
#
# File -> Import -> Specctra Session
# ------------------------------------------------------------

echo "======================================================"
echo "IMPORT THE ROUTING"
echo "======================================================"
echo
echo "Open:"
echo
echo "  $COPY"
echo
echo "Then:"
echo
echo "  File"
echo "    -> Import"
echo "       -> Specctra Session..."
echo
echo "Select:"
echo
echo "  $SES"
echo
echo "Save the result as:"
echo
echo "  ${WORK}/${BASE}-routed.kicad_pcb"
echo
echo "After saving, run DRC:"
echo
echo "  kicad-cli pcb drc \\"
echo "      --output ${WORK}/${BASE}-routed-drc.json \\"
echo "      ${WORK}/${BASE}-routed.kicad_pcb"
echo
echo "Original PCB remains untouched."
