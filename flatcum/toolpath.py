"""Toolpath generation, GCode output, and time estimation."""

import math
from dataclasses import dataclass

from shapely import unary_union
from shapely.affinity import rotate as shapely_rotate, scale as shapely_scale, translate as shapely_translate
from shapely.geometry import MultiPolygon, Polygon
from shapely.validation import make_valid

from .config import Config
from .log import error
from .parsers import DrillHole, ensure_multi_polygon


# ── Geometry processing ──────────────────────────────────────────────────────


def flip_geometry(geom, board_width: float) -> MultiPolygon:
    flipped = shapely_scale(geom, xfact=-1, origin=(board_width / 2, 0))
    return ensure_multi_polygon(flipped)


def flip_holes(holes: list[DrillHole], board_width: float) -> list[DrillHole]:
    return [
        DrillHole(x=board_width - h.x, y=h.y, diameter=h.diameter, file_function=h.file_function)
        for h in holes
    ]


def rotate_all(
    board_outline: Polygon, copper: MultiPolygon, holes: list[DrillHole],
) -> tuple[Polygon, MultiPolygon, list[DrillHole]]:
    """Rotate board, copper, and drill holes 90 degrees CCW, then translate so min coords are at origin."""
    board_outline = shapely_rotate(board_outline, 90, origin=(0, 0))
    copper = shapely_rotate(copper, 90, origin=(0, 0))

    minx, miny, _, _ = board_outline.bounds
    board_outline = shapely_translate(board_outline, xoff=-minx, yoff=-miny)
    copper = ensure_multi_polygon(shapely_translate(copper, xoff=-minx, yoff=-miny))

    # 90 CCW: (x, y) -> (-y, x), then translate by (-minx, -miny)
    rotated_holes = [
        DrillHole(x=-h.y - minx, y=h.x - miny, diameter=h.diameter, file_function=h.file_function)
        for h in holes
    ]
    return board_outline, copper, rotated_holes


def panelize_all(
    board_outline: Polygon, copper: MultiPolygon, holes: list[DrillHole],
    nx: int, ny: int, gap: float,
) -> tuple[Polygon, MultiPolygon, list[DrillHole]]:
    """Tile board, copper, and drill holes in an NxM grid with the given gap between copies."""
    minx, miny, maxx, maxy = board_outline.bounds
    w = maxx - minx
    h = maxy - miny

    all_outlines = []
    all_copper = []
    all_holes: list[DrillHole] = []

    for ix in range(nx):
        for iy in range(ny):
            dx = ix * (w + gap)
            dy = iy * (h + gap)
            all_outlines.append(shapely_translate(board_outline, xoff=dx, yoff=dy))
            all_copper.append(shapely_translate(copper, xoff=dx, yoff=dy))
            for hole in holes:
                all_holes.append(DrillHole(
                    x=hole.x + dx, y=hole.y + dy,
                    diameter=hole.diameter, file_function=hole.file_function,
                ))

    panel_outline = unary_union(all_outlines)
    panel_copper = ensure_multi_polygon(unary_union(all_copper))

    return panel_outline, panel_copper, all_holes


def translate_all(
    board_outline: Polygon, copper: MultiPolygon, holes: list[DrillHole],
    dx: float, dy: float,
) -> tuple[Polygon, MultiPolygon, list[DrillHole]]:
    """Translate board outline, copper, and drill holes by (dx, dy)."""
    return (
        shapely_translate(board_outline, xoff=dx, yoff=dy),
        ensure_multi_polygon(shapely_translate(copper, xoff=dx, yoff=dy)),
        [DrillHole(x=h.x + dx, y=h.y + dy, diameter=h.diameter, file_function=h.file_function)
         for h in holes],
    )


# ── Contour-parallel toolpath generation ─────────────────────────────────────


@dataclass
class ToolpathContour:
    points: list[tuple[float, float]]


