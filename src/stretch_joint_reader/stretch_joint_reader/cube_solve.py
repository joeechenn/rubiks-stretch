#!/usr/bin/env python3
"""Solve a scanned cube: face turns only (U R F D L B, with ' and 2), no slice or wide moves.

Usage:
    python3 cube_solve.py              # newest cube_dataset/*/state.txt
    python3 cube_solve.py <54 letters> # a URFDLB facelet string
    python3 cube_solve.py --short 5    # also search every sequence up to 5 moves for the
                                       # shortest one the taught moves can run (no D program)
    python3 cube_solve.py --near 4     # the cube is known to be <= 4 moves from solved: match
                                       # the latest scan's raw reads against every such state
                                       # (robust to a few misread stickers), then solve that

Uses the `kociemba` two-phase solver (pip install --user kociemba) and checks the answer
with cube_moves.apply_moves before printing it. The output can go straight to
cube_moves.py --moves "...".
"""
import glob
import os
import sys

import kociemba

from cube_map import OUT_ROOT
from cube_moves import FACES, apply_moves, parse_moves


def latest_state():
    files = sorted(glob.glob(os.path.join(OUT_ROOT, '*', 'state.txt')), key=os.path.getmtime)
    if not files:
        sys.exit(f'no state.txt under {OUT_ROOT}')
    return open(files[-1]).read().strip(), files[-1]


def short_solutions(state, max_len=5, robot_ok=True):
    """Shortest move sequences (up to max_len) that solve `state`, by depth-first search.
    robot_ok: only sequences the taught moves can run, i.e. no move needs the D program
    once the cube's turning between moves is accounted for (cube_taught_moves relabeling).
    Returns a list of move lists (all of the shortest length found)."""
    import numpy as np
    from cube_map import face_axes
    from cube_move_programs import ideal_tip
    from cube_taught_moves import SPINS
    from cube_move_programs import position_of, spin_rot
    solved = ''.join(f * 9 for f in FACES)
    d = np.array([0.0, -1.0])
    axes = face_axes(np.array([0.0, 1.0, 0.0]))
    R_tip = ideal_tip(d)
    opposite = {'U': 'D', 'D': 'U', 'R': 'L', 'L': 'R', 'F': 'B', 'B': 'F'}
    found = []

    def dfs(st, R, seq, depth):
        if st == solved:
            found.append(list(seq))
            return
        if depth == 0:
            return
        for f in FACES:
            if seq and (seq[-1][0] == f or (seq[-1][0] == opposite[f] and f < seq[-1][0])):
                continue                     # same face twice / commuting pair in one order
            R2 = R
            if robot_ok:
                pos = position_of(f, R, axes, d)
                for sp in SPINS[pos]:
                    R2 = R_tip @ spin_rot(sp) @ R2
            for q in (1, -1, 2):
                seq.append((f, q))
                dfs(apply_moves(st, [(f, q)]), R2, seq, depth - 1)
                seq.pop()

    for n in range(0, max_len + 1):
        dfs(state, np.eye(3), [], n)
        if found:
            return [x for x in found if len(x) == n]
    return []


def nearest_state(reads, max_moves):
    """The state within max_moves of solved that best matches a scan's raw colour reads
    (reads.json 'reads': face -> 9 colour names or None). Returns (score, n_read, state,
    scramble, runner-up score)."""
    opp = {'white': 'yellow', 'yellow': 'white', 'red': 'orange', 'orange': 'red',
           'blue': 'green', 'green': 'blue'}
    to_face = {reads[f][4]: f for f in 'URFLB'}
    to_face[opp[reads['U'][4]]] = 'D'
    seen = {(f, i): to_face.get(c) for f in 'URFLB' for i, c in enumerate(reads[f] or [])
            if c}
    idx = {(f, i): 9 * FACES.index(f) + i for f, i in seen}
    opposite = {'U': 'D', 'D': 'U', 'R': 'L', 'L': 'R', 'F': 'B', 'B': 'F'}
    best = {}

    def dfs(st, seq, depth):
        sc = sum(st[idx[k]] == v for k, v in seen.items())
        if st not in best or best[st][0] < sc:
            best[st] = (sc, list(seq))
        if depth == 0:
            return
        for f in FACES:
            if seq and (seq[-1][0] == f or (seq[-1][0] == opposite[f] and f < seq[-1][0])):
                continue
            for q in (1, -1, 2):
                seq.append((f, q))
                dfs(apply_moves(st, [(f, q)]), seq, depth - 1)
                seq.pop()

    dfs(''.join(f * 9 for f in FACES), [], max_moves)
    ranked = sorted(best.items(), key=lambda kv: -kv[1][0])
    (st, (sc, seq)), runner = ranked[0], ranked[1][1][0] if len(ranked) > 1 else 0
    return sc, len(seen), st, seq, runner


