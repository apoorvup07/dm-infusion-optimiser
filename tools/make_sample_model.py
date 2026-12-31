"""Write a synthetic plate model so the app can be tried without a LIMS model.

The mesh is generated from scratch: a 1 m x 1 m x 10 mm preform (18 x 18 x 4
bricks), a 1 mm distribution-media layer (18 x 18 quads) on the top surface and
a one-dimensional inlet runner along x = 0. Properties are those listed in the
README. It has the structure this app expects from a DMP file. It has not been
run in LIMS, so export your own model from LIMS for real studies.

    python tools/make_sample_model.py sample_plate.dmp
"""
from __future__ import annotations

import sys
from pathlib import Path

N, NZ = 18, 4            # cells in x/y and through the thickness
SIZE, THICK = 1.0, 0.01  # metres


def node(ix: int, iy: int, iz: int) -> int:
    return ix * (N + 1) * (NZ + 1) + iy * (NZ + 1) + iz + 1


def build() -> str:
    out = ["# Synthetic sample plate written by make_sample_model.py", "#!SI", "#!Contains 3D Geometry"]
    out += [f"Number of nodes : {(N + 1) ** 2 * (NZ + 1)}", " Index  x  y  z", "=" * 51]
    for ix in range(N + 1):
        for iy in range(N + 1):
            for iz in range(NZ + 1):
                out.append(f"{node(ix, iy, iz):6d} {ix * SIZE / N:14.6f} {iy * SIZE / N:14.6f} {iz * THICK / NZ:14.6f}")

    elements: list[str] = []

    def add(kind: str, nodes: list[int], props: str) -> None:
        elements.append(f"{len(elements) + 1:6d} {kind:>4s} " + " ".join(f"{n:5d}" for n in nodes) + "  " + props)

    cells = [(ix, iy) for ix in range(N) for iy in range(N)]
    for ix, iy in cells:
        for iz in range(NZ):
            ring = [(ix, iy), (ix + 1, iy), (ix + 1, iy + 1), (ix, iy + 1)]
            add("B", [node(a, b, z) for z in (iz, iz + 1) for a, b in ring], "1 0.5 1e-11 0 1e-11 1e-13 0 0")
    for ix, iy in cells:
        ring = [(ix, iy), (ix + 1, iy), (ix + 1, iy + 1), (ix, iy + 1)]
        add("4", [node(a, b, NZ) for a, b in ring], "0.001 0.5 1e-09 0 1e-09")
    for iy in range(N):
        add("2", [node(0, iy, NZ), node(0, iy + 1, NZ)], "0.0001 0.01 1e-05")

    out += [f"Number of elements : {len(elements)}", " Index  NNOD  nodes  h  Vf  Kxx  Kxy  Kyy  Kzz  Kzx", "=" * 51]
    return "\r\n".join(out + elements + ["Resin Viscosity model NEWTON", "Viscosity : 0.1"]) + "\r\n"


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "sample_plate.dmp")
    target.write_text(build(), encoding="cp1252", newline="")
    print(f"Wrote {target}")