def generate_laser_toolpath(
    clearance: MultiPolygon, config: Config
) -> list[ToolpathContour]:
    """Generate contour-parallel toolpaths (FlatCAM Standard paint method).

    Paints the clearance (non-copper) areas from outside-in.
    Contours are simplified to reduce point count while preserving shape.
    """
    beam_radius = config.machine.laser_beam_diameter / 2
    step = config.machine.laser_beam_diameter * (1 - config.cam.overlap)
    # The contour IS the toolpath center; the beam extends beam_radius on each side.
    # To keep the beam edge cam.offset away from copper, offset by offset + beam_radius.
    initial_offset = config.cam.offset + beam_radius
    # Simplification tolerance: half the step size preserves accuracy while
    # dramatically reducing point count on complex polygons
    simplify_tol = step / 2

    if step <= 0:
        error(f"Invalid step size: beam={config.machine.laser_beam_diameter}, overlap={config.cam.overlap}")

    current = clearance.buffer(-initial_offset)
    if not current.is_valid:
        current = make_valid(current)
    current = ensure_multi_polygon(current)

    all_contours: list[ToolpathContour] = []

    while not current.is_empty:
        for poly in current.geoms:
            if poly.is_empty or not isinstance(poly, Polygon):
                continue
            # Simplify and extract exterior ring
            simplified = poly.simplify(simplify_tol, preserve_topology=True)
            if simplified.is_empty or not isinstance(simplified, Polygon):
                continue
            coords = list(simplified.exterior.coords)
            if len(coords) >= 3:
                all_contours.append(ToolpathContour(points=coords))
            for interior in simplified.interiors:
                coords = list(interior.coords)
                if len(coords) >= 3:
                    all_contours.append(ToolpathContour(points=coords))

        current = current.buffer(-step)
        current = ensure_multi_polygon(
            current if isinstance(current, (Polygon, MultiPolygon)) else
            (current if hasattr(current, "geoms") else MultiPolygon())
        )

    if all_contours:
        all_contours = _order_contours(all_contours)

    return all_contours


def _order_contours(contours: list[ToolpathContour]) -> list[ToolpathContour]:
    """Nearest-start-point greedy ordering to minimize travel."""
    if len(contours) <= 1:
        return contours

    ordered = [contours[0]]
    remaining = list(contours[1:])
    current_pos = contours[0].points[-1]

    while remaining:
        best_idx = 0
        best_dist = float("inf")
        best_reversed = False

        for i, c in enumerate(remaining):
            d_start = (current_pos[0] - c.points[0][0]) ** 2 + (current_pos[1] - c.points[0][1]) ** 2
            if d_start < best_dist:
                best_dist = d_start
                best_idx = i
                best_reversed = False
            d_end = (current_pos[0] - c.points[-1][0]) ** 2 + (current_pos[1] - c.points[-1][1]) ** 2
            if d_end < best_dist:
                best_dist = d_end
                best_idx = i
                best_reversed = True

        chosen = remaining.pop(best_idx)
        if best_reversed:
            chosen = ToolpathContour(points=list(reversed(chosen.points)))
        ordered.append(chosen)
        current_pos = chosen.points[-1]

    return ordered


# ── Drill ordering ───────────────────────────────────────────────────────────


def order_drill_holes(holes: list[DrillHole]) -> list[DrillHole]:
    if len(holes) <= 1:
        return holes

    ordered = [holes[0]]
    remaining = list(holes[1:])
    cx, cy = holes[0].x, holes[0].y

    while remaining:
        best_idx = min(range(len(remaining)), key=lambda i: (remaining[i].x - cx) ** 2 + (remaining[i].y - cy) ** 2)
        chosen = remaining.pop(best_idx)
        ordered.append(chosen)
        cx, cy = chosen.x, chosen.y

    return ordered


# ── GCode generation ─────────────────────────────────────────────────────────


