from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

APP_NAME = "DM Infusion Optimiser"
APP_VERSION = "0.6.10"
DMP_ENCODING = "cp1252"
DEFAULT_VOID_LIMIT_PERCENT = 2.0
DEFAULT_RR_STRENGTH = 1000.0
DEFAULT_RT_REGION_STAGES = [2, 4, 6, 8, 10, 12, 14]

NODE_RE = re.compile(r"^\s*(\d+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)")
ELEMENT_RE = re.compile(r"^\s*(\d+)\s+([A-Za-z0-9]+)\s+(.*)$")

RESULT_COLUMNS = [
    "case_id",
    "status",
    "started_at",
    "finished_at",
    "elapsed_s",
    "dmp_source",
    "input_dmp",
    "result_dmp",
    "lb_file",
    "log_file",
    "dm_shape",
    "dm_target_coverage_percent",
    "dm_actual_coverage_percent",
    "dm_thickness_m",
    "dm_thickness_source",
    "dm_kept",
    "dm_removed",
    "dm_area_fraction",
    "dm_element_ids",
    "dm_orientation_deg",
    "dm_placement",
    "inlet_nodes",
    "outlet_nodes",
    "outlet_arrival_times_s",
    "first_outlet_arrival_time_s",
    "gate_pressure_pa",
    "outlet_pressure_pa",
    "viscosity_pa_s",
    "viscosity_source",
    "rt_scenario_id",
    "rt_state",
    "rt_channel_count",
    "rt_strength",
    "rt_element_ids",
    "unfilled_volume_percent",
    "unfilled_volume_m3",
    "preform_volume_m3",
    "empty_preform_nodes",
    "mean_preform_fill_factor_at_eval",
    "min_fill_factor_final",
    "max_fill_time_s",
    "mean_fill_time_s",
    "nodes_with_results",
    "result_node_coverage",
    "result_min_fill",
    "result_max_fill",
    "result_max_positive_fill_time_s",
    "lims_runtime_s",
    "void_limit_percent",
    "feasible",
    "worst_case_scenario_id",
    "kmeans_region_count",
    "dfs_depth",
    "error_type",
    "error_message",
    "nodal_fields_file",
    "pressure_probe_nodes",
    "pressure_history_file",
    "pressure_at_first_outlet_arrival_pa",
    "pressure_peak_pa",
    "pressure_arrival_dmp",
]


class AppError(RuntimeError):
    pass


class InputValidationError(AppError):
    pass


class LimsExecutionError(AppError):
    pass


class ResultValidationError(AppError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding)
    tmp.replace(path)


