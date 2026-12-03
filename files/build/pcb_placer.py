#!/usr/bin/env python3
"""Conservative connectivity-aware KiCad placement optimizer.

Keeps ICs, connectors, oscillators and through-hole parts fixed. Moves only
small passive/support footprints. Does not route tracks or alter nets,
footprint geometry, rotations, layers, or board outline.

Usage: python3 pcb_placer.py input.kicad_pcb -o optimized.kicad_pcb
"""
import argparse, math, random, re, sys
from collections import defaultdict

NUM = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
AT_RE = re.compile(r'\(at\s+(' + NUM + r')\s+(' + NUM + r')(?:\s+(' + NUM + r'))?\)')
REF_RE = re.compile(r'\(property\s+"Reference"\s+"([^"]+)"')
PAD_RE = re.compile(r'\(pad\s+"([^"]*)"\s+.*?\(net\s+"([^"]*)"\)', re.S)
NET_RE = re.compile(r'\(net\s+(\d+)\s+"([^"]*)"\)')


def blocks(s, token='(footprint '):
    out=[]; pos=0
    while True:
        i=s.find(token,pos)
        if i < 0: break
        depth=0; quoted=False; esc=False; end=None
        for j in range(i,len(s)):
            ch=s[j]
            if quoted:
                if esc: esc=False
                elif ch=='\\': esc=True
                elif ch=='"': quoted=False
                continue
            if ch=='"': quoted=True
            elif ch=='(': depth+=1
            elif ch==')':
                depth-=1
                if depth==0: end=j+1; break
        if end is None: raise ValueError('Unbalanced footprint expression')
        out.append((i,end,s[i:end])); pos=end
    return out


def footprint_dims(b):
    # Prefer courtyard geometry; otherwise use conservative package-name heuristics.
    coords=[]
    for m in re.finditer(r'\((?:fp_rect|fp_line|fp_circle|fp_arc|fp_poly)\b.*?\(layer "[FB]\.CrtYd"\).*?\)', b, re.S):
        sub=m.group(0)
        for p in re.finditer(r'\((?:start|end|center)\s+('+NUM+r')\s+('+NUM+r')', sub):
            coords.append((float(p.group(1)),float(p.group(2))))
    if len(coords)>=2:
        xs=[p[0] for p in coords]; ys=[p[1] for p in coords]
        w=max(xs)-min(xs); h=max(ys)-min(ys)
        if .3 < w < 80 and .3 < h < 80: return max(w,.7),max(h,.7)
    name=re.search(r'^\(footprint\s+"([^"]+)"',b)
    n=name.group(1) if name else ''
    if '0402' in n: return 1.4,0.9
    if '0603' in n: return 1.9,1.2
    if '0805' in n: return 2.4,1.6
    if '1206' in n: return 3.6,1.9
    if 'SOT-23' in n: return 3.2,2.0
    if 'SOT-223' in n: return 7.0,6.5
    if 'QFN' in n or 'DFN' in n: return 5.0,5.0
    return 2.2,1.8


def parse(board):
    fps=[]
    for idx,(a,z,b) in enumerate(blocks(board)):
        at=AT_RE.search(b); ref=REF_RE.search(b)
        if not at: continue
        fps.append({'ref':ref.group(1) if ref else f'FP{idx}', 'x':float(at.group(1)), 'y':float(at.group(2)),
                    'rot':float(at.group(3) or 0), 'start':a,'end':z,'block':b,
                    'nets':{m.group(2) for m in PAD_RE.finditer(b) if m.group(2)},
                    'dims':footprint_dims(b), 'name':re.search(r'^\(footprint\s+"([^"]+)"',b).group(1)})
    return fps