def generate_gcode(
    contours: list[ToolpathContour],
    holes: list[DrillHole],
    config: Config,
    x_offset: float,
    y_offset: float,
) -> str:
    lines: list[str] = []
    mc = config.machine
    job = config.job

    # Validate all coordinates are within machine bounds before generating
    oob: list[str] = []
    for contour in contours:
        for px, py in contour.points:
            fx, fy = px + x_offset, py + y_offset
            if fx < 0 or fx > mc.x_size or fy < 0 or fy > mc.y_size:
                oob.append(f"laser ({fx:.4f}, {fy:.4f})")
                break
    for hole in holes:
        fx, fy = hole.x + x_offset, hole.y + y_offset
        if fx < 0 or fx > mc.x_size or fy < 0 or fy > mc.y_size:
            oob.append(f"drill ({fx:.4f}, {fy:.4f})")
    if oob:
        error(
            f"Coordinates out of machine bounds (0..{mc.x_size}, 0..{mc.y_size}):\n"
            + "\n".join(f"  {s}" for s in oob[:5])
            + (f"\n  ... and {len(oob)-5} more" if len(oob) > 5 else "")
        )

    def xy(x: float, y: float) -> str:
        return f"X{x + x_offset:.4f} Y{y + y_offset:.4f}"

    lines.append("; init printer")
    lines.append("G28")
    lines.append("G21")
    lines.append("G90")
    lines.append("")

    if contours:
        lines.append("; start lasering")
        lines.append("USE_LASER")
        lines.append(f"G0 Z{mc.laser_z:.4f} F{mc.move_feedrate:.4f}")

        for contour in contours:
            if not contour.points:
                continue
            sx, sy = contour.points[0]
            lines.append(f"G1 {xy(sx, sy)} F{mc.move_feedrate:.4f}")
            lines.append(f"LASER_SET S={job.laser_power:.4f}")
            for px, py in contour.points[1:]:
                lines.append(f"G1 {xy(px, py)} F{job.laser_feedrate:.4f}")
            lines.append(f"G1 {xy(sx, sy)} F{job.laser_feedrate:.4f}")
            lines.append("LASER_OFF")

        lines.append("LASER_OFF")
        lines.append("G28")
        lines.append("")

    if holes:
        lines.append("; start drilling")
        lines.append("USE_SPINDLE")
        lines.append(f"G0 Z{mc.spindle_z_home:.4f} F{mc.move_feedrate:.4f}")
        lines.append(f"SPINDLE_SET S={job.spindle_power / 2:.4f}")
        lines.append("G4 P5000")
        lines.append(f"SPINDLE_SET S={job.spindle_power:.4f}")

        for hole in holes:
            lines.append(f"G0 {xy(hole.x, hole.y)} F{mc.move_feedrate:.4f}")
            lines.append(f"G1 Z{mc.spindle_z_pre_drill:.4f} F{mc.move_feedrate:.4f}")
            lines.append(f"G1 Z{mc.spindle_z_drill:.4f} F{job.spindle_feedrate:.4f}")
            lines.append(f"G1 Z{mc.spindle_z_pre_drill:.4f} F{job.spindle_feedrate:.4f}")
            lines.append(f"G1 Z{mc.spindle_z_home:.4f} F{mc.move_feedrate:.4f}")

        lines.append("SPINDLE_OFF")
        lines.append("G28")

    lines.append("")
    return "\n".join(lines)


# ── Time estimation ──────────────────────────────────────────────────────────


def estimate_job_time(
    contours: list[ToolpathContour],
    holes: list[DrillHole],
    config: Config,
) -> float:
    """Estimate total job time in seconds."""
    mc = config.machine
    job = config.job
    total = 0.0

    prev_x, prev_y = 0.0, 0.0
    for contour in contours:
        if not contour.points:
            continue
        sx, sy = contour.points[0]
        total += math.hypot(sx - prev_x, sy - prev_y) / (mc.move_feedrate / 60)

        lase = 0.0
        px, py = sx, sy
        for cx, cy in contour.points[1:]:
            lase += math.hypot(cx - px, cy - py)
            px, py = cx, cy
        lase += math.hypot(sx - px, sy - py)
        total += lase / (job.laser_feedrate / 60)
        prev_x, prev_y = sx, sy

    if holes:
        total += 5.0  # spindle ramp-up
        prev_x, prev_y = 0.0, 0.0
        for h in holes:
            total += math.hypot(h.x - prev_x, h.y - prev_y) / (mc.move_feedrate / 60)
            total += (mc.spindle_z_home - mc.spindle_z_pre_drill) / (mc.move_feedrate / 60)
            total += (mc.spindle_z_pre_drill - mc.spindle_z_drill) / (job.spindle_feedrate / 60)
            total += (mc.spindle_z_pre_drill - mc.spindle_z_drill) / (job.spindle_feedrate / 60)
            total += (mc.spindle_z_home - mc.spindle_z_pre_drill) / (mc.move_feedrate / 60)
            prev_x, prev_y = h.x, h.y

    return total
