#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
route_board.py  --  KiCad 10 board  ->  87 x 113 mm, net classes, freerouting, report
===================================================================================

Stages (run them one by one, or `all`):

  prepare   (plain python3, no KiCad needed)
            * outline  -> 87.0 x 113.0 mm
            * re-places every footprint so it fits the smaller board
              (edge connectors stay on their edge, decoupling / support
              passives travel with the IC they belong to, overlaps removed)
            * adds inner layers (GND plane + VCC3V3 plane, optional extra signal layers)
            * writes net classes (track width, clearance, via size, diff-pair
              width/gap) into the .kicad_pro and detects all differential pairs
            * writes a placement preview PNG

  route     (needs KiCad's python: `pcbnew` module, and a freerouting jar + Java)
            * exports Specctra DSN, runs freerouting, imports the SES result,
              refills zones, saves the routed board

  report    (plain python3)
            * per-class track widths / via sizes actually used
            * differential-pair length skew, DDR3 group length spread

  all       prepare + route + report

Usage examples
  python route_board.py prepare Xilinx-Eval-Board.kicad_pcb
  "C:/Program Files/KiCad/10.0/bin/python.exe" route_board.py route build/Xilinx-Eval-Board_87x113.kicad_pcb --jar freerouting.jar
  python route_board.py report build/Xilinx-Eval-Board_87x113_routed.kicad_pcb

All numbers that you may want to change are in the CONFIG block right below.
"""
import argparse, collections, fnmatch, json, math, os, re, shutil, subprocess, sys, uuid

# =============================================================================
# CONFIG  (all dimensions in mm)
# =============================================================================
BOARD_W, BOARD_H = 87.0, 113.0          # 8.7 cm x 11.3 cm  (swap them if you want landscape)
OLD_W,   OLD_H   = 150.0, 150.0         # outline of the file you uploaded
ORIGIN           = (350.0, 0.0)         # top-left corner of the outline (same origin as the original)

# --- layer plan ---------------------------------------------------------------
# 4-layer default: F.Cu signal | In1 GND plane | In2 VCC3V3 plane | B.Cu signal
# If freerouting cannot finish with 4 layers, set EXTRA_SIGNAL_LAYERS = 2 (6-layer):
#   F.Cu | In1 GND | In2 signal | In3 signal | In4 VCC3V3 | B.Cu
EXTRA_SIGNAL_LAYERS = 0
GND_NET, PWR_PLANE_NET = "GND", "VCC3V3"

# --- fab capability (JLCPCB-class 4/6 layer process) --------------------------
MIN_TRACK, MIN_SPACE = 0.09, 0.09
MIN_VIA_DIA, MIN_VIA_DRILL = 0.45, 0.20
COPPER_EDGE_CLEARANCE = 0.30
PLANE_PULLBACK = 0.40                    # plane copper stays this far from the board edge

# --- net classes ---------------------------------------------------------------
# Impedances were estimated (IPC-2141 microstrip) for prepreg 0.0994 mm / Er 4.1 / 1 oz
# outer copper (JLC04161H-3313 stackup).  Re-check with your fab's calculator!
#   0.15 mm  single ended  ~ 50 ohm
#   0.11 / 0.13 gap        ~ 100 ohm differential  (DDR3 CK/DQS, Ethernet, Pmod pairs)
#   0.13 / 0.11 gap        ~  90 ohm differential  (USB)
NETCLASSES = [
    # name,        track, clearance, via_dia, via_drill, dp_width, dp_gap
    ("Default",     0.15, 0.10, 0.45, 0.20, 0.15, 0.15),
    ("PWR_HI",      0.60, 0.15, 0.60, 0.30, 0.60, 0.20),   # 5 V / USB / input rails  (~2 A)
    ("PWR_MID",     0.30, 0.12, 0.45, 0.20, 0.30, 0.15),   # 0V95 / 1V35 / 1V8 / 3V3 rails
    ("PWR_ANALOG",  0.20, 0.12, 0.45, 0.20, 0.20, 0.15),   # AVCC / XADC supplies + refs
    ("CLOCK",       0.15, 0.20, 0.45, 0.20, 0.15, 0.20),   # extra spacing against crosstalk
    ("DDR3_SE",     0.15, 0.12, 0.45, 0.20, 0.15, 0.15),   # 50 ohm single-ended
    ("DDR3_DIFF",   0.11, 0.13, 0.45, 0.20, 0.11, 0.13),   # 100 ohm CK / DQS
    ("DIFF_100",    0.11, 0.13, 0.45, 0.20, 0.11, 0.13),   # Ethernet TD/RD, Pmod JB/JC
    ("USB_DIFF",    0.13, 0.11, 0.45, 0.20, 0.13, 0.11),   # 90 ohm
    ("DIFF_ANALOG", 0.15, 0.15, 0.45, 0.20, 0.15, 0.15),   # XADC AD*/CK_AN*, sense pairs
]
# lower number = higher priority in KiCad
CLASS_PRIORITY = {"PWR_HI": 0, "PWR_MID": 1, "PWR_ANALOG": 2, "CLOCK": 3, "USB_DIFF": 4,
                  "DDR3_DIFF": 5, "DIFF_100": 6, "DIFF_ANALOG": 7, "DDR3_SE": 8}

PWR_HI_NETS     = ["VCC5V0", "VUSB", "/USB and UART Sheet/VBUS", "JPR5V0", "REG5V0", "VU", "VREG"]
PWR_MID_NETS    = ["VCC0V95", "DDR1V35", "VCC1V8", "+3V3", "ETH_3V3", "VCC3V3"]
PWR_ANALOG_NETS = ["AVCC1V8", "AVCC3V3", "XADC1V8", "XADCVREF", "XADCGND"]
CLOCK_NETS      = ["GCLK100", "ETH_REF_CLK", "ETH_TX_CLK", "ETH_RX_CLK", "QSPI_SCK", "TCK",
                   "/USB and UART Sheet/OSCI", "/USB and UART Sheet/OSCI_R",
                   "Net-(U6-X1)", "Net-(U6-X2)"]
DDR3_SE_PATTERN = "DDR3_*"               # the DDR3 CK / DQS pairs are caught first (higher priority)

# --- placement -----------------------------------------------------------------
PLACE_GAP         = 0.15                 # extra gap between courtyards
PLACE_EDGE_MARGIN = 0.60                 # keep courtyards this far from the outline
FOLLOW_RADIUS     = 6.0                  # passive within this distance of an IC travels with it
FOLLOWER_RE = re.compile(r"^(R|C|FB|LD|RILIM|RFAULT)\d*$")
EDGE_SNAP   = 3.5                        # parts this close to an old edge are edge-locked

# --- freerouting ---------------------------------------------------------------
FREEROUTING_PASSES = 100


# =============================================================================
# small s-expression helpers
# =============================================================================
def _tok(s):
    return re.findall(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()"]+', s)

def sx_parse(s):
    stack = [[]]
    for t in _tok(s):
        if t == "(":
            stack.append([])
        elif t == ")":
            x = stack.pop(); stack[-1].append(x)
        else:
            stack[-1].append(t[1:-1].replace('\\"', '"') if t[0] == '"' else t)
    return stack[0][0]

def sx_find(n, k):
    return [c for c in n if isinstance(c, list) and c and c[0] == k]

def top_level_blocks(text):
    """[(start, end, keyword)] for every direct child of the root (kicad_pcb ...) list."""
    out, depth, i, n = [], 0, 0, len(text)
    start = None
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "(":
            depth += 1
            if depth == 2:
                start = i
        elif c == ")":
            if depth == 2:
                m = re.match(r"\(\s*([^\s()\"]+)", text[start:start + 60])
                out.append((start, i + 1, m.group(1) if m else "?"))
            depth -= 1
        i += 1
    return out

def apply_edits(text, edits):
    """edits = [(start, end, new)] non overlapping"""
    for s, e, new in sorted(edits, key=lambda x: -x[0]):
        text = text[:s] + new + text[e:]
    return text

def fnum(v):
    return ("%.6f" % v).rstrip("0").rstrip(".")


# =============================================================================
# net naming helpers  (class assignment + differential pair detection)
# =============================================================================
def pair_key(name):
    """(key, 'P'|'N') for names that look like one leg of a differential pair"""
    for style, rx in (("u", r"^(.*)_([PN])$"), ("s", r"^(.*)([+-])$"), ("p", r"^(.*)([+-])\)$")):
        m = re.match(rx, name)
        if m:
            return (style + "|" + m.group(1), "P" if m.group(2) in ("P", "+") else "N")
    return None

def detect_pairs(netnames):
    legs = collections.defaultdict(dict)
    for n in netnames:
        k = pair_key(n)
        if k:
            legs[k[0]][k[1]] = n
    return sorted((v["P"], v["N"]) for v in legs.values() if "P" in v and "N" in v)

def classify_pair(p):
    u = p.upper()
    if "USB" in u:                                   return "USB_DIFF"
    if u.startswith("DDR3_"):                        return "DDR3_DIFF"
    if re.search(r"(^|[-_(])(TD|RD)[+-]", u):        return "DIFF_100"   # RJ45 magnetics
    if re.match(r"^J[BC]\d", u):                     return "DIFF_100"   # Pmod JB / JC
    return "DIFF_ANALOG"                              # AD*, CK_AN*, V_P, SNS*, XADC_V*

def build_class_assignment(netnames):
    """returns ordered list of (netclass, pattern)"""
    present = set(netnames)
    pats = []
    for n in PWR_HI_NETS:     pats.append(("PWR_HI", n))
    for n in PWR_MID_NETS:    pats.append(("PWR_MID", n))
    for n in PWR_ANALOG_NETS: pats.append(("PWR_ANALOG", n))
    for n in CLOCK_NETS:      pats.append(("CLOCK", n))
    for p, n in detect_pairs(netnames):
        c = classify_pair(p)
        pats.append((c, p)); pats.append((c, n))
    pats.append(("DDR3_SE", DDR3_SE_PATTERN))
    out = []
    for c, p in pats:                                # keep only patterns that hit something
        if any(fnmatch.fnmatchcase(n, p) for n in present):
            out.append((c, p))
    return out


# =============================================================================
# reading the board
# =============================================================================
class Item:
    __slots__ = ("ref", "name", "side", "tht", "x", "y", "rot", "lcx", "lcy", "hw", "hh",
                 "x0", "y0", "follower", "anchor", "off", "lock", "mass", "block", "nets", "pinned")

def load_items(text, blocks):
    items = []
    for (s, e, kw) in blocks:
        if kw != "footprint":
            continue
        txt = text[s:e]
        node = sx_parse(txt)
        it = Item()
        it.block = (s, e)
        it.name = node[1]
        it.ref = next((p[2] for p in sx_find(node, "property") if p[1] == "Reference"), "?")
        it.side = "B" if sx_find(node, "layer")[0][1].startswith("B.") else "F"
        at = sx_find(node, "at")[0]
        it.x, it.y = float(at[1]), float(at[2])
        it.rot = float(at[3]) if len(at) > 3 else 0.0
        it.x0, it.y0 = it.x, it.y
        it.tht = any(p[2] in ("thru_hole", "np_thru_hole") for p in sx_find(node, "pad"))
        pts = []
        for g in node:
            if isinstance(g, list) and g and g[0] in ("fp_rect", "fp_line", "fp_poly", "fp_circle", "fp_arc"):
                lay = sx_find(g, "layer")
                if lay and "CrtYd" in lay[0][1]:
                    for k in ("start", "end", "center", "mid"):
                        for q in sx_find(g, k):
                            pts.append((float(q[1]), float(q[2])))
                    for q in sx_find(g, "pts"):
                        for xy in sx_find(q, "xy"):
                            pts.append((float(xy[1]), float(xy[2])))
        if not pts:                                   # fall back to pad extents
            for p in sx_find(node, "pad"):
                pa, sz = sx_find(p, "at")[0], sx_find(p, "size")[0]
                px, py = float(pa[1]), float(pa[2])
                w, h = float(sz[1]) / 2, float(sz[2]) / 2
                pts += [(px - w - .25, py - h - .25), (px + w + .25, py + h + .25)]
        if not pts:
            pts = [(-0.5, -0.5), (0.5, 0.5)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        it.lcx, it.lcy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        it.hw, it.hh = (max(xs) - min(xs)) / 2, (max(ys) - min(ys)) / 2
        it.follower, it.anchor, it.off, it.lock = False, None, (0.0, 0.0), None
        it.pinned = False
        it.nets = {n[1] for p in sx_find(node, "pad") for n in sx_find(p, "net")}
        it.mass = max(0.5, 4 * it.hw * it.hh) ** 1.3
        items.append(it)
    return items

def rot_vec(lx, ly, rot):
    """KiCad: positive angle = counter-clockwise on screen (y down)"""
    c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))
    return lx * c + ly * s, -lx * s + ly * c

def obb(it):
    ox, oy = rot_vec(it.lcx, it.lcy, it.rot)
    c, s = math.cos(math.radians(it.rot)), math.sin(math.radians(it.rot))
    return (it.x + ox, it.y + oy, it.hw, it.hh, (c, -s), (s, c))   # centre, half sizes, ux, uy

def obb_aabb(o):
    cx, cy, hw, hh, ux, uy = o
    ex = hw * abs(ux[0]) + hh * abs(uy[0])
    ey = hw * abs(ux[1]) + hh * abs(uy[1])
    return cx - ex, cy - ey, cx + ex, cy + ey

def sat_push(a, b, gap):
    """minimum translation (dx, dy, depth) that moves a away from b, or None"""
    best = None
    d = (a[0] - b[0], a[1] - b[1])
    for ax in (a[4], a[5], b[4], b[5]):
        ra = a[2] * abs(ax[0] * a[4][0] + ax[1] * a[4][1]) + a[3] * abs(ax[0] * a[5][0] + ax[1] * a[5][1])
        rb = b[2] * abs(ax[0] * b[4][0] + ax[1] * b[4][1]) + b[3] * abs(ax[0] * b[5][0] + ax[1] * b[5][1])
        dist = d[0] * ax[0] + d[1] * ax[1]
        pen = ra + rb + gap - abs(dist)
        if pen <= 0:
            return None
        if best is None or pen < best[2]:
            sgn = 1.0 if dist >= 0 else -1.0
            best = (ax[0] * sgn, ax[1] * sgn, pen)
    return best


# =============================================================================
# placement into the smaller board
# =============================================================================
def point_obb_dist(px, py, o):
    cx, cy, hw, hh, ux, uy = o
    dx, dy = px - cx, py - cy
    lx, ly = dx * ux[0] + dy * ux[1], dx * uy[0] + dy * uy[1]
    return math.hypot(max(abs(lx) - hw, 0), max(abs(ly) - hh, 0))

POWER_NET_RE = re.compile(r"(^|/)(GND|XADCGND|\+?\d?V\d+|VCC|VU|VUSB|VREG|REG5V0|JPR5V0|AVCC|XADC1V8|DDR1V35|ETH_3V3|VBUS)", re.I)

def _sides(i):
    return "BOTH" if i.tht else i.side

def _collide(a, b):
    sa, sb = _sides(a), _sides(b)
    return sa == sb or "BOTH" in (sa, sb)

def original_overlaps(items):
    """pairs that already overlap in the uploaded layout (parts sitting inside connector courtyards etc.)"""
    out, o = set(), [(i, obb(i)) for i in items]
    for x in range(len(o)):
        for y in range(x + 1, len(o)):
            a, oa = o[x]; b, ob = o[y]
            if not _collide(a, b):
                continue
            aa, ab = obb_aabb(oa), obb_aabb(ob)
            if aa[2] < ab[0] or ab[2] < aa[0] or aa[3] < ab[1] or ab[3] < aa[1]:
                continue
            r = sat_push(oa, ob, 0.0)
            if r and r[2] > 0.02:
                out.add(frozenset((a.ref, b.ref)))
    return out

def layout_edges(items, anchors, log):
    """connectors that sat on an old edge: keep them on that edge, in the same order, evenly squeezed"""
    X0, Y0 = ORIGIN
    X1, Y1 = X0 + BOARD_W, Y0 + BOARD_H
    ox1, oy1 = X0 + OLD_W, Y0 + OLD_H
    sx, sy = BOARD_W / OLD_W, BOARD_H / OLD_H
    m, gap = PLACE_EDGE_MARGIN, 0.4
    groups = collections.defaultdict(list)
    for it in anchors:
        if it.lock:
            groups[it.lock].append(it)
    for (ax, side), lst in groups.items():
        horiz = (ax == "y")                       # top / bottom edge: parts run along x
        lo, hi = (X0 + m, X1 - m) if horiz else (Y0 + m, Y1 - m)
        info = []
        for it in lst:
            a = obb_aabb(obb(it))
            c = (a[0] + a[2]) / 2 if horiz else (a[1] + a[3]) / 2
            half = ((a[2] - a[0]) if horiz else (a[3] - a[1])) / 2
            tgt = (X0 + (c - X0) * sx) if horiz else (Y0 + (c - Y0) * sy)
            info.append([c, half, tgt, it, c - ((it.x) if horiz else (it.y))])
        info.sort(key=lambda r: r[0])
        pos, prev_end = [], lo
        for r in info:                            # forward sweep
            p = max(r[2], prev_end + r[1]); pos.append(p); prev_end = p + r[1] + gap
        nxt = hi
        for k in range(len(info) - 1, -1, -1):   # backward sweep
            p = min(pos[k], nxt - info[k][1]); pos[k] = p; nxt = p - info[k][1] - gap
        if pos and pos[0] - info[0][1] < lo - 1e-6:
            log("   WARNING: connectors on the %s edge need more length than the board has: %s"
                % (side, ", ".join(r[3].ref for r in info)))
        for r, p in zip(info, pos):
            it = r[3]
            if horiz: it.x = p - r[4]
            else:     it.y = p - r[4]

def pin_ties(items, tie, byid, exempt, log):
    """put big, tightly coupled ICs (DDR3, PHY ...) as close to their partner as the big parts allow"""
    X0, Y0 = ORIGIN
    X1, Y1 = X0 + BOARD_W, Y0 + BOARD_H
    m = PLACE_EDGE_MARGIN
    members = collections.defaultdict(list)
    for i in items:
        if i.follower:
            members[id(i.anchor)].append(i)
    big = [i for i in items if 4 * i.hw * i.hh >= 20.0 or i.lock]
    def free(group, dx, dy, others):
        for i in group:
            ox, oy = i.x, i.y
            i.x, i.y = ox + dx, oy + dy
            o = obb(i); a = obb_aabb(o)
            i.x, i.y = ox, oy
            if a[0] < X0 + m or a[2] > X1 - m or a[1] < Y0 + m or a[3] > Y1 - m:
                return False
            for j in others:
                if j in group or not _collide(i, j) or frozenset((i.ref, j.ref)) in exempt:
                    continue
                oj = obb_aabb(obb(j))
                if a[2] < oj[0] or oj[2] < a[0] or a[3] < oj[1] or oj[3] < a[1]:
                    continue
                if sat_push(o, obb(j), PLACE_GAP):
                    return False
        return True
    pinned = []
    for p, (q, w) in sorted(tie.items(), key=lambda kv: -kv[1][1]):
        light, heavy = byid[p], byid[q]
        if 4 * light.hw * light.hh < 20.0:
            continue
        group = [light] + members[p]
        ho = obb(heavy)
        found = None
        for ring in range(0, 200):
            r = ring * 0.5
            npts = max(1, int(2 * math.pi * r / 0.5))
            cands = []
            for t in range(npts):
                ang = 2 * math.pi * t / npts
                tx, ty = ho[0] + r * math.cos(ang), ho[1] + r * math.sin(ang)
                cands.append((tx - light.x, ty - light.y))
            for dx, dy in cands:
                if free(group, dx, dy, big):
                    found = (dx, dy); break
            if found:
                break
        if found:
            for i in group:
                i.x += found[0]; i.y += found[1]
            light.pinned = True
            pinned.append(light.ref)
    log("   pinned next to partner IC: %s" % ", ".join("%s(%.0f mm from %s)" % (
        r, math.dist((byid_ref(items, r).x, byid_ref(items, r).y), (byid[tie_of(tie, items, r)].x, byid[tie_of(tie, items, r)].y)),
        byid[tie_of(tie, items, r)].ref) for r in pinned))
    return

def byid_ref(items, ref):
    return next(i for i in items if i.ref == ref)

def tie_of(tie, items, ref):
    i = byid_ref(items, ref)
    return tie[id(i)][0]

def legalize(items, exempt, log):
    """move every group (part + its passives) that still overlaps to the nearest free spot"""
    X0, Y0 = ORIGIN
    X1, Y1 = X0 + BOARD_W, Y0 + BOARD_H
    m = PLACE_EDGE_MARGIN
    groups = collections.defaultdict(list)
    for i in items:
        groups[id(i.anchor) if i.follower else id(i)].append(i)
    byid = {id(i): i for i in items}
    cell = 8.0
    def build_grid():
        g = collections.defaultdict(list)
        for i in items:
            a = obb_aabb(obb(i))
            for gx in range(int(a[0] // cell), int(a[2] // cell) + 1):
                for gy in range(int(a[1] // cell), int(a[3] // cell) + 1):
                    g[(gx, gy)].append(i)
        return g
    def group_ok(members, dx, dy, grid, memberset):
        for i in members:
            ox, oy = i.x, i.y
            i.x, i.y = ox + dx, oy + dy
            o = obb(i); a = obb_aabb(o)
            i.x, i.y = ox, oy
            if a[0] < X0 + m or a[2] > X1 - m or a[1] < Y0 + m or a[3] > Y1 - m:
                if not i.lock:
                    return False
            seen = set()
            for gx in range(int(a[0] // cell), int(a[2] // cell) + 1):
                for gy in range(int(a[1] // cell), int(a[3] // cell) + 1):
                    for j in grid.get((gx, gy), ()):
                        if id(j) in memberset or id(j) in seen:
                            continue
                        seen.add(id(j))
                        if not _collide(i, j) or frozenset((i.ref, j.ref)) in exempt:
                            continue
                        r = sat_push(o, obb(j), PLACE_GAP)
                        if r:
                            return False
        return True
    moved = 0
    for rnd in range(12):
        over, _ = check_placement(items, exempt)
        bad = {r for a, b, d in over for r in (a, b)}
        todo = []
        for k, mem in groups.items():
            if not any(i.ref in bad for i in mem):
                continue
            anchor = byid[k]
            movable_anchor = (anchor.ref in bad) and not anchor.lock and not anchor.pinned
            if movable_anchor and (rnd < 2 or 4 * anchor.hw * anchor.hh < 20.0):
                todo.append(mem)                 # small part: move it together with its passives
            else:                                # big / fixed part stays; only the offending passives move
                todo += [[i] for i in mem if i.ref in bad and i.follower]
                if not any(i.follower and i.ref in bad for i in mem) and movable_anchor:
                    todo.append(mem)
        if not todo:
            break
        todo.sort(key=lambda mem: max(i.hw * i.hh for i in mem))      # small parts first, big ICs stay put
        for mem in todo:
            grid = build_grid()
            ms = {id(i) for i in mem}
            if group_ok(mem, 0, 0, grid, ms):
                continue
            found = None
            step = 0.5
            for ring in range(1, 160):
                best = None
                r = ring * step
                npts = max(8, int(2 * math.pi * r / step))
                for t in range(npts):
                    ang = 2 * math.pi * t / npts
                    dx, dy = r * math.cos(ang), r * math.sin(ang)
                    if group_ok(mem, dx, dy, grid, ms):
                        best = (dx, dy); break
                if best:
                    found = best; break
            if found:
                for i in mem:
                    i.x += found[0]; i.y += found[1]
                moved += 1
    log("   legalization moved %d groups" % moved)

def place(items, log=print):
    X0, Y0 = ORIGIN
    X1, Y1 = X0 + BOARD_W, Y0 + BOARD_H
    ox1, oy1 = X0 + OLD_W, Y0 + OLD_H
    sx, sy = BOARD_W / OLD_W, BOARD_H / OLD_H
    exempt = original_overlaps(items)

    # 1. followers: small R/C/FB/LED close to an IC or connector move together with it
    anchors = [i for i in items if not FOLLOWER_RE.match(i.ref)]
    for it in items:
        if not FOLLOWER_RE.match(it.ref):
            continue
        best, bd = None, FOLLOW_RADIUS
        for a in anchors:
            d = point_obb_dist(it.x, it.y, obb(a))
            if d < bd:
                best, bd = a, d
        if best:
            it.follower, it.anchor = True, best
            it.off = (it.x - best.x, it.y - best.y)
        else:
            anchors.append(it)               # lonely passive: treated like an anchor

    # 2. connectors that sit on / over an old edge stay on that edge
    for it in anchors:
        if it.ref[0] != "J":
            continue
        a = obb_aabb(obb(it))
        if   a[0] < X0 + EDGE_SNAP:  it.lock = ("x", "L")
        elif a[2] > ox1 - EDGE_SNAP: it.lock = ("x", "R")
        elif a[1] < Y0 + EDGE_SNAP:  it.lock = ("y", "T")
        elif a[3] > oy1 - EDGE_SNAP: it.lock = ("y", "B")

    # 3. connectivity weights between anchors (power / ground / big fan-out nets ignored)
    owner = {id(i): (i.anchor if i.follower else i) for i in items}
    pads = collections.defaultdict(set)
    for i in items:
        for n in i.nets:
            if n and not POWER_NET_RE.search(n) and not n.startswith("unconnected"):
                pads[n].add(id(owner[id(i)]))
    byid = {id(i): i for i in anchors}
    W = collections.defaultdict(float)
    for n, members in pads.items():
        if 2 <= len(members) <= 12:
            w = 1.0 / (len(members) - 1)
            ms = list(members)
            for x in range(len(ms)):
                for y in range(x + 1, len(ms)):
                    W[(ms[x], ms[y])] += w; W[(ms[y], ms[x])] += w
    nbr = collections.defaultdict(list)
    for (p, q), w in W.items():
        nbr[p].append((q, w))

    # 4. first guess: scale anchors, edge connectors keep their edge distance and are laid out in order
    for it in anchors:
        nx = X0 + (it.x - X0) * sx
        ny = Y0 + (it.y - Y0) * sy
        if it.lock:
            ax, side = it.lock
            if ax == "x": nx = it.x if side == "L" else it.x - (ox1 - X1); ny = it.y
            else:         ny = it.y if side == "T" else it.y - (oy1 - Y1); nx = it.x
        it.x, it.y = nx, ny
    layout_edges(items, anchors, log)
    for it in items:
        if it.lock:
            it.mass = 1e9
    for it in items:
        if it.follower:
            it.x, it.y = it.anchor.x + it.off[0], it.anchor.y + it.off[1]
    # strong ties: a light part with >= TIE_MIN shared signal nets is pulled towards its heavier partner
    TIE_MIN = 6.0
    tie = {}
    for p, lst in nbr.items():
        for q, w in lst:
            if w >= TIE_MIN and byid[q].mass > 1.5 * byid[p].mass and not byid[p].lock:
                if p not in tie or w > tie[p][1]:
                    tie[p] = (q, w)
    log("   strong ties pulled together: %s" % ", ".join("%s->%s" % (byid[p].ref, byid[q].ref) for p, (q, w) in tie.items()))

    # 5. relaxation: connectivity attraction (first phase) + collision removal
    cell, m = 8.0, PLACE_EDGE_MARGIN
    ATTRACT_PASSES, TOTAL = 300, 2500
    last = (0, 0.0)
    for it_no in range(TOTAL):
        grid, obbs = collections.defaultdict(list), {}
        for i in items:
            o = obb(i); obbs[id(i)] = o
            a = obb_aabb(o)
            for gx in range(int(a[0] // cell), int(a[2] // cell) + 1):
                for gy in range(int(a[1] // cell), int(a[3] // cell) + 1):
                    grid[(gx, gy)].append(i)
        disp = collections.defaultdict(lambda: [0.0, 0.0])
        seen, maxd, ncol = set(), 0.0, 0
        for lst in grid.values():
            for ai in range(len(lst)):
                for bi in range(ai + 1, len(lst)):
                    a, b = lst[ai], lst[bi]
                    key = (id(a), id(b)) if id(a) < id(b) else (id(b), id(a))
                    if key in seen or not _collide(a, b) or frozenset((a.ref, b.ref)) in exempt:
                        continue
                    seen.add(key)
                    r = sat_push(obbs[id(a)], obbs[id(b)], PLACE_GAP)
                    if not r:
                        continue
                    ncol += 1; maxd = max(maxd, r[2])
                    wa = b.mass / (a.mass + b.mass); wb = 1 - wa
                    d = r[2] * 0.6
                    disp[id(a)][0] += r[0] * d * wa; disp[id(a)][1] += r[1] * d * wa
                    disp[id(b)][0] -= r[0] * d * wb; disp[id(b)][1] -= r[1] * d * wb
        last = (ncol, maxd)
        alpha = 0.05 * max(0.0, 1 - it_no / ATTRACT_PASSES)          # attraction fades out
        for i in items:
            dx, dy = disp[id(i)] if id(i) in disp else (0.0, 0.0)
            if i.lock:
                continue
            if i.follower:
                tx, ty = i.anchor.x + i.off[0], i.anchor.y + i.off[1]
                dx += (tx - i.x) * 0.25; dy += (ty - i.y) * 0.25
            elif alpha > 0 and id(i) in tie:
                q = byid[tie[id(i)][0]]
                dx += (q.x - i.x) * alpha; dy += (q.y - i.y) * alpha
            i.x += dx; i.y += dy
            a = obb_aabb(obb(i))
            if a[0] < X0 + m: i.x += X0 + m - a[0]
            if a[2] > X1 - m: i.x -= a[2] - (X1 - m)
            if a[1] < Y0 + m: i.y += Y0 + m - a[1]
            if a[3] > Y1 - m: i.y -= a[3] - (Y1 - m)
        if it_no > ATTRACT_PASSES and maxd < 0.01:
            break
    log("   relaxation: %d passes, worst remaining overlap %.3f mm, %d colliding pairs" % (it_no + 1, last[1], last[0]))
    pin_ties(items, tie, byid, exempt, log)
    legalize(items, exempt, log)
    return exempt

def check_placement(items, exempt=frozenset()):
    """independent final check: overlaps + parts outside outline"""
    X0, Y0 = ORIGIN
    X1, Y1 = X0 + BOARD_W, Y0 + BOARD_H
    over = []
    obbs = [(i, obb(i)) for i in items]
    for ai in range(len(obbs)):
        a, oa = obbs[ai]
        aa = obb_aabb(oa)
        for bi in range(ai + 1, len(obbs)):
            b, ob = obbs[bi]
            if not _collide(a, b) or frozenset((a.ref, b.ref)) in exempt:
                continue
            ab = obb_aabb(ob)
            if aa[2] < ab[0] or ab[2] < aa[0] or aa[3] < ab[1] or ab[3] < aa[1]:
                continue
            r = sat_push(oa, ob, 0.0)
            if r and r[2] > 0.02:
                over.append((a.ref, b.ref, round(r[2], 2)))
    outside = []
    for i, o in obbs:
        a = obb_aabb(o)
        tol = 0.05
        if i.lock:
            continue
        if a[0] < X0 - tol or a[2] > X1 + tol or a[1] < Y0 - tol or a[3] > Y1 + tol:
            outside.append(i.ref)
    return over, outside

def render_preview(items, path):
    try:
        import matplotlib; matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Polygon, Rectangle
    except Exception:
        return False
    X0, Y0 = ORIGIN
    fig, ax = plt.subplots(figsize=(7.5, 9.6), dpi=130)
    ax.add_patch(Rectangle((X0, Y0), BOARD_W, BOARD_H, fill=False, ec="k", lw=1.5))
    for i in items:
        cx, cy, hw, hh, ux, uy = obb(i)
        pts = [(cx + sa * hw * ux[0] + sb * hh * uy[0], cy + sa * hw * ux[1] + sb * hh * uy[1])
               for sa, sb in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        col = "#c0392b" if i.tht else ("#2e86c1" if i.side == "F" else "#d4ac0d")
        big = i.hw * i.hh > 12
        ax.add_patch(Polygon(pts, closed=True, fc=col, ec="k", lw=0.25, alpha=0.55 if not big else 0.4))
        if big or i.ref[0] in "UJ":
            ax.text(cx, cy, i.ref, fontsize=5, ha="center", va="center")
    ax.set_xlim(X0 - 3, X0 + BOARD_W + 3); ax.set_ylim(Y0 + BOARD_H + 3, Y0 - 3)
    ax.set_aspect("equal"); ax.set_title("%.0f x %.0f mm  (blue=top, yellow=bottom, red=through-hole)" % (BOARD_W, BOARD_H), fontsize=8)
    fig.tight_layout(); fig.savefig(path); plt.close(fig)
    return True


# =============================================================================
# PREPARE stage
# =============================================================================
def new_uuid():
    return str(uuid.uuid4())

def plane_zone(layer, net, name):
    X0, Y0 = ORIGIN
    p = PLANE_PULLBACK
    pts = [(X0 + p, Y0 + p), (X0 + BOARD_W - p, Y0 + p), (X0 + BOARD_W - p, Y0 + BOARD_H - p), (X0 + p, Y0 + BOARD_H - p)]
    xy = " ".join("(xy %s %s)" % (fnum(x), fnum(y)) for x, y in pts)
    return ('\t(zone\n\t\t(net "%s")\n\t\t(layer "%s")\n\t\t(uuid "%s")\n\t\t(name "%s")\n'
            '\t\t(hatch edge 0.5)\n\t\t(connect_pads\n\t\t\t(clearance 0.2)\n\t\t)\n\t\t(min_thickness 0.15)\n'
            '\t\t(filled_areas_thickness no)\n\t\t(fill yes\n\t\t\t(thermal_gap 0.2)\n\t\t\t(thermal_bridge_width 0.25)\n\t\t)\n'
            '\t\t(polygon\n\t\t\t(pts\n\t\t\t\t%s\n\t\t\t)\n\t\t)\n\t)\n') % (net, layer, new_uuid(), name, xy)

def layer_plan():
    """[(kicad layer id, name, 'power'|'signal', net or None)] for the inner layers"""
    plan = [(4, "In1.Cu", "power", GND_NET)]
    lid = 6
    for _ in range(EXTRA_SIGNAL_LAYERS):
        plan.append((lid, "In%d.Cu" % (len(plan) + 1), "signal", None)); lid += 2
    plan.append((lid, "In%d.Cu" % (len(plan) + 1), "power", PWR_PLANE_NET))
    return plan

def write_project(src_pro, dst_pro, netnames, log=print):
    pro = json.load(open(src_pro, encoding="utf-8"))
    ns = pro.setdefault("net_settings", {})
    base = {k: v for k, v in (ns.get("classes") or [{}])[0].items()}
    classes = []
    for (name, tw, cl, vd, vdr, dpw, dpg) in NETCLASSES:
        c = dict(base) if base else {}
        c.update({"name": name, "track_width": tw, "clearance": cl, "via_diameter": vd, "via_drill": vdr,
                  "diff_pair_width": dpw, "diff_pair_gap": dpg, "diff_pair_via_gap": dpg,
                  "microvia_diameter": 0.3, "microvia_drill": 0.1,
                  "bus_width": 12, "wire_width": 6, "line_style": 0, "tuning_profile": "",
                  "pcb_color": "rgba(0, 0, 0, 0.000)", "schematic_color": "rgba(0, 0, 0, 0.000)",
                  "priority": 2147483647 if name == "Default" else CLASS_PRIORITY.get(name, 9)})
        classes.append(c)
    ns["classes"] = classes
    assign = build_class_assignment(netnames)
    ns["netclass_patterns"] = [{"netclass": c, "pattern": p} for c, p in assign]
    ns["netclass_assignments"] = None
    ns.setdefault("meta", {"version": 5})
    ds = pro.setdefault("board", {}).setdefault("design_settings", {})
    r = ds.setdefault("rules", {})
    r.update({"min_clearance": MIN_SPACE, "min_track_width": MIN_TRACK, "min_via_diameter": MIN_VIA_DIA,
              "min_through_hole_diameter": MIN_VIA_DRILL, "min_via_annular_width": 0.1,
              "min_copper_edge_clearance": COPPER_EDGE_CLEARANCE})
    json.dump(pro, open(dst_pro, "w", encoding="utf-8"), indent=2)
    return assign

def prepare(src_pcb, outdir, log=print):
    os.makedirs(outdir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(src_pcb))[0]
    dst_pcb = os.path.join(outdir, "%s_%dx%d.kicad_pcb" % (stem, BOARD_W, BOARD_H))
    dst_pro = dst_pcb.replace(".kicad_pcb", ".kicad_pro")
    src_pro = src_pcb.replace(".kicad_pcb", ".kicad_pro")
    text = open(src_pcb, encoding="utf-8").read()
    blocks = top_level_blocks(text)
    kinds = collections.Counter(k for _, _, k in blocks)
    log("1) read board: %s" % dict(kinds))

    items = load_items(text, blocks)
    netnames = sorted({n for (s, e, k) in blocks if k == "footprint"
                       for n in re.findall(r'\(net "([^"]*)"\)', text[s:e])})
    log("   %d footprints, %d nets" % (len(items), len(netnames)))
    if any(k in kinds for k in ("segment", "via", "arc")):
        log("   NOTE: board already contains tracks/vias - they are removed (the board is re-routed from scratch)")

    log("2) placing %d parts on %.1f x %.1f mm" % (len(items), BOARD_W, BOARD_H))
    exempt = place(items, log)
    over, outside = check_placement(items, exempt)
    log("   final check: %d overlapping pairs, %d parts outside the outline" % (len(over), len(outside)))
    if over:
        log("   worst overlaps: %s" % sorted(over, key=lambda t: -t[2])[:12])
    if outside:
        log("   outside: %s" % outside[:20])

    # ---- build the new text
    edits = []
    X0, Y0 = ORIGIN
    for it in items:
        s, e = it.block
        seg = text[s:e]
        m = re.search(r"\n\t\t\(at ([-\d.]+) ([-\d.]+)((?: [-\d.]+)?)\)", seg)
        new = "\n\t\t(at %s %s%s)" % (fnum(it.x), fnum(it.y), m.group(3))
        edits.append((s + m.start(), s + m.end(), new))
        # keepout / rule-area polygons inside a footprint are stored in ABSOLUTE board coordinates,
        # so they must be translated by the same amount as the footprint itself
        ddx, ddy = it.x - it.x0, it.y - it.y0
        if abs(ddx) > 1e-9 or abs(ddy) > 1e-9:
            for zm in re.finditer(r"\n\t\t\(zone\n", seg):
                depth, k = 0, zm.start() + 1
                while True:
                    ch = seg[k]
                    if ch == "(": depth += 1
                    elif ch == ")":
                        depth -= 1
                        if depth == 0: break
                    k += 1
                for pm in re.finditer(r"\(xy ([-\d.]+) ([-\d.]+)\)", seg[zm.start():k]):
                    edits.append((s + zm.start() + pm.start(), s + zm.start() + pm.end(),
                                  "(xy %s %s)" % (fnum(float(pm.group(1)) + ddx), fnum(float(pm.group(2)) + ddy))))
    sx, sy = BOARD_W / OLD_W, BOARD_H / OLD_H
    removed_edge = 0
    for (s, e, k) in blocks:
        seg = text[s:e]
        if k == "gr_line" and '(layer "Edge.Cuts")' in seg:
            edits.append((s, e, "")); removed_edge += 1
        elif k in ("segment", "via", "arc"):
            edits.append((s, e, ""))
        elif k == "gr_text":                       # keep free text inside the smaller board
            m = re.search(r"\n\t\t\(at ([-\d.]+) ([-\d.]+)", seg)
            if m:
                nx = X0 + (float(m.group(1)) - X0) * sx
                ny = Y0 + (float(m.group(2)) - Y0) * sy
                edits.append((s + m.start(), s + m.end(), "\n\t\t(at %s %s" % (fnum(nx), fnum(ny))))
    log("   removed %d old outline lines" % removed_edge)

    outline = ""
    x0, y0, x1, y1 = X0, Y0, X0 + BOARD_W, Y0 + BOARD_H
    for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
        outline += ('\t(gr_line\n\t\t(start %s %s)\n\t\t(end %s %s)\n\t\t(stroke\n\t\t\t(width 0.05)\n\t\t\t(type default)\n\t\t)\n'
                    '\t\t(layer "Edge.Cuts")\n\t\t(uuid "%s")\n\t)\n') % (fnum(a[0]), fnum(a[1]), fnum(b[0]), fnum(b[1]), new_uuid())
    plan = layer_plan()
    zones = "".join(plane_zone(n, net, "%s_PLANE" % net) for (_, n, kind, net) in plan if net)
    # new geometry goes right before the final closing paren
    last = text.rstrip().rfind(")")
    edits.append((last, last, outline + zones))
    # inner layers
    m = re.search(r'\t\t\(0 "F\.Cu" signal\)\n', text)
    inner = "".join('\t\t(%d "%s" %s)\n' % (lid, n, kind) for (lid, n, kind, _) in plan)
    edits.append((m.end(), m.end(), inner))
    new = apply_edits(text, edits)
    open(dst_pcb, "w", encoding="utf-8").write(new)
    log("3) layers: F.Cu + %s + B.Cu  (%d copper layers)" % (" + ".join("%s(%s)" % (n, net or "signal") for _, n, _, net in plan), 2 + len(plan)))

    # sanity: re-parse
    chk = sx_parse(new)
    nfp = len(sx_find(chk, "footprint"))
    assert nfp == len(items), "footprint count changed!"
    log("   re-parse OK, %d footprints, %d zones" % (nfp, len(sx_find(chk, "zone"))))

    assign = write_project(src_pro, dst_pro, netnames, log)
    pairs = detect_pairs(netnames)
    log("4) net classes: %d patterns; %d differential pairs:" % (len(assign), len(pairs)))
    for p, n in pairs:
        log("     %-12s %s / %s" % (classify_pair(p), p, n))
    png = dst_pcb.replace(".kicad_pcb", "_placement.png")
    if render_preview(items, png):
        log("5) placement preview: %s" % png)
    log("\nwrote %s\n      %s" % (dst_pcb, dst_pro))
    return dst_pcb


# =============================================================================
# ROUTE stage  (pcbnew + freerouting)
# =============================================================================
def patch_dsn(dsn_path, log=print):
    """freerouting must treat plane layers as non-routable power layers"""
    t = open(dsn_path, encoding="utf-8", errors="replace").read()
    n = 0
    for _, name, kind, net in layer_plan():
        if kind == "power":
            t, k = re.subn(r"(\(layer\s+%s\s*\(type\s+)signal" % re.escape(name), r"\1power", t)
            n += k
    open(dsn_path, "w", encoding="utf-8").write(t)
    planes = len(re.findall(r"\(plane\s", t))
    log("   DSN patched (%d layer types set to power); %d (plane ...) statements in DSN" % (n, planes))
    if planes == 0:
        log("   WARNING: DSN has no plane statements - GND / %s would have to be routed on the outer layers" % PWR_PLANE_NET)

def find_jar(arg):
    for c in [arg, os.environ.get("FREEROUTING_JAR")] + sorted(
            [os.path.join(".", f) for f in os.listdir(".") if f.lower().startswith("freerouting") and f.endswith(".jar")]):
        if c and os.path.isfile(c):
            return c
    return None

def ensure_planes(board, pcbnew, log):
    """safety net: if KiCad did not load the plane zones written by `prepare`, create them through the API"""
    try:
        have = {}
        for z in board.Zones():
            try:
                if z.GetIsRuleArea():
                    continue
            except Exception:
                pass
            have[z.GetLayerName()] = z.GetNetname()
    except Exception as e:
        log("   (could not inspect zones: %s)" % e); return
    X0, Y0 = ORIGIN
    p = PLANE_PULLBACK
    for _, name, kind, net in layer_plan():
        if not net or have.get(name) == net:
            continue
        log("   creating %s plane on %s through the API" % (net, name))
        z = pcbnew.ZONE(board)
        z.SetLayer(board.GetLayerID(name))
        z.SetNet(board.FindNet(net))
        ol = z.Outline(); ol.NewOutline()
        for x, y in ((X0 + p, Y0 + p), (X0 + BOARD_W - p, Y0 + p), (X0 + BOARD_W - p, Y0 + BOARD_H - p), (X0 + p, Y0 + BOARD_H - p)):
            ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
        z.SetMinThickness(pcbnew.FromMM(0.15))
        board.Add(z)

def route(pcb, jar, extra_args, passes, log=print):
    try:
        import pcbnew
    except ImportError:
        sys.exit("`route` needs KiCad's python (module pcbnew). On Windows run it with\n"
                 '  "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe" route_board.py route ...\n'
                 "On Linux/macOS use the python that ships with / is linked to KiCad.")
    jar = find_jar(jar)
    if not jar:
        sys.exit("freerouting jar not found. Download it from https://github.com/freerouting/freerouting/releases\n"
                 "and pass --jar path/to/freerouting-X.jar (or set FREEROUTING_JAR).")
    base = os.path.splitext(pcb)[0]
    dsn, ses, routed = base + ".dsn", base + ".ses", base + "_routed.kicad_pcb"
    board = pcbnew.LoadBoard(pcb)
    try:
        board.SynchronizeNetsAndNetClasses(False)
    except Exception:
        pass
    ensure_planes(board, pcbnew, log)
    pcbnew.SaveBoard(pcb, board)          # keep the (possibly API-created) planes for later steps
    log("1) export DSN")
    if not pcbnew.ExportSpecctraDSN(board, dsn):
        sys.exit("DSN export failed")
    patch_dsn(dsn, log)
    log("2) freerouting (%d passes) ..." % passes)
    cmd = ["java", "-jar", jar, "-de", dsn, "-do", ses, "-mp", str(passes)] + (extra_args or [])
    log("   " + " ".join(cmd))
    r = subprocess.run(cmd)
    if not os.path.isfile(ses):
        sys.exit("freerouting produced no .ses file (exit code %s)" % r.returncode)
    log("3) import SES")
    board = pcbnew.LoadBoard(pcb)
    if not pcbnew.ImportSpecctraSession(board, ses):
        sys.exit("SES import failed")
    filler = pcbnew.ZONE_FILLER(board)
    filler.Fill(board.Zones())
    pcbnew.SaveBoard(routed, board)
    try:
        un = board.GetConnectivity().GetUnconnectedCount(True)
    except TypeError:
        un = board.GetConnectivity().GetUnconnectedCount()
    log("4) saved %s   (unconnected: %s)" % (routed, un))
    kc = shutil.which("kicad-cli")
    if kc:
        drc = base + "_drc.json"
        subprocess.run([kc, "pcb", "drc", "--format", "json", "--severity-all", "--output", drc, routed])
        log("5) DRC written to %s" % drc)
    return routed


# =============================================================================
# REPORT stage  (pure python on the routed .kicad_pcb)
# =============================================================================
def report(pcb, log=print):
    text = open(pcb, encoding="utf-8").read()
    root = sx_parse(text)
    segs = collections.defaultdict(list); vias = collections.defaultdict(list)
    netmap = {n[1]: n[2] for n in sx_find(root, "net") if len(n) > 2}
    def netname(node):
        n = sx_find(node, "net")
        if not n: return None
        v = n[0][1]
        return netmap.get(v, v)
    for s in sx_find(root, "segment") + sx_find(root, "arc"):
        a = sx_find(s, "start")[0]; b = sx_find(s, "end")[0]
        w = float(sx_find(s, "width")[0][1]); L = sx_find(s, "layer")[0][1]
        if s[0] == "arc":
            m = sx_find(s, "mid")[0]
            p0 = (float(a[1]), float(a[2])); pm = (float(m[1]), float(m[2])); p1 = (float(b[1]), float(b[2]))
            ln = math.dist(p0, pm) + math.dist(pm, p1)
        else:
            ln = math.dist((float(a[1]), float(a[2])), (float(b[1]), float(b[2])))
        segs[netname(s)].append((w, L, ln))
    for v in sx_find(root, "via"):
        vias[netname(v)].append((float(sx_find(v, "size")[0][1]), float(sx_find(v, "drill")[0][1])))
    if not segs and not vias:
        log("no tracks / vias in %s" % pcb); return
    nets = {n for n in list(segs) + list(vias) if n}
    assign = []
    pro = pcb.replace("_routed.kicad_pcb", ".kicad_pro")
    if not os.path.isfile(pro): pro = os.path.splitext(pcb)[0] + ".kicad_pro"
    cls = {c[0]: c for c in NETCLASSES}
    if os.path.isfile(pro):
        for p in json.load(open(pro)).get("net_settings", {}).get("netclass_patterns", []):
            assign.append((p["netclass"], p["pattern"]))
    def klass(n):
        best = None
        for c, p in assign:
            if fnmatch.fnmatchcase(n, p):
                pr = CLASS_PRIORITY.get(c, 9)
                if best is None or pr < best[0]: best = (pr, c)
        return best[1] if best else "Default"
    log("tracks: %d segments, %d vias, %d routed nets" % (sum(map(len, segs.values())), sum(map(len, vias.values())), len(nets)))
    log("\nper net class (widths and via sizes really used):")
    byc = collections.defaultdict(lambda: [collections.Counter(), collections.Counter(), 0])
    for n in nets:
        c = klass(n)
        for w, L, ln in segs.get(n, []): byc[c][0][w] += 1
        for sz, dr in vias.get(n, []):   byc[c][1][(sz, dr)] += 1
    bad = 0
    for c, (ws, vs, _) in sorted(byc.items()):
        want = cls[c][1] if c in cls else None
        under = sum(k for w, k in ws.items() if want and w < want - 1e-6)
        bad += under
        log("  %-12s widths %s  vias %s%s" % (c, dict(sorted(ws.items())), dict(vs),
                                             ("   <-- %d segments thinner than the class width %.3f" % (under, want)) if under else ""))
    def length(n): return sum(s[2] for s in segs.get(n, []))
    pairs = detect_pairs(nets | set())
    log("\ndifferential pairs (routed):")
    for p, n in pairs:
        if p in segs or n in segs:
            lp, ln = length(p), length(n)
            log("  %-12s %-34s %7.2f / %7.2f mm   skew %.2f mm   vias %d/%d" % (
                classify_pair(p), p, lp, ln, abs(lp - ln), len(vias.get(p, [])), len(vias.get(n, []))))
    groups = {"DDR3 byte lane 0 (DQ0-7,DM0)": [f"DDR3_DQ{i}" for i in range(8)] + ["DDR3_DM0"],
              "DDR3 byte lane 1 (DQ8-15,DM1)": [f"DDR3_DQ{i}" for i in range(8, 16)] + ["DDR3_DM1"],
              "DDR3 addr/cmd/ctrl": [f"DDR3_A{i}" for i in range(14)] + ["DDR3_BA0", "DDR3_BA1", "DDR3_BA2", "DDR3_RAS",
                                    "DDR3_CAS", "DDR3_WE", "DDR3_CKE0", "DDR3_CS", "DDR3_ODT", "DDR3_RESET"]}
    log("\nDDR3 length groups (freerouting does NOT length-match; tune these in KiCad):")
    for g, lst in groups.items():
        ls = [(length(n), n) for n in lst if n in segs]
        if ls:
            lo, hi = min(ls)[0], max(ls)[0]
            log("  %-32s %2d nets  min %.2f  max %.2f  spread %.2f mm" % (g, len(ls), lo, hi, hi - lo))
    return bad


# =============================================================================
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["prepare", "route", "report", "all"])
    ap.add_argument("pcb")
    ap.add_argument("--out", default="build")
    ap.add_argument("--jar", default=None, help="path to freerouting*.jar")
    ap.add_argument("--passes", type=int, default=FREEROUTING_PASSES)
    ap.add_argument("--freerouting-args", default="", help='extra CLI args, e.g. "--gui.enabled=false"')
    a = ap.parse_args()
    extra = a.freerouting_args.split() if a.freerouting_args else []
    if a.stage == "prepare":
        prepare(a.pcb, a.out)
    elif a.stage == "route":
        route(a.pcb, a.jar, extra, a.passes)
    elif a.stage == "report":
        report(a.pcb)
    else:
        p = prepare(a.pcb, a.out)
        r = route(p, a.jar, extra, a.passes)
        report(r)

if __name__ == "__main__":
    main()