def _ball(start, depth):
    """{state: one move list reaching it} for every state within `depth` moves of start."""
    opposite = {'U': 'D', 'D': 'U', 'R': 'L', 'L': 'R', 'F': 'B', 'B': 'F'}
    seen = {start: []}
    frontier = [(start, [])]
    for _ in range(depth):
        nxt = []
        for st, seq in frontier:
            for f in FACES:
                if seq and (seq[-1][0] == f or (seq[-1][0] == opposite[f] and f < seq[-1][0])):
                    continue
                for q in (1, -1, 2):
                    s2 = apply_moves(st, [(f, q)])
                    if s2 not in seen:
                        seen[s2] = seq + [(f, q)]
                        nxt.append((s2, seen[s2]))
        frontier = nxt
    return seen


def robot_runnable(seq):
    """True if the taught moves can run seq without the D program (relabeling included)."""
    import numpy as np
    from cube_map import face_axes
    from cube_move_programs import ideal_tip
    from cube_taught_moves import plan_taught
    d = np.array([0.0, -1.0])
    try:
        plan_taught(seq, np.eye(3), face_axes(np.array([0.0, 1.0, 0.0])), d, ideal_tip(d))
        return True
    except RuntimeError:
        return False


def meet_solutions(state, half=3, limit=200):
    """Solutions up to 2*half moves by meeting in the middle: every state within `half`
    moves of the scramble is looked up among every state within `half` of solved.
    Returns robot-runnable solutions (shortest first) and the shortest overall."""
    solved = ''.join(f * 9 for f in FACES)
    inv = {1: -1, -1: 1, 2: 2}
    back = _ball(solved, half)
    fwd = _ball(state, half)
    sols = []
    for st, a in fwd.items():
        b = back.get(st)
        if b is not None:
            seq = a + [(f, inv[q]) for f, q in reversed(b)]
            # merge a turn of the same face at the junction (e.g. R then R -> R2)
            out = []
            for f, q in seq:
                if out and out[-1][0] == f:
                    t = (out[-1][1] + q) % 4
                    out.pop()
                    if t:
                        out.append((f, {1: 1, 2: 2, 3: -1}[t]))
                else:
                    out.append((f, q))
            if apply_moves(state, out) == solved:
                sols.append(out)
    sols.sort(key=len)
    shortest = sols[0] if sols else None
    ok = [x for x in sols[:limit * 10] if robot_runnable(x)]
    uniq = []
    for x in ok:
        if x not in uniq:
            uniq.append(x)
    return uniq[:limit], shortest


def fmt_moves(seq):
    return ' '.join(f + {1: '', -1: "'", 2: '2'}[q] for f, q in seq)


def main():
    short = None
    if '--short' in sys.argv:
        i = sys.argv.index('--short')
        short = int(sys.argv[i + 1])
        del sys.argv[i:i + 2]
    near = None
    if '--near' in sys.argv:
        i = sys.argv.index('--near')
        near = int(sys.argv[i + 1])
        del sys.argv[i:i + 2]
    if len(sys.argv) > 1:
        state, src = sys.argv[1].strip(), 'argument'
    else:
        state, src = latest_state()
    if near is not None:
        import json
        rpath = os.path.join(os.path.dirname(src), 'reads.json') if src != 'argument' else None
        if not rpath or not os.path.exists(rpath):
            sys.exit('--near needs the latest scan folder with reads.json')
        sc, n, st, scr, runner = nearest_state(json.load(open(rpath))['reads'], near)
        print(f'closest state within {near} moves of solved: {sc}/{n} stickers agree '
              f'(next best {runner}/{n}); scramble {fmt_moves(scr) or "(none: solved)"}')
        if st != state:
            print(f'  differs from the scan\'s own state {state}')
        state, src = st, f'nearest to the reads in {os.path.dirname(rpath)}'
        if short is None:
            short = near
    solved = ''.join(f * 9 for f in FACES)
    if state == solved:
        print('already solved')
        return 0
    try:
        sol = kociemba.solve(state)
    except ValueError as e:
        sys.exit(f'not a valid cube state ({e}): {state}')
    if apply_moves(state, parse_moves(sol)) != solved:
        sys.exit(f'solver answer did not check out: {sol}')
    print(f'state ({src}): {state}')
    print(f'solution ({len(sol.split())} moves, verified): {sol}')
    if short is not None:
        if short > 5:
            best, shortest = meet_solutions(state, half=(short + 1) // 2)
            if best:
                n = len(best[0])
                best = [b for b in best if len(b) == n]
            if shortest is not None:
                print(f'shortest overall: {len(shortest)} moves ({fmt_moves(shortest)})')
        else:
            best = short_solutions(state, short)
        if best:
            print(f'shortest the taught moves can run ({len(best[0])} moves): '
                  + ' | '.join(fmt_moves(b) for b in best[:6]))
        else:
            print(f'no robot-runnable solution within {short} moves; use the solver\'s')
    return 0


if __name__ == '__main__':
    sys.exit(main())
