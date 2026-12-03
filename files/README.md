# Xilinx-Eval-Board -> 87 x 113 mm + freerouting

## Run order
1. `python route_board.py prepare Xilinx-Eval-Board.kicad_pcb`            (plain Python 3, already run -> files in this folder)
2. Open `Xilinx-Eval-Board_87x113.kicad_pcb` in KiCad, look at the placement, fix anything you dislike, run DRC.
3. `"C:\Program Files\KiCad\10.0\bin\python.exe" route_board.py route Xilinx-Eval-Board_87x113.kicad_pcb --jar freerouting.jar`
   (KiCad's own Python is needed for `pcbnew`; freerouting from https://github.com/freerouting/freerouting/releases, Java 17+/21)
   If your freerouting version opens a GUI or rejects a flag use `--freerouting-args "..."`.
4. `python route_board.py report Xilinx-Eval-Board_87x113_routed.kicad_pcb`

## What `prepare` did (tested here)
* outline 87.0 x 113.0 mm (swap `BOARD_W/BOARD_H` for landscape)
* 565 footprints re-placed, 0 new courtyard overlaps, nothing outside the outline.
  Edge connectors stay on their old edge in the old order; R/C/FB/LED travel with their IC;
  DDR3 (U7) and Ethernet PHY (U6) are pulled to ~15 mm from the FPGA (they were 92 mm away).
  The 12 overlaps that already existed in your layout (parts inside connector courtyards) are left alone.
* 2 -> 4 copper layers: In1 = GND plane, In2 = VCC3V3 plane (`EXTRA_SIGNAL_LAYERS = 2` gives 6 layers)
* 10 net classes + 97 net patterns written to the .kicad_pro, 34 differential pairs detected

| class | track | clearance | via dia/drill | nets |
|---|---|---|---|---|
| Default | 0.15 | 0.10 | 0.45/0.20 | everything else |
| PWR_HI | 0.60 | 0.15 | 0.60/0.30 | VCC5V0, VUSB, VBUS, JPR5V0, REG5V0, VU, VREG |
| PWR_MID | 0.30 | 0.12 | 0.45/0.20 | VCC0V95, DDR1V35, VCC1V8, +3V3, ETH_3V3, VCC3V3 |
| PWR_ANALOG | 0.20 | 0.12 | 0.45/0.20 | AVCC*, XADC* |
| CLOCK | 0.15 | 0.20 | 0.45/0.20 | GCLK100, ETH/QSPI/TCK clocks, crystal nets |
| DDR3_SE | 0.15 | 0.12 | 0.45/0.20 | DDR3_* (about 50 ohm) |
| DDR3_DIFF | 0.11 | 0.13 (=gap) | 0.45/0.20 | DDR3_CLK0, DQS0/1 (about 100 ohm) |
| DIFF_100 | 0.11 | 0.13 (=gap) | 0.45/0.20 | Ethernet TD/RD, Pmod JB/JC pairs |
| USB_DIFF | 0.13 | 0.11 (=gap) | 0.45/0.20 | USB_P/N (about 90 ohm) |
| DIFF_ANALOG | 0.15 | 0.15 | 0.45/0.20 | AD*, CK_AN*, XADC_V*, SNS* pairs |

Impedances are IPC-2141 estimates for 0.0994 mm prepreg, Er 4.1 (JLC04161H-3313). Check them with your fab's calculator.

## Not tested here / limits (please read)
* The `route` stage (pcbnew + freerouting) could NOT be run in my sandbox (no KiCad, no internet). Expect to fix small API/flag differences.
* The plane zones are written in KiCad-10 syntax from memory; `route` re-creates them through the API if KiCad did not load them.
* freerouting does not do coupled differential routing or length matching. It uses width/clearance per class only.
  `report` prints P/N skew and DDR3 byte-lane spread; tune those in KiCad (Route > Tune length).
* A 0.8 mm BGA with 0.45/0.20 vias needs a fab that supports them (JLCPCB 4/6-layer does).
* Only VCC3V3 has a plane; the 0V95 core, 1V35 and 1V8 rails are wide tracks - add local pours around the FPGA/DDR3.