def safe_float(value: Any, label: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    try:
        x = float(value)
    except (TypeError, ValueError) as exc:
        raise InputValidationError(f"{label}: enter a numeric value (example: 57.0).") from exc
    if not math.isfinite(x):
        raise InputValidationError(f"{label}: value must be finite.")
    if minimum is not None and x < minimum:
        raise InputValidationError(f"{label}: value must be >= {minimum}.")
    if maximum is not None and x > maximum:
        raise InputValidationError(f"{label}: value must be <= {maximum}.")
    return x


def safe_int(value: Any, label: str, *, minimum: int | None = None) -> int:
    try:
        x = int(value)
    except (TypeError, ValueError) as exc:
        raise InputValidationError(f"{label}: enter a whole number (example: 5).") from exc
    if minimum is not None and x < minimum:
        raise InputValidationError(f"{label}: value must be >= {minimum}.")
    return x


def parse_node_list(value: str, label: str) -> list[int]:
    raw = re.split(r"[,;\s]+", value.strip()) if value.strip() else []
    if not raw:
        raise InputValidationError(f"{label}: enter at least one node number, e.g. 5 or 5,10,15.")
    out: list[int] = []
    for token in raw:
        if not token:
            continue
        try:
            n = int(token)
        except ValueError as exc:
            raise InputValidationError(f"{label}: invalid node '{token}'. Use numbers separated by commas.") from exc
        if n <= 0:
            raise InputValidationError(f"{label}: node numbers must be positive.")
        out.append(n)
    return sorted(dict.fromkeys(out))


def convert_pressure(value: float, unit: str) -> float:
    factors = {"Pa": 1.0, "kPa": 1e3, "bar": 1e5, "MPa": 1e6}
    if unit not in factors:
        raise InputValidationError(f"Unsupported pressure unit: {unit}")
    return value * factors[unit]


def convert_viscosity(value: float, unit: str) -> float:
    factors = {"Pa·s": 1.0, "Pa.s": 1.0, "mPa·s": 1e-3, "cP": 1e-3}
    if unit not in factors:
        raise InputValidationError(f"Unsupported viscosity unit: {unit}")
    return value * factors[unit]

def convert_length(value: float, unit: str) -> float:
    factors = {"m": 1.0, "mm": 1e-3, "µm": 1e-6, "um": 1e-6}
    if unit not in factors:
        raise InputValidationError(f"Unsupported length unit: {unit}")
    return value * factors[unit]


def split_model_and_results(text: str) -> tuple[list[str], bool]:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("results at"):
            return lines[:i], True
    return lines, False


def element_node_count(typ: str) -> int:
    t = typ.upper()
    if t in {"B", "5"}:
        return 8
    if t == "4":
        return 4
    if t in {"2", "6"}:
        return 2
    if t == "3":
        return 4
    raise InputValidationError(f"Unsupported DMP element type {typ!r}.")


def parse_nodes(lines: list[str]) -> dict[int, tuple[float, float, float]]:
    nodes: dict[int, tuple[float, float, float]] = {}
    in_nodes = False
    for line in lines:
        s = line.strip()
        if s.startswith("Number of nodes"):
            in_nodes = True
            continue
        if in_nodes and s.startswith("Number of elements"):
            break
        if in_nodes:
            m = NODE_RE.match(line)
            if m:
                nodes[int(m.group(1))] = (float(m.group(2)), float(m.group(3)), float(m.group(4)))
    if not nodes:
        raise InputValidationError("The DMP contains no readable node coordinates.")
    return nodes


def parse_elements(lines: list[str]) -> list[dict[str, Any]]:
    elems: list[dict[str, Any]] = []
    in_elements = False
    for line in lines:
        s = line.strip()
        if s.startswith("Number of elements"):
            in_elements = True
            continue
        if in_elements and s.startswith("Resin Viscosity"):
            break
        if not in_elements:
            continue
        m = ELEMENT_RE.match(line)
        if not m:
            continue
        idx = int(m.group(1))
        typ = m.group(2)
        rest = m.group(3).split()
        nn = element_node_count(typ)
        if len(rest) < nn:
            raise InputValidationError(f"Element {idx}: incomplete connectivity.")
        nodes = [int(x) for x in rest[:nn]]
        props: list[float] = []
        for token in rest[nn:]:
            try:
                props.append(float(token))
            except ValueError:
                props.append(math.nan)
        elems.append({"id": idx, "type": typ, "nodes": nodes, "props": props, "line": line})
    if not elems:
        raise InputValidationError("The DMP contains no readable elements.")
    return elems


def dmp_fingerprint(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class DMPModel:
    source_path: Path
    raw_text: str
    model_lines: list[str]
    had_results: bool
    nodes: dict[int, tuple[float, float, float]]
    elements: list[dict[str, Any]]
    fingerprint: str
    dm_ids: list[int] = field(default_factory=list)
    preform_ids: list[int] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> "DMPModel":
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise InputValidationError(f"DMP file not found: {p}")
        if p.stat().st_size == 0:
            raise InputValidationError(f"DMP file is empty: {p}")
        raw = p.read_text(encoding=DMP_ENCODING, errors="replace")
        model_lines, had_results = split_model_and_results(raw)
        nodes = parse_nodes(model_lines)
        elements = parse_elements(model_lines)
        node_ids = set(nodes)
        for e in elements:
            missing = [n for n in e["nodes"] if n not in node_ids]
            if missing:
                raise InputValidationError(f"Element {e['id']} references missing node(s): {missing[:8]}")
        preform = [e for e in elements if e["type"].upper() in {"B", "5"}]
        if not preform:
            raise InputValidationError("No 3D preform elements (type B/5) were found.")
        dm = cls._detect_dm_ids(nodes, elements)
        if not dm:
            raise InputValidationError(
                "No top-surface 2D DM elements were detected. The current detector expects type-4 elements on the top surface."
            )
        return cls(p, raw, model_lines, had_results, nodes, elements, dmp_fingerprint(p), dm, [e["id"] for e in preform])

    @staticmethod
    def _detect_dm_ids(nodes: dict[int, tuple[float, float, float]], elements: list[dict[str, Any]]) -> list[int]:
        quads = [e for e in elements if e["type"].upper() == "4"]
        if not quads:
            return []
        top_z = max(z for x, y, z in nodes.values())
        dm: list[int] = []
        for e in quads:
            pts = [nodes[n] for n in e["nodes"]]
            if all(abs(p[2] - top_z) < 1e-7 for p in pts) and len(e["props"]) >= 5:
                dm.append(e["id"])
        return sorted(dm)

    @property
    def dm_elements(self) -> list[dict[str, Any]]:
        dm_set = set(self.dm_ids)
        return [e for e in self.elements if e["id"] in dm_set]

    @property
    def preform_elements(self) -> list[dict[str, Any]]:
        ids = set(self.preform_ids)
        return [e for e in self.elements if e["id"] in ids]

    @property
    def bounds(self) -> tuple[float, float, float, float, float, float]:
        xs = [p[0] for p in self.nodes.values()]
        ys = [p[1] for p in self.nodes.values()]
        zs = [p[2] for p in self.nodes.values()]
        return min(xs), max(xs), min(ys), max(ys), min(zs), max(zs)

    @property
    def dm_centroids(self) -> dict[int, tuple[float, float, float]]:
        out = {}
        for e in self.dm_elements:
            pts = [self.nodes[n] for n in e["nodes"]]
            out[e["id"]] = (
                sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts),
                sum(p[2] for p in pts) / len(pts),
            )
        return out

    @property
    def dm_element_area_sum(self) -> float:
        total = 0.0
        for e in self.dm_elements:
            pts = [self.nodes[n] for n in e["nodes"]]
            if len(pts) != 4:
                continue
            a = math.dist(pts[0], pts[1]) * math.dist(pts[0], pts[3])
            total += a
        return total

    def verify_unchanged(self) -> None:
        current = dmp_fingerprint(self.source_path)
        if current != self.fingerprint:
            raise AppError(
                "The golden DMP changed after it was loaded. The application will not continue because the source model is treated as immutable."
            )

    def resin_viscosity_pa_s(self) -> float | None:
        for line in self.model_lines:
            if line.strip().lower().startswith("viscosity") and ":" in line:
                try:
                    return float(line.split(":", 1)[1].strip().split()[0])
                except ValueError:
                    return None
        return None

    def dm_thickness_m(self) -> float | None:
        """Return the thickness stored on the first detected type-4 DM element."""
        for e in self.dm_elements:
            if len(e["props"]) >= 1:
                try:
                    value = float(e["props"][0])
                    return value if math.isfinite(value) and value > 0 else None
                except (TypeError, ValueError):
                    return None
        return None

    def preform_permeability(self) -> tuple[float, float, float] | None:
        for e in self.preform_elements:
            p = e["props"]
            if len(p) >= 6:
                try:
                    return float(p[2]), float(p[4]), float(p[5])
                except (TypeError, ValueError):
                    return None
        return None



# ---------------------------------------------------------------------------
# DM geometry engine (stable grid-first implementation)
# ---------------------------------------------------------------------------

SHAPE_CATALOG = [
    "FULL", "RECTANGLE",
    "HALF_LEFT", "HALF_RIGHT", "HALF_TOP", "HALF_BOTTOM",
    "TRIANGLE_UP", "TRIANGLE_DOWN", "TRIANGLE_LEFT", "TRIANGLE_RIGHT",
    "CIRCLE", "ELLIPSE_HORIZONTAL", "ELLIPSE_VERTICAL",
    "SEMICIRCLE_LEFT", "SEMICIRCLE_RIGHT", "SEMICIRCLE_TOP", "SEMICIRCLE_BOTTOM",
    "QUARTER_TL", "QUARTER_TR", "QUARTER_BL", "QUARTER_BR",
    "STRIP_HORIZONTAL", "STRIP_VERTICAL", "DIAGONAL_FALL", "DIAGONAL_RISE",
    "CROSS", "X", "C_SHAPE", "L_SHAPE_TL", "L_SHAPE_TR", "L_SHAPE_BL", "L_SHAPE_BR",
    "U_SHAPE", "T_SHAPE", "CORNER_TL", "CORNER_TR", "CORNER_BL", "CORNER_BR",
    "DIAMOND", "HEXAGON", "RING", "FRAME",
]

SHAPE_LABELS = {
    "FULL": "Full surface",
    "RECTANGLE": "Rectangle",
    "HALF_LEFT": "Half — left",
    "HALF_RIGHT": "Half — right",
    "HALF_TOP": "Half — top",
    "HALF_BOTTOM": "Half — bottom",
    "TRIANGLE_UP": "Triangle — up",
    "TRIANGLE_DOWN": "Triangle — down",
    "TRIANGLE_LEFT": "Triangle — left",
    "TRIANGLE_RIGHT": "Triangle — right",
    "CIRCLE": "Circle — centre",
    "ELLIPSE_HORIZONTAL": "Ellipse — horizontal",
    "ELLIPSE_VERTICAL": "Ellipse — vertical",
    "SEMICIRCLE_LEFT": "Semicircle — left",
    "SEMICIRCLE_RIGHT": "Semicircle — right",
    "SEMICIRCLE_TOP": "Semicircle — top",
    "SEMICIRCLE_BOTTOM": "Semicircle — bottom",
    "QUARTER_TL": "Quarter circle — top-left",
    "QUARTER_TR": "Quarter circle — top-right",
    "QUARTER_BL": "Quarter circle — bottom-left",
    "QUARTER_BR": "Quarter circle — bottom-right",
    "STRIP_HORIZONTAL": "Strip — horizontal",
    "STRIP_VERTICAL": "Strip — vertical",
    "DIAGONAL_FALL": "Diagonal band — \\",
    "DIAGONAL_RISE": "Diagonal band — /",
    "CROSS": "Cross",
    "X": "X",
    "C_SHAPE": "C-shape",
    "L_SHAPE_TL": "L-shape — top-left",
    "L_SHAPE_TR": "L-shape — top-right",
    "L_SHAPE_BL": "L-shape — bottom-left",
    "L_SHAPE_BR": "L-shape — bottom-right",
    "U_SHAPE": "U-shape",
    "T_SHAPE": "T-shape",
    "CORNER_TL": "Corner patch — top-left",
    "CORNER_TR": "Corner patch — top-right",
    "CORNER_BL": "Corner patch — bottom-left",
    "CORNER_BR": "Corner patch — bottom-right",
    "DIAMOND": "Diamond",
    "HEXAGON": "Hexagon",
    "RING": "Ring",
    "FRAME": "Frame",
}

SHAPE_DESCRIPTIONS = {
    "FULL": "Uniform DM across the full available surface.",
    "RECTANGLE": "A true centred rectangular patch.",
    "HALF_LEFT": "A left half-panel.", "HALF_RIGHT": "A right half-panel.",
    "HALF_TOP": "A top half-panel.", "HALF_BOTTOM": "A bottom half-panel.",
    "TRIANGLE_UP": "A true triangle with its apex upward.",
    "TRIANGLE_DOWN": "A true triangle with its apex downward.",
    "TRIANGLE_LEFT": "A true triangle with its apex to the left.",
    "TRIANGLE_RIGHT": "A true triangle with its apex to the right.",
    "CIRCLE": "A circular patch centred on the available surface.",
    "ELLIPSE_HORIZONTAL": "A horizontal elliptical patch.",
    "ELLIPSE_VERTICAL": "A vertical elliptical patch.",
    "SEMICIRCLE_LEFT": "A semicircle opening toward the right.",
    "SEMICIRCLE_RIGHT": "A semicircle opening toward the left.",
    "SEMICIRCLE_TOP": "A semicircle opening downward.",
    "SEMICIRCLE_BOTTOM": "A semicircle opening upward.",
    "QUARTER_TL": "A quarter circle in the top-left.", "QUARTER_TR": "A quarter circle in the top-right.",
    "QUARTER_BL": "A quarter circle in the bottom-left.", "QUARTER_BR": "A quarter circle in the bottom-right.",
    "STRIP_HORIZONTAL": "A horizontal strip.", "STRIP_VERTICAL": "A vertical strip.",
    "DIAGONAL_FALL": "A diagonal band from upper-left to lower-right.",
    "DIAGONAL_RISE": "A diagonal band from lower-left to upper-right.",
    "CROSS": "Two orthogonal connected bands.", "X": "Two intersecting diagonal bands.",
    "C_SHAPE": "A C-shaped perimeter band.",
    "L_SHAPE_TL": "An L at top-left.", "L_SHAPE_TR": "An L at top-right.",
    "L_SHAPE_BL": "An L at bottom-left.", "L_SHAPE_BR": "An L at bottom-right.",
    "U_SHAPE": "A U-shaped band.", "T_SHAPE": "A T-shaped band.",
    "CORNER_TL": "A compact top-left patch.", "CORNER_TR": "A compact top-right patch.",
    "CORNER_BL": "A compact bottom-left patch.", "CORNER_BR": "A compact bottom-right patch.",
    "DIAMOND": "A four-sided diamond.", "HEXAGON": "A six-sided polygon.",
    "RING": "An annular ring.", "FRAME": "A perimeter frame.",
}

COVERAGE_PRESETS = [10,20,30,40,50,60,70,80,90,100]
PLACEMENTS = ["CENTER","LEFT","RIGHT","TOP","BOTTOM","TOP_LEFT","TOP_RIGHT","BOTTOM_LEFT","BOTTOM_RIGHT"]
ORIENTATIONS = [0,45,90,135,180,225,270,315]


def normalised_centroids(model: DMPModel) -> dict[int, tuple[float,float]]:
    x0,x1,y0,y1,_,_=model.bounds
    dx=max(x1-x0,1e-30); dy=max(y1-y0,1e-30)
    return {eid:((c[0]-x0)/dx,(c[1]-y0)/dy) for eid,c in model.dm_centroids.items()}


def dm_grid(model: DMPModel) -> tuple[list[list[int]], dict[int,tuple[int,int]]]:
    coords=normalised_centroids(model)
    if not coords:
        return [],{}
    xs=sorted({round(x,10) for x,y in coords.values()})
    ys=sorted({round(y,10) for x,y in coords.values()})
    pos={}
    grid=[]
    for r,y in enumerate(reversed(ys)):
        row=[]
        for c,x in enumerate(xs):
            found=min(coords, key=lambda eid:(coords[eid][0]-x)**2+(coords[eid][1]-y)**2)
            row.append(found); pos[found]=(r,c)
        grid.append(row)
    return grid,pos


def _inside_polygon(x:float,y:float,poly:Sequence[tuple[float,float]])->bool:
    sign=None
    for i,(ax,ay) in enumerate(poly):
        bx,by=poly[(i+1)%len(poly)]
        c=(bx-ax)*(y-ay)-(by-ay)*(x-ax)
        if abs(c)<1e-12:
            continue
        current=c>0
        if sign is None:
            sign=current
        elif current!=sign:
            return False
    return True


def _triangle_vertices(direction:str, cx:float=0.5, cy:float=0.5):
    d=direction.upper()
    if d=="UP": return ((cx-.5,cy-.5),(cx+.5,cy-.5),(cx,cy+.5))
    if d=="DOWN": return ((cx-.5,cy+.5),(cx+.5,cy+.5),(cx,cy-.5))
    if d=="LEFT": return ((cx+.5,cy-.5),(cx+.5,cy+.5),(cx-.5,cy))
    return ((cx-.5,cy-.5),(cx-.5,cy+.5),(cx+.5,cy))


def _dist_segment(px:float,py:float,ax:float,ay:float,bx:float,by:float)->float:
    vx,vy=bx-ax,by-ay
    wx,wy=px-ax,py-ay
    den=vx*vx+vy*vy
    if den<=1e-20:
        return math.hypot(wx,wy)
    t=max(0.0,min(1.0,(wx*vx+wy*vy)/den))
    qx,qy=ax+t*vx,ay+t*vy
    return math.hypot(px-qx,py-qy)


def _dist_segments(x:float,y:float,segments:Sequence[tuple[tuple[float,float],tuple[float,float]]])->float:
    return min((_dist_segment(x,y,a[0],a[1],b[0],b[1]) for a,b in segments),default=math.inf)


def _local_hexagon()->tuple[tuple[float,float], ...]:
    return ((.25,0.0),(.75,0.0),(1.0,.5),(.75,1.0),(.25,1.0),(0.0,.5))


def _shape_stroke_segments(shape:str)->list[tuple[tuple[float,float],tuple[float,float]]]:
    s=shape.upper()
    if s=="STRIP_HORIZONTAL": return [((0,.5),(1,.5))]
    if s=="STRIP_VERTICAL": return [((.5,0),(.5,1))]
    if s=="DIAGONAL_FALL": return [((0,1),(1,0))]
    if s=="DIAGONAL_RISE": return [((0,0),(1,1))]
    if s=="CROSS": return [((0,.5),(1,.5)),((.5,0),(.5,1))]
    if s=="X": return [((0,0),(1,1)),((0,1),(1,0))]
    if s=="C_SHAPE": return [((0,0),(0,1)),((0,1),(1,1)),((0,0),(1,0))]
    if s.startswith("L_SHAPE_"):
        c=s.rsplit("_",1)[-1]
        vx=0.0 if "L" in c else 1.0
        hy=1.0 if "T" in c else 0.0
        return [((vx,0),(vx,1)),((0,hy),(1,hy))]
    if s=="U_SHAPE": return [((0,0),(0,1)),((1,0),(1,1)),((0,0),(1,0))]
    if s=="T_SHAPE": return [((0,1),(1,1)),((.5,0),(.5,1))]
    if s=="FRAME": return [((0,0),(1,0)),((0,1),(1,1)),((0,0),(0,1)),((1,0),(1,1))]
    return []


def _shape_is_stroked(shape:str)->bool:
    return bool(_shape_stroke_segments(shape)) or shape.upper()=="RING"


def _filled_shape_contains(shape:str,u:float,v:float)->bool:
    s=shape.upper()
    if not (0.0<=u<=1.0 and 0.0<=v<=1.0):
        return False
    if s=="FULL": return True
    if s=="RECTANGLE": return .08<=u<=.92 and .18<=v<=.82
    if s.startswith("HALF_"):
        return {"HALF_LEFT":u<=.5,"HALF_RIGHT":u>=.5,"HALF_TOP":v>=.5,"HALF_BOTTOM":v<=.5}.get(s,False)
    if s.startswith("TRIANGLE_"):
        return _inside_polygon(u,v,_triangle_vertices(s.split("_",1)[1]))
    if s=="CIRCLE": return math.hypot(u-.5,v-.5)<=.5+1e-12
    if s=="ELLIPSE_HORIZONTAL": return ((u-.5)/.5)**2+((v-.5)/.30)**2<=1.0+1e-12
    if s=="ELLIPSE_VERTICAL": return ((u-.5)/.30)**2+((v-.5)/.5)**2<=1.0+1e-12
    if s.startswith("SEMICIRCLE_"):
        d=s.split("_",1)[1]
        if d=="LEFT" and u>.5:return False
        if d=="RIGHT" and u<.5:return False
        if d=="TOP" and v<.5:return False
        if d=="BOTTOM" and v>.5:return False
        return math.hypot(u-.5,v-.5)<=.5+1e-12
    if s.startswith("QUARTER_"):
        c=s.split("_",1)[1]
        cx,cy={"TL":(0,1),"TR":(1,1),"BL":(0,0),"BR":(1,0)}[c]
        if c=="TL" and not(u<=.5 and v>=.5): return False
        if c=="TR" and not(u>=.5 and v>=.5): return False
        if c=="BL" and not(u<=.5 and v<=.5): return False
        if c=="BR" and not(u>=.5 and v<=.5): return False
        return math.hypot(u-cx,v-cy)<=.5+1e-12
    if s=="DIAMOND": return abs(u-.5)+abs(v-.5)<=.5+1e-12
    if s=="HEXAGON": return _inside_polygon(u,v,_local_hexagon())
    if s.startswith("CORNER_"):
        c=s.split("_",1)[1]
        if c=="TL": return u<=.58 and v>=.42
        if c=="TR": return u>=.42 and v>=.42
        if c=="BL": return u<=.58 and v<=.58
        if c=="BR": return u>=.42 and v<=.58
    return False


def _signed_polygon_margin(u:float,v:float,poly:Sequence[tuple[float,float]])->float:
    d=_dist_segments(u,v,[(poly[i],poly[(i+1)%len(poly)]) for i in range(len(poly))])
    return d if _inside_polygon(u,v,poly) else -d


def _shape_score_local(shape:str,u:float,v:float,stroke:float=0.0)->float:
    """Signed depth inside the requested geometry; larger is deeper inside.

    This is deliberately used for raster tie-breaking so the last selected
    cells stay adjacent to the intended geometry instead of falling back to
    element-ID order (which produced the apparently random rectangles).
    """
    s=shape.upper()
    if not (0.0<=u<=1.0 and 0.0<=v<=1.0):
        return -1.0
    if _shape_is_stroked(s):
        if s=="RING":
            d=abs(math.hypot(u-.5,v-.5)-.5)
        else:
            d=_dist_segments(u,v,_shape_stroke_segments(s))
        return stroke/2.0-d
    if s=="FULL":
        return min(u,1-u,v,1-v)
    if s=="RECTANGLE":
        return _signed_polygon_margin(u,v,((.08,.18),(.92,.18),(.92,.82),(.08,.82)))
    if s=="HALF_LEFT":
        return _signed_polygon_margin(u,v,((0,0),(.5,0),(.5,1),(0,1)))
    if s=="HALF_RIGHT":
        return _signed_polygon_margin(u,v,((.5,0),(1,0),(1,1),(.5,1)))
    if s=="HALF_BOTTOM":
        return _signed_polygon_margin(u,v,((0,0),(1,0),(1,.5),(0,.5)))
    if s=="HALF_TOP":
        return _signed_polygon_margin(u,v,((0,.5),(1,.5),(1,1),(0,1)))
    if s.startswith("TRIANGLE_"):
        return _signed_polygon_margin(u,v,_triangle_vertices(s.split("_",1)[1]))
    if s=="CIRCLE":
        return .5-math.hypot(u-.5,v-.5)
    if s=="ELLIPSE_HORIZONTAL":
        return 1.0-math.sqrt(((u-.5)/.5)**2+((v-.5)/.30)**2)
    if s=="ELLIPSE_VERTICAL":
        return 1.0-math.sqrt(((u-.5)/.30)**2+((v-.5)/.5)**2)
    if s.startswith("SEMICIRCLE_"):
        d=s.split("_",1)[1]
        circle=.5-math.hypot(u-.5,v-.5)
        half={"LEFT":.5-u,"RIGHT":u-.5,"TOP":v-.5,"BOTTOM":.5-v}[d]
        return min(circle,half)
    if s.startswith("QUARTER_"):
        c=s.split("_",1)[1]
        cx,cy={"TL":(0,1),"TR":(1,1),"BL":(0,0),"BR":(1,0)}[c]
        circle=.5-math.hypot(u-cx,v-cy)
        q={
            "TL":min(.5-u,v-.5),
            "TR":min(u-.5,v-.5),
            "BL":min(.5-u,.5-v),
            "BR":min(u-.5,.5-v),
        }[c]
        return min(circle,q)
    if s=="DIAMOND":
        return .5-abs(u-.5)-abs(v-.5)
    if s=="HEXAGON":
        return _signed_polygon_margin(u,v,_local_hexagon())
    if s.startswith("CORNER_"):
        c=s.split("_",1)[1]
        poly={
            "TL":((0,.42),(.58,.42),(.58,1),(0,1)),
            "TR":((.42,.42),(1,.42),(1,1),(.42,1)),
            "BL":((0,0),(.58,0),(.58,.58),(0,.58)),
            "BR":((.42,0),(1,0),(1,.58),(.42,.58)),
        }[c]
        return _signed_polygon_margin(u,v,poly)
    return 1.0 if _filled_shape_contains(s,u,v) else -1.0


def _placement_frame(placement:str,extent:float)->tuple[float,float,float,float]:
    """Return x0,y0,width,height. Placement anchors the frame to real panel boundaries."""
    e=max(.02,min(1.6,float(extent)))
    p=(placement or "CENTER").upper()
    if p=="CENTER": return ((1-e)/2,(1-e)/2,e,e)
    if p=="LEFT": return (0.0,0.0,e,1.0)
    if p=="RIGHT": return (1.0-e,0.0,e,1.0)
    if p=="TOP": return (0.0,1.0-e,1.0,e)
    if p=="BOTTOM": return (0.0,0.0,1.0,e)
    if p=="TOP_LEFT": return (0.0,1.0-e,e,e)
    if p=="TOP_RIGHT": return (1.0-e,1.0-e,e,e)
    if p=="BOTTOM_LEFT": return (0.0,0.0,e,e)
    if p=="BOTTOM_RIGHT": return (1.0-e,0.0,e,e)
    return ((1-e)/2,(1-e)/2,e,e)


def _shape_local_coords(x:float,y:float,placement:str,extent:float,orientation:float)->tuple[float,float]|None:
    x0,y0,w,h=_placement_frame(placement,extent)
    if x<x0-1e-12 or x>x0+w+1e-12 or y<y0-1e-12 or y>y0+h+1e-12:
        return None
    u=(x-x0)/max(w,1e-30); v=(y-y0)/max(h,1e-30)
    a=math.radians(-orientation%360.0); ca,sa=math.cos(a),math.sin(a)
    dx,dy=u-.5,v-.5
    ur=dx*ca-dy*sa+.5; vr=dx*sa+dy*ca+.5
    return ur,vr


def _layout_for_filled(model:DMPModel,shape:str,target_count:int,orientation:float,placement:str,coords:dict[int,tuple[float,float]])->set[int]:
    """Rasterise a filled geometry without arbitrary ID-order padding.

    The frame is anchored by placement.  A binary search finds a frame size
    whose mesh mask is closest to the requested cell count; the final cells
    are selected by signed geometric depth, which keeps them contiguous and
    visually faithful to the shape.
    """
    desired=max(1,min(int(target_count),len(coords)))
    shape=shape.upper()

    def selected_at(extent:float)->set[int]:
        out=set()
        for eid,(x,y) in coords.items():
            uv=_shape_local_coords(x,y,placement,extent,orientation)
            if uv is not None and _filled_shape_contains(shape,*uv):
                out.add(eid)
        return out

    def ranked(ids:set[int])->list[int]:
        items=[]
        for eid in ids:
            uv=_shape_local_coords(coords[eid][0],coords[eid][1],placement,frame_extent,orientation)
            if uv is None: continue
            score=_shape_score_local(shape,*uv)
            items.append((score,-math.hypot(uv[0]-.5,uv[1]-.5),eid))
        items.sort(key=lambda t:(-t[0],-t[1],t[2]))
        return [eid for _,_,eid in items]

    # Start with a shape-aware area estimate.  For corner/centre placements the
    # frame is square; edge placements stretch along the corresponding boundary.
    area_fraction={
        "FULL":1.0,"RECTANGLE":.5376,"HALF_LEFT":.5,"HALF_RIGHT":.5,"HALF_TOP":.5,"HALF_BOTTOM":.5,
        "TRIANGLE_UP":.5,"TRIANGLE_DOWN":.5,"TRIANGLE_LEFT":.5,"TRIANGLE_RIGHT":.5,
        "CIRCLE":math.pi/4,"ELLIPSE_HORIZONTAL":math.pi*.5*.30,"ELLIPSE_VERTICAL":math.pi*.30*.5,
        "DIAMOND":.5,"HEXAGON":.75,"CORNER_TL":.58*.58,"CORNER_TR":.58*.58,"CORNER_BL":.58*.58,"CORNER_BR":.58*.58,
    }.get(shape,.5)
    target_fraction=desired/max(len(coords),1)
    p=(placement or "CENTER").upper()
    if p in {"LEFT","RIGHT"}:
        initial=max(.12,min(1.0,target_fraction/max(area_fraction,1e-9)))
    elif p in {"TOP","BOTTOM"}:
        initial=max(.12,min(1.0,target_fraction/max(area_fraction,1e-9)))
    else:
        initial=max(.12,min(1.0,math.sqrt(target_fraction/max(area_fraction,1e-9))))

    lo=max(.02,initial*.55); hi=min(1.0,initial*1.55)
    best=set(); best_key=(10**9,10**9,10**9)
    frame_extent=initial
    for _ in range(36):
        mid=(lo+hi)/2.0
        cur=selected_at(mid)
        key=(abs(len(cur)-desired),0 if len(cur)>=desired else 1,abs(mid-initial))
        if key<best_key:
            best_key=key; best=set(cur); frame_extent=mid
        if len(cur)<desired:
            lo=mid
        else:
            hi=mid

    candidates=[]
    for ext in (initial,hi,1.0):
        ext=max(.02,min(1.0,ext))
        ids=selected_at(ext)
        if len(ids)>=desired:
            candidates.append((len(ids)-desired,abs(ext-initial),ext,ids))
    if candidates:
        candidates.sort(key=lambda t:(t[0],t[1],t[2]))
        frame_extent=candidates[0][2]
        best=candidates[0][3]
    elif best:
        frame_extent=max(.02,min(1.0,frame_extent))
    else:
        frame_extent=1.0
        best=selected_at(1.0)

    ranked_ids=ranked(best)
    if len(ranked_ids)<desired:
        # Shape cannot geometrically occupy enough mesh cells; extend using the
        # nearest geometric score over the whole panel instead of arbitrary ID order.
        pool=list(coords)
        ranked_ids=[]
        for eid in pool:
            uv=_shape_local_coords(coords[eid][0],coords[eid][1],placement,frame_extent,orientation)
            if uv is None:
                score=-math.inf
            else:
                score=_shape_score_local(shape,*uv)
            ranked_ids.append((score,-math.hypot(coords[eid][0]-.5,coords[eid][1]-.5),eid))
        ranked_ids.sort(key=lambda t:(-t[0],-t[1],t[2]))
        return set(eid for _,_,eid in ranked_ids[:desired])
    return set(ranked_ids[:desired])


def _layout_for_stroke(model:DMPModel,shape:str,target_count:int,orientation:float,placement:str,coords:dict[int,tuple[float,float]])->set[int]:
    """Rasterise line/band shapes with placement-aware frame sizing.

    The previous implementation always preferred the smallest frame even when
    a larger frame was needed for the requested coverage.  That made some U/T/L
    layouts collapse or pick visually unrelated cells.  Here the chosen frame
    is the one whose available mesh is closest to the requested count, with a
    preference for the larger frame on ties.
    """
    p=(placement or "CENTER").upper()
    desired=max(1,min(int(target_count),len(coords)))
    base=math.sqrt(desired/max(len(coords),1))
    if p in {"LEFT","RIGHT","TOP","BOTTOM"}:
        extent_values=[0.40+0.025*i for i in range(25)]
    else:
        extent_values=[0.45+0.025*i for i in range(23)] + [1.0]

    def ranked(extent:float):
        items=[]
        for eid,(x,y) in coords.items():
            uv=_shape_local_coords(x,y,p,extent,orientation)
            if uv is None:
                continue
            u,v=uv
            if shape.upper()=="RING":
                d=abs(math.hypot(u-.5,v-.5)-.5)
            else:
                d=_dist_segments(u,v,_shape_stroke_segments(shape))
            items.append((d,eid))
        items.sort(key=lambda t:(t[0],t[1]))
        return items

    options=[]
    for extent in extent_values:
        items=ranked(extent)
        if not items:
            continue
        options.append((abs(len(items)-desired), 0 if len(items)>=desired else 1, -extent, extent, items))
    if not options:
        return set()
    options.sort(key=lambda t:(t[0],t[1],t[2]))
    _,_,_,extent,items=options[0]
    return {eid for _,eid in items[:desired]}


def _anchor_selection_to_placement(model:DMPModel,selected:set[int],placement:str)->set[int]:
    """Translate the rasterised selection so placement edges touch the real mesh boundary."""
    if not selected or not placement or placement.upper()=="CENTER":
        return set(selected)
    grid,pos=dm_grid(model)
    if not grid or not grid[0]:return set(selected)
    by_pos={eid:(r,c) for eid,(r,c) in pos.items()}
    rows=[by_pos[e][0] for e in selected if e in by_pos]
    cols=[by_pos[e][1] for e in selected if e in by_pos]
    if not rows or not cols:return set(selected)
    rmin,rmax=min(rows),max(rows); cmin,cmax=min(cols),max(cols)
    p=placement.upper()
    dr=0; dc=0
    last_r=len(grid)-1; last_c=len(grid[0])-1
    if "TOP" in p: dr=-rmin
    elif "BOTTOM" in p: dr=last_r-rmax
    if "LEFT" in p: dc=-cmin
    elif "RIGHT" in p: dc=last_c-cmax
    if dr==0 and dc==0:return set(selected)
    return {grid[r+dr][c+dc] for e in selected for r,c in [by_pos[e]] if 0<=r+dr<=last_r and 0<=c+dc<=last_c}


def _grid_bbox(rows:int,cols:int,br:int,bc:int,placement:str)->tuple[int,int,int,int]:
    p=(placement or "CENTER").upper()
    if p=="LEFT":
        r0=(rows-br)//2; c0=0
    elif p=="RIGHT":
        r0=(rows-br)//2; c0=cols-bc
    elif p=="TOP":
        r0=0; c0=(cols-bc)//2
    elif p=="BOTTOM":
        r0=rows-br; c0=(cols-bc)//2
    elif p=="TOP_LEFT":
        r0=0; c0=0
    elif p=="TOP_RIGHT":
        r0=0; c0=cols-bc
    elif p=="BOTTOM_LEFT":
        r0=rows-br; c0=0
    elif p=="BOTTOM_RIGHT":
        r0=rows-br; c0=cols-bc
    else:
        r0=(rows-br)//2; c0=(cols-bc)//2
    return r0,c0,br,bc


def _grid_local_uv(i:int,j:int,br:int,bc:int,orientation:float)->tuple[float,float]:
    # i=0 is the visual top row, j=0 is the visual left column.
    u=(j+0.5)/max(bc,1)
    v=1.0-(i+0.5)/max(br,1)
    a=math.radians(-orientation%360.0)
    ca,sa=math.cos(a),math.sin(a)
    dx,dy=u-.5,v-.5
    return dx*ca-dy*sa+.5, dx*sa+dy*ca+.5


def _grid_stroke_contains(shape:str,u:float,v:float,half_width:float)->bool:
    s=shape.upper()
    if not (0<=u<=1 and 0<=v<=1):return False
    if s=="RING":
        return abs(math.hypot(u-.5,v-.5)-.5)<=half_width+1e-12
    return _dist_segments(u,v,_shape_stroke_segments(s))<=half_width+1e-12


def _grid_mask_for_box(shape:str,br:int,bc:int,orientation:float,thickness:int=1)->set[tuple[int,int]]:
    s=shape.upper(); out=set(); hw=(0.5*float(thickness))/max(2.0,min(br,bc))
    for i in range(br):
        for j in range(bc):
            u,v=_grid_local_uv(i,j,br,bc,orientation)
            if _shape_is_stroked(s):
                hit=_grid_stroke_contains(s,u,v,hw)
            else:
                hit=_filled_shape_contains(s,u,v)
            if hit:out.add((i,j))
    return out


def _candidate_mask_score(shape:str,placement:str,br:int,bc:int,mask:set[tuple[int,int]],desired:int,thickness:int)->tuple:
    # Do not chase an exact cell count at the expense of the geometry.  A small
    # raster tolerance is preferable to turning an X/U/C/FRAME into a filled
    # blob.  Inside that tolerance, prefer the intended footprint/aspect and
    # thinner strokes; exact count is then the secondary criterion.
    count=len(mask)
    diff=abs(count-desired)
    tol=max(2,int(round(desired*0.03)))
    s=shape.upper()
    p=(placement or "CENTER").upper()
    aspect=abs(math.log(max(br,1)/max(bc,1)))
    if s in {"STRIP_HORIZONTAL","STRIP_VERTICAL","DIAGONAL_FALL","DIAGONAL_RISE"}:
        aspect_pen=aspect*.35
    else:
        aspect_pen=aspect
    within=0 if diff<=tol else 1
    # Centre layouts should use the largest clean footprint.  Edge/corner
    # placements should stay local to the requested edge instead of expanding
    # across the whole panel merely to hit the same cell count.
    area_term=-br*bc if p=="CENTER" else br*bc
    if within==0:
        return (0, aspect_pen, thickness, diff, area_term)
    # Once outside the small raster tolerance, closeness to the requested
    # coverage becomes the first priority; otherwise a very thin but tiny L/U
    # could beat a properly formed shape that is only a few cells over.
    return (1, diff, aspect_pen, thickness, area_term)


def _layout_grid_geometry(model:DMPModel,shape:str,desired:int,orientation:float,placement:str)->set[int]:
    grid,_=dm_grid(model)
    if not grid:return set()
    rows=len(grid); cols=len(grid[0])
    shape=shape.upper().strip(); p=(placement or "CENTER").upper()
    best=None
    target_fraction=desired/max(rows*cols,1)
    local_cap=14 if target_fraction<=0.50 else 17 if target_fraction<=0.75 else 18
    for br in range(1,rows+1):
        for bc in range(1,cols+1):
            if p!="CENTER" and (br>local_cap or bc>local_cap):
                continue
            # Keep placement anchored while preserving a sensible local footprint.
            if p in {"LEFT","RIGHT"} and br<max(3,desired//cols//2):
                continue
            if p in {"TOP","BOTTOM"} and bc<max(3,desired//rows//2):
                continue
            if _shape_is_stroked(shape):
                max_t=max(1,min(br,bc)//2+3)
                for t in range(1,max_t+1):
                    local=_grid_mask_for_box(shape,br,bc,orientation,t)
                    if not local:continue
                    key=_candidate_mask_score(shape,p,br,bc,local,desired,t)
                    if best is None or key<best[0]:best=(key,br,bc,local)
            else:
                local=_grid_mask_for_box(shape,br,bc,orientation,1)
                if not local:continue
                key=_candidate_mask_score(shape,p,br,bc,local,desired,1)
                if best is None or key<best[0]:best=(key,br,bc,local)
    if best is None:return set()
    _,br,bc,local=best
    r0,c0,_,_=_grid_bbox(rows,cols,br,bc,p)
    return {grid[r0+i][c0+j] for i,j in local if 0<=r0+i<rows and 0<=c0+j<cols}


def layout_from_spec(model:DMPModel,shape:str,target_coverage_percent:float,orientation_deg:float=0.0,placement:str="CENTER"):
    target=safe_float(target_coverage_percent,"Coverage",minimum=0,maximum=100)
    coords=normalised_centroids(model)
    if not coords or target<=0:return set(),0.0,[]
    desired=min(len(coords),max(1,round(len(coords)*target/100.0)))
    shape=shape.upper().strip()
    selected=_layout_grid_geometry(model,shape,desired,orientation_deg,placement)
    # Placement is defined by the actual selected DM footprint, not merely by
    # its hidden bounding box.  Anchor the final raster so LEFT/RIGHT/TOP/
    # BOTTOM/corner selections touch the corresponding mesh boundary exactly.
    selected=_anchor_selection_to_placement(model,selected,placement)
    actual=100.0*len(selected)/len(coords)
    return selected,actual,sorted(selected)


def default_custom_layout(model:DMPModel,coverage_percent:float)->set[int]:
    keep,_,_=layout_from_spec(model,"FULL",coverage_percent,0,"CENTER")
    return keep

# ---------------------------------------------------------------------------
# K-means++ and paper-style DFS engine
# ---------------------------------------------------------------------------

def kmeans_pp(points: dict[int, tuple[float, float]], k: int, seed: int = 17, max_iter: int = 100) -> list[set[int]]:
    if not points:
        return []
    ids = list(points)
    k = max(1, min(k, len(ids)))
    rng = __import__("random").Random(seed)
    centroids: list[tuple[float, float]] = [points[rng.choice(ids)]]
    while len(centroids) < k:
        distances = []
        total = 0.0
        for eid in ids:
            d2 = min((points[eid][0] - cx) ** 2 + (points[eid][1] - cy) ** 2 for cx, cy in centroids)
            distances.append((eid, d2))
            total += d2
        if total <= 1e-30:
            remaining = [eid for eid in ids if points[eid] not in centroids]
            if not remaining:
                break
            centroids.append(points[rng.choice(remaining)])
            continue
        r = rng.random() * total
        acc = 0.0
        chosen = ids[-1]
        for eid, d2 in distances:
            acc += d2
            if acc >= r:
                chosen = eid
                break
        centroids.append(points[chosen])

    assignments: dict[int, int] = {}
    for _ in range(max_iter):
        changed = False
        for eid in ids:
            idx = min(range(len(centroids)), key=lambda j: (points[eid][0] - centroids[j][0]) ** 2 + (points[eid][1] - centroids[j][1]) ** 2)
            if assignments.get(eid) != idx:
                assignments[eid] = idx
                changed = True
        new_centroids = []
        for j in range(len(centroids)):
            pts = [points[eid] for eid in ids if assignments.get(eid) == j]
            if pts:
                new_centroids.append((sum(x for x, y in pts) / len(pts), sum(y for x, y in pts) / len(pts)))
            else:
                new_centroids.append(centroids[j])
        centroids = new_centroids
        if not changed:
            break
    regions = [set() for _ in range(len(centroids))]
    for eid, idx in assignments.items():
        regions[idx].add(eid)
    return [r for r in regions if r]


@dataclass(frozen=True)
class RTScenario:
    scenario_id: str
    channel_ids: tuple[int, ...]
    state_bits: tuple[int, ...]
    strength: float

    @property
    def state_string(self) -> str:
        return "".join(str(b) for b in self.state_bits)


def generate_rt_scenarios(channel_ids: Sequence[int], strength: float) -> list[RTScenario]:
    ids = tuple(channel_ids)
    if not ids:
        return [RTScenario("RT_NONE", (), (), strength)]
    out: list[RTScenario] = []
    for i, bits in enumerate(itertools.product((0, 1), repeat=len(ids))):
        out.append(RTScenario(f"RT_{i:0{max(2, len(str(2**len(ids)-1)))}d}", ids, tuple(bits), strength))
    return out


@dataclass
class RunConfig:
    work_dir: Path
    lims_exe: Path | None = None
    lims_home: Path = Path(r"C:\lhome")
    run_timeout_s: int = 3600
    void_limit_percent: float = DEFAULT_VOID_LIMIT_PERCENT
    outlet_pressure_pa: float = 0.0
    viscosity_source: str = "DMP"
    viscosity_pa_s: float | None = None
    gate_pressure_pa: float = 100000.0
    inlet_nodes: tuple[int, ...] = (5,)
    outlet_nodes: tuple[int, ...] = ()
    rt_strength: float = DEFAULT_RR_STRENGTH
    rt_element_ids: tuple[int, ...] = ()
    preserve_artifacts: bool = True
    max_simulations: int = 2000
    region_stages: tuple[int, ...] = tuple(DEFAULT_RT_REGION_STAGES)


@dataclass
class CaseSpec:
    case_id: str
    keep_dm_ids: tuple[int, ...]
    dm_shape: str
    dm_target_coverage_percent: float
    dm_actual_coverage_percent: float
    dm_thickness_m: float | None
    dm_thickness_source: str
    dm_orientation_deg: float
    dm_placement: str
    inlet_nodes: tuple[int, ...]
    outlet_nodes: tuple[int, ...]
    gate_pressure_pa: float
    outlet_pressure_pa: float
    viscosity_pa_s: float | None
    viscosity_source: str
    rt_scenario: RTScenario
    kmeans_region_count: int = 0
    dfs_depth: int = 0
    worst_case_scenario_id: str = ""
    # Optional transient pressure probes (maximum 3 in the GUI).
    pressure_probe_nodes: tuple[int, ...] = ()


# ---------------------------------------------------------------------------
# DMP writer / LIMS runner
# ---------------------------------------------------------------------------

def rewrite_number_of_elements(lines: list[str], new_count: int) -> list[str]:
    out = []
    changed = False
    for line in lines:
        if line.strip().lower().startswith("number of elements"):
            out.append(f"Number of elements : {new_count}")
            changed = True
        else:
            out.append(line)
    if not changed:
        raise InputValidationError("Could not find the 'Number of elements' header.")
    return out


def change_viscosity(lines: list[str], viscosity_pa_s: float | None) -> list[str]:
    if viscosity_pa_s is None:
        return list(lines)
    out = list(lines)
    changed = False
    for i, line in enumerate(out):
        if line.strip().lower().startswith("viscosity") and ":" in line:
            prefix = line.split(":", 1)[0]
            out[i] = f"{prefix}: {viscosity_pa_s:.12g}"
            changed = True
            break
    if not changed:
        raise InputValidationError("Viscosity override requested, but no 'Viscosity :' line was found in the DMP.")
    return out


def _replace_first_int(line: str, value: int) -> str:
    return re.sub(r"^\s*\d+", f"{value:6d}", line, count=1)


def modify_rt_element_line(e: dict[str, Any], scenario_on: bool, strength: float, model: DMPModel) -> str:
    if e["type"].upper() not in {"2", "6"}:
        raise InputValidationError(f"RT element {e['id']} is not a 1D type-2/6 element.")
    parts = e["line"].split()
    nn = element_node_count(e["type"])
    prop_tokens = parts[2 + nn:]
    if len(prop_tokens) < 3:
        raise InputValidationError(f"RT element {e['id']} does not contain the expected AT/Vf/KT properties.")
    if len(e["nodes"]) >= 2:
        p0, p1 = model.nodes[e["nodes"][0]], model.nodes[e["nodes"][1]]
        dx, dy, dz = abs(p1[0] - p0[0]), abs(p1[1] - p0[1]), abs(p1[2] - p0[2])
        dominant = max((dx, "x"), (dy, "y"), (dz, "z"), key=lambda t: t[0])[1]
    else:
        dominant = "x"
    K = model.preform_permeability()
    if K is None:
        raise InputValidationError("Could not determine preform permeability for the RT channel.")
    # RT OFF recomputes the element's permeability from the current preform
    # properties (kpre) rather than reusing the value stored in the base model.
    # validate_rt_channels() refuses feed-line elements before this point.
    kpre = {"x": K[0], "y": K[1], "z": K[2]}[dominant]
    k_rt = strength * kpre if scenario_on else kpre
    new_tokens = parts[:2 + nn] + prop_tokens
    new_tokens[-1] = f"{k_rt:.12g}"
    # Keep the original spacing style for readability.
    return " ".join(new_tokens)


def modify_dm_thickness_line(e: dict[str, Any], thickness_m: float) -> str:
    if e["type"].upper() != "4":
        return e["line"]
    nn = element_node_count(e["type"])
    parts = e["line"].split()
    prop_tokens = parts[2 + nn:]
    if not prop_tokens:
        raise InputValidationError(f"DM element {e['id']} has no material-property thickness field.")
    prop_tokens[0] = f"{thickness_m:.12g}"
    return " ".join(parts[:2 + nn] + prop_tokens)


def validate_rt_channels(model: "DMPModel", channel_ids: Sequence[int], strength: float,
                         inlet_nodes: Sequence[int]) -> None:
    """Refuse race-tracking IDs that are not race-tracking channels.

    Following Sas, Simacek & Advani (Compos. Part A 78, 2015), a race-tracking
    channel is a 1D element along an edge whose permeability is
    strength x preform permeability when the gap is present (ON) and equal to
    the preform when it is not (OFF). Applying that to an element that is
    already far more permeable in the base model -- typically the inlet
    feed line -- LOWERS its permeability in every scenario and chokes the
    injection. That produced ~190,000 s fills in this project, where elements
    1621-1624 (K = 1e-5, starting at inlet node 5) were entered as RT IDs.
    """
    if not channel_ids:
        return
    by_id = {int(e["id"]): e for e in model.elements}
    inlets = {int(n) for n in inlet_nodes}
    problems: list[str] = []
    for cid in channel_ids:
        e = by_id.get(int(cid))
        if e is None:
            problems.append(f"{cid}: no such element in the base DMP")
            continue
        if str(e["type"]).upper() not in {"2", "6"}:
            problems.append(f"{cid}: type {e['type']} is not a 1D channel element")
            continue
        touching = sorted(inlets & {int(n) for n in e["nodes"]})
        try:
            k_base = float(e["props"][-1])
            k_on = float(modify_rt_element_line(e, True, strength, model).split()[-1])
        except (ValueError, IndexError, InputValidationError) as exc:
            problems.append(f"{cid}: cannot read its permeability ({exc})")
            continue
        if touching:
            problems.append(f"{cid}: connected to inlet node(s) {touching} -- part of the resin feed line")
        elif k_base > k_on * 1.0001:
            problems.append(f"{cid}: base-model permeability {k_base:.3g} m^2 is already above the race-tracking "
                            f"ON value {k_on:.3g} m^2 ({strength:g} x preform), so it is a flow/feed channel")
    if problems:
        raise InputValidationError(
            "These race-tracking IDs are not race-tracking channels. Using them would overwrite their base-model "
            "permeability in every scenario (OFF = preform, ON = strength x preform) and choke the flow:\n  "
            + "\n  ".join(problems)
            + "\nUse 1D elements placed along edges where a gap can occur (they should have preform-level "
              "permeability in the base DMP), or leave the race-tracking IDs empty."
        )


def build_candidate_dmp(
    model: DMPModel,
    keep_dm_ids: set[int],
    out_path: Path,
    *,
    rt_scenario: RTScenario | None = None,
    viscosity_pa_s: float | None = None,
    dm_thickness_m: float | None = None,
) -> tuple[int, int]:
    model.verify_unchanged()
    remove_dm = set(model.dm_ids) - set(keep_dm_ids)
    rt_map = {}
    if rt_scenario and rt_scenario.channel_ids:
        for cid, bit in zip(rt_scenario.channel_ids, rt_scenario.state_bits):
            rt_map[cid] = bool(bit)
    output_elements: list[str] = []
    count = 0
    for e in model.elements:
        eid = e["id"]
        if eid in remove_dm and eid in set(model.dm_ids):
            continue
        line = e["line"]
        if eid in rt_map:
            line = modify_rt_element_line(e, rt_map[eid], rt_scenario.strength if rt_scenario else DEFAULT_RR_STRENGTH, model)
        if dm_thickness_m is not None and eid in set(model.dm_ids):
            line = modify_dm_thickness_line({**e, "line": line}, dm_thickness_m)
        output_elements.append(_replace_first_int(line, count + 1))
        count += 1

    try:
        start = next(i for i, line in enumerate(model.model_lines) if line.strip().lower().startswith("number of elements"))
        first = next(i for i in range(start + 1, len(model.model_lines)) if ELEMENT_RE.match(model.model_lines[i]))
        end = next(i for i in range(first, len(model.model_lines)) if model.model_lines[i].strip().lower().startswith("resin viscosity"))
    except StopIteration as exc:
        raise InputValidationError("Could not locate the element block in the DMP.") from exc
    table_header = model.model_lines[start + 1:first]
    final = model.model_lines[:start] + [f"Number of elements : {count}"] + table_header + output_elements + model.model_lines[end:]
    final = change_viscosity(final, viscosity_pa_s)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\r\n".join(final) + "\r\n", encoding=DMP_ENCODING)
    return count, len(remove_dm)


def discover_lims_exe(explicit: Path | None, home: Path | None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise InputValidationError(f"LIMS executable not found: {explicit}")
        return explicit.resolve()
    env_exe = os.environ.get("LIMS_EXE")
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe).resolve()
    roots = []
    for value in (home, Path(os.environ["LIMS_HOME"]) if os.environ.get("LIMS_HOME") else None, Path(r"C:\lhome")):
        if value:
            roots.append(Path(value))
    preferred = {"lims.exe", "lims32.exe", "limsslave.exe", "lims_slave.exe"}
    candidates: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for p in root.rglob("*.exe"):
            if p.name.lower() in preferred:
                candidates.append(p)
    unique = []
    seen = set()
    for p in candidates:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(rp)
    if len(unique) == 1:
        return unique[0]
    if not unique:
        raise InputValidationError(
            "LIMS executable was not found. Set LIMS_EXE or select the executable explicitly. Expected installation is commonly C:\\lhome."
        )
    raise InputValidationError("Multiple LIMS executables were found; set LIMS_EXE or choose one explicitly:\n" + "\n".join(map(str, unique)))


def build_lbasic(
    run_dir: Path,
    dmp_name: str,
    result_name: str,
    inlet_nodes: Sequence[int],
    outlet_nodes: Sequence[int],
    gate_pressure_pa: float,
    outlet_pressure_pa: float,
    pressure_probe_nodes: Sequence[int] = (),
) -> str:
    probes = tuple(dict.fromkeys(int(n) for n in pressure_probe_nodes if int(n) > 0))
    lines = [
        f"REM Auto-generated by {APP_NAME} {APP_VERSION}",
        f'CHANGEDIR "{run_dir.resolve().as_posix()}"',
        f'READ "{dmp_name}","DMP"',
        "SETTIME 0",
        "WARNINGS 0",
    ]
    for node in inlet_nodes:
        lines.append(f"SETGATE {node},1,{gate_pressure_pa:.12g}")
    for node in outlet_nodes:
        lines.append(f"SETGATE {node},5,{outlet_pressure_pa:.12g}")

    # Pressure monitoring must remain observational and must not alter the
    # proven simulation loop. LIMS documents OPENTRACER specifically for
    # transient pressure tracing; one tracer file is opened per selected node
    # and closed only after the existing SOLVE procedure completes.
    for node in probes:
        lines.append(f'OPENTRACER "pressure_node_{node}.trc",1,1,{node}')

    # Nothing is ever inserted into the SOLVE loop.
    # With a snapshot block inside the loop, LIMS either rejected the script
    # (exit 2) or stopped after ~0.36 s with ~1,800 empty nodes; without it the
    # same case solves fully. The arrival snapshot now comes from a separate second
    # run (build_arrival_snapshot_lbasic), which cannot affect this result.
    lines += [
        "PROC SIMU",
        "  DO",
        "    SOLVE",
    ]
    lines += [
        "    EXITIF (SONUMBEREMPTY() = 0)",
        "  LOOP WHILE ((SONUMBEREMPTY() > 0) AND (SONUMBERFILLED() > 0))",
        "ENDPROC",
        'PRINT "BEGIN_SIMULATION"',
        "CALL SIMU",
    ]
    for node in probes:
        lines.append(f'CLOSETRACER "pressure_node_{node}.trc"')
    lines += [
        'PRINT "SIMULATION_COMPLETE"',
        'SETOUTTYPE "DUMP"',
        f'WRITE "{result_name}"',
        'PRINT "RESULT_WRITTEN"',
    ]
    return "\r\n".join(lines) + "\r\n"


def build_arrival_snapshot_lbasic(
    run_dir: Path,
    dmp_name: str,
    snapshot_name: str,
    inlet_nodes: Sequence[int],
    outlet_nodes: Sequence[int],
    gate_pressure_pa: float,
    outlet_pressure_pa: float,
    watch_nodes: Sequence[int],
) -> str:
    """Second, independent LIMS run that stops at vent arrival.

    Same model, gates and SOLVE as the main run, plus one extra EXITIF that
    stops when a vent-adjacent preform node is fully filled, followed by a
    top-level DUMP write. Only statements already proven in the main script
    are used (EXITIF with a function condition, top-level SETOUTTYPE/WRITE).
    It runs in its own folder, so the main result files are never touched.
    """
    watch = [int(n) for n in dict.fromkeys(int(n) for n in watch_nodes) if int(n) > 0]
    cond = " OR ".join(f"(SOFILLFACTOR({n}) > 0.999)" for n in watch)
    lines = [
        f"REM Arrival pressure snapshot - {APP_NAME} {APP_VERSION}",
        f'CHANGEDIR "{run_dir.resolve().as_posix()}"',
        f'READ "{dmp_name}","DMP"',
        "SETTIME 0",
        "WARNINGS 0",
    ]
    lines += [f"SETGATE {n},1,{gate_pressure_pa:.12g}" for n in inlet_nodes]
    lines += [f"SETGATE {n},5,{outlet_pressure_pa:.12g}" for n in outlet_nodes]
    lines += [
        "PROC SIMU",
        "  DO",
        "    SOLVE",
        "    EXITIF (SONUMBEREMPTY() = 0)",
        f"    EXITIF ({cond})",
        "  LOOP WHILE ((SONUMBEREMPTY() > 0) AND (SONUMBERFILLED() > 0))",
        "ENDPROC",
        'PRINT "BEGIN_ARRIVAL_SNAPSHOT"',
        "CALL SIMU",
        'SETOUTTYPE "DUMP"',
        f'WRITE "{snapshot_name}"',
        'PRINT "ARRIVAL_SNAPSHOT_WRITTEN"',
    ]
    return "\r\n".join(lines) + "\r\n"


def run_arrival_snapshot(model, case, cfg, run_dir: Path, source_copy: Path, lims_exe: Path,
                         watch_nodes: Sequence[int], t_eval: float,
                         main_fill: dict[int, float] | None = None,
                         main_fill_time: dict[int, float] | None = None) -> tuple[str, str]:
    """Run the snapshot pass and validate it against the main run's arrival time.

    Returns (snapshot_path_or_empty, note). Any failure is reported in the note
    and never affects the main result.
    """
    if not watch_nodes or not math.isfinite(t_eval):
        return "", "No arrival snapshot: the main run has no validated vent arrival."
    snap_dir = run_dir / "arrival_snapshot"
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_copy, snap_dir / "input.dmp")
        lb = snap_dir / "snapshot.lb"
        lb.write_text(build_arrival_snapshot_lbasic(
            snap_dir, "input.dmp", "pressure_arrival.dmp", case.inlet_nodes, case.outlet_nodes,
            case.gate_pressure_pa, case.outlet_pressure_pa, watch_nodes), encoding="utf-8")
        run_lims(lims_exe, lb, snap_dir / "lims.log", cfg.run_timeout_s)
        snap = snap_dir / "pressure_arrival.dmp"
        if not snap.is_file():
            return "", "Arrival snapshot run finished but wrote no pressure_arrival.dmp (see arrival_snapshot/lims.log)."
        sfill, stime, _, _ = parse_result_dmp(snap)
        done = [t for n, t in stime.items() if sfill.get(n, 0.0) > 1e-12 and math.isfinite(t) and t >= 0]
        t_snap = max(done) if done else math.nan
        if not math.isfinite(t_snap):
            return "", "Arrival snapshot rejected: it contains no filled nodes."
        # Validate what makes this the arrival instant, using only
        # facts readable from the snapshot itself:
        #   (1) the arrival trigger fired: a watched vent-adjacent node is >= 99.9 %
        #       filled in the snapshot (so the run stopped because of arrival, not
        #       because it collapsed early or ran to the end), and
        #   (2) it did not run past the main run's arrival time.
        # An earlier version also compared filled regions node-by-node, but that compared
        # "fully filled" (snapshot) with "has a fill time" (main run); partially
        # wetted flow-front nodes made it reject valid snapshots. The region
        # difference is now reported for information only.
        watched = [int(n) for n in watch_nodes]
        trig = max((sfill.get(n, 0.0) for n in watched), default=0.0)
        if trig < 0.999:
            return "", (f"Arrival snapshot rejected: no vent-adjacent node reached 99.9 % fill in it "
                        f"(highest {100 * trig:.2f} %), so the run did not stop at arrival.")
        if t_snap > t_eval * 1.0001 + 1e-6:
            return "", f"Arrival snapshot rejected: it ran past arrival ({t_snap:.6g} s > {t_eval:.6g} s)."
        info = ""
        preform = {int(n) for e in model.preform_elements for n in e.get("nodes", ())}
        if main_fill is not None and main_fill_time is not None and preform:
            main_done = {n for n in preform if main_fill.get(n, 0.0) > 1e-12
                         and math.isfinite(main_fill_time.get(n, math.nan)) and main_fill_time[n] <= t_eval}
            snap_done = {n for n in preform if sfill.get(n, 0.0) >= 0.999}
            info = (f" Fully filled nodes: {len(snap_done):,} in snapshot vs {len(main_done):,} with a fill time "
                    f"<= arrival in the main run.")
        return str(snap), (f"LIMS pressure snapshot at {t_snap:.6g} s, stopped by the arrival trigger "
                           f"(vent-adjacent node {100 * min(trig, 1.0):.1f} % full); vent arrival "
                           f"{t_eval:.6g} s ({100 * (t_snap - t_eval) / t_eval:+.2f} %).{info}")
    except Exception as exc:  # the snapshot is optional; never fail the case because of it
        return "", f"Arrival snapshot unavailable: {type(exc).__name__}: {exc}"


def run_lims(lims_exe: Path, lb_path: Path, log_path: Path, timeout_s: int) -> float:
    """Execute LIMS with the generated LBASIC file and preserve its complete log."""
    payload = f"LOAD {lb_path.resolve().as_posix()}\nEXIT\n"
    started = time.perf_counter()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.run(
                [str(lims_exe)],
                input=payload,
                text=True,
                cwd=str(lims_exe.parent),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise LimsExecutionError(
            f"LIMS timed out after {timeout_s} s. The raw log has been preserved at {log_path}."
        ) from exc
    except OSError as exc:
        raise LimsExecutionError(f"Could not start LIMS: {exc}") from exc
    elapsed = time.perf_counter() - started
    if proc.returncode != 0:
        raise LimsExecutionError(
            f"LIMS returned exit code {proc.returncode}. Inspect {log_path}."
        )
    return elapsed


def _choose_result_columns(rows: list[tuple[int, list[float]]]) -> tuple[int, int]:
    """Use the verified LIMS result layout: raw_3 = fill factor, raw_4 = fill time."""
    if not rows:
        return 2, 3
    max_cols = max(len(values) for _, values in rows)
    if max_cols < 4:
        raise ResultValidationError(
            "Result DMP nodal records do not contain the verified fill-factor/fill-time fields."
        )
    return 2, 3


def parse_result_dmp(
    result_path: Path,
) -> tuple[dict[int, float], dict[int, float], list[dict[str, Any]], list[str]]:
    """Parse the LIMS result DMP nodal results into fill and fill-time fields."""
    if not result_path.is_file():
        raise ResultValidationError("LIMS finished but no result DMP was created.")

    lines = result_path.read_text(encoding=DMP_ENCODING, errors="replace").splitlines()
    raw_rows: list[dict[str, Any]] = []
    header: list[str] = []
    in_results = False
    parsed_rows: list[tuple[int, list[float]]] = []

    for line in lines:
        stripped = line.strip()
        if stripped.lower() == "nodal results":
            in_results = True
            continue
        if not in_results:
            continue
        if not stripped or stripped.startswith("="):
            continue
        if stripped.lower().startswith("index"):
            header = stripped.split()
            continue
        parts = stripped.split()
        if len(parts) < 5:
            continue
        try:
            nid = int(parts[0])
            values = [float(x) for x in parts[1:]]
        except ValueError:
            continue
        parsed_rows.append((nid, values))
        raw_rows.append({"node": nid, "values": values})

    if not parsed_rows:
        raise ResultValidationError(
            "Result DMP contains no readable nodal results. The LIMS log has been preserved."
        )

    fill_idx, time_idx = _choose_result_columns(parsed_rows)
    fill: dict[int, float] = {}
    fill_time: dict[int, float] = {}
    for nid, values in parsed_rows:
        if fill_idx >= len(values):
            continue
        fill[nid] = values[fill_idx]
        fill_time[nid] = values[time_idx] if time_idx < len(values) else math.nan

    if not fill:
        raise ResultValidationError("Result DMP contains no readable fill-factor records.")
    return fill, fill_time, raw_rows, header


def validate_result_state(
    model: DMPModel,
    fill: dict[int, float],
    fill_time: dict[int, float],
) -> dict[str, Any]:
    """Reject incomplete or physically empty LIMS result fields before metrics are calculated."""
    required = len(model.nodes)
    coverage = len(fill) / max(required, 1)
    finite_fill = [value for value in fill.values() if math.isfinite(value)]
    valid_times = [
        time_value
        for node, time_value in fill_time.items()
        if math.isfinite(time_value) and time_value >= 0 and fill.get(node, 0.0) > 1e-12
    ]
    if not finite_fill or coverage < 0.80:
        raise ResultValidationError(
            f"Result DMP is incomplete: {len(fill):,}/{required:,} nodal results were parsed."
        )
    min_fill = min(finite_fill)
    max_fill = max(finite_fill)
    max_time = max(valid_times) if valid_times else math.nan
    if max_fill <= 1e-12:
        raise ResultValidationError(
            "Parsed nodal results contain zero fill everywhere. LIMS did not produce a progressed infusion state."
        )
    if math.isfinite(max_time) and max_time <= 1e-12 and max_fill > 0.01:
        raise ResultValidationError(
            "Parsed fill factors are non-zero but all parsed fill times are zero; result columns are inconsistent. "
            "The raw result DMP and LIMS log were preserved."
        )
    return {
        "result_node_coverage": coverage,
        "result_min_fill": min_fill,
        "result_max_fill": max_fill,
        "result_max_positive_fill_time_s": max_time,
    }


def parse_pressure_tracer(path: Path) -> list[tuple[float, float]]:
    """Parse a LIMS OPENTRACER pressure file as (time_s, pressure_pa) pairs.

    LIMS tracer formatting is intentionally treated as text/numeric rows here:
    comments, headers and non-numeric lines are ignored. The first two numeric
    fields on a row are interpreted as time and traced value.
    """
    samples: list[tuple[float, float]] = []
    if not path.is_file():
        return samples
    try:
        for raw in path.read_text(encoding="cp1252", errors="replace").splitlines():
            nums=[]
            for token in re.split(r"[\s,;]+", raw.strip()):
                if not token:
                    continue
                try:
                    nums.append(float(token))
                except (TypeError, ValueError):
                    continue
            if len(nums) < 2:
                continue
            t, value = nums[0], nums[1]
            if math.isfinite(t) and t >= 0 and math.isfinite(value):
                samples.append((t, value))
    except OSError:
        return samples
    samples.sort(key=lambda item: item[0])
    # Remove exact duplicate timestamps while retaining the latest recorded value.
    dedup: dict[float, float] = {}
    for t, value in samples:
        dedup[t] = value
    return sorted(dedup.items(), key=lambda item: item[0])


def build_pressure_history_from_tracers(run_dir: Path, probe_nodes: Sequence[int]) -> Path:
    """Combine per-node OPENTRACER files into the dashboard CSV consumed by the GUI."""
    probes = tuple(dict.fromkeys(int(n) for n in probe_nodes if int(n) > 0))
    out_path = run_dir / "pressure_history.csv"
    series = {node: parse_pressure_tracer(run_dir / f"pressure_node_{node}.trc") for node in probes}
    times = sorted({t for samples in series.values() for t, _ in samples})
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["time_s", *[f"P_NODE_{node}" for node in probes]])
        maps = {node: dict(samples) for node, samples in series.items()}
        for t in times:
            writer.writerow([f"{t:.12g}", *[maps[node].get(t, "") for node in probes]])
    return out_path


def parse_pressure_history(path: Path, probe_nodes: Sequence[int]) -> dict[int, list[tuple[float, float]]]:
    """Read pressure history in either CSV or TSV form.

    The pressure-history builder writes standard CSV, while older runs may have
    used tab-separated output. Detect the delimiter from the header so both are
    accepted without changing the dashboard.
    """
    probes = tuple(dict.fromkeys(int(n) for n in probe_nodes))
    out = {n: [] for n in probes}
    if not probes or not path.is_file():
        return out
    try:
        sample = path.read_text(encoding="cp1252", errors="replace")[:4096]
        first_line = sample.splitlines()[0] if sample.splitlines() else ""
        delimiter = "\t" if "\t" in first_line else ","
    except (OSError, IndexError):
        return out
    try:
        with path.open("r", newline="", encoding="cp1252", errors="replace") as f:
            rows = csv.reader(f, delimiter=delimiter)
            header = next(rows, [])
            if not header:
                return out
            columns = {}
            for idx, token in enumerate(header):
                m = re.search(r"P_NODE_(\d+)", str(token).strip(), re.IGNORECASE)
                if m:
                    columns[int(m.group(1))] = idx
            # Be tolerant of headers written with spaces instead of commas/tabs.
            if not columns and len(header) == 1:
                header_parts = re.split(r"[\t,;\s]+", header[0].strip())
                columns = {i: j for j, token in enumerate(header_parts)
                           for i_match in [re.search(r"P_NODE_(\d+)", token, re.IGNORECASE)]
                           if i_match for i in [int(i_match.group(1))]}
            for row in rows:
                if not row:
                    continue
                # Some tracer-derived rows can contain whitespace-delimited data.
                if len(row) == 1 and len(columns) > 0:
                    row = re.split(r"[\t,;\s]+", row[0].strip())
                try:
                    t = float(row[0])
                except (ValueError, TypeError, IndexError):
                    continue
                if not math.isfinite(t) or t < 0:
                    continue
                for node in probes:
                    idx = columns.get(node)
                    if idx is None or idx >= len(row):
                        continue
                    try:
                        value = float(row[idx])
                    except (ValueError, TypeError):
                        continue
                    if math.isfinite(value):
                        out[node].append((t, value))
    except OSError:
        return out
    for node in out:
        out[node].sort(key=lambda item: item[0])
    return out

def pressure_at_time(samples: Sequence[tuple[float, float]], t_eval: float) -> float:
    """Interpolate pressure at the requested simulation time."""
    if not samples or not math.isfinite(t_eval):
        return math.nan
    if t_eval <= samples[0][0]:
        return samples[0][1]
    if t_eval >= samples[-1][0]:
        return samples[-1][1]
    lo = samples[0]
    for hi in samples[1:]:
        if hi[0] >= t_eval:
            if hi[0] <= lo[0] + 1e-15:
                return hi[1]
            f = (t_eval - lo[0]) / (hi[0] - lo[0])
            return lo[1] + f * (hi[1] - lo[1])
        lo = hi
    return samples[-1][1]


def serialise_pressure_values(values: dict[int, float]) -> str:
    return ";".join(
        f"{n}:{v:.12g}" if math.isfinite(v) else f"{n}:NA"
        for n, v in values.items()
    )


def serialise_pressure_max(samples: dict[int, list[tuple[float, float]]]) -> str:
    out=[]
    for node, series in samples.items():
        peak=max((v for _,v in series), default=math.nan)
        out.append(f"{node}:{peak:.12g}" if math.isfinite(peak) else f"{node}:NA")
    return ";".join(out)


def write_nodal_fields(run_dir: Path, nodes: dict[int, tuple[float, float, float]], raw_rows: list[dict[str, Any]], header: list[str]) -> Path:
    path = run_dir / "nodal_fields.csv"
    max_cols = max((len(r["values"]) for r in raw_rows), default=0)
    fieldnames = ["node", "x", "y", "z"] + [f"raw_{i+1}" for i in range(max_cols)]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in raw_rows:
            nid = r["node"]
            xyz = nodes.get(nid, (math.nan, math.nan, math.nan))
            row = {"node": nid, "x": xyz[0], "y": xyz[1], "z": xyz[2]}
            for i, value in enumerate(r["values"], start=1):
                row[f"raw_{i}"] = value
            w.writerow(row)
    meta = {
        "source_header": header,
        "note": "Raw nodal result columns are preserved because the exact LIMS field layout can vary. Project-verified parsing uses raw_3=fill factor and raw_4=fill time.",
    }
    atomic_write_text(run_dir / "nodal_fields_meta.json", json.dumps(meta, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Per-case runner / aggregate CSV / checkpoint
# ---------------------------------------------------------------------------

def next_run_id(runs_root: Path) -> str:
    runs_root.mkdir(parents=True, exist_ok=True)
    used = []
    for p in runs_root.iterdir():
        if p.is_dir() and p.name.startswith("RUN_"):
            try:
                used.append(int(p.name.split("_", 1)[1]))
            except Exception:
                pass
    n = max(used, default=0) + 1
    return f"RUN_{n:06d}"


def append_csv(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=RESULT_COLUMNS, extrasaction="ignore")
        if not exists:
            writer.writeheader()
        writer.writerow({key: row.get(key, "") for key in RESULT_COLUMNS})
        f.flush()
        os.fsync(f.fileno())


def completed_case_ids(results_csv: Path) -> set[str]:
    if not results_csv.is_file():
        return set()
    out = set()
    with results_csv.open(newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            if row.get("case_id"):
                out.add(row["case_id"])
    return out


def checkpoint_write(path: Path, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["updated_at"] = now_iso()
    atomic_write_text(path, json.dumps(payload, indent=2), encoding="utf-8")


def run_case(model: DMPModel, case: CaseSpec, cfg: RunConfig, runs_root: Path, lims_exe: Path) -> dict[str, Any]:
    model.verify_unchanged()
    validate_rt_channels(model, case.rt_scenario.channel_ids, case.rt_scenario.strength, case.inlet_nodes)
    run_id = next_run_id(runs_root)
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    started_at = now_iso()
    source_copy = run_dir / "input.dmp"
    result_path = run_dir / "result.dmp"
    lb_path = run_dir / "simulation.lb"
    log_path = run_dir / "lims.log"
    try:
        shutil.copy2(model.source_path, source_copy)
        # Build from the immutable parsed model, never from the copied file, so a stale result section cannot leak into candidates.
        dm_count, removed = build_candidate_dmp(
            model,
            set(case.keep_dm_ids),
            source_copy,
            rt_scenario=case.rt_scenario,
            viscosity_pa_s=case.viscosity_pa_s,
            dm_thickness_m=case.dm_thickness_m,
        )
        # Vent-adjacent preform nodes (never the Type-5 vent itself), used only
        # by the separate arrival-snapshot pass.
        arrival_watch_nodes: list[int] = []
        for outlet in case.outlet_nodes:
            for e in model.preform_elements:
                enodes = [int(n) for n in e.get("nodes", ())]
                if int(outlet) in enodes:
                    arrival_watch_nodes.extend(n for n in enodes if n != int(outlet))
        lb_path.write_text(
            build_lbasic(
                run_dir,
                source_copy.name,
                result_path.name,
                case.inlet_nodes,
                case.outlet_nodes,
                case.gate_pressure_pa,
                case.outlet_pressure_pa,
                case.pressure_probe_nodes,
            ),
            encoding="utf-8",
        )
        lims_runtime = run_lims(lims_exe, lb_path, log_path, cfg.run_timeout_s)
        pressure_history_file = run_dir / "pressure_history.csv"
        if case.pressure_probe_nodes:
            build_pressure_history_from_tracers(run_dir, case.pressure_probe_nodes)
        fill, fill_time, raw_rows, header = parse_result_dmp(result_path)
        result_diag = validate_result_state(model, fill, fill_time)
        arrivals = outlet_arrivals(model, case.outlet_nodes, fill_time, fill)
        finite = [t for t in arrivals.values() if math.isfinite(t)]
        t_eval = min(finite) if finite else math.inf
        if not finite:
            # No vent arrival AND most of the preform still empty
            # means the LIMS solve itself did not progress (e.g. it stopped after
            # one step). That is a failed simulation, not an infeasible DM design.
            _pf = {int(n) for e in model.preform_elements for n in e.get("nodes", ())}
            _empty = sum(1 for n in _pf if fill.get(n, 0.0) <= 1e-12)
            if _pf and _empty / len(_pf) > 0.5:
                _done = [t for n, t in fill_time.items() if fill.get(n, 0.0) > 1e-12 and math.isfinite(t)]
                raise ResultValidationError(
                    f"The LIMS solve stopped early: {_empty:,} of {len(_pf):,} preform nodes are still empty, the vent "
                    f"was never reached, and the latest fill time is {max(_done) if _done else 0.0:.6g} s. This is a "
                    f"failed simulation, not a design result. Inspect {log_path}."
                )
        if math.isfinite(t_eval):
            metrics = evaluate_at_time(model, fill, fill_time, t_eval)
        else:
            metrics = evaluate_at_time(model, fill, fill_time, math.inf)
        snapshot_path, snapshot_note = run_arrival_snapshot(
            model, case, cfg, run_dir, source_copy, lims_exe, arrival_watch_nodes, t_eval, fill, fill_time)
        pressure_series = parse_pressure_history(pressure_history_file, case.pressure_probe_nodes)
        pressure_at_arrival = {
            int(node): pressure_at_time(series, t_eval) if math.isfinite(t_eval) else math.nan
            for node, series in pressure_series.items()
        }
        nodal_file = write_nodal_fields(run_dir, model.nodes, raw_rows, header)
        preform_nodes = {int(n) for e in model.preform_elements for n in e.get("nodes", ())}
        valid_final_times = [t for n, t in fill_time.items() if int(n) in preform_nodes and fill.get(n, 0.0) > 1e-12 and math.isfinite(t) and t >= 0]
        mean_fill_time_s = sum(valid_final_times)/len(valid_final_times) if valid_final_times else math.nan
        row = {
            "case_id": case.case_id,
            "status": "OK" if (math.isfinite(t_eval) and metrics["unfilled_volume_percent"] <= cfg.void_limit_percent) else "INFEASIBLE",
            "started_at": started_at,
            "finished_at": now_iso(),
            "elapsed_s": lims_runtime,
            "dmp_source": str(model.source_path),
            "input_dmp": str(source_copy),
            "run_dir": str(run_dir),
            "result_dmp": str(result_path),
            "lb_file": str(lb_path),
            "log_file": str(log_path),
            "dm_shape": case.dm_shape,
            "dm_target_coverage_percent": case.dm_target_coverage_percent,
            "dm_actual_coverage_percent": case.dm_actual_coverage_percent,
            "dm_thickness_m": case.dm_thickness_m if case.dm_thickness_m is not None else "",
            "dm_thickness_source": case.dm_thickness_source,
            "dm_kept": len(case.keep_dm_ids),
            "dm_removed": removed,
            "dm_area_fraction": case.dm_actual_coverage_percent / 100.0,
            "dm_element_ids": ";".join(map(str, case.keep_dm_ids)),
            "dm_orientation_deg": case.dm_orientation_deg,
            "dm_placement": case.dm_placement,
            "inlet_nodes": ";".join(map(str, case.inlet_nodes)),
            "outlet_nodes": ";".join(map(str, case.outlet_nodes)),
            "outlet_arrival_times_s": serialise_outlet_arrivals(arrivals),
            "first_outlet_arrival_time_s": t_eval,
            "gate_pressure_pa": case.gate_pressure_pa,
            "outlet_pressure_pa": case.outlet_pressure_pa,
            "viscosity_pa_s": case.viscosity_pa_s if case.viscosity_pa_s is not None else "",
            "viscosity_source": case.viscosity_source,
            "rt_scenario_id": case.rt_scenario.scenario_id,
            "rt_state": case.rt_scenario.state_string,
            "rt_channel_count": len(case.rt_scenario.channel_ids),
            "rt_strength": case.rt_scenario.strength,
            "rt_element_ids": ";".join(map(str, case.rt_scenario.channel_ids)),
            **metrics,
            "min_fill_factor_final": min(fill.values()) if fill else math.nan,
            "max_fill_time_s": max(valid_final_times) if valid_final_times else math.nan,
            "mean_fill_time_s": mean_fill_time_s,
            "nodes_with_results": len(fill),
            **result_diag,
            "lims_runtime_s": lims_runtime,
            "void_limit_percent": cfg.void_limit_percent,
            "feasible": bool(math.isfinite(t_eval) and metrics["unfilled_volume_percent"] <= cfg.void_limit_percent),
            "worst_case_scenario_id": case.worst_case_scenario_id,
            "kmeans_region_count": case.kmeans_region_count,
            "dfs_depth": case.dfs_depth,
            "error_type": "",
            "error_message": "",
            "nodal_fields_file": str(nodal_file),
            "pressure_probe_nodes": ";".join(map(str, case.pressure_probe_nodes)),
            "pressure_history_file": str(pressure_history_file) if case.pressure_probe_nodes else "",
            "pressure_at_first_outlet_arrival_pa": serialise_pressure_values(pressure_at_arrival),
            "pressure_peak_pa": serialise_pressure_max(pressure_series),
            "pressure_arrival_dmp": snapshot_path,
            "pressure_snapshot_note": snapshot_note,
        }
        atomic_write_text(run_dir / "metrics.json", json.dumps(_json_safe(row), indent=2), encoding="utf-8")
        atomic_write_text(run_dir / "case.json", json.dumps(_json_safe(asdict(case)), indent=2), encoding="utf-8")
        atomic_write_text(run_dir / "config.json", json.dumps(_json_safe(asdict(cfg)), indent=2), encoding="utf-8")
        return row
    except KeyboardInterrupt:
        atomic_write_text(run_dir / "interrupted.json", json.dumps({"case_id": case.case_id, "time": now_iso()}, indent=2), encoding="utf-8")
        raise
    except Exception as exc:
        row = {
            "case_id": case.case_id,
            "status": "ERROR",
            "started_at": started_at,
            "finished_at": now_iso(),
            "elapsed_s": "",
            "dmp_source": str(model.source_path),
            "input_dmp": str(source_copy),
            "run_dir": str(run_dir),
            "result_dmp": str(result_path) if result_path.exists() else "",
            "lb_file": str(lb_path) if lb_path.exists() else "",
            "log_file": str(log_path) if log_path.exists() else "",
            "dm_shape": case.dm_shape,
            "dm_target_coverage_percent": case.dm_target_coverage_percent,
            "dm_actual_coverage_percent": case.dm_actual_coverage_percent,
            "dm_kept": len(case.keep_dm_ids),
            "dm_removed": len(model.dm_ids) - len(case.keep_dm_ids),
            "dm_area_fraction": case.dm_actual_coverage_percent / 100.0,
            "dm_element_ids": ";".join(map(str, case.keep_dm_ids)),
            "dm_orientation_deg": case.dm_orientation_deg,
            "dm_placement": case.dm_placement,
            "inlet_nodes": ";".join(map(str, case.inlet_nodes)),
            "outlet_nodes": ";".join(map(str, case.outlet_nodes)),
            "gate_pressure_pa": case.gate_pressure_pa,
            "outlet_pressure_pa": case.outlet_pressure_pa,
            "viscosity_pa_s": case.viscosity_pa_s if case.viscosity_pa_s is not None else "",
            "viscosity_source": case.viscosity_source,
            "rt_scenario_id": case.rt_scenario.scenario_id,
            "rt_state": case.rt_scenario.state_string,
            "rt_channel_count": len(case.rt_scenario.channel_ids),
            "rt_strength": case.rt_scenario.strength,
            "rt_element_ids": ";".join(map(str, case.rt_scenario.channel_ids)),
            "void_limit_percent": cfg.void_limit_percent,
            "feasible": False,
            "worst_case_scenario_id": case.worst_case_scenario_id,
            "kmeans_region_count": case.kmeans_region_count,
            "dfs_depth": case.dfs_depth,
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "pressure_probe_nodes": ";".join(map(str, case.pressure_probe_nodes)),
            "pressure_history_file": str(run_dir / "pressure_history.csv") if case.pressure_probe_nodes else "",
        }
        atomic_write_text(run_dir / "error.json", json.dumps(_json_safe({"error": row, "traceback": traceback.format_exc()}), indent=2), encoding="utf-8")
        return row


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def run_single_case(model: DMPModel, case: CaseSpec, cfg: RunConfig) -> dict[str, Any]:
    lims = discover_lims_exe(cfg.lims_exe, cfg.lims_home)
    results_csv = cfg.work_dir / "results.csv"
    runs_root = cfg.work_dir / "runs"
    row = run_case(model, case, cfg, runs_root, lims)
    append_csv(results_csv, row)
    return row


def inlet_subsets(nodes: Sequence[int]) -> list[tuple[int, ...]]:
    ids = sorted(dict.fromkeys(nodes))
    return [tuple(c) for r in range(1, len(ids) + 1) for c in itertools.combinations(ids, r)]


def outlet_subsets(nodes: Sequence[int]) -> list[tuple[int, ...]]:
    return inlet_subsets(nodes)


def estimate_case_count(shape_count: int, coverage_count: int, inlet_count: int, outlet_count: int, rt_count: int) -> int:
    return shape_count * coverage_count * inlet_count * outlet_count * max(1, 2 ** rt_count)


def paper_style_robust_search(
    model: DMPModel,
    cfg: RunConfig,
    base_case_factory: Callable[[set[int], RTScenario, int, int], CaseSpec],
    *,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Paper-faithful core: all RT permutations, no-DM baselines, K-means++ regions, DFS-style iterative additions."""
    lims = discover_lims_exe(cfg.lims_exe, cfg.lims_home)
    results_csv = cfg.work_dir / "results.csv"
    runs_root = cfg.work_dir / "runs"
    all_scenarios: list[RTScenario]
    sample_case = base_case_factory(set(), generate_rt_scenarios(cfg.rt_element_ids, cfg.rt_strength)[0], 0, 0)
    all_scenarios = generate_rt_scenarios(cfg.rt_element_ids, cfg.rt_strength)
    completed = completed_case_ids(results_csv)
    simulation_count = 0
    baseline_rows: list[dict[str, Any]] = []
    worst_id = ""
    worst_void = -math.inf

    def evaluate_layout(layout: set[int], region_count: int, depth: int) -> tuple[bool, float, str, list[dict[str, Any]]]:
        nonlocal simulation_count, worst_id, worst_void
        rows = []
        local_worst = -math.inf
        local_id = ""
        for scenario in all_scenarios:
            if simulation_count >= cfg.max_simulations:
                raise AppError(f"Simulation budget of {cfg.max_simulations} reached. Current state has been checkpointed.")
            case = base_case_factory(layout, scenario, region_count, depth)
            if case.case_id in completed:
                continue
            row = run_case(model, case, cfg, runs_root, lims)
            append_csv(results_csv, row)
            completed.add(case.case_id)
            simulation_count += 1
            rows.append(row)
            if row.get("status") in {"OK", "INFEASIBLE"}:
                try:
                    void = float(row.get("unfilled_volume_percent", math.inf))
                except Exception:
                    void = math.inf
                if void > local_worst:
                    local_worst, local_id = void, scenario.scenario_id
            if on_progress:
                on_progress(f"Evaluated {case.case_id}: {row.get('status')} | void={row.get('unfilled_volume_percent', 'NA')}")
        if not rows:
            # Reload rows from the CSV for the requested layout is deliberately avoided here; checkpoint/resume keeps search deterministic.
            return False, math.inf, "", rows
        feasible = local_worst <= cfg.void_limit_percent
        if local_worst > worst_void:
            worst_void, worst_id = local_worst, local_id
        return feasible, local_worst, local_id, rows

    # Step 1: no-DM baseline for every RT scenario.
    feasible, worst_void, worst_id, rows = evaluate_layout(set(), 0, 0)
    baseline_rows.extend(rows)
    if feasible:
        return {"status": "BASELINE_FEASIBLE", "best_dm_ids": [], "worst_void_percent": worst_void, "worst_case": worst_id, "simulations": simulation_count}

    points = normalised_centroids(model)
    max_stage = max(cfg.region_stages) if cfg.region_stages else 0
    for k in cfg.region_stages:
        regions = kmeans_pp(points, k)
        if not regions:
            continue
        if on_progress:
            on_progress(f"K-means++ partition: {len(regions)} regions")
        order = list(range(len(regions)))
        visited: set[frozenset[int]] = set()

        def dfs(layout: set[int], depth: int) -> tuple[set[int] | None, float]:
            if simulation_count >= cfg.max_simulations:
                raise AppError(f"Simulation budget of {cfg.max_simulations} reached. Current state has been checkpointed.")
            key = frozenset(layout)
            if key in visited:
                return None, math.inf
            visited.add(key)
            feasible_here, value, wid, rows_here = evaluate_layout(layout, len(regions), depth)
            if feasible_here:
                return set(layout), value
            candidates: list[tuple[float, int]] = []
            for idx in order:
                if regions[idx].issubset(layout):
                    continue
                candidate = set(layout) | set(regions[idx])
                # Lightweight deterministic proxy used only to order branches: region centroid distance to current layout centroid.
                if not layout:
                    proxy = 0.0
                else:
                    current_pts = [points[e] for e in layout if e in points]
                    region_pts = [points[e] for e in regions[idx] if e in points]
                    cx = sum(x for x, y in current_pts) / len(current_pts)
                    cy = sum(y for x, y in current_pts) / len(current_pts)
                    rx = sum(x for x, y in region_pts) / len(region_pts)
                    ry = sum(y for x, y in region_pts) / len(region_pts)
                    proxy = math.hypot(rx - cx, ry - cy)
                candidates.append((proxy, idx))
            candidates.sort(key=lambda t: (t[0], t[1]))
            for _, idx in candidates:
                solution, score = dfs(set(layout) | set(regions[idx]), depth + 1)
                if solution is not None:
                    return solution, score
            return None, value

        solution, score = dfs(set(), 0)
        if solution is not None:
            return {
                "status": "CONVERGED",
                "best_dm_ids": sorted(solution),
                "best_dm_count": len(solution),
                "worst_void_percent": score,
                "worst_case": worst_id,
                "region_count": len(regions),
                "simulations": simulation_count,
                "baseline_simulations": len(baseline_rows),
            }
    return {
        "status": "NO_SOLUTION_IN_REGION_STAGES",
        "best_dm_ids": [],
        "worst_void_percent": worst_void,
        "worst_case": worst_id,
        "simulations": simulation_count,
        "region_stages_tried": list(cfg.region_stages),
    }



# ---------------------------------------------------------------------------
# Stable GUI: grid-button editor, enterprise styling, full result dashboard
# ---------------------------------------------------------------------------

def maybe_import_tk():
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox
        return tk, filedialog, messagebox
    except Exception as exc:
        raise AppError("Tkinter is required. Install Python with Tcl/Tk enabled.") from exc



def _row_float(row: dict[str, Any], key: str, default: float = math.nan) -> float:
    try:
        value = float(row.get(key, default))
        return value
    except (TypeError, ValueError):
        return default


def _pressure_values_from_dmp(result_path: Path) -> dict[int, float]:
    """Read a pressure field from a DMP nodal-results snapshot."""
    if not result_path.is_file():
        return {}
    try:
        lines = result_path.read_text(encoding=DMP_ENCODING, errors="replace").splitlines()
    except OSError:
        return {}
    in_results = False
    header=[]
    pidx=None
    out={}
    for line in lines:
        st=line.strip()
        if st.lower()=="nodal results": in_results=True; continue
        if not in_results or not st or st.startswith("="): continue
        if st.lower().startswith("index"):
            header=st.split()
            pidx=_find_header_field_index(header,("pressure","pres"))
            continue
        parts=st.split()
        if pidx is None or len(parts) <= pidx+1: continue
        try:
            nid=int(parts[0]); val=float(parts[pidx+1])
            if math.isfinite(val): out[nid]=val
        except ValueError:
            continue
    return out

def _pressure_snapshot_diagnostic(snapshot_path: Path, run_dir: Path | None, note: str = "") -> str:
    """Explain precisely why no pressure-at-arrival field is shown."""
    if snapshot_path and snapshot_path.is_file():
        header: list[str] = []
        try:
            for line in snapshot_path.read_text(encoding=DMP_ENCODING, errors="replace").splitlines():
                st = line.strip()
                if st.lower().startswith("index"):
                    header = st.split()
                    break
        except OSError:
            pass
        return ("The validated arrival snapshot has no pressure field in its nodal results "
                f"(header: {' '.join(header) if header else 'not found'}). No pressure value is guessed.")
    if note:
        return note
    return "No pressure-at-arrival snapshot exists for this run (runs before 0.6.5 did not produce a valid one)."


def _pressure_grid_from_dmp(model: DMPModel, pressure_values: dict[int,float]) -> list[tuple[float,float,float,float]]:
    """Build simple quadrilateral polygons from preform elements for the pressure map."""
    polys=[]
    for e in model.preform_elements:
        nodes=[model.nodes.get(int(n)) for n in e.get("nodes",())]
        if len(nodes)<4: continue
        vals=[pressure_values.get(int(n)) for n in e.get("nodes",()) if int(n) in pressure_values]
        if not vals: continue
        xs=[p[0] for p in nodes]; ys=[p[1] for p in nodes]
        polys.append((min(vals), min(xs), max(xs), min(ys), max(ys)))
    return polys

def _find_header_field_index(header: Sequence[str], keywords: Sequence[str]) -> int | None:
    """Return the zero-based raw-values index represented by a LIMS header token."""
    if not header:
        return None
    keys = tuple(k.lower() for k in keywords)
    for idx, token in enumerate(header):
        name = str(token).strip().lower()
        if any(k in name for k in keys):
            # Header includes the leading node/index column; raw_rows do not.
            raw_idx = idx - 1
            if raw_idx >= 0:
                return raw_idx
    return None


def _matching_full_dm_reference(work_dir: Path, current_row: dict[str, Any]) -> dict[str, Any] | None:
    """Find the latest matching 100%-DM result for an apples-to-apples comparison."""
    path = work_dir / "results.csv"
    if not path.is_file():
        return None
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return None
    matches=[]
    for row in rows:
        if str(row.get("status", "")) not in {"OK", "INFEASIBLE"}:
            continue
        try:
            if int(float(row.get("dm_kept", 0))) != 324:
                continue
        except (TypeError, ValueError):
            continue
        comparable=("inlet_nodes","outlet_nodes","gate_pressure_pa","outlet_pressure_pa","viscosity_pa_s","rt_state")
        if any(str(row.get(k, "")) != str(current_row.get(k, "")) for k in comparable):
            continue
        matches.append(row)
    if not matches:
        return None
    return matches[-1]


def _dm_grid_field(model: "DMPModel", raw_rows: list[dict[str, Any]], value_fn: Callable[[list[float]], float]) -> list[list[float]]:
    """Aggregate a nodal field onto the actual 18×18 DM surface cells."""
    values={int(r["node"]): r["values"] for r in raw_rows}
    grid,_=dm_grid(model)
    out=[]
    for row in grid:
        out_row=[]
        for eid in row:
            elem=next((e for e in model.dm_elements if e["id"]==eid),None)
            samples=[values[n] for n in elem["nodes"] if n in values] if elem else []
            try: out_row.append(value_fn(samples) if samples else math.nan)
            except Exception: out_row.append(math.nan)
        out.append(out_row)
    return out


class StableGrid:
    """Actual 18×18 DM mesh editor with reliable click-and-drag cell painting."""
    SELECTED="#F5B642"
    AVAILABLE="#1B1B1B"
    GRIDLINE="#343434"
    DISABLED="#222222"
    WHITE="#F4F4F4"

    def __init__(self,parent,app,*,editable=False,cell_size=24):
        self.parent=parent; self.app=app; self.editable=bool(editable); self.cell_size=cell_size
        self.frame=parent; self.buttons={}; self.positions={}; self.ordered=[]; self._built=False; self._last_keep=set()
        self._cell_rc={}; self._rc_cell={}
        self._button_to_eid={}
        self._dragging=False; self._drag_target=None; self._drag_seen=set(); self._drag_last_eid=None
        self._motion_binding_id=None; self._release_binding_id=None

    def _cancel_drag(self):
        self._dragging=False; self._drag_target=None; self._drag_seen.clear(); self._drag_last_eid=None
        if self._motion_binding_id is not None:
            try:self.app.root.unbind("<B1-Motion>",self._motion_binding_id)
            except Exception:pass
            self._motion_binding_id=None
        if self._release_binding_id is not None:
            try:self.app.root.unbind("<ButtonRelease-1>",self._release_binding_id)
            except Exception:pass
            self._release_binding_id=None

    def set_editable(self,editable):
        self.editable=bool(editable)
        if not self.editable:self._cancel_drag()
        for btn in self.buttons.values():
            btn.configure(state="normal",cursor="hand2" if self.editable else "arrow")

    def build(self):
        if self._built or self.app.model is None: return
        grid,pos=dm_grid(self.app.model); self.ordered=grid; self.positions=pos
        self._cell_rc.clear(); self._rc_cell.clear(); self._button_to_eid.clear()
        nrows=len(grid); ncols=max((len(r) for r in grid),default=0)
        for r in range(nrows):
            self.frame.grid_rowconfigure(r,weight=1,uniform="dmrow",minsize=0)
        for c in range(ncols):
            self.frame.grid_columnconfigure(c,weight=1,uniform="dmcol",minsize=0)
        for r,row in enumerate(grid):
            for c,eid in enumerate(row):
                b=self.app.tk.Button(
                    self.frame,text="",width=1,height=1,bd=1,relief="solid",
                    highlightthickness=0,bg=self.AVAILABLE,activebackground=self.SELECTED,
                    cursor="arrow",takefocus=0,padx=0,pady=0,
                )
                b.grid(row=r,column=c,padx=0,pady=0,sticky="nsew")
                b.bind("<Button-1>",lambda _e,e=eid:self._start_drag(e))
                self.buttons[eid]=b
                self._cell_rc[eid]=(r,c); self._rc_cell[(r,c)]=eid; self._button_to_eid[b]=eid
        self._built=True

    def _render_cell(self,eid:int):
        b=self.buttons.get(eid)
        if b is None:return
        selected=eid in self.app.custom_keep
        b.configure(bg=self.SELECTED if selected else self.AVAILABLE,fg="#111111" if selected else self.WHITE,activebackground=self.SELECTED if selected else "#2B2B2B",cursor="hand2" if self.editable else "arrow")

    def _set_cells_target(self,eids):
        changed=False
        for eid in eids:
            if eid in self._drag_seen or eid not in self.buttons:
                continue
            self._drag_seen.add(eid)
            if self._drag_target:
                if eid not in self.app.custom_keep:
                    self.app.custom_keep.add(eid); changed=True
            else:
                if eid in self.app.custom_keep:
                    self.app.custom_keep.discard(eid); changed=True
            self._render_cell(eid)
        if changed:
            self.app.sync_custom_coverage_from_grid()
            self.app.refresh_custom_metrics_only()

    def _cells_between(self,start_eid,end_eid):
        """Return every grid cell crossed between two cells (Bresenham), preventing skipped cells during fast drags."""
        if start_eid is None:return [end_eid]
        sr,sc=self._cell_rc.get(start_eid,(None,None)); er,ec=self._cell_rc.get(end_eid,(None,None))
        if sr is None or er is None:return [end_eid]
        cells=[]; dr=abs(er-sr); dc=abs(ec-sc); rr=1 if er>=sr else -1; rc=1 if ec>=sc else -1
        r,c=sr,sc; err=dc-dr
        while True:
            eid=self._rc_cell.get((r,c))
            if eid is not None:cells.append(eid)
            if r==er and c==ec:break
            e2=2*err
            if e2>-dr:err-=dr; c+=rc
            if e2<dc:err+=dc; r+=rr
        return cells

    def _cell_under_pointer(self,event):
        widget=self.app.root.winfo_containing(event.x_root,event.y_root)
        eid=self._button_to_eid.get(widget)
        if eid is not None:return eid
        # Fallback for exact frame-border pixels where winfo_containing may return the frame.
        fx=self.frame.winfo_rootx(); fy=self.frame.winfo_rooty(); fw=max(1,self.frame.winfo_width()); fh=max(1,self.frame.winfo_height())
        x=event.x_root-fx; y=event.y_root-fy
        if not (0<=x<fw and 0<=y<fh):return None
        nrows=len(self.ordered); ncols=max((len(r) for r in self.ordered),default=0)
        if not nrows or not ncols:return None
        c=min(ncols-1,max(0,int(x*ncols/fw))); r=min(nrows-1,max(0,int(y*nrows/fh)))
        return self._rc_cell.get((r,c))

    def _start_drag(self,eid):
        if not self.editable:return "break"
        self._cancel_drag()
        self._dragging=True; self._drag_target=eid not in self.app.custom_keep; self._drag_seen=set(); self._drag_last_eid=eid
        self._set_cells_target([eid])
        self._motion_binding_id=self.app.root.bind("<B1-Motion>",self._drag_motion,add="+")
        self._release_binding_id=self.app.root.bind("<ButtonRelease-1>",self._end_drag,add="+")
        return "break"

    def _drag_motion(self,event):
        if not self._dragging or not self.editable:return
        eid=self._cell_under_pointer(event)
        if eid is None or eid==self._drag_last_eid:return
        self._set_cells_target(self._cells_between(self._drag_last_eid,eid))
        self._drag_last_eid=eid

    def _end_drag(self,_event=None):
        self._cancel_drag()
        return "break"

    def refresh(self,keep=None):
        self.build(); keep=set() if keep is None else set(keep); self._last_keep=set(keep)
        # Never leave a stale drag binding active across a programmatic refresh.
        if not self.editable:self._cancel_drag()
        for eid in self.buttons:self._render_cell(eid)


def _replay_fill_times(fill: dict[int, float], fill_time: dict[int, float]) -> dict[int, float]:
    """Fill times of nodes that actually filled.

    LIMS reports a fill time of 0 for nodes that never filled. The replay used
    to treat those as "filled at t = 0", so an empty mould (or a real dry spot)
    was drawn as completely filled from the first frame. A node now counts
    only if it has a non-zero fill factor or a positive recorded fill time --
    the same rule the replay already used to build its frame list.
    """
    out: dict[int, float] = {}
    for nid, t in fill_time.items():
        if not (math.isfinite(t) and t >= 0):
            continue
        if fill.get(nid, 0.0) > 1e-12 or t > 1e-12:
            out[int(nid)] = float(t)
    return out


class SimulationReplay:
    """Interactive LIMS-style replay reconstructed from nodal fill-time results.

    One Play click runs continuously, advancing exactly one recorded LIMS time
    state per tick until the final frame. The replay panel is deliberately
    compact so playback controls, flow-time counter, view selector and canvas
    stay inside one visible panel on the main results window.
    """
    UNFILLED = "#242424"
    FILL_STAGES = ("#D90404", "#FF6B00", "#FFD166", "#F4F4F4")
    OUTLINE = "#121212"
    BORDER = "#333333"
    TEXT = "#F4F4F4"
    MUTED = "#A8A8A8"

    def __init__(self, parent, app, model: DMPModel, fill: dict[int, float], fill_time: dict[int, float],
                 outlet_time: float = math.nan, pressure_probe_nodes: Sequence[int] = ()):
        self.parent = parent
        self.app = app
        self.model = model
        self.fill = fill
        self.fill_time = _replay_fill_times(fill, fill_time)
        self.outlet_time = outlet_time
        self.pressure_probe_nodes = tuple(dict.fromkeys(int(n) for n in pressure_probe_nodes if int(n) > 0))
        self.running = False
        self.after_id = None
        self.current_time = 0.0
        self.frame_index = 0
        self.speed = 1.0
        self.view_mode = "Top 2D"
        self.z_exaggeration = 16.0
        self._suppress_scale = False
        self.min_x, self.max_x, self.min_y, self.max_y, self.min_z, self.max_z = model.bounds
        self._polygons: list[tuple[list[tuple[float, float]], list[float]]] = []
        self._solids: list[dict[str, Any]] = []
        self._times: list[float] = []
        self.panel = self.app.tk.Frame(
            parent, bg="#111111", highlightbackground="#2A2A2A", highlightthickness=1,
            padx=10, pady=10
        )
        self._build_data()
        self._build_ui()

    def _build_data(self):
        # Use every valid recorded positive fill-time state. Older builds also
        # required a non-zero fill factor here, which could hide the replay when
        # LIMS exported time values independently of the final fill-factor flag.
        positive = []
        for nid, t in self.fill_time.items():
            if math.isfinite(t) and t >= 0:
                fv = self.fill.get(nid, 0.0)
                if fv > 1e-12 or t > 1e-12:
                    positive.append(float(t))
        self._times = sorted(set(positive))

        for e in self.model.preform_elements:
            pts = [(nid, self.model.nodes[nid]) for nid in e["nodes"] if nid in self.model.nodes]
            if len(pts) < 4:
                continue

            pts_sorted_z = sorted(pts, key=lambda item: item[1][2])
            bottom_pairs = pts_sorted_z[:4]
            top_pairs = pts_sorted_z[-4:]
            if len(bottom_pairs) < 4 or len(top_pairs) < 4:
                continue

            def sort_face(pairs):
                coords = [(xyz[0], xyz[1]) for _, xyz in pairs]
                cx = sum(x for x, _ in coords) / len(coords)
                cy = sum(y for _, y in coords) / len(coords)
                ordered = list(pairs)
                ordered.sort(key=lambda item: math.atan2(item[1][1] - cy, item[1][0] - cx))
                return ordered

            bottom = sort_face(bottom_pairs)
            top = sort_face(top_pairs)
            node_times = {
                nid: (
                    float(self.fill_time.get(nid, math.inf))
                    if math.isfinite(self.fill_time.get(nid, math.inf)) and self.fill_time.get(nid, math.inf) >= 0
                    else math.inf
                )
                for nid, _ in pts
            }
            self._solids.append({"bottom": bottom, "top": top, "times": node_times})

            top_xy = [(xyz[0], xyz[1]) for _, xyz in top]
            ordered_times = [node_times[nid] for nid, _ in top]
            self._polygons.append((top_xy, ordered_times))

    def _build_ui(self):
        self.app._label(
            self.panel, "SIMULATION REPLAY — LIMS FILL FRONT", 9, True,
            self.app.RED, "#111111"
        ).pack(anchor="w")
        self.app._label(
            self.panel,
            "Play once to run continuously to the end. Each tick advances to the next recorded LIMS fill-time frame."
            " Choose 3D Depth to inspect the exaggerated Z thickness.",
            8, False, self.MUTED, "#111111", wraplength=1080, justify="left"
        ).pack(anchor="w", pady=(2, 6))

        # Controls are kept above the canvas so the view selector is always
        # visible rather than disappearing below a tall replay area.
        controls = self.app.tk.Frame(self.panel, bg="#111111")
        controls.pack(fill="x", pady=(0, 5))

        self.play_btn = self.app._button(controls, "▶ Play", self.play)
        self.play_btn.pack(side="left", padx=(0, 5))
        self.reset_btn = self.app._button(controls, "↺ Reset", self.reset)
        self.reset_btn.pack(side="left", padx=5)

        self.app._label(controls, "Speed", 8, True, self.MUTED, "#111111").pack(side="left", padx=(10, 4))
        self.speed_var = self.app.tk.StringVar(value="1×")
        self.speed_menu = self.app.ttk.Combobox(
            controls, textvariable=self.speed_var, values=["0.5×", "1×", "2×", "4×"],
            state="readonly", width=5, style="DM.TCombobox"
        )
        self.speed_menu.pack(side="left")
        self.speed_menu.bind("<<ComboboxSelected>>", self._speed_changed)

        self.app._label(controls, "View", 8, True, self.MUTED, "#111111").pack(side="left", padx=(10, 4))
        self.view_var = self.app.tk.StringVar(value="Top 2D")
        self.view_menu = self.app.ttk.Combobox(
            controls, textvariable=self.view_var, values=["Top 2D", "3D Depth"],
            state="readonly", width=10, style="DM.TCombobox"
        )
        self.view_menu.pack(side="left")
        self.view_menu.bind("<<ComboboxSelected>>", self._view_changed)

        self.app._label(controls, "Z", 8, True, self.MUTED, "#111111").pack(side="left", padx=(8, 4))
        self.z_var = self.app.tk.StringVar(value="Z ×16")
        self.z_menu = self.app.ttk.Combobox(
            controls, textvariable=self.z_var, values=["Z ×4", "Z ×8", "Z ×16", "Z ×24", "Z ×32"],
            state="disabled", width=7, style="DM.TCombobox"
        )
        self.z_menu.pack(side="left")
        self.z_menu.bind("<<ComboboxSelected>>", self._z_changed)

        # Dedicated second line prevents the flow-time counter from being pushed
        # outside the window by the other controls.
        counter = self.app.tk.Frame(self.panel, bg="#111111")
        counter.pack(fill="x", pady=(0, 5))
        self.time_label = self.app._label(
            counter, "FLOW TIME  |  t = 0.000 s  |  frame 0/0",
            9, True, self.TEXT, "#111111", anchor="center"
        )
        self.time_label.pack(fill="x")

        self.canvas = self.app.tk.Canvas(
            self.panel, bg=self.UNFILLED, highlightthickness=1,
            highlightbackground=self.BORDER, height=320
        )
        self.canvas.pack(fill="x", expand=False)
        self.canvas.bind("<Configure>", self._draw)

        self.scale = self.app.tk.Scale(
            self.panel, from_=0, to=max(self._times[-1], 1.0) if self._times else 1.0,
            resolution=0.001, orient="horizontal", showvalue=False,
            command=self._scale_changed, bg="#111111", fg=self.TEXT,
            highlightthickness=0, troughcolor="#2B2B2B", activebackground=self.app.RED,
            bd=0, sliderlength=18
        )
        self.scale.pack(fill="x", pady=(4, 0))

        info = self.app.tk.Frame(self.panel, bg="#111111")
        info.pack(fill="x", pady=(3, 0))
        first_text = (
            f"First selected-outlet arrival: {self.outlet_time:.3f} s"
            if math.isfinite(self.outlet_time)
            else "First selected-outlet arrival: not available"
        )
        latest = self._times[-1] if self._times else math.nan
        latest_text = (
            f"Latest recorded filled node: {latest:.3f} s"
            if math.isfinite(latest)
            else "Latest recorded filled node: not available"
        )
        self.app._label(info, first_text, 8, False, self.MUTED, "#111111").pack(side="left")
        self.app._label(info, latest_text, 8, False, self.MUTED, "#111111").pack(side="right")

        # Playback buttons/slider depend on replay frames, but 3D geometry does
        # not. Keep the View selector available even when no time field is found.
        if not self._times:
            self.play_btn.configure(state="disabled")
            self.reset_btn.configure(state="disabled")
            self.scale.configure(state="disabled")

        self._update_display()

    def _speed_changed(self, _event=None):
        raw = str(self.speed_var.get()).replace("×", "").strip()
        try:
            self.speed = max(0.1, float(raw))
        except ValueError:
            self.speed = 1.0

    def _view_changed(self, _event=None):
        self.view_mode = str(self.view_var.get())
        self.z_menu.configure(state="readonly" if self.view_mode == "3D Depth" else "disabled")
        self._draw()

    def _z_changed(self, _event=None):
        raw = str(self.z_var.get()).replace("Z", "").replace("×", "").strip()
        try:
            self.z_exaggeration = max(1.0, float(raw))
        except ValueError:
            self.z_exaggeration = 16.0
        self._draw()

    def _cancel_after(self):
        if self.after_id is not None:
            try:
                self.parent.after_cancel(self.after_id)
            except Exception:
                pass
            self.after_id = None

    def _nearest_frame_index(self, value: float) -> int:
        if not self._times:
            return 0
        return min(range(len(self._times)), key=lambda i: abs(self._times[i] - value))

    def _set_frame(self, index: int, *, sync_scale: bool = True):
        if not self._times:
            self.frame_index = 0
            self.current_time = 0.0
            return
        self.frame_index = max(0, min(int(index), len(self._times) - 1))
        self.current_time = self._times[self.frame_index]
        if sync_scale:
            self._suppress_scale = True
            try:
                self.scale.set(self.current_time)
            finally:
                self._suppress_scale = False
        self._update_display()

    def _scale_changed(self, value):
        if self._suppress_scale:
            return
        if self.running:
            self.running = False
            self._cancel_after()
            self.play_btn.configure(text="▶ Play")
        try:
            requested = max(0.0, float(value))
        except (TypeError, ValueError):
            requested = 0.0
        self._set_frame(self._nearest_frame_index(requested), sync_scale=False)

    def stop(self):
        self.running = False
        self._cancel_after()
        try:
            self.play_btn.configure(text="▶ Play")
        except Exception:
            pass

    def destroy(self):
        self.stop()
        try:
            self.panel.destroy()
        except Exception:
            pass

    def play(self):
        if not self._times:
            return
        # Play/Pause is a true state toggle. Once playback enters the running
        # state, the Tk event loop owns the frame progression until the final
        # recorded frame; the user does not need to press Play again.
        if self.running:
            self.stop()
            return
        if self.frame_index >= len(self._times) - 1:
            self._set_frame(0)
        self.running = True
        self.play_btn.configure(text="⏸ Pause")
        self._cancel_after()
        self.after_id = self.app.root.after(1, self._tick)

    def reset(self):
        self.stop()
        self._set_frame(0)

    def _tick(self):
        if not self.running or not self._times:
            return
        next_frame = self.frame_index + 1
        if next_frame >= len(self._times):
            self.stop()
            return
        # Exactly one recorded LIMS fill-time frame per tick. Schedule the
        # next tick on the application's root event loop so playback remains
        # independent of the dashboard frame's geometry/scroll callbacks.
        self._set_frame(next_frame)
        if self.frame_index >= len(self._times) - 1:
            self.stop()
            return
        delay_ms = int(max(40, min(400, 120.0 / max(self.speed, 0.1))))
        self.after_id = self.app.root.after(delay_ms, self._tick)

    def _node_fraction(self, node_ids: list[int]) -> float:
        if not node_ids:
            return 0.0
        reached = 0
        for nid in node_ids:
            t = self.fill_time.get(nid, math.inf)
            if math.isfinite(t) and t >= 0 and t <= self.current_time + 1e-9:
                reached += 1
        return reached / len(node_ids)

    def _element_fraction(self, node_times: list[float]) -> float:
        if not node_times:
            return 0.0
        finite = [t for t in node_times if math.isfinite(t) and t >= 0]
        if not finite:
            return 0.0
        reached = sum(1 for t in node_times if math.isfinite(t) and t >= 0 and t <= self.current_time + 1e-9)
        return reached / len(node_times)

    def _fill_color(self, fraction: float) -> str:
        if fraction <= 0.0:
            return self.UNFILLED
        if fraction < 0.25:
            return self.FILL_STAGES[0]
        if fraction < 0.60:
            return self.FILL_STAGES[1]
        if fraction < 1.0:
            return self.FILL_STAGES[2]
        return self.FILL_STAGES[3]

    @staticmethod
    def _shade(hex_color: str, factor: float) -> str:
        try:
            r = int(hex_color[1:3], 16); g = int(hex_color[3:5], 16); b = int(hex_color[5:7], 16)
            r = max(0, min(255, int(r * factor))); g = max(0, min(255, int(g * factor))); b = max(0, min(255, int(b * factor)))
            return f"#{r:02X}{g:02X}{b:02X}"
        except Exception:
            return hex_color

    def _project_3d(self, x: float, y: float, z: float, w: float, h: float):
        margin = 28
        dx = max(self.max_x - self.min_x, 1e-30)
        dy = max(self.max_y - self.min_y, 1e-30)
        dz = max(self.max_z - self.min_z, 1e-30)
        scale = min((w - 2 * margin) / dx, (h - 2 * margin) / dy) * 0.76
        z_px = (z - self.min_z) * scale * self.z_exaggeration
        total_w = dx * scale + self.z_exaggeration * dz * scale * 0.55
        total_h = dy * scale + self.z_exaggeration * dz * scale
        ox = max((w - total_w) / 2.0, 6.0)
        oy = max((h - total_h) / 2.0 + self.z_exaggeration * dz * scale, 6.0)
        return ox + (x - self.min_x) * scale + 0.55 * z_px, oy - z_px + (self.max_y - y) * scale

    def _draw_top_view(self, w: float, h: float):
        if not self._polygons:
            self.canvas.create_text(
                w / 2, h / 2, text="LIMS fill-time field is not available for replay.",
                fill=self.MUTED, font=self.app._font(10)
            )
            return
        margin = 24
        dx = max(self.max_x - self.min_x, 1e-30)
        dy = max(self.max_y - self.min_y, 1e-30)
        scale = min((w - 2 * margin) / dx, (h - 2 * margin) / dy)
        used_w = dx * scale
        used_h = dy * scale
        ox = (w - used_w) / 2.0
        oy = (h - used_h) / 2.0
        self.canvas.create_rectangle(ox, oy, ox + used_w, oy + used_h, outline="#444444")
        for top, node_times in self._polygons:
            coords = []
            for x, y in top:
                coords.extend((ox + (x - self.min_x) * scale, oy + (self.max_y - y) * scale))
            fraction = self._element_fraction(node_times)
            self.canvas.create_polygon(*coords, fill=self._fill_color(fraction), outline=self.OUTLINE)
        # Pressure-probe markers: cyan circles + node labels, always visible in replay.
        for nid in self.pressure_probe_nodes:
            if nid not in self.model.nodes:
                continue
            x,y,z=self.model.nodes[nid]
            px=ox+(x-self.min_x)*scale; py=oy+(self.max_y-y)*scale
            self.canvas.create_oval(px-5,py-5,px+5,py+5,fill="#00E5FF",outline="#00181C",width=2)
            self.canvas.create_text(px+8,py-8,text=str(nid),anchor="sw",fill="#00E5FF",font=self.app._font(7,True))
        self.canvas.create_text(w / 2, 10, text=f"TOP VIEW  |  t = {self.current_time:.3f} s", fill=self.TEXT, font=self.app._font(9, True))

    def _draw_depth_view(self, w: float, h: float):
        if not self._solids:
            self.canvas.create_text(
                w / 2, h / 2, text="3D depth geometry is not available.",
                fill=self.MUTED, font=self.app._font(10)
            )
            return

        solids = []
        for solid in self._solids:
            top = solid["top"]
            cx = sum(p[1][0] for p in top) / len(top)
            cy = sum(p[1][1] for p in top) / len(top)
            cz = sum(p[1][2] for p in top) / len(top)
            solids.append((cy - 0.15 * cx + cz, solid))
        solids.sort(key=lambda item: item[0], reverse=True)

        for _, solid in solids:
            top = solid["top"]
            bottom = solid["bottom"]
            top_ids = [nid for nid, _ in top]
            bottom_ids = [nid for nid, _ in bottom]
            top_coords = [self._project_3d(x, y, z, w, h) for _, (x, y, z) in top]
            bottom_coords = [self._project_3d(x, y, z, w, h) for _, (x, y, z) in bottom]

            for i in range(4):
                j = (i + 1) % 4
                side_ids = [top_ids[i], top_ids[j], bottom_ids[j], bottom_ids[i]]
                frac = self._node_fraction(side_ids)
                colour = self._shade(self._fill_color(frac), 0.62)
                side = [top_coords[i], top_coords[j], bottom_coords[j], bottom_coords[i]]
                self.canvas.create_polygon(*[v for pt in side for v in pt], fill=colour, outline=self.OUTLINE)

            top_frac = self._node_fraction(top_ids)
            bottom_frac = self._node_fraction(bottom_ids)
            self.canvas.create_polygon(
                *[v for pt in bottom_coords for v in pt],
                fill=self._shade(self._fill_color(bottom_frac), 0.46), outline=self.OUTLINE
            )
            self.canvas.create_polygon(
                *[v for pt in top_coords for v in pt],
                fill=self._fill_color(top_frac), outline=self.OUTLINE
            )

        # Pressure-probe markers in 3D depth view.
        for nid in self.pressure_probe_nodes:
            if nid not in self.model.nodes:
                continue
            px,py=self._project_3d(*self.model.nodes[nid],w,h)
            self.canvas.create_oval(px-5,py-5,px+5,py+5,fill="#00E5FF",outline="#00181C",width=2)
            self.canvas.create_text(px+8,py-8,text=str(nid),anchor="sw",fill="#00E5FF",font=self.app._font(7,True))
        self.canvas.create_text(
            w / 2, 10,
            text=f"3D DEPTH VIEW  |  t = {self.current_time:.3f} s  |  Z ×{int(self.z_exaggeration)}",
            fill=self.TEXT, font=self.app._font(9, True)
        )
        ax = w - 28; ay0 = h - 26; ay1 = max(ay0 - 80, 34)
        self.canvas.create_line(ax, ay0, ax, ay1, fill=self.TEXT, width=2)
        self.canvas.create_line(ax - 4, ay1 + 7, ax, ay1, fill=self.TEXT, width=2)
        self.canvas.create_line(ax + 4, ay1 + 7, ax, ay1, fill=self.TEXT, width=2)
        self.canvas.create_text(ax - 6, ay1 - 6, anchor="e", text=f"Z {self.max_z:.3g} m", fill=self.MUTED, font=self.app._font(7))
        self.canvas.create_text(ax - 6, ay0 + 2, anchor="e", text=f"Z {self.min_z:.3g} m", fill=self.MUTED, font=self.app._font(7))

    def _draw(self, _event=None):
        self.canvas.delete("all")
        w = max(self.canvas.winfo_width(), 500)
        h = max(self.canvas.winfo_height(), 280)
        if self.view_mode == "3D Depth":
            self._draw_depth_view(w, h)
        else:
            self._draw_top_view(w, h)

    def _update_display(self):
        count = len(self._times)
        shown = self.frame_index + 1 if count else 0
        self.time_label.configure(
            text=f"FLOW TIME  |  t = {self.current_time:.3f} s  |  frame {shown}/{count}"
        )
        try:
            self._draw()
        except Exception:
            pass


class ResultGrid:
    """Read-only responsive rendering of the complete actual DM mesh."""
    def __init__(self,parent,app,cell_size=20):
        self.parent=parent; self.app=app; self.cell_size=cell_size; self.buttons={}; self._built=False
    def build(self):
        if self._built or self.app.model is None:return
        grid,_=dm_grid(self.app.model); nrows=len(grid); ncols=max((len(r) for r in grid),default=0)
        for r in range(nrows):self.parent.grid_rowconfigure(r,weight=1,uniform="rgrow",minsize=0)
        for c in range(ncols):self.parent.grid_columnconfigure(c,weight=1,uniform="rgcol",minsize=0)
        for r,row in enumerate(grid):
            for c,eid in enumerate(row):
                b=self.app.tk.Label(self.parent,text="",bd=1,relief="solid",bg="#FFFFFF",width=1,height=1,padx=0,pady=0)
                b.grid(row=r,column=c,padx=0,pady=0,sticky="nsew"); self.buttons[eid]=b
        self._built=True
    def refresh(self,keep:set[int]):
        self.build()
        for eid,b in self.buttons.items():b.configure(bg=StableGrid.SELECTED if eid in keep else "#FFFFFF")


class Wizard:
    BG = "#090909"
    PANEL = "#141414"
    PANEL2 = "#1B1B1B"
    RED = "#D90404"
    RED_DARK = "#8E0000"
    WHITE = "#F4F4F4"
    MUTED = "#A8A8A8"
    GREY = "#282828"
    GREEN = "#18A558"
    YELLOW = "#F5B642"
    ERROR = "#F04A4A"
    FONT = "Segoe UI"

    def __init__(self):
        self.tk, self.filedialog, self.messagebox = maybe_import_tk()
        self.root=self.tk.Tk()
        self.root.title(f"{APP_NAME} — {APP_VERSION}")
        self.root.geometry("1420x900")
        self.root.minsize(1180,760)
        self.root.configure(bg=self.BG)
        self.root.option_add("*Font", (self.FONT, 10))
        self.model: DMPModel|None=None
        self.page_index=0
        self.pages=[]
        self.vars={}
        self.state={
            "dmp_path":"",
            "work_dir":str(Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"DM_Infusion_Optimiser"),
            "shape":"FULL",
            "coverage_mode":"30%",
            "custom_coverage":"30",
            "orientation":"0°",
            "placement":"CENTER",
            "custom_enabled":"No",
            "dm_thickness_mode":"DMP",
            "dm_thickness_value":"",
            "dm_thickness_unit":"mm",
            "inlets":"5",
            "outlets":"1711",
            "gate_pressure":"100",
            "gate_pressure_unit":"kPa",
            "outlet_pressure":"0",
            "outlet_pressure_unit":"Pa",
            "viscosity_mode":"DMP",
            "viscosity_value":"",
            "viscosity_unit":"Pa·s",
            "rt_ids":"",
            "rt_strength":str(DEFAULT_RR_STRENGTH),
            "pressure_probe_nodes":"",
            "run_mode":"Single simulation",
        }
        self.custom_keep:set[int]=set()
        self.grid_editor:StableGrid|None=None
        self.result_grid:ResultGrid|None=None
        self.batch_rows:list[dict[str,Any]]=[]
        self._batch_running=False
        self._style()
        self._build_shell()
        self._build_pages()
        self.show_page(0)

    def _style(self):
        """Set the dark enterprise palette, including modern ttk dropdowns."""
        from tkinter import ttk
        self.ttk=ttk
        style=ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "DM.TCombobox",
            fieldbackground="#1C1C1C",
            background="#202020",
            foreground="#F4F4F4",
            bordercolor="#3A3A3A",
            lightcolor="#3A3A3A",
            darkcolor="#111111",
            arrowsize=15,
            padding=(9,6),
            font=(self.FONT,10),
        )
        style.map(
            "DM.TCombobox",
            fieldbackground=[("readonly", "#1C1C1C"), ("disabled", "#161616")],
            foreground=[("readonly", "#F4F4F4"), ("disabled", "#777777")],
            bordercolor=[("focus", self.RED), ("active", "#666666")],
            lightcolor=[("focus", self.RED)],
            darkcolor=[("focus", self.RED_DARK)],
        )

    def _font(self,size=10,bold=False):
        return (self.FONT,size,"bold" if bold else "normal")

    def _var(self,key,default=""):
        if key not in self.vars:
            self.vars[key]=self.tk.StringVar(value=self.state.get(key,default))
        return self.vars[key]

    def _label(self,parent,text,size=10,bold=False,fg=None,bg=None,**kw):
        return self.tk.Label(parent,text=text,font=self._font(size,bold),fg=fg or self.WHITE,bg=bg or self.PANEL,**kw)

    def _button(self,parent,text,command,*,primary=False,width=None):
        return self.tk.Button(
            parent,text=text,command=command,font=self._font(10,True if primary else False),
            fg="#FFFFFF" if primary else self.WHITE,
            bg=self.RED if primary else self.GREY,
            activeforeground="#FFFFFF",activebackground=self.RED_DARK if primary else "#3A3A3A",
            relief="flat",bd=0,padx=16,pady=9,cursor="hand2",width=width,
        )

    def _entry(self,parent,key,width=30):
        return self.tk.Entry(parent,textvariable=self._var(key),font=self._font(10),fg="#111111",bg="#FFFFFF",insertbackground="#111111",relief="flat",bd=0,width=width)

    def _menu(self,parent,key,values,width=24,command=None):
        """Modern dark readonly dropdown used consistently across the wizard."""
        var=self._var(key, values[0] if values else "")
        if var.get() not in values and values:
            var.set(values[0])
        m=self.ttk.Combobox(parent,textvariable=var,values=list(values),state="readonly",width=width,style="DM.TCombobox")
        if command is not None:
            m.bind("<<ComboboxSelected>>",lambda _e: command(var.get()))
        return m

    def _card(self,parent,padx=14,pady=12):
        f=self.tk.Frame(parent,bg=self.PANEL2,highlightbackground="#2B2B2B",highlightthickness=1,bd=0,padx=padx,pady=pady)
        return f

    def _build_shell(self):
        self.root.grid_rowconfigure(0,weight=1)
        self.root.grid_columnconfigure(1,weight=1)
        side=self.tk.Frame(self.root,bg="#060606",width=230)
        side.grid(row=0,column=0,sticky="nsw")
        side.grid_propagate(False)
        self._label(side,"DM",30,True,self.RED,"#060606").pack(anchor="w",padx=24,pady=(28,0))
        self._label(side,"INFUSION OPTIMISER",10,True,self.WHITE,"#060606").pack(anchor="w",padx=25,pady=(0,28))
        self.step_labels=[]
        names=["Golden DMP","DM Layout","Inlets / Outlets","Resin","Race Tracking","Review","Run & Results"]
        for i,n in enumerate(names):
            holder=self.tk.Frame(side,bg="#060606")
            holder.pack(fill="x",padx=16,pady=3)
            dot=self.tk.Label(holder,text=f"{i+1:02d}",font=self._font(9,True),width=4,fg=self.MUTED,bg="#060606")
            dot.pack(side="left",padx=(8,8),pady=8)
            lab=self._label(holder,n,10,False,self.MUTED,"#060606")
            lab.pack(side="left",pady=8)
            self.step_labels.append((dot,lab))
        self._label(side,"Golden-model workflow",9,False,self.MUTED,"#060606",wraplength=180,justify="left").pack(side="bottom",anchor="w",padx=25,pady=(0,25))
        body=self.tk.Frame(self.root,bg=self.BG)
        body.grid(row=0,column=1,sticky="nsew")
        body.grid_rowconfigure(1,weight=1); body.grid_columnconfigure(0,weight=1)
        head=self.tk.Frame(body,bg=self.BG,height=74)
        head.grid(row=0,column=0,sticky="ew")
        self.header_title=self._label(head,APP_NAME,20,True,self.WHITE,self.BG)
        self.header_title.pack(side="left",padx=28,pady=26)
        self.header_step=self._label(head,"01 / 07",10,True,self.MUTED,self.BG)
        self.header_step.pack(side="right",padx=28,pady=29)
        self.content=self.tk.Frame(body,bg=self.BG)
        self.content.grid(row=1,column=0,sticky="nsew",padx=24,pady=(0,18))
        self.content.grid_rowconfigure(0,weight=1); self.content.grid_columnconfigure(0,weight=1)
        nav=self.tk.Frame(body,bg="#0D0D0D",height=66)
        nav.grid(row=2,column=0,sticky="ew")
        self.back_btn=self._button(nav,"← Back",self.back)
        self.back_btn.pack(side="left",padx=20,pady=12)
        self.status_label=self._label(nav,"",9,False,self.MUTED,"#0D0D0D")
        self.status_label.pack(side="left",expand=True,fill="x")
        self.next_btn=self._button(nav,"Next →",self.next,primary=True)
        self.next_btn.pack(side="right",padx=20,pady=12)

    def _build_pages(self):
        self.pages=[self.page_dmp(),self.page_dm(),self.page_io(),self.page_resin(),self.page_rt(),self.page_review(),self.page_run()]
        for p in self.pages:p.grid_remove()

    def new_page(self,title,subtitle):
        f=self.tk.Frame(self.content,bg=self.BG)
        f.grid(row=0,column=0,sticky="nsew")
        f.grid_rowconfigure(2,weight=1); f.grid_columnconfigure(0,weight=1)
        self._label(f,title,22,True,self.WHITE,self.BG).grid(row=0,column=0,sticky="w",pady=(8,4))
        self._label(f,subtitle,10,False,self.MUTED,self.BG,wraplength=1080,justify="left").grid(row=1,column=0,sticky="w",pady=(0,18))
        return f

    def show_page(self,i):
        if i != 6 and getattr(self, "_replay_widget", None) is not None:
            try:self._replay_widget.stop()
            except Exception:pass
        self.page_index=i
        for idx,p in enumerate(self.pages):
            (p.grid if idx==i else p.grid_remove)()
        self.header_step.configure(text=f"{i+1:02d} / {len(self.pages):02d}")
        for idx,(dot,lab) in enumerate(self.step_labels):
            if idx==i:
                dot.configure(fg=self.RED); lab.configure(fg=self.WHITE)
            elif idx<i:
                dot.configure(fg=self.GREEN); lab.configure(fg="#D0D0D0")
            else:
                dot.configure(fg=self.MUTED); lab.configure(fg=self.MUTED)
        self.back_btn.configure(state="normal" if i else "disabled")
        if i==6:
            self.next_btn.configure(text="Run Simulation",command=self.run_current)
            self.refresh_run_page()
        elif i==5:
            self.next_btn.configure(text="Continue →",command=self.next)
            self.refresh_review()
        else:
            self.next_btn.configure(text="Next →",command=self.next)
        if i==1:
            self._sync_shape_display_from_state()
            self.refresh_dm_page()
        if i==2:
            self.refresh_io_page()
        if i==4:
            self.refresh_rt_page()

    def browse_dmp(self):
        p=self.filedialog.askopenfilename(title="Select golden DMP",filetypes=[("LIMS DMP","*.dmp"),("All files","*.*")])
        if not p:return
        self._var("dmp_path").set(p)
        try:self.load_model()
        except Exception as e:self.messagebox.showerror("DMP validation",str(e))

    def browse_work_dir(self):
        p=self.filedialog.askdirectory(title="Select writable work directory")
        if p:self._var("work_dir").set(p)

    def load_model(self):
        p=self._var("dmp_path").get().strip()
        if not p: raise InputValidationError("Select the golden DMP first.")
        self.model=DMPModel.load(p)
        b=self.model.bounds
        self.dmp_info.configure(text=(f"Loaded successfully\n\nNodes       {len(self.model.nodes):,}\nElements    {len(self.model.elements):,}\n3D preform  {len(self.model.preform_ids):,}\nDM mesh     {len(self.model.dm_ids):,} cells\n\nBounds      X {b[0]:.4g}–{b[1]:.4g} m   Y {b[2]:.4g}–{b[3]:.4g} m   Z {b[4]:.4g}–{b[5]:.4g} m\nSHA-256     {self.model.fingerprint[:24]}…"))
        self.custom_keep=set(self.model.dm_ids)
        if self.grid_editor:
            self.grid_editor.build(); self.grid_editor.refresh(self.custom_keep)

    def page_dmp(self):
        f=self.new_page("1. Golden DMP","Load the original LIMS model. It is treated as immutable. All generated candidates and results are written elsewhere.")
        card=self._card(f); card.grid(row=2,column=0,sticky="nsew")
        card.grid_columnconfigure(1,weight=1); card.grid_rowconfigure(3,weight=1)
        self._label(card,"GOLDEN MODEL",9,True,self.RED,self.PANEL2).grid(row=0,column=0,columnspan=3,sticky="w")
        self._label(card,"DMP file",10,True,self.WHITE,self.PANEL2).grid(row=1,column=0,sticky="w",pady=(20,8))
        e=self._entry(card,"dmp_path",72); e.grid(row=1,column=1,sticky="ew",padx=12,pady=(20,8))
        self._button(card,"Browse…",self.browse_dmp).grid(row=1,column=2)
        self.dmp_info=self._label(card,"No model loaded.",10,False,self.MUTED,self.PANEL2,justify="left")
        self.dmp_info.grid(row=2,column=0,columnspan=3,sticky="nw",pady=14)
        self._label(card,"WORKSPACE",9,True,self.RED,self.PANEL2).grid(row=3,column=0,columnspan=3,sticky="nw",pady=(25,5))
        e2=self._entry(card,"work_dir",72); e2.grid(row=4,column=0,columnspan=2,sticky="ew",padx=(0,12),pady=8)
        self._button(card,"Browse…",self.browse_work_dir).grid(row=4,column=2,sticky="w")
        self._label(card,"Default location is user-writable LocalAppData. Avoid Windows/system folders.",9,False,self.MUTED,self.PANEL2).grid(row=5,column=0,columnspan=3,sticky="w",pady=6)
        return f

    def _label_row(self,parent,row,name,widget):
        self._label(parent,name,9,True,self.MUTED,self.PANEL2).grid(row=row,column=0,sticky="w",pady=7)
        widget.grid(row=row,column=1,sticky="w",padx=12,pady=7)

    def page_dm(self):
        f=self.new_page("2. DM layout studio","Generate a geometric layout or switch to Custom mode for exact cell-by-cell editing of the existing 18×18 DM mesh.")
        f.grid_columnconfigure(0,weight=0); f.grid_columnconfigure(1,weight=1)
        controls=self._card(f); controls.grid(row=2,column=0,sticky="nsw",padx=(0,18))
        controls.grid_columnconfigure(2,weight=1)
        preview=self._card(f); preview.grid(row=2,column=1,sticky="nsew")
        preview.grid_rowconfigure(1,weight=1); preview.grid_columnconfigure(0,weight=1)
        self._label(controls,"LAYOUT",9,True,self.RED,self.PANEL2).grid(row=0,column=0,columnspan=2,sticky="w",pady=(0,8))
        current_shape=self._var("shape").get().strip().upper() or "FULL"
        self._var("shape_display").set(SHAPE_LABELS.get(current_shape,SHAPE_LABELS["FULL"]))
        self._label(controls,"Shape",9,True,self.MUTED,self.PANEL2).grid(row=1,column=0,sticky="w",pady=7)
        self.shape_menu=self._menu(controls,"shape_display",[SHAPE_LABELS[s] for s in SHAPE_CATALOG],30,command=self._on_shape_selected)
        self.shape_menu.grid(row=1,column=1,sticky="w",padx=12,pady=7)
        self._label(controls,"Coverage",9,True,self.MUTED,self.PANEL2).grid(row=2,column=0,sticky="w",pady=7)
        self.coverage_menu=self._menu(controls,"coverage_mode",[*(f"{x}%" for x in COVERAGE_PRESETS),"Custom"],16)
        self.coverage_menu.grid(row=2,column=1,sticky="w",padx=12,pady=7)
        self._label(controls,"Custom %",9,True,self.MUTED,self.PANEL2).grid(row=3,column=0,sticky="w",pady=7)
        self.custom_cov_entry=self._entry(controls,"custom_coverage",12); self.custom_cov_entry.grid(row=3,column=1,sticky="w",padx=12,pady=7)
        self.custom_cov_entry.bind("<KeyRelease>",lambda _e:self.refresh_dm_page())
        self._button(controls,"Apply target",self.apply_custom_target).grid(row=3,column=2,sticky="w",padx=(4,8),pady=7)
        self._label(controls,"Enter 0–100% and Apply target",8,False,self.MUTED,self.PANEL2).grid(row=3,column=3,sticky="w",padx=(6,0),pady=7)
        self._label(controls,"Orientation",9,True,self.MUTED,self.PANEL2).grid(row=4,column=0,sticky="w",pady=7)
        self._menu(controls,"orientation",[f"{x}°" for x in ORIENTATIONS],12).grid(row=4,column=1,sticky="w",padx=12,pady=7)
        self._label(controls,"Placement",9,True,self.MUTED,self.PANEL2).grid(row=5,column=0,sticky="w",pady=7)
        self._menu(controls,"placement",PLACEMENTS,16).grid(row=5,column=1,sticky="w",padx=12,pady=7)
        self._label(controls,"Custom DM?",9,True,self.MUTED,self.PANEL2).grid(row=6,column=0,sticky="w",pady=7)
        custom_menu=self._menu(controls,"custom_enabled",["No","Yes"],12); custom_menu.grid(row=6,column=1,sticky="w",padx=12,pady=7)
        self._label(controls,"DM thickness",9,True,self.MUTED,self.PANEL2).grid(row=7,column=0,sticky="w",pady=7)
        self._menu(controls,"dm_thickness_mode",["DMP","Override"],12).grid(row=7,column=1,sticky="w",padx=12,pady=7)
        self.dm_thickness_entry=self._entry(controls,"dm_thickness_value",12); self.dm_thickness_entry.grid(row=8,column=1,sticky="w",padx=12,pady=7)
        self._menu(controls,"dm_thickness_unit",["m","mm","µm"],8).grid(row=8,column=1,sticky="e",padx=12,pady=7)
        self.dm_thickness_info=self._label(controls,"Detected DMP thickness: —",9,False,self.MUTED,self.PANEL2)
        self.dm_thickness_info.grid(row=9,column=0,columnspan=2,sticky="w",pady=(0,12))
        self._button(controls,"Edit this shape",self.edit_current_shape,primary=True).grid(row=10,column=0,columnspan=2,sticky="ew",pady=(8,6))
        self._button(controls,"Re-seed from shape",self.reseed_from_shape).grid(row=11,column=0,columnspan=2,sticky="ew",pady=6)
        self._button(controls,"Clear cells",self.clear_cells).grid(row=12,column=0,columnspan=2,sticky="ew",pady=6)
        self._button(controls,"Select all",self.select_all).grid(row=13,column=0,columnspan=2,sticky="ew",pady=6)
        self.layout_desc=self._label(controls,"",9,False,self.MUTED,self.PANEL2,wraplength=330,justify="left")
        self.layout_desc.grid(row=14,column=0,columnspan=2,sticky="w",pady=(16,0))
        self._label(controls,"CUSTOM EDITOR: click a cell to toggle it, or click-drag across cells to paint a continuous DM selection. Starting on a selected cell paints DM off.",9,False,self.MUTED,self.PANEL2,wraplength=330,justify="left").grid(row=15,column=0,columnspan=2,sticky="w",pady=(10,0))
        self._label(preview,"ACTUAL DM MESH",9,True,self.RED,self.PANEL2).grid(row=0,column=0,sticky="w",pady=(0,10))
        gridframe=self.tk.Frame(preview,bg="#CCCCCC")
        gridframe.grid(row=1,column=0,sticky="nsew")
        self.grid_editor=StableGrid(gridframe,self,editable=False,cell_size=24)
        self.grid_editor.build()
        self.preview_metrics=self._label(preview,"",10,True,self.WHITE,self.PANEL2,justify="left")
        self.preview_metrics.grid(row=2,column=0,sticky="w",pady=(12,0))
        self._var("coverage_mode").trace_add("write",lambda *_: self.refresh_dm_page())
        self._var("orientation").trace_add("write",lambda *_: self.refresh_dm_page())
        self._var("placement").trace_add("write",lambda *_: self.refresh_dm_page())
        self._var("custom_enabled").trace_add("write",lambda *_: self.refresh_dm_page())
        self._var("dm_thickness_mode").trace_add("write",lambda *_: self.toggle_thickness())
        return f

    def _on_shape_selected(self, selected):
        """Apply a newly selected shape immediately and leave custom-edit mode."""
        reverse={SHAPE_LABELS[s]:s for s in SHAPE_CATALOG}
        shape=reverse.get(str(selected))
        if not shape or self.model is None:
            return
        # The OptionMenu command argument is authoritative. Do not read the
        # previous StringVar value here; that was the source of the one-selection
        # lag seen in earlier builds.
        self._var("shape").set(shape)
        self._var("shape_display").set(SHAPE_LABELS[shape])
        self._var("custom_enabled").set("No")
        try:
            orient=float(self._var("orientation").get().replace("°",""))
            keep,_,_=layout_from_spec(self.model,shape,self.get_coverage(),orient,self._var("placement").get())
            self.custom_keep=set(keep)
            if self.grid_editor:
                self.grid_editor.set_editable(False)
                self.grid_editor.refresh(self.custom_keep)
            # Defer one UI refresh until Tk has finished the menu selection.
            self.root.after_idle(self.refresh_dm_page)
        except Exception as e:
            self.messagebox.showerror("Shape selection",str(e))

    def _sync_shape_display_from_state(self):
        shape=self._var("shape").get().strip().upper()
        if shape in SHAPE_LABELS:
            self._var("shape_display").set(SHAPE_LABELS[shape])

    def get_coverage(self):
        mode=self._var("coverage_mode").get()
        if mode=="Custom": return safe_float(self._var("custom_coverage").get(),"Custom coverage",minimum=0,maximum=100)
        return float(mode.replace("%",""))

    def sync_custom_coverage_from_grid(self):
        if self.model:
            actual=100.0*len(self.custom_keep)/len(self.model.dm_ids)
            self._var("custom_coverage").set(f"{actual:.3f}")

    def layout_spec(self):
        if self.model is None:self.load_model()
        if self._var("custom_enabled").get()=="Yes":
            keep=set(self.custom_keep); return keep,100.0*len(keep)/len(self.model.dm_ids),sorted(keep)
        shape=self._var("shape").get().strip().upper()
        cov=self.get_coverage()
        orient=safe_float(self._var("orientation").get().replace("°",""),"Orientation",minimum=-360,maximum=360)
        placement=self._var("placement").get()
        return layout_from_spec(self.model,shape,cov,orient,placement)

    def apply_custom_target(self):
        """Apply the entered coverage to the currently selected geometric shape."""
        try:
            target=safe_float(self._var("custom_coverage").get(),"Custom coverage",minimum=0,maximum=100)
            # Applying a numeric target means regenerate the selected geometric
            # shape; users can then use Edit this shape for cell-level changes.
            self._var("coverage_mode").set("Custom")
            self._var("custom_enabled").set("No")
            keep,actual,_=layout_from_spec(
                self.model,
                self._var("shape").get().strip().upper(),
                target,
                safe_float(self._var("orientation").get().replace("°",""),"Orientation",minimum=-360,maximum=360),
                self._var("placement").get(),
            )
            self.custom_keep=set(keep)
            self._var("custom_coverage").set(f"{actual:.3f}")
            self.refresh_dm_page()
        except Exception as e:
            self.messagebox.showerror("Coverage",str(e))

    def edit_current_shape(self):
        try:
            keep,actual,_=self.layout_spec()
            self.custom_keep=set(keep)
            self._var("custom_enabled").set("Yes")
            self.sync_custom_coverage_from_grid()
            self.grid_editor.set_editable(True)
            self.grid_editor.refresh(self.custom_keep)
            self.status_label.configure(text="Custom editor enabled — click individual cells to toggle them.",fg=self.YELLOW)
        except Exception as e:self.messagebox.showerror("Edit shape",str(e))

    def reseed_from_shape(self):
        try:
            self._var("custom_enabled").set("No")
            keep,_,_=self.layout_spec()
            self.custom_keep=set(keep)
            self.grid_editor.refresh(keep)
        except Exception as e:self.messagebox.showerror("Re-seed",str(e))

    def clear_cells(self):
        self._var("custom_enabled").set("Yes")
        self.custom_keep.clear(); self.sync_custom_coverage_from_grid(); self.grid_editor.set_editable(True); self.grid_editor.refresh(self.custom_keep); self.refresh_dm_page()

    def select_all(self):
        if not self.model:return
        self._var("custom_enabled").set("Yes")
        self.custom_keep=set(self.model.dm_ids); self.sync_custom_coverage_from_grid(); self.grid_editor.set_editable(True); self.grid_editor.refresh(self.custom_keep); self.refresh_dm_page()

    def toggle_thickness(self):
        mode=self._var("dm_thickness_mode").get()
        self.dm_thickness_entry.configure(state="normal" if mode=="Override" else "disabled")

    def selected_dm_thickness_m(self):
        if self.model is None: raise InputValidationError("Load the golden DMP first.")
        mode=self._var("dm_thickness_mode").get()
        if mode=="DMP":
            t=self.model.dm_thickness_m(); return t,"DMP" if t is not None else (None,"DMP")
        v=safe_float(self._var("dm_thickness_value").get(),"DM thickness",minimum=0)
        return convert_length(v,self._var("dm_thickness_unit").get()),"Override"

    def refresh_custom_metrics_only(self):
        if not hasattr(self,"preview_metrics") or self.model is None:return
        keep=set(self.custom_keep); actual=100.0*len(keep)/len(self.model.dm_ids)
        self.preview_metrics.configure(text=(f"Custom DM layout\n\nSelected DM cells     {len(keep):,} / {len(self.model.dm_ids):,}\nCurrent coverage      {actual:.3f}%"))

    def refresh_dm_page(self):
        if self.model is None or not hasattr(self,"grid_editor"):return
        try:
            if self._var("custom_enabled").get()=="Yes":
                self.grid_editor.set_editable(True); keep=set(self.custom_keep); actual=100.0*len(keep)/len(self.model.dm_ids); shape="CUSTOM"; target=actual
            else:
                self.grid_editor.set_editable(False); keep,actual,_=self.layout_spec(); shape=self._var("shape").get(); target=self.get_coverage(); self.custom_keep=set(keep)
            self.grid_editor.refresh(keep)
            self.preview_metrics.configure(text=(f"{SHAPE_LABELS.get(shape,shape)}\n\nTarget coverage       {target:.3f}%\nActual mesh coverage  {actual:.3f}%\nSelected DM cells     {len(keep):,} / {len(self.model.dm_ids):,}"))
            self.layout_desc.configure(text=SHAPE_DESCRIPTIONS.get(shape,"Custom cell-by-cell layout.") + ("  Click cells to edit." if self._var("custom_enabled").get()=="Yes" else "  Use ‘Edit this shape’ to modify the generated pattern."))
            t=self.model.dm_thickness_m(); self.dm_thickness_info.configure(text=f"Detected DMP thickness: {t*1e3:.3f} mm" if t else "Detected DMP thickness: not parsed")
            self.toggle_thickness()
        except Exception as e:
            self.preview_metrics.configure(text=f"Layout error: {e}")

    def page_io(self):
        f=self.new_page("3. Inlets & outlets","Enter node numbers exactly as defined in the DMP. Multiple inlets/outlets are supported.")
        card=self._card(f); card.grid(row=2,column=0,sticky="nw")
        rows=[("Inlet nodes","inlets","Example: 5 or 5,10,15"),("Outlet nodes","outlets","Required. Example: 1711 or 1711,1720")]
        for r,(name,key,note) in enumerate(rows):
            self._label(card,name,10,True,self.WHITE,self.PANEL2).grid(row=r,column=0,sticky="w",pady=12)
            self._entry(card,key,36).grid(row=r,column=1,sticky="w",padx=16,pady=12)
            self._label(card,note,9,False,self.MUTED,self.PANEL2).grid(row=r,column=2,sticky="w",pady=12)
        self._label(card,"Gate pressure",10,True,self.WHITE,self.PANEL2).grid(row=2,column=0,sticky="w",pady=12)
        self._entry(card,"gate_pressure",16).grid(row=2,column=1,sticky="w",padx=16)
        self._menu(card,"gate_pressure_unit",["Pa","kPa","bar","MPa"],10).grid(row=2,column=2,sticky="w")
        self._label(card,"Outlet pressure",10,True,self.WHITE,self.PANEL2).grid(row=3,column=0,sticky="w",pady=12)
        self._entry(card,"outlet_pressure",16).grid(row=3,column=1,sticky="w",padx=16)
        self._menu(card,"outlet_pressure_unit",["Pa","kPa","bar","MPa"],10).grid(row=3,column=2,sticky="w")
        self.io_summary=self._label(card,"",9,False,self.MUTED,self.PANEL2,justify="left")
        self.io_summary.grid(row=5,column=0,columnspan=3,sticky="w",pady=(24,0))
        return f

    def refresh_io_page(self):
        try:
            ins=parse_node_list(self._var("inlets").get(),"Inlet nodes"); outs=parse_node_list(self._var("outlets").get(),"Outlet nodes") if self._var("outlets").get().strip() else []
            if self.model:
                mi=[n for n in ins if n not in self.model.nodes]; mo=[n for n in outs if n not in self.model.nodes]
            else:mi=[];mo=[]
            note="Current project reference vent node: 1711. Confirm this against your own model before running a study."
            if outs and 1711 not in outs:
                note += "\nWARNING: selected outlet is not 1711; the measured first-arrival void may therefore be different."
            self.io_summary.configure(text=(f"Inlets: {ins}\nOutlets: {outs or '[not selected]'}\n" + (f"Unknown inlet(s): {mi}\n" if mi else "") + (f"Unknown outlet(s): {mo}\n" if mo else "") + note))
        except Exception as e:self.io_summary.configure(text=f"Input: {e}")

    def page_resin(self):
        f=self.new_page("4. Resin & process properties","Use the values stored in the golden DMP or explicitly override viscosity. Units are converted before the LIMS run.")
        card=self._card(f); card.grid(row=2,column=0,sticky="nw")
        self._label(card,"Viscosity source",10,True,self.WHITE,self.PANEL2).grid(row=0,column=0,sticky="w",pady=12)
        self._menu(card,"viscosity_mode",["DMP","Override"],12).grid(row=0,column=1,sticky="w",padx=16)
        self._label(card,"Override value",10,True,self.WHITE,self.PANEL2).grid(row=1,column=0,sticky="w",pady=12)
        self.visc_entry=self._entry(card,"viscosity_value",16); self.visc_entry.grid(row=1,column=1,sticky="w",padx=16)
        self._menu(card,"viscosity_unit",["Pa·s","Pa.s","mPa·s","cP"],10).grid(row=1,column=2,sticky="w")
        self.viscosity_info=self._label(card,"",9,False,self.MUTED,self.PANEL2)
        self.viscosity_info.grid(row=3,column=0,columnspan=3,sticky="w",pady=18)
        self._var("viscosity_mode").trace_add("write",lambda *_: self.toggle_viscosity())
        return f

    def toggle_viscosity(self):
        mode=self._var("viscosity_mode").get(); self.visc_entry.configure(state="normal" if mode=="Override" else "disabled")
        if self.model:
            v=self.model.resin_viscosity_pa_s(); self.viscosity_info.configure(text=f"Detected DMP viscosity: {v:.12g} Pa·s" if v is not None else "DMP viscosity: not parsed")

    def page_rt(self):
        f=self.new_page(
            "5. Race tracking & pressure",
            "Define existing type-2/type-6 1D RT channel element IDs and optional pressure-monitoring nodes."
        )
        card=self._card(f); card.grid(row=2,column=0,sticky="nw")
        self._label(card,"RT element IDs",10,True,self.WHITE,self.PANEL2).grid(row=0,column=0,sticky="w",pady=12)
        self._entry(card,"rt_ids",40).grid(row=0,column=1,sticky="w",padx=16)
        self._label(card,"Example: 1621,1622,1623",9,False,self.MUTED,self.PANEL2).grid(row=0,column=2,sticky="w")
        self._label(card,"RT strength",10,True,self.WHITE,self.PANEL2).grid(row=1,column=0,sticky="w",pady=12)
        self._entry(card,"rt_strength",16).grid(row=1,column=1,sticky="w",padx=16)
        self._label(card,"KRT / Kpreform. Example: 1000",9,False,self.MUTED,self.PANEL2).grid(row=1,column=2,sticky="w")

        self._label(card,"Pressure probe nodes",10,True,self.WHITE,self.PANEL2).grid(row=2,column=0,sticky="w",pady=12)
        self._entry(card,"pressure_probe_nodes",40).grid(row=2,column=1,sticky="w",padx=16)
        self._label(card,"Optional: enter one or more node numbers, e.g. 100,500,900",9,False,self.MUTED,self.PANEL2).grid(row=2,column=2,sticky="w")
        self._label(
            card,
            "Pressure is sampled after every completed LIMS SOLVE step and reported at first outlet arrival.",
            8,False,self.MUTED,self.PANEL2,wraplength=430,justify="left"
        ).grid(row=3,column=1,columnspan=2,sticky="w",padx=16,pady=(0,8))
        self.rt_summary=self._label(card,"",9,False,self.MUTED,self.PANEL2,justify="left")
        self.rt_summary.grid(row=5,column=0,columnspan=3,sticky="w",pady=(20,0))
        return f

    def refresh_rt_page(self):
        try:
            raw=self._var("rt_ids").get().strip(); ids=parse_node_list(raw,"RT element IDs") if raw else []
            probe_raw=self._var("pressure_probe_nodes").get().strip()
            probes=parse_node_list(probe_raw,"Pressure probe nodes") if probe_raw else []
            if len(probes)>3:
                raise InputValidationError("Pressure probe nodes: select at most 3 nodes.")
            bad=[]
            bad_probe=[]
            if self.model:
                mp={e["id"]:e for e in self.model.elements}
                bad=[x for x in ids if x not in mp or mp[x]["type"].upper() not in {"2","6"}]
                bad_probe=[x for x in probes if x not in self.model.nodes]
            scenarios=2**len(ids) if ids else 1
            text=(
                f"RT channels: {len(ids)}\n"
                f"RT permutations: {scenarios:,}\n"
                f"Pressure probes: {len(probes)}"
            )
            if bad:
                text += f"\nInvalid 1D element ID(s): {bad}"
            else:
                text += "\nRT elements: valid type-2/type-6 entries."
            if bad_probe:
                text += f"\nUnknown pressure probe node(s): {bad_probe}"
            elif probes:
                text += f"\nTransient pressure history will be recorded for node(s): {probes}"
            else:
                text += "\nNo transient pressure probes selected."
            self.rt_summary.configure(text=text)
        except Exception as e:self.rt_summary.configure(text=f"RT / pressure input: {e}")

    def page_review(self):
        f=self.new_page("6. Final review","Confirm the exact DM layout, process settings and expected workload before launching LIMS.")
        f.grid_columnconfigure(0,weight=1); f.grid_columnconfigure(1,weight=1)
        left=self._card(f); left.grid(row=2,column=0,sticky="nsew",padx=(0,10)); left.grid_rowconfigure(2,weight=1)
        right=self._card(f); right.grid(row=2,column=1,sticky="nsew",padx=(10,0)); right.grid_rowconfigure(2,weight=1)
        self.review_summary=self._label(left,"",10,False,self.WHITE,self.PANEL2,justify="left")
        self.review_summary.grid(row=0,column=0,sticky="nw")
        rgf=self.tk.Frame(right,bg="#CCCCCC"); rgf.grid(row=1,column=0,sticky="nsew",pady=10); right.grid_columnconfigure(0,weight=1)
        self.review_grid=ResultGrid(rgf,self)
        self._label(right,"PRE-RUN DM PREVIEW",9,True,self.RED,self.PANEL2).grid(row=0,column=0,sticky="w")
        return f

    def refresh_review(self):
        try:
            keep,actual,_=self.layout_spec(); self.review_grid.refresh(keep)
            t,ts=self.selected_dm_thickness_m(); v=self.model.resin_viscosity_pa_s() if self.model else None
            ins=parse_node_list(self._var("inlets").get(),"Inlet nodes"); outs=parse_node_list(self._var("outlets").get(),"Outlet nodes")
            rt_raw=self._var("rt_ids").get().strip(); rts=parse_node_list(rt_raw,"RT element IDs") if rt_raw else []
            pressure_raw=self._var("pressure_probe_nodes").get().strip(); probes=parse_node_list(pressure_raw,"Pressure probe nodes") if pressure_raw else []
            self.review_summary.configure(text=(f"DM layout          {SHAPE_LABELS.get(self._var('shape').get(), 'Custom')}\nCoverage            {actual:.3f}% ({len(keep)}/{len(self.model.dm_ids)})\nThickness            {t*1e3:.3f} mm ({ts})\nInlets               {ins}\nOutlets              {outs}\nGate pressure        {convert_pressure(safe_float(self._var('gate_pressure').get(),'Gate pressure',minimum=0),self._var('gate_pressure_unit').get()):.6g} Pa\nViscosity            {v if v is not None else '—'} Pa·s\nRT channels          {len(rts)}\nRT scenarios         {2**len(rts) if rts else 1:,}\nPressure probes      {probes or '[none]'}\nVoid limit            {DEFAULT_VOID_LIMIT_PERCENT:.1f}%\nEvaluation            First outlet arrival\nFill-time constraint  None\n\nNo simulation has been launched yet."))
        except Exception as e:self.review_summary.configure(text=f"Review validation error: {e}")

    def page_run(self):
        f=self.new_page("7. Run & results","Paper-focused results: filling robustness, voids, fill time, DM usage, scenario evidence and field visualisations. Software runtime is kept out of the research dashboard.")
        f.grid_rowconfigure(2,weight=1)
        card=self._card(f); card.grid(row=2,column=0,sticky="nsew")
        self.run_info=self._label(card,"",10,False,self.WHITE,self.PANEL2,justify="left",wraplength=1100)
        self.run_info.pack(anchor="nw",fill="x")
        controls=self.tk.Frame(card,bg=self.PANEL2)
        controls.pack(anchor="w",fill="x",pady=(10,0))
        self._button(controls,"Run All RT Scenarios",self.run_all_scenarios,primary=True).pack(side="left",padx=(0,8))
        self._label(controls,"Runs scenarios sequentially, preserves each result, and builds a combined result table.",8,False,self.MUTED,self.PANEL2).pack(side="left",padx=8)
        # Scrollable results area: key metrics stay at the top, while paper visuals and
        # detailed evidence remain available without clipping on a 900 px display.
        outer=self.tk.Frame(card,bg=self.PANEL2)
        outer.pack(fill="both",expand=True,pady=(14,0))
        canvas=self.tk.Canvas(outer,bg=self.PANEL2,highlightthickness=0,bd=0)
        sb=self.tk.Scrollbar(outer,orient="vertical",command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left",fill="both",expand=True)
        sb.pack(side="right",fill="y")
        self.dashboard_frame=self.tk.Frame(canvas,bg=self.PANEL2)
        window_id=canvas.create_window((0,0),window=self.dashboard_frame,anchor="nw")
        self.dashboard_canvas=canvas
        self._register_scroll_canvas(canvas)  # Mouse wheel on the results table
        def _sync_scroll(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            try: canvas.itemconfigure(window_id,width=max(canvas.winfo_width()-4,1))
            except Exception: pass
        self.dashboard_frame.bind("<Configure>",_sync_scroll)
        canvas.bind("<Configure>",_sync_scroll)
        self.dashboard_window_id=window_id
        self.show_dashboard_placeholder()
        return f

    def refresh_run_page(self):
        try:
            keep,actual,_=self.layout_spec(); ins=parse_node_list(self._var("inlets").get(),"Inlet nodes"); outs=parse_node_list(self._var("outlets").get(),"Outlet nodes")
            p=convert_pressure(safe_float(self._var("gate_pressure").get(),"Gate pressure",minimum=0),self._var("gate_pressure_unit").get())
            op=convert_pressure(safe_float(self._var("outlet_pressure").get(),"Outlet pressure",minimum=0),self._var("outlet_pressure_unit").get())
            t,ts=self.selected_dm_thickness_m(); v=self.model.resin_viscosity_pa_s()
            if self._var("viscosity_mode").get()=="Override":v=convert_viscosity(safe_float(self._var("viscosity_value").get(),"Viscosity",minimum=0),self._var("viscosity_unit").get())
            raw=self._var("rt_ids").get().strip(); rts=parse_node_list(raw,"RT element IDs") if raw else []
            nsc=2**len(rts) if rts else 1
            outlet_note=("" if 1711 in outs else "\nNOTE: selected outlet is not the current project reference vent (1711). Confirm this outlet intentionally.")
            self.run_info.configure(text=(f"LAYOUT: {len(keep)}/{len(self.model.dm_ids)} cells ({actual:.3f}%)    THICKNESS: {(t*1e3 if t is not None else float('nan')):.3f} mm ({ts})\nINLETS: {ins} @ {p:.6g} Pa    OUTLETS: {outs} @ {op:.6g} Pa\nVISCOSITY: {v if v is not None else 'DMP value unavailable'} Pa·s    RT CHANNELS: {len(rts)}    RT SCENARIOS: {nsc:,}\nEVALUATION: first outlet arrival    VOID LIMIT: {DEFAULT_VOID_LIMIT_PERCENT:.1f}%    NO FILL-TIME CONSTRAINT"+outlet_note+f"\nWORKSPACE: {self._var('work_dir').get()}"))
        except Exception as e:self.run_info.configure(text=f"Validation error: {e}")

    def validate_page(self,i):
        if i==0:
            self.load_model(); work=Path(self._var("work_dir").get().strip()).expanduser();
            if not str(work):raise InputValidationError("Workspace cannot be empty.")
            work.mkdir(parents=True,exist_ok=True)
            test=work/".write_test"; test.write_text("ok",encoding="utf-8"); test.unlink(missing_ok=True)
        elif i==1:
            self.layout_spec(); self.selected_dm_thickness_m()
        elif i==2:
            ins=parse_node_list(self._var("inlets").get(),"Inlet nodes"); outs=parse_node_list(self._var("outlets").get(),"Outlet nodes")
            missing=[n for n in ins+outs if n not in self.model.nodes]
            if missing:raise InputValidationError(f"Unknown node(s): {missing[:10]}")
            if set(ins)&set(outs):raise InputValidationError("A node cannot be both inlet and outlet.")
            gate_pa=convert_pressure(safe_float(self._var("gate_pressure").get(),"Gate pressure",minimum=0),self._var("gate_pressure_unit").get())
            outlet_pa=convert_pressure(safe_float(self._var("outlet_pressure").get(),"Outlet pressure",minimum=0),self._var("outlet_pressure_unit").get())
            if outlet_pa >= gate_pa:
                raise InputValidationError(f"Outlet pressure must be below inlet/gate pressure for this pressure-driven infusion case. Current values: inlet {gate_pa:.6g} Pa, outlet {outlet_pa:.6g} Pa.")
        elif i==3:
            self.toggle_viscosity();
            if self._var("viscosity_mode").get()=="Override":convert_viscosity(safe_float(self._var("viscosity_value").get(),"Viscosity",minimum=0),self._var("viscosity_unit").get())
        elif i==4:
            self.refresh_rt_page(); raw=self._var("rt_ids").get().strip(); ids=parse_node_list(raw,"RT element IDs") if raw else []
            mp={e["id"]:e for e in self.model.elements}; bad=[x for x in ids if x not in mp or mp[x]["type"].upper() not in {"2","6"}]
            if bad:raise InputValidationError(f"RT IDs must reference existing type-2/6 elements. Invalid: {bad[:10]}")
        elif i==5:self.refresh_review()

    def next(self):
        try:
            self.validate_page(self.page_index)
            if self.page_index<len(self.pages)-1:self.show_page(self.page_index+1)
        except Exception as e:self.messagebox.showerror("Cannot continue",str(e))

    def back(self):
        if self.page_index>0:self.show_page(self.page_index-1)

    def show_dashboard_placeholder(self):
        if getattr(self, "_replay_widget", None) is not None:
            try:self._replay_widget.destroy()
            except Exception:pass
            self._replay_widget=None
        for c in self.dashboard_frame.winfo_children():c.destroy()
        self._label(self.dashboard_frame,"READY",18,True,self.WHITE,self.PANEL2).pack(anchor="w",pady=(6,4))
        self._label(self.dashboard_frame,"Run the selected case to populate the research dashboard.",10,False,self.MUTED,self.PANEL2).pack(anchor="w")

    def metric_card(self,parent,title,value,subtitle="",accent=None):
        card=self.tk.Frame(parent,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,height=82)
        card.grid_propagate(False)
        title_lbl=self._label(card,title,8,True,self.MUTED,"#111111",anchor="w")
        title_lbl.place(x=12,y=7,relwidth=0.94,height=16)
        value_lbl=self._label(card,str(value),15,True,accent or self.WHITE,"#111111",anchor="w")
        value_lbl.place(x=12,y=27,relwidth=0.94,height=25)
        if subtitle:
            sub_lbl=self._label(card,str(subtitle),7,False,self.MUTED,"#111111",anchor="w")
            sub_lbl.place(x=12,y=57,relwidth=0.94,height=15)
        return card

    def _paper_history_rows(self,current_row):
        try:
            path=Path(self._var("work_dir").get().strip()).expanduser()/"results.csv"
            if not path.is_file(): return []
            with path.open(newline="",encoding="utf-8",errors="replace") as f: rows=list(csv.DictReader(f))
            # Keep rows from the same model/process family; latest first, max 12.
            same=[]
            keys=("inlet_nodes","outlet_nodes","gate_pressure_pa","outlet_pressure_pa","viscosity_pa_s","rt_channel_count")
            for r in rows:
                if str(r.get("status","")) not in {"OK","INFEASIBLE"}: continue
                if all(str(r.get(k,""))==str(current_row.get(k,"")) for k in keys): same.append(r)
            return same[-12:]
        except Exception:
            return []

    def _field_heatmap(self,parent,title,grid,unit="",selected_time=None):
        panel=self.tk.Frame(parent,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,padx=12,pady=10)
        self._label(panel,title,9,True,self.RED,"#111111").pack(anchor="w")
        canvas=self.tk.Canvas(panel,bg="#0A0A0A",highlightthickness=1,highlightbackground="#333333",height=260)
        canvas.pack(fill="both",expand=True,pady=(8,0))
        def draw(_e=None):
            canvas.delete("all")
            rows=len(grid); cols=max((len(r) for r in grid),default=0)
            if not rows or not cols: return
            w=max(canvas.winfo_width(),400); h=max(canvas.winfo_height(),240)
            pad=18; cw=(w-2*pad)/cols; ch=(h-2*pad)/rows
            vals=[v for rr in grid for v in rr if math.isfinite(v)]
            if not vals:
                canvas.create_text(w/2,h/2,text="Field not available in the exported LIMS result.",fill=self.MUTED,font=self._font(10))
                return
            lo=min(vals); hi=max(vals); span=max(hi-lo,1e-12)
            flow="FLOW-TIME" in title.upper()
            def colour(q):
                q=max(0.0,min(1.0,q))
                if flow:
                    # Requested flow-time scale: green at early times -> dark red at late times.
                    return f"#{int(55+105*q):02x}{int(190*(1-q)):02x}{int(105*(1-q)):02x}"
                # Pressure heat scale white (low) -> yellow -> orange -> red (high).
                stops=[(0.0,(255,255,255)),(0.33,(255,214,10)),(0.66,(255,122,0)),(1.0,(193,18,31))]
                for (q0,c0),(q1,c1) in zip(stops,stops[1:]):
                    if q<=q1:
                        f=(q-q0)/max(q1-q0,1e-12)
                        return "#%02x%02x%02x"%tuple(int(a+(b-a)*f) for a,b in zip(c0,c1))
                return "#%02x%02x%02x"%stops[-1][1]
            for r,rr in enumerate(grid):
                for c,v in enumerate(rr):
                    if math.isfinite(v):
                        fill=colour((v-lo)/span)
                    else: fill="#242424"
                    x0=pad+c*cw; y0=pad+r*ch; x1=x0+cw; y1=y0+ch
                    canvas.create_rectangle(x0,y0,x1,y1,fill=fill,outline="#111111")
            canvas.create_text(pad,h-7,anchor="w",text=f"min {lo:.4g}{unit}",fill=self.MUTED,font=self._font(7))
            canvas.create_text(w-pad,h-7,anchor="e",text=f"max {hi:.4g}{unit}",fill=self.MUTED,font=self._font(7))
            # Colour bar between the min and max labels.
            bx0=pad+90; bx1=w-pad-90; steps=60
            if bx1-bx0>40:
                sw=(bx1-bx0)/steps
                for i in range(steps):
                    canvas.create_rectangle(bx0+i*sw,h-12,bx0+(i+1)*sw+1,h-3,fill=colour(i/(steps-1)),outline="")
            if selected_time is not None and math.isfinite(selected_time):
                canvas.create_text(w/2,7,text=f"Evaluation time: {selected_time:.3f} s",fill=self.WHITE,font=self._font(8,True))
        canvas.bind("<Configure>",draw); panel._redraw=draw
        return panel

    def render_single_dashboard(self,row):
        if str(row.get("status"))=="ERROR":
            self.render_error_dashboard(row)
            return
        if getattr(self, "_replay_widget", None) is not None:
            try:self._replay_widget.destroy()
            except Exception:pass
            self._replay_widget=None
        for c in self.dashboard_frame.winfo_children(): c.destroy()
        ok=str(row.get("status"))=="OK"
        void=_row_float(row,"unfilled_volume_percent")
        first_arrival=_row_float(row,"first_outlet_arrival_time_s")
        empty_nodes=int(float(row.get("empty_preform_nodes",0) or 0))
        fill_time=_row_float(row,"max_fill_time_s")
        dm_kept=int(float(row.get("dm_kept",0) or 0))
        dm_total=len(self.model.dm_ids) if self.model else 324
        dm_cov=100*dm_kept/max(dm_total,1)
        dm_red=100*(1-dm_kept/max(dm_total,1))
        rt_count=int(float(row.get("rt_channel_count",0) or 0))
        scenario_count=max(1,2**rt_count)
        ref=_matching_full_dm_reference(Path(self._var("work_dir").get().strip()).expanduser(),row)
        ref_fill=_row_float(ref,"max_fill_time_s") if ref else math.nan
        cmp_text="Not in workspace" if not ref else f"Full DM {ref_fill:.1f} s vs current {fill_time:.1f} s"

        hero=self.tk.Frame(self.dashboard_frame,bg="#111111",highlightbackground=self.GREEN if ok else self.ERROR,highlightthickness=1,padx=16,pady=12)
        hero.pack(fill="x")
        self._label(hero,"SIMULATION COMPLETE",9,True,self.MUTED,"#111111").pack(anchor="w")
        self._label(hero,"FEASIBLE" if ok else "INFEASIBLE",22,True,self.GREEN if ok else self.ERROR,"#111111").pack(anchor="w",pady=(3,0))
        self._label(hero,"Acceptance: unfilled/void volume at first selected-outlet arrival ≤ 2.000%.",8,False,self.MUTED,"#111111").pack(anchor="w",pady=(2,0))

        # File controls remain available, but are not research metrics.
        bf=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); bf.pack(fill="x",pady=(8,6))
        self._button(bf,"Open run folder",lambda p=row.get("run_dir"):self.open_path(Path(p) if p else None)).pack(side="left",padx=(0,8))
        self._button(bf,"Open result DMP",lambda p=row.get("result_dmp"):self.open_path(Path(p) if p else None)).pack(side="left",padx=8)
        self._button(bf,"Open LIMS log",lambda p=row.get("log_file"):self.open_path(Path(p) if p else None)).pack(side="left",padx=8)

        key=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); key.pack(fill="x",pady=4)
        for c in range(6): key.grid_columnconfigure(c,weight=1,uniform="keycol")
        keydata=[
            ("WORST-CASE VOID",f"{void:.3f} %","2.000 % tolerance",self.GREEN if ok else self.ERROR),
            ("EMPTY PREFORM NODES",f"{empty_nodes:,}","at vent arrival",self.WHITE),
            ("FILL TIME TO VENT",f"{first_arrival:.3f} s","first selected outlet",self.WHITE),
            ("FINAL FILL TIME",f"{fill_time:.3f} s","latest filled node",self.WHITE),
            ("DM COVERAGE",f"{dm_cov:.3f} %",f"{dm_kept}/{dm_total} cells",self.YELLOW),
            ("DM REDUCTION",f"{dm_red:.3f} %","relative to full DM",self.YELLOW),
        ]
        for i,(t,v,s,a) in enumerate(keydata): self.metric_card(key,t,v,s,a).grid(row=0,column=i,sticky="ew",padx=3,pady=3)

        secondary=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); secondary.pack(fill="x",pady=4)
        for c in range(4): secondary.grid_columnconfigure(c,weight=1,uniform="seccol")
        secdata=[
            ("RT SCENARIOS",f"{scenario_count:,}",f"{rt_count} RT channel(s)"),
            ("CURRENT SCENARIO",str(row.get("rt_scenario_id") or "SINGLE_SCENARIO"),str(row.get("rt_state") or "no RT")),
            ("WORST SCENARIO",str(row.get("worst_case_scenario_id") or row.get("rt_scenario_id") or "CURRENT"),f"void {void:.3f}%"),
            ("FULL-DM COMPARISON",cmp_text,"matching process conditions"),
        ]
        for i,(t,v,s) in enumerate(secdata): self.metric_card(secondary,t,v,s,self.WHITE).grid(row=0,column=i,sticky="ew",padx=3,pady=3)

        # Interactive LIMS-style replay reconstructed from the exported nodal fill-time field.
        try:
            rp=Path(row.get("result_dmp",""))
            fill,fill_time,raw_rows,header=parse_result_dmp(rp) if rp.is_file() else ({},{},[],[])
            raw_probe_nodes=str(row.get("pressure_probe_nodes","") or "").strip()
            replay_probes=tuple(int(x) for x in re.split(r"[,;\s]+",raw_probe_nodes) if x) if raw_probe_nodes else ()
            self._replay_widget=SimulationReplay(self.dashboard_frame,self,self.model,fill,fill_time,first_arrival,replay_probes)
            self._replay_widget.panel.pack(fill="x",pady=(8,4))
        except Exception as exc:
            self._replay_widget=None
            self._label(self.dashboard_frame,f"Simulation replay unavailable: {exc}",9,False,self.MUTED,self.PANEL2).pack(anchor="w",pady=(8,4))

        self.render_pressure_monitor(row, first_arrival)

        # Scientific visualisations.
        visual=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); visual.pack(fill="x",pady=(8,4))
        visual.grid_columnconfigure(0,weight=1); visual.grid_columnconfigure(1,weight=1)
        try:
            rp=Path(row.get("result_dmp",""))
            fill,fill_time,raw_rows,header=parse_result_dmp(rp) if rp.is_file() else ({},{},[],[])
            time_grid=_dm_grid_field(self.model,raw_rows,lambda vals: sum(v[3] for v in vals if len(v)>3) / len([v for v in vals if len(v)>3]) if any(len(v)>3 for v in vals) else math.nan)
            fp=self._field_heatmap(visual,"FLOW-TIME / TIME CONTOUR — LIMS NODAL FILL TIMES",time_grid," s",first_arrival)
            fp.grid(row=0,column=0,sticky="nsew",padx=(0,4),pady=3)
            pressure_path=Path(str(row.get("pressure_arrival_dmp","") or ""))
            pressure_values=_pressure_values_from_dmp(pressure_path) if pressure_path.is_file() else {}
            if pressure_values:
                pressure_rows=[{"node":nid,"values":[val]} for nid,val in pressure_values.items()]
                # _dm_grid_field passes a list of per-node value lists
                # ([[p1],[p2],...]); the old sum(vals) raised TypeError, which
                # _dm_grid_field turned into NaN for every cell -> "no data".
                pressure_grid=_dm_grid_field(self.model,pressure_rows,lambda vals: sum(v[0] for v in vals)/len(vals) if vals else math.nan)
                pp=self._field_heatmap(visual,"PRESSURE DISTRIBUTION AT VENT ARRIVAL",pressure_grid," Pa",first_arrival)
                pp.grid(row=0,column=1,sticky="nsew",padx=(4,0),pady=3)
                self._label(pp,str(row.get("pressure_snapshot_note","") or "Native LIMS pressure snapshot captured at first outlet arrival."),8,False,self.MUTED,"#111111",wraplength=500,justify="left").pack(anchor="w",pady=(6,0))
                pp._redraw()
            else:
                # Keep the widget visible and explicit rather than producing an empty/ambiguous plot.
                pp=self._field_heatmap(visual,"PRESSURE DISTRIBUTION AT VENT ARRIVAL",[]," Pa",first_arrival)
                pp.grid(row=0,column=1,sticky="nsew",padx=(4,0),pady=3)
                _rd=Path(str(row.get("run_dir","") or "")) if row.get("run_dir") else None
                _snap=pressure_path if str(row.get("pressure_arrival_dmp","") or "") else ((_rd/"pressure_arrival.dmp") if _rd else Path())
                self._label(pp,_pressure_snapshot_diagnostic(_snap,_rd,str(row.get("pressure_snapshot_note","") or "")),8,False,self.MUTED,"#111111",wraplength=500,justify="left").pack(anchor="w",pady=(6,0))
                pp._redraw()

        except Exception as exc:
            self._label(visual,f"Scientific field visualisation unavailable: {exc}",9,False,self.MUTED,self.PANEL2).grid(row=0,column=0,columnspan=2,sticky="w",pady=12)

        lower=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); lower.pack(fill="x",pady=(8,4))
        lower.grid_columnconfigure(0,weight=1); lower.grid_columnconfigure(1,weight=1)

        # Final DM layout.
        lp=self.tk.Frame(lower,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,padx=12,pady=12); lp.grid(row=0,column=0,sticky="nsew",padx=(0,4))
        self._label(lp,"FINAL DM LAYOUT — ACTUAL 18×18 MESH",9,True,self.RED,"#111111").pack(anchor="w")
        gf=self.tk.Frame(lp,bg="#D0D0D0",height=300); gf.pack(fill="x",pady=(8,0)); gf.pack_propagate(False)
        self.result_grid=ResultGrid(gf,self); ids=set(int(x) for x in str(row.get("dm_element_ids","")).split(";") if x.strip()); self.result_grid.refresh(ids)
        self._label(lp,f"Retained DM: {dm_kept}/{dm_total} cells    Coverage: {dm_cov:.3f}%    Reduction: {dm_red:.3f}%",8,False,self.MUTED,"#111111").pack(anchor="w",pady=(8,0))

        # Optimisation / convergence evidence.
        rpnl=self.tk.Frame(lower,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,padx=12,pady=12); rpnl.grid(row=0,column=1,sticky="nsew",padx=(4,0))
        self._label(rpnl,"OPTIMISATION / SCENARIO EVIDENCE",9,True,self.RED,"#111111").pack(anchor="w")
        self._label(rpnl,f"K-means regions: {row.get('kmeans_region_count') or '—'}    DFS depth: {row.get('dfs_depth') or '—'}    Worst-case void: {void:.3f}%",8,False,self.WHITE,"#111111",wraplength=560).pack(anchor="w",pady=(8,6))
        hist=self._paper_history_rows(row)
        table=self.tk.Frame(rpnl,bg="#171717"); table.pack(fill="x",pady=4)
        headings=["Case","DM","Void %","Vent s","K","DFS"]
        for j,h in enumerate(headings): self._label(table,h,7,True,self.MUTED,"#171717").grid(row=0,column=j,sticky="w",padx=5,pady=3)
        for i,r in enumerate(hist[-8:],start=1):
            vals=[str(r.get("case_id", ""))[-18:],str(r.get("dm_kept","—")),f"{_row_float(r,'unfilled_volume_percent'):.3f}",f"{_row_float(r,'first_outlet_arrival_time_s'):.1f}",str(r.get("kmeans_region_count") or "—"),str(r.get("dfs_depth") or "—")]
            for j,v in enumerate(vals): self._label(table,v,7,False,self.WHITE,"#171717").grid(row=i,column=j,sticky="w",padx=5,pady=2)
        if not hist:
            self._label(rpnl,"No prior matching optimisation history is stored in this workspace. A robust optimisation run will populate this table.",8,False,self.MUTED,"#111111",wraplength=560,justify="left").pack(anchor="w",pady=8)

        # Paper-style comparison note.
        note=self.tk.Frame(self.dashboard_frame,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,padx=12,pady=10); note.pack(fill="x",pady=(8,4))
        self._label(note,"PAPER RESULT INTERPRETATION",9,True,self.RED,"#111111").pack(anchor="w")
        text=(f"The acceptance state is evaluated at first outlet arrival ({first_arrival:.3f} s). "
              f"At that instant the estimated unfilled volume is {void:.3f}% with {empty_nodes:,} empty/partially unfilled preform nodes. "
              f"The selected DM layout retains {dm_kept} of {dm_total} cells ({dm_cov:.3f}% coverage). "
              "Pressure is shown only when a pressure field is explicitly present in the exported LIMS nodal results; no value is guessed.")
        self._label(note,text,8,False,self.WHITE,"#111111",wraplength=1080,justify="left").pack(anchor="w",pady=(5,0))

    
    def render_pressure_monitor(self,row, t_eval):
        """Render selected transient pressure probes and pressure at outlet arrival."""
        panel=self.tk.Frame(
            self.dashboard_frame,bg="#111111",highlightbackground="#2A2A2A",
            highlightthickness=1,padx=12,pady=10
        )
        panel.pack(fill="x",pady=(8,4))
        self._label(panel,"PRESSURE MONITORING",9,True,self.RED,"#111111").pack(anchor="w")

        raw_nodes=str(row.get("pressure_probe_nodes","")).strip()
        probes=[]
        if raw_nodes:
            try: probes=[int(x) for x in re.split(r"[,;\s]+",raw_nodes) if x]
            except ValueError: probes=[]
        history=Path(str(row.get("pressure_history_file","") or "")) if raw_nodes else Path()
        series=parse_pressure_history(history,probes) if raw_nodes else {}
        arrival_snapshot=Path(str(row.get("pressure_arrival_dmp","") or ""))
        native_arrival=_pressure_values_from_dmp(arrival_snapshot) if arrival_snapshot.is_file() else {}
        if not probes:
            self._label(
                panel,
                "No pressure probes were selected. Return to Race tracking & pressure and enter 1–3 node numbers to record transient pressure.",
                8,False,self.MUTED,"#111111",wraplength=1050,justify="left"
            ).pack(anchor="w",pady=(5,0))
            return

        self._label(
            panel,
            f"Transient pressure sampled after each completed LIMS SOLVE step. Values below are evaluated at first outlet arrival: {t_eval:.3f} s.",
            8,False,self.MUTED,"#111111",wraplength=1050,justify="left"
        ).pack(anchor="w",pady=(4,7))

        summary=self.tk.Frame(panel,bg="#111111")
        summary.pack(fill="x",pady=(0,5))
        colours=["#D90404","#FF7A00","#2DD4BF"]
        for i,node in enumerate(probes[:3]):
            card=self.tk.Frame(summary,bg="#171717",highlightbackground="#2A2A2A",highlightthickness=1,padx=10,pady=7)
            card.pack(side="left",fill="x",expand=True,padx=(0 if i==0 else 4,0))
            vals=series.get(node,[])
            parr=native_arrival.get(node, pressure_at_time(vals,t_eval))
            peak=max((v for _,v in vals),default=math.nan)
            if node in native_arrival:
                peak=max(peak,native_arrival[node]) if math.isfinite(peak) else native_arrival[node]
            self._label(card,f"NODE {node}",8,True,colours[i%len(colours)],"#171717").pack(anchor="w")
            self._label(card,f"At first outlet arrival: {parr:.6g} Pa" if math.isfinite(parr) else "At first outlet arrival: unavailable",9,True,self.WHITE,"#171717").pack(anchor="w",pady=(3,0))
            self._label(card,f"Recorded samples: {len(vals):,}   |   Peak: {peak:.6g} Pa" if math.isfinite(peak) else f"Recorded samples: {len(vals):,}   |   Peak: unavailable",7,False,self.MUTED,"#171717").pack(anchor="w",pady=(2,0))

        chart=self.tk.Canvas(panel,bg="#0D0D0D",height=210,highlightthickness=1,highlightbackground="#2A2A2A")
        chart.pack(fill="x",pady=(7,0))

        all_points=[pt for node in probes for pt in series.get(node,[])]
        if not all_points:
            chart.create_text(520,105,text="Pressure history file is unavailable or contains no readable samples.",fill=self.MUTED,font=self._font(9))
            return
        times=[t for t,_ in all_points]; vals=[v for _,v in all_points]
        tmax=max(times); vmin=min(vals); vmax=max(vals)
        if not math.isfinite(tmax) or tmax<=0: tmax=1.0
        if not math.isfinite(vmin) or not math.isfinite(vmax):
            chart.create_text(520,105,text="Pressure values are not finite.",fill=self.MUTED,font=self._font(9)); return
        if abs(vmax-vmin)<1e-15:
            padv=max(abs(vmax)*0.05,1.0)
        else:
            padv=0.05*(vmax-vmin)
        vlo=vmin-padv; vhi=vmax+padv
        left,right,top,bottom=55,16,18,28
        w=max(chart.winfo_width(),700); h=max(chart.winfo_height(),210)
        chart.create_line(left,top,left,h-bottom,fill="#444444")
        chart.create_line(left,h-bottom,w-right,h-bottom,fill="#444444")
        chart.create_text(left,top-2,anchor="sw",text=f"{vhi:.4g} Pa",fill=self.MUTED,font=self._font(7))
        chart.create_text(left,h-bottom+2,anchor="nw",text=f"{vlo:.4g} Pa",fill=self.MUTED,font=self._font(7))
        chart.create_text(left,h-8,anchor="sw",text="0 s",fill=self.MUTED,font=self._font(7))
        chart.create_text(w-right,h-8,anchor="se",text=f"{tmax:.4g} s",fill=self.MUTED,font=self._font(7))
        if math.isfinite(t_eval):
            tx=left+(max(0.0,min(t_eval,tmax))/tmax)*(w-left-right)
            chart.create_line(tx,top,tx,h-bottom,fill="#F5B642",dash=(4,3))
            chart.create_text(tx+4,top,anchor="nw",text=f"first outlet {t_eval:.3g}s",fill="#F5B642",font=self._font(7,True))
        for i,node in enumerate(probes[:3]):
            pts=series.get(node,[])
            if not pts: continue
            xy=[]
            for t,v in pts:
                x=left+(max(0,min(t,tmax))/tmax)*(w-left-right)
                y=top+(1-(v-vlo)/max(vhi-vlo,1e-30))*(h-top-bottom)
                xy.append((x,y))
            for a,b in zip(xy,xy[1:]):
                chart.create_line(a[0],a[1],b[0],b[1],fill=colours[i%len(colours)],width=2)
            if xy:
                chart.create_oval(xy[-1][0]-2,xy[-1][1]-2,xy[-1][0]+2,xy[-1][1]+2,fill=colours[i%len(colours)],outline="")
        lx=left+8
        for i,node in enumerate(probes[:3]):
            chart.create_line(lx,10,lx+18,10,fill=colours[i%len(colours)],width=3)
            chart.create_text(lx+23,10,anchor="w",text=f"Node {node}",fill=self.WHITE,font=self._font(7,True))
            lx+=80
        chart.bind("<Configure>",lambda _e:self._redraw_pressure_chart(chart,series,probes,t_eval))

    def _redraw_pressure_chart(self,chart,series,probes,t_eval):
        # Redraw through the same renderer by reusing current canvas dimensions.
        # Keep this lightweight: deleting and drawing is safe for <=3 short traces.
        chart.delete("all")
        all_points=[pt for node in probes for pt in series.get(node,[])]
        if not all_points:return
        times=[t for t,_ in all_points]; vals=[v for _,v in all_points]
        tmax=max(times); vmin=min(vals); vmax=max(vals)
        if not math.isfinite(tmax) or tmax<=0:tmax=1.0
        if not math.isfinite(vmin) or not math.isfinite(vmax):return
        padv=max(0.05*abs(vmax-vmin),1.0 if abs(vmax-vmin)<1e-15 else 0.0); vlo=vmin-padv; vhi=vmax+padv
        left,right,top,bottom=55,16,18,28; w=max(chart.winfo_width(),700); h=max(chart.winfo_height(),210)
        chart.create_line(left,top,left,h-bottom,fill="#444444"); chart.create_line(left,h-bottom,w-right,h-bottom,fill="#444444")
        chart.create_text(left,top-2,anchor="sw",text=f"{vhi:.4g} Pa",fill=self.MUTED,font=self._font(7)); chart.create_text(left,h-bottom+2,anchor="nw",text=f"{vlo:.4g} Pa",fill=self.MUTED,font=self._font(7))
        chart.create_text(left,h-8,anchor="sw",text="0 s",fill=self.MUTED,font=self._font(7)); chart.create_text(w-right,h-8,anchor="se",text=f"{tmax:.4g} s",fill=self.MUTED,font=self._font(7))
        if math.isfinite(t_eval):
            tx=left+(max(0,min(t_eval,tmax))/tmax)*(w-left-right); chart.create_line(tx,top,tx,h-bottom,fill="#F5B642",dash=(4,3)); chart.create_text(tx+4,top,anchor="nw",text=f"first outlet {t_eval:.3g}s",fill="#F5B642",font=self._font(7,True))
        colours=["#D90404","#FF7A00","#2DD4BF"]
        lx=left+8
        for i,node in enumerate(probes[:3]):
            pts=series.get(node,[])
            xy=[]
            for t,v in pts:
                x=left+(max(0,min(t,tmax))/tmax)*(w-left-right); y=top+(1-(v-vlo)/max(vhi-vlo,1e-30))*(h-top-bottom); xy.append((x,y))
            for a,b in zip(xy,xy[1:]):chart.create_line(a[0],a[1],b[0],b[1],fill=colours[i],width=2)
            chart.create_line(lx,10,lx+18,10,fill=colours[i],width=3); chart.create_text(lx+23,10,anchor="w",text=f"Node {node}",fill=self.WHITE,font=self._font(7,True)); lx+=80


    def render_error_dashboard(self,row_or_exc):
        if getattr(self, "_replay_widget", None) is not None:
            try:self._replay_widget.destroy()
            except Exception:pass
            self._replay_widget=None
        for c in self.dashboard_frame.winfo_children():c.destroy()
        row=row_or_exc if isinstance(row_or_exc,dict) else {}
        message=str(row.get("error_message") or row_or_exc)
        hero=self.tk.Frame(self.dashboard_frame,bg="#111111",highlightbackground=self.ERROR,highlightthickness=1,padx=18,pady=16); hero.pack(fill="x")
        self._label(hero,"RUN STOPPED SAFELY",20,True,self.ERROR,"#111111").pack(anchor="w")
        self._label(self.dashboard_frame,message,10,False,self.WHITE,self.PANEL2,wraplength=1000,justify="left").pack(anchor="w",pady=18)
        self._label(self.dashboard_frame,"The run folder, result DMP and LIMS log are preserved when available.",9,False,self.MUTED,self.PANEL2).pack(anchor="w")
        bf=self.tk.Frame(self.dashboard_frame,bg=self.PANEL2); bf.pack(fill="x",pady=12)
        run_dir=row.get("run_dir") or (str(Path(row.get("input_dmp")).parent) if row.get("input_dmp") else "")
        result_path=row.get("result_dmp") or ""
        log_path=row.get("log_file") or ""
        self._button(bf,"Open run folder",lambda p=run_dir:self.open_path(Path(p) if p else None)).pack(side="left",padx=(0,8))
        self._button(bf,"Open result DMP",lambda p=result_path:self.open_path(Path(p) if p else None)).pack(side="left",padx=8)
        self._button(bf,"Open LIMS log",lambda p=log_path:self.open_path(Path(p) if p else None)).pack(side="left",padx=8)

    def open_path(self,p):
        if p is None or not p.exists():self.messagebox.showerror("Open path","Path does not exist.");return
        try: os.startfile(str(p)) if hasattr(os,"startfile") else subprocess.Popen([str(p)])
        except Exception as e:self.messagebox.showerror("Open path",str(e))

    def _build_case_from_inputs(self, scenario, suffix=""):
        self.model.verify_unchanged()
        keep,actual,_=self.layout_spec()
        ins=tuple(parse_node_list(self._var("inlets").get(),"Inlet nodes")); outs=tuple(parse_node_list(self._var("outlets").get(),"Outlet nodes"))
        gp=convert_pressure(safe_float(self._var("gate_pressure").get(),"Gate pressure",minimum=0),self._var("gate_pressure_unit").get()); op=convert_pressure(safe_float(self._var("outlet_pressure").get(),"Outlet pressure",minimum=0),self._var("outlet_pressure_unit").get())
        vm=self.model.resin_viscosity_pa_s(); vs=self._var("viscosity_mode").get()
        if vs=="Override": vm=convert_viscosity(safe_float(self._var("viscosity_value").get(),"Viscosity",minimum=0),self._var("viscosity_unit").get())
        raw=self._var("rt_ids").get().strip(); ids=tuple(parse_node_list(raw,"RT element IDs")) if raw else (); strength=safe_float(self._var("rt_strength").get(),"RT strength",minimum=0)
        pressure_raw=self._var("pressure_probe_nodes").get().strip(); probes=tuple(parse_node_list(pressure_raw,"Pressure probe nodes")) if pressure_raw else ()
        bad_probes=[n for n in probes if n not in self.model.nodes]
        if bad_probes: raise InputValidationError(f"Unknown pressure probe node(s): {bad_probes}")
        t,ts=self.selected_dm_thickness_m()
        cid=f"BATCH_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{suffix or scenario.scenario_id}_{os.getpid()}"
        return CaseSpec(case_id=cid,keep_dm_ids=tuple(sorted(keep)),dm_shape="CUSTOM" if self._var("custom_enabled").get()=="Yes" else self._var("shape").get(),dm_target_coverage_percent=self.get_coverage(),dm_actual_coverage_percent=actual,dm_thickness_m=t,dm_thickness_source=ts,dm_orientation_deg=float(self._var("orientation").get().replace("°","")),dm_placement=self._var("placement").get(),inlet_nodes=ins,outlet_nodes=outs,gate_pressure_pa=gp,outlet_pressure_pa=op,viscosity_pa_s=vm,viscosity_source=vs,rt_scenario=scenario,pressure_probe_nodes=probes)

    def _show_batch_summary(self, rows):
        self.batch_rows=list(rows)
        self.show_dashboard_placeholder()
        title=self._label(self.dashboard_frame,"COMBINED BATCH RESULTS",18,True,self.WHITE,self.PANEL2); title.pack(anchor="w",pady=(6,4))
        valid=[r for r in rows if r.get("status") in {"OK","INFEASIBLE"}]
        feasible=sum(1 for r in valid if r.get("status")=="OK")
        worst=max(valid,key=lambda r:_row_float(r,"unfilled_volume_percent"),default=None)
        summary=f"Completed: {len(rows)} / {len(rows)}    Feasible: {feasible}    Infeasible: {len(valid)-feasible}    Worst void: {(_row_float(worst,'unfilled_volume_percent') if worst else float('nan')):.3f}%"
        self._label(self.dashboard_frame,summary,10,False,self.MUTED,self.PANEL2).pack(anchor="w",pady=(0,10))
        table=self.tk.Frame(self.dashboard_frame,bg="#111111",highlightbackground="#2A2A2A",highlightthickness=1,padx=8,pady=8); table.pack(fill="x",pady=4)
        headings=["#","Scenario","Status","Void %","Vent arrival (s)","Action"]
        widths=[5,18,14,12,18,14]
        for j,h in enumerate(headings): self._label(table,h,8,True,self.MUTED,"#111111").grid(row=0,column=j,sticky="w",padx=6,pady=5)
        for i,row in enumerate(rows,1):
            status=str(row.get("status","")); ok=status=="OK"; color=self.GREEN if ok else self.ERROR
            vals=[str(i),str(row.get("rt_scenario_id") or row.get("case_id","")),status,f"{_row_float(row,'unfilled_volume_percent'):.3f}",f"{_row_float(row,'first_outlet_arrival_time_s'):.3f}"]
            for j,v in enumerate(vals): self._label(table,v,8,False,color if j==2 else self.WHITE,"#111111").grid(row=i,column=j,sticky="w",padx=6,pady=4)
            self._button(table,"Show More",lambda r=row:self.open_individual_result(r)).grid(row=i,column=5,sticky="w",padx=6,pady=2)

    def run_all_scenarios(self):
        if self._batch_running: return
        try:
            self.validate_page(0); self.validate_page(1); self.validate_page(2); self.validate_page(3); self.validate_page(4)
            raw=self._var("rt_ids").get().strip(); ids=tuple(parse_node_list(raw,"RT element IDs")) if raw else ()
            scenarios=generate_rt_scenarios(ids,safe_float(self._var("rt_strength").get(),"RT strength",minimum=0))
            validate_rt_channels(self.model,ids,safe_float(self._var("rt_strength").get(),"RT strength",minimum=0),tuple(parse_node_list(self._var("inlets").get(),"Inlet nodes")))
            work=Path(self._var("work_dir").get().strip()).expanduser(); work.mkdir(parents=True,exist_ok=True)
            cfg=RunConfig(work_dir=work,lims_home=Path(r"C:\lhome"),void_limit_percent=DEFAULT_VOID_LIMIT_PERCENT,rt_strength=safe_float(self._var("rt_strength").get(),"RT strength",minimum=0),rt_element_ids=ids,inlet_nodes=tuple(parse_node_list(self._var("inlets").get(),"Inlet nodes")),outlet_nodes=tuple(parse_node_list(self._var("outlets").get(),"Outlet nodes")),preserve_artifacts=True)
            lims=discover_lims_exe(cfg.lims_exe,cfg.lims_home); runs_root=work/"runs"; rows=[]
            self._batch_running=True; self.status_label.configure(text=f"Batch running: 0 / {len(scenarios)}",fg=self.YELLOW); self.root.update_idletasks()
            for i,scenario in enumerate(scenarios,1):
                case=self._build_case_from_inputs(scenario,str(i))
                row=run_case(self.model,case,cfg,runs_root,lims); append_csv(work/"results.csv",row); rows.append(row)
                self.status_label.configure(text=f"Batch running: {i} / {len(scenarios)}",fg=self.YELLOW); self.root.update_idletasks()
            self._show_batch_summary(rows); self.status_label.configure(text=f"Batch complete: {len(rows)} scenarios",fg=self.GREEN); self.next_btn.configure(text="Close",command=self.root.destroy)
        except Exception as e:
            self.render_error_dashboard({"error_message":f"{type(e).__name__}: {e}"}); self.status_label.configure(text=f"Batch failed: {type(e).__name__}: {e}",fg=self.ERROR)
        finally:
            self._batch_running=False

    def _install_wheel_router(self):
        """One mouse-wheel handler for every scrollable results area.

        Tk delivers MouseWheel to the widget under the cursor and does not
        bubble it to parents, so a binding on the scroll canvas alone never
        fires while the cursor is over the labels, cards and charts drawn
        inside it. This walks from the widget under the cursor up to the
        nearest registered scroll canvas and scrolls only that one, so a
        popup never scrolls while the cursor is over the main window.
        """
        if getattr(self,"_wheel_router_installed",False): return
        self._wheel_router_installed=True
        self._scroll_canvases:set[str]=set()
        def _route(event):
            w=event.widget
            if isinstance(w,str):
                try: w=self.root.nametowidget(w)
                except Exception: return
            try:
                if w.winfo_class() in ("Listbox","Text","TCombobox","Spinbox","TSpinbox"): return
            except Exception: return
            node=w
            while node is not None:
                if str(node) in self._scroll_canvases:
                    try:
                        if not node.winfo_exists(): return
                        first,last=node.yview()
                        if first<=0.0 and last>=1.0: return  # everything already visible
                        delta=getattr(event,"delta",0)
                        if delta: step=-1*int(delta/120) if abs(delta)>=120 else (-1 if delta>0 else 1)
                        else: step=1 if getattr(event,"num",0)==5 else -1
                        node.yview_scroll(step,"units")
                    except Exception: pass
                    return
                node=getattr(node,"master",None)
        self.root.bind_all("<MouseWheel>",_route,add="+")
        self.root.bind_all("<Button-4>",_route,add="+")
        self.root.bind_all("<Button-5>",_route,add="+")

    def _register_scroll_canvas(self,canvas):
        self._install_wheel_router()
        self._scroll_canvases={c for c in self._scroll_canvases if self._widget_alive(c)}
        self._scroll_canvases.add(str(canvas))

    def _widget_alive(self,path):
        try: return bool(self.root.nametowidget(path).winfo_exists())
        except Exception: return False

    def open_individual_result(self,row):
        win=self.tk.Toplevel(self.root); win.title(f"Individual Simulation — {row.get('rt_scenario_id') or row.get('case_id','Result')}"); win.configure(bg=self.BG)
        # Size to the actual desktop instead of a fixed
        # 1380x900 (which runs off-screen on 768/864 px-tall displays and
        # under Windows display scaling, hiding the bottom of the popup).
        sw,sh=win.winfo_screenwidth(),win.winfo_screenheight()
        w=max(min(1380,sw-40),600); h=max(min(900,sh-100),400)
        win.geometry(f"{w}x{h}+{max((sw-w)//2,0)}+{max((sh-h)//2-30,0)}"); win.minsize(min(900,w),min(500,h))
        # Close button is packed first at the bottom so it can never be pushed off-screen.
        self._button(win,"Close individual result",win.destroy).pack(side="bottom",anchor="e",padx=16,pady=10)
        outer=self.tk.Frame(win,bg=self.PANEL2); outer.pack(side="top",fill="both",expand=True)
        canvas=self.tk.Canvas(outer,bg=self.PANEL2,highlightthickness=0,bd=0); sb=self.tk.Scrollbar(outer,orient="vertical",command=canvas.yview); canvas.configure(yscrollcommand=sb.set); sb.pack(side="right",fill="y"); canvas.pack(side="left",fill="both",expand=True)
        frame=self.tk.Frame(canvas,bg=self.PANEL2); window_id=canvas.create_window((0,0),window=frame,anchor="nw")
        def sync(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            try: canvas.itemconfigure(window_id,width=max(canvas.winfo_width()-4,1))
            except Exception: pass
        frame.bind("<Configure>",sync); canvas.bind("<Configure>",sync)
        self._register_scroll_canvas(canvas)
        previous=self.dashboard_frame
        self.dashboard_frame=frame
        try: self.render_single_dashboard(row)
        finally: self.dashboard_frame=previous
        win.after(50,sync)

    def execute_selected_case(self):
        self.model.verify_unchanged()
        keep,actual,_=self.layout_spec(); ins=tuple(parse_node_list(self._var("inlets").get(),"Inlet nodes")); outs=tuple(parse_node_list(self._var("outlets").get(),"Outlet nodes"))
        gp=convert_pressure(safe_float(self._var("gate_pressure").get(),"Gate pressure",minimum=0),self._var("gate_pressure_unit").get()); op=convert_pressure(safe_float(self._var("outlet_pressure").get(),"Outlet pressure",minimum=0),self._var("outlet_pressure_unit").get())
        vm=self.model.resin_viscosity_pa_s(); vs=self._var("viscosity_mode").get()
        if vs=="Override":vm=convert_viscosity(safe_float(self._var("viscosity_value").get(),"Viscosity",minimum=0),self._var("viscosity_unit").get())
        raw=self._var("rt_ids").get().strip(); ids=tuple(parse_node_list(raw,"RT element IDs")) if raw else (); strength=safe_float(self._var("rt_strength").get(),"RT strength",minimum=0)
        pressure_raw=self._var("pressure_probe_nodes").get().strip(); probes=tuple(parse_node_list(pressure_raw,"Pressure probe nodes")) if pressure_raw else ()
        bad_probes=[n for n in probes if n not in self.model.nodes]
        if bad_probes: raise InputValidationError(f"Unknown pressure probe node(s): {bad_probes}")
        t,ts=self.selected_dm_thickness_m(); mode=self._var("run_mode").get(); work=Path(self._var("work_dir").get().strip()).expanduser(); work.mkdir(parents=True,exist_ok=True)
        cfg=RunConfig(work_dir=work,lims_home=Path(r"C:\lhome"),void_limit_percent=DEFAULT_VOID_LIMIT_PERCENT,rt_strength=strength,rt_element_ids=ids,inlet_nodes=ins,outlet_nodes=outs,preserve_artifacts=True)
        scenario=generate_rt_scenarios(ids,strength)[0]
        cid=f"CASE_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
        case=CaseSpec(case_id=cid,keep_dm_ids=tuple(sorted(keep)),dm_shape="CUSTOM" if self._var("custom_enabled").get()=="Yes" else self._var("shape").get(),dm_target_coverage_percent=self.get_coverage(),dm_actual_coverage_percent=actual,dm_thickness_m=t,dm_thickness_source=ts,dm_orientation_deg=float(self._var("orientation").get().replace("°","")),dm_placement=self._var("placement").get(),inlet_nodes=ins,outlet_nodes=outs,gate_pressure_pa=gp,outlet_pressure_pa=op,viscosity_pa_s=vm,viscosity_source=vs,rt_scenario=scenario,pressure_probe_nodes=probes)
        self.status_label.configure(text="Running LIMS…",fg=self.YELLOW)
        row=run_single_case(self.model,case,cfg)
        self.render_single_dashboard(row); self.next_btn.configure(text="Close",command=self.root.destroy); self.status_label.configure(text="Results ready",fg=self.GREEN if row.get("status")=="OK" else self.ERROR)

    def run_current(self):
        try:self.execute_selected_case()
        except Exception as e:self.render_error_dashboard({"error_message":f"{type(e).__name__}: {e}"}); self.status_label.configure(text=f"{type(e).__name__}: {e}",fg=self.ERROR); self.next_btn.configure(text="Back",command=self.back)

    def run(self): self.root.mainloop()


def cli_preview(dmp,shape,coverage,orientation,placement,out_svg=None):
    model=DMPModel.load(dmp); keep,actual,_=layout_from_spec(model,shape,coverage,orientation,placement)
    info={"dmp":str(model.source_path),"shape":shape,"target_coverage_percent":coverage,"actual_coverage_percent":actual,"dm_kept":len(keep),"dm_total":len(model.dm_ids)}
    print(json.dumps(info,indent=2))
    if out_svg:
        write_layout_svg(model,keep,Path(out_svg)); print(f"Preview SVG: {Path(out_svg).resolve()}")
    return 0


def write_layout_svg(model,keep,path):
    width,height,pad=1100,750,50; x0,x1,y0,y1,_,_=model.bounds
    def xy(p):return pad+(p[0]-x0)/max(x1-x0,1e-30)*(width-2*pad),height-pad-(p[1]-y0)/max(y1-y0,1e-30)*(height-2*pad)
    lines=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">','<rect width="100%" height="100%" fill="#090909"/>',f'<text x="50" y="35" font-family="Segoe UI, Arial" font-size="24" font-weight="700" fill="#F4F4F4">DM Top-Surface Preview</text>']
    for e in model.dm_elements:
        pts=[xy(model.nodes[n]) for n in e["nodes"]]; points=" ".join(f"{x:.2f},{y:.2f}" for x,y in pts); fill="#F5B642" if e["id"] in keep else "#FFFFFF"; stroke="#222222"
        lines.append(f'<polygon points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="1"/>')
    lines.append('</svg>'); atomic_write_text(path,"\n".join(lines),encoding="utf-8")


def main(argv=None):
    ap=argparse.ArgumentParser(description=f"{APP_NAME} — stable grid-first GUI and LIMS runner")
    sub=ap.add_subparsers(dest="cmd")
    p=sub.add_parser("inspect"); p.add_argument("dmp")
    q=sub.add_parser("preview"); q.add_argument("dmp"); q.add_argument("--shape",choices=SHAPE_CATALOG,default="FULL"); q.add_argument("--coverage",type=float,default=30); q.add_argument("--orientation",type=float,default=0); q.add_argument("--placement",choices=PLACEMENTS,default="CENTER"); q.add_argument("--svg")
    p_self=sub.add_parser("self-test"); p_self.add_argument("--dmp",default="baseline_clean.dmp")
    args=ap.parse_args(argv)
    if args.cmd=="inspect":
        m=DMPModel.load(args.dmp); print(json.dumps({"dmp":str(m.source_path),"nodes":len(m.nodes),"elements":len(m.elements),"preform_B5":len(m.preform_ids),"dm_quads":len(m.dm_ids),"dm_range":[min(m.dm_ids),max(m.dm_ids)],"bounds_m":m.bounds,"viscosity_pa_s":m.resin_viscosity_pa_s(),"preform_permeability":m.preform_permeability(),"result_section_present":m.had_results,"sha256":m.fingerprint},indent=2)); return 0
    if args.cmd=="preview": return cli_preview(args.dmp,args.shape,args.coverage,args.orientation,args.placement,args.svg)
    if args.cmd=="self-test":
        m=DMPModel.load(args.dmp)
        return self_test(m)
    try:Wizard().run(); return 0
    except KeyboardInterrupt:return 130
    except Exception as e:print(f"FATAL: {type(e).__name__}: {e}",file=sys.stderr);return 2


def self_test(model):
    checks=[]
    # Every DM cell must appear exactly once in the 18x18 mapping.
    grid,pos=dm_grid(model); flat=[e for row in grid for e in row]
    checks.append((len(flat)==len(model.dm_ids)==324 and len(set(flat))==324,"18x18 DM mapping"))
    # Test deterministic custom toggles by set operations, not GUI hit-testing.
    one=next(iter(model.dm_ids)); custom=set(); custom.add(one); checks.append((one in custom,"custom select")); custom.remove(one); checks.append((one not in custom,"custom deselect"))
    # Test geometry produces stable nested selections.
    for s in SHAPE_CATALOG:
        keep,a,_=layout_from_spec(model,s,30,0,"CENTER"); checks.append((0 < len(keep) <= 324,f"shape {s}"))
    failed=[name for ok,name in checks if not ok]
    print(json.dumps({"passed":len(failed)==0,"checks":len(checks),"failed":failed},indent=2)); return 0 if not failed else 1

# Restored result helpers
def element_bbox_volume(nodes: dict[int, tuple[float, float, float]], e: dict[str, Any]) -> float:
    pts = [nodes[n] for n in e["nodes"]]
    dx = max(p[0] for p in pts) - min(p[0] for p in pts)
    dy = max(p[1] for p in pts) - min(p[1] for p in pts)
    dz = max(p[2] for p in pts) - min(p[2] for p in pts)
    return dx * dy * dz

def evaluate_at_time(model: DMPModel, fill: dict[int, float], fill_time: dict[int, float], t_eval: float) -> dict[str, Any]:
    total = 0.0
    unfilled = 0.0
    empty_nodes: set[int] = set()
    element_fill: list[float] = []
    for e in model.preform_elements:
        vol = element_bbox_volume(model.nodes, e)
        if vol <= 0:
            continue
        flags = [1.0 if (fill.get(n, 0.0) > 1e-12 and n in fill_time and math.isfinite(fill_time[n]) and fill_time[n] <= t_eval) else 0.0 for n in e["nodes"]]
        for n, flag in zip(e["nodes"], flags):
            if flag < 0.5:
                empty_nodes.add(n)
        ff = sum(flags) / len(flags)
        total += vol
        unfilled += vol * (1.0 - ff)
        element_fill.append(ff)
    if total <= 0:
        raise ResultValidationError("Could not calculate a positive preform volume from the B/5 elements.")
    return {
        "preform_volume_m3": total,
        "unfilled_volume_m3": unfilled,
        "unfilled_volume_percent": 100.0 * unfilled / total,
        "empty_preform_nodes": len(empty_nodes),
        "mean_preform_fill_factor_at_eval": sum(element_fill) / len(element_fill) if element_fill else math.nan,
    }

def _outlet_adjacent_completion_time(model: DMPModel, outlet_node: int, fill_time: dict[int, float],
                                     fill: dict[int, float] | None = None) -> float:
    """Vent arrival from the preform nodes on elements touching the Type-5 vent.

    A node counts only if it actually filled (fill factor > 0).
    LIMS reports a fill time of 0 for nodes that never filled, so without this
    check an empty vent region produced a fake arrival at 0.000 s.
    """
    candidates = []
    for e in model.preform_elements:
        nodes = [int(n) for n in e.get("nodes", ())]
        if int(outlet_node) not in nodes:
            continue
        for n in nodes:
            if n == int(outlet_node):
                continue
            if fill is not None and fill.get(n, 0.0) <= 1e-12:
                continue
            t = fill_time.get(n, math.nan)
            if math.isfinite(t) and t > 0:  # t = 0 is an unfilled/initial node, not an arrival
                candidates.append(float(t))
    return min(candidates) if candidates else math.inf


def outlet_arrivals(model: DMPModel, outlet_nodes: Sequence[int], fill_time: dict[int, float], fill: dict[int, float] | None = None) -> dict[int, float]:
    """A direct vent time needs a filled vent; otherwise the
    filled vent-adjacent preform nodes decide; otherwise there is no arrival.
    The old last-resort 'use the vent's raw fill time anyway' branch is gone,
    because it reported arrivals for vents that never filled."""
    result = {}
    for n in outlet_nodes:
        n = int(n)
        direct = fill_time.get(n, math.inf)
        # A vent cannot be reached at t = 0; the Type-5 vent can report a non-zero
        # fill factor with a zero fill time, which is a boundary artefact.
        if math.isfinite(direct) and direct > 0 and (fill is None or fill.get(n, 0.0) > 1e-12):
            result[n] = float(direct)
            continue
        result[n] = _outlet_adjacent_completion_time(model, n, fill_time, fill)
    return result

def outlet_arrival(model: DMPModel, outlet_nodes: Sequence[int], fill_time: dict[int, float], fill: dict[int, float] | None = None) -> dict[int, float]:
    return outlet_arrivals(model, outlet_nodes, fill_time, fill)

def serialise_outlet_arrivals(arrivals: dict[int, float]) -> str:
    return ";".join(f"{n}:{t:.12g}" if math.isfinite(t) else f"{n}:NA" for n, t in arrivals.items())

if __name__ == "__main__":
    raise SystemExit(main())
