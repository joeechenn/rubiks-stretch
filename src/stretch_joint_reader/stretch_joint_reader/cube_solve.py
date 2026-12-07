#!/usr/bin/env python3
"""Solve a scanned cube: face turns only (U R F D L B, with ' and 2), no slice or wide moves.

Usage:
    python3 cube_solve.py              # newest cube_dataset/*/state.txt
    python3 cube_solve.py <54 letters> # a URFDLB facelet string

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


def main():
    if len(sys.argv) > 1:
        state, src = sys.argv[1].strip(), 'argument'
    else:
        state, src = latest_state()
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
    return 0


if __name__ == '__main__':
    sys.exit(main())
