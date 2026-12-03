import pcbnew
from pathlib import Path
import shutil

# ==========================================
# USER SETTINGS
# ==========================================

TEXT_WIDTH = 0.3
TEXT_HEIGHT = 0.3
TEXT_THICKNESS = 0.05

REF_VISIBLE = True
VALUE_VISIBLE = False

TARGET_LAYER = pcbnew.B_SilkS

# ==========================================
# LOAD PCB
# ==========================================

folder = Path(__file__).resolve().parent
pcb_files = list(folder.glob("*.kicad_pcb"))

if len(pcb_files) != 1:
    raise RuntimeError("Expected exactly one PCB file.")

pcb_path = pcb_files[0]
backup_path = pcb_path.with_suffix(".kicad_pcb.backup")

if not backup_path.exists():
    shutil.copy2(pcb_path, backup_path)

board = pcbnew.LoadBoard(str(pcb_path))

# ==========================================
# TEXT MODIFICATION
# ==========================================

count = 0

def adjust_text(text, visible=None):

    global count

    if text.GetLayer() != TARGET_LAYER:
        return

    # Change dimensions independently
    text.SetTextWidth(pcbnew.FromMM(TEXT_WIDTH))
    text.SetTextHeight(pcbnew.FromMM(TEXT_HEIGHT))
    text.SetTextThickness(pcbnew.FromMM(TEXT_THICKNESS))

    if visible is not None:
        text.SetVisible(visible)

    count += 1

    print(
        f"{text.GetText()} | "
        f"Width: {pcbnew.ToMM(text.GetTextWidth()):.3f} | "
        f"Height: {pcbnew.ToMM(text.GetTextHeight()):.3f} | "
        f"Thickness: {pcbnew.ToMM(text.GetTextThickness()):.3f}"
    )

# ==========================================
# FOOTPRINT TEXTS
# ==========================================

for footprint in board.GetFootprints():

    adjust_text(footprint.Reference(), REF_VISIBLE)
    adjust_text(footprint.Value(), VALUE_VISIBLE)

    for item in footprint.GraphicalItems():

        if hasattr(item, "SetTextWidth"):
            adjust_text(item)

# ==========================================
# STANDALONE PCB TEXTS
# ==========================================

for item in board.GetDrawings():

    if isinstance(item, pcbnew.PCB_TEXT):
        adjust_text(item)

# ==========================================
# SAVE PCB
# ==========================================

pcbnew.SaveBoard(str(pcb_path), board)

print(f"\nModified texts: {count}")
print("PCB saved successfully.")

# ==========================================
# VERIFY SAVED DIMENSIONS
# ==========================================

saved_board = pcbnew.LoadBoard(str(pcb_path))

print("\nVERIFYING SAVED FILE:")

for footprint in saved_board.GetFootprints():

    text = footprint.Reference()

    if text.GetLayer() == TARGET_LAYER:

        print(
            f"{text.GetText()}: "
            f"{pcbnew.ToMM(text.GetTextWidth()):.3f} x "
            f"{pcbnew.ToMM(text.GetTextHeight()):.3f} mm"
        )