def is_fixed(f):
    r=f['ref'].upper(); n=f['name'].lower(); b=f['block']
    if r.startswith(('U','J','Y','X','SW','TP')): return True
    if '(attr through_hole)' in b or '(attr exclude_from_pos_files)' in b: return True
    if r.startswith(('Q','D','L','FB')): return True
    return False


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('input'); ap.add_argument('-o','--output',required=True)
    ap.add_argument('--iterations',type=int,default=7000); ap.add_argument('--seed',type=int,default=17)
    args=ap.parse_args(); random.seed(args.seed)
    board=open(args.input,encoding='utf-8').read(); fps=parse(board)
    if not fps: sys.exit('No footprints parsed')
    # Board outline is a rectangle in this design: derive it from Edge.Cuts segments.
    edge=board[board.find('(gr_line'):] if '(gr_line' in board else ''
    edge_lines=[]
    for m in re.finditer(r'\(gr_line\b(.*?)\(layer "Edge\.Cuts"\)',edge,re.S):
        pts=re.findall(r'\((?:start|end)\s+('+NUM+r')\s+('+NUM+r')\)',m.group(1))
        edge_lines += [(float(x),float(y)) for x,y in pts]
    if edge_lines:
        xmin=min(x for x,y in edge_lines); xmax=max(x for x,y in edge_lines)
        ymin=min(y for x,y in edge_lines); ymax=max(y for x,y in edge_lines)
    else: raise SystemExit('Could not determine Edge.Cuts outline; refusing to move parts.')
    net_refs=defaultdict(list)
    for f in fps:
        for net in f['nets']: net_refs[net].append(f['ref'])
    byref={f['ref']:f for f in fps}
    # Build weighted passive-to-fixed connectivity. Ignore high-fanout rails/buses.
    links=defaultdict(list)
    for net,refs in net_refs.items():
        if len(refs)<2 or len(refs)>35: continue
        fixed=[r for r in refs if is_fixed(byref[r])]
        movable=[r for r in refs if not is_fixed(byref[r])]
        for r in movable:
            for anchor in fixed:
                links[r].append((anchor,1.0/max(1,len(refs)-1)))
    movable=[f for f in fps if not is_fixed(f) and links.get(f['ref'])]
    if not movable:
        print(f'Parsed {len(fps)} footprints; no eligible passives with direct fixed-component nets. No placement changes made.')
        open(args.output,'w').write(board); return
    pos={f['ref']:(f['x'],f['y']) for f in fps}
    fixed=[f for f in fps if is_fixed(f)]
    # Local cost: net-length benefit plus conservative courtyard clearance and board-edge constraints.
    def local_cost(f,x,y):
        c=0.0; r=f['ref']; w,h=f['dims']
        for peer,wt in links[r]:
            px,py=pos[peer]
            c += wt*math.hypot(x-px,y-py)
        # Avoid collisions with every other footprint using conservative bounding circles.
        rad=0.5*math.hypot(w,h)
        for g in fps:
            if g['ref']==r: continue
            gx,gy=pos[g['ref']]; gw,gh=g['dims']
            gr=0.5*math.hypot(gw,gh)
            d=math.hypot(x-gx,y-gy); clearance=rad+gr+0.20
            if d<clearance: c += 18.0*(clearance-d)**2
        margin=rad+0.4
        dx=max(0,xmin+margin-x,x-(xmax-margin),0)
        dy=max(0,ymin+margin-y,y-(ymax-margin),0)
        c += 500*(dx*dx+dy*dy)
        return c
    before=sum(local_cost(f,f['x'],f['y']) for f in movable)
    # Each candidate is a small move toward connected fixed components or a local perturbation.
    for k in range(args.iterations):
        f=random.choice(movable); r=f['ref']; ox,oy=pos[r]
        temp=max(.025,1.0*(1-k/args.iterations))
        peers=links[r]
        if random.random()<.78 and peers:
            sw=sum(w for _,w in peers)
            tx=sum(pos[p][0]*w for p,w in peers)/sw
            ty=sum(pos[p][1]*w for p,w in peers)/sw
            nx=ox+(tx-ox)*random.uniform(.015,.12)+random.gauss(0,temp*.22)
            ny=oy+(ty-oy)*random.uniform(.015,.12)+random.gauss(0,temp*.22)
        else:
            nx=ox+random.gauss(0,temp*.5); ny=oy+random.gauss(0,temp*.5)
        old=local_cost(f,ox,oy); new=local_cost(f,nx,ny)
        if new<old or random.random()<math.exp(min(0,(old-new)/max(temp,.01))): pos[r]=(nx,ny)
    after=sum(local_cost(f,*pos[f['ref']]) for f in movable)
    # Limit displacement: this is a placement refinement, not a wholesale floorplan change.
    for f in movable:
        ox,oy=f['x'],f['y']; nx,ny=pos[f['ref']]
        d=math.hypot(nx-ox,ny-oy)
        if d>4.0:
            pos[f['ref']]=(ox+(nx-ox)*4.0/d,oy+(ny-oy)*4.0/d)
    # Replace only footprint origin coordinates; retain original rotations and all other data.
    edits=[]
    for f in movable:
        x,y=pos[f['ref']]
        at=AT_RE.search(f['block'])
        if at and (abs(x-f['x'])>1e-4 or abs(y-f['y'])>1e-4):
            rot=at.group(3)
            replacement=f'(at {x:.4f} {y:.4f}'+(f' {rot}' if rot is not None else '')+')'
            newblock=f['block'][:at.start()]+replacement+f['block'][at.end():]
            edits.append((f['start'],f['end'],newblock))
    out=board
    for a,z,b in sorted(edits,reverse=True): out=out[:a]+b+out[z:]
    open(args.output,'w',encoding='utf-8').write(out)
    # Structural validation after write.
    check=parse(out)
    if len(check)!=len(fps) or {f['ref'] for f in check}!={f['ref'] for f in fps}:
        os.remove(args.output); raise SystemExit('Validation failed: footprint references/count changed')
    moved=sum(math.hypot(pos[f['ref']][0]-f['x'],pos[f['ref']][1]-f['y'])>1e-3 for f in movable)
    maxmove=max((math.hypot(pos[f['ref']][0]-f['x'],pos[f['ref']][1]-f['y']) for f in movable),default=0)
    print(f'Footprints parsed: {len(fps)}; fixed: {len(fixed)}; eligible passives: {len(movable)}')
    print(f'Board outline: {xmax-xmin:.2f} x {ymax-ymin:.2f} mm')
    print(f'Placement refinement: moved {moved}; max displacement {maxmove:.2f} mm')
    print(f'Local objective before/after (lower is better): {before:.2f} / {after:.2f}')
    print(f'Output: {args.output}')

if __name__=='__main__': main()
