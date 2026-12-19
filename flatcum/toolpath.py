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

# Klipper expires an M73 progress value after this many seconds (M73_TIMEOUT in
# display_status.py), so progress markers are refreshed slightly more often.
M73_REFRESH = 4.0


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
) -> tuple[str, float]:
    lines: list[tuple[str, float | None]] = []
    elapsed = 0.0
    mc = config.machine
    job = config.job

    def emit(line: str, seconds: float | None = None) -> None:
        nonlocal elapsed
        if seconds is not None:
            elapsed += seconds
        lines.append((line, elapsed if seconds is not None else None))

    def move_xy(command: str, x: float, y: float, feedrate: float) -> None:
        nonlocal prev_x, prev_y
        seconds = math.hypot(x - prev_x, y - prev_y) * 60 / feedrate
        emit(f"{command} {xy(x, y)} F{feedrate:.4f}", seconds)
        prev_x, prev_y = x, y

    def move_z(z: float, previous_z: float, feedrate: float) -> None:
        emit(f"G1 Z{z:.4f} F{feedrate:.4f}", abs(z - previous_z) * 60 / feedrate)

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

    emit("; init printer")
    emit("M73 P0")
    emit("G28")
    emit("G21")
    emit("G90")
    emit("")

    if contours:
        emit("; start lasering")
        emit("USE_LASER")
        emit(f"G0 Z{mc.laser_z:.4f} F{mc.move_feedrate:.4f}")
        prev_x, prev_y = -x_offset, -y_offset

        for contour in contours:
            if not contour.points:
                continue
            sx, sy = contour.points[0]
            move_xy("G1", sx, sy, mc.move_feedrate)
            emit(f"LASER_SET S={job.laser_power:.4f}")
            for px, py in contour.points[1:]:
                move_xy("G1", px, py, job.laser_feedrate)
            move_xy("G1", sx, sy, job.laser_feedrate)
            emit("LASER_OFF")

        emit("LASER_OFF")
        emit("G28")
        emit("")

    if holes:
        emit("; start drilling")
        emit("USE_SPINDLE")
        emit(f"G0 Z{mc.spindle_z_home:.4f} F{mc.move_feedrate:.4f}")
        emit(f"SPINDLE_SET S={job.spindle_power / 2:.4f}")
        emit("G4 P5000", 5.0)
        emit(f"SPINDLE_SET S={job.spindle_power:.4f}")
        # For timing, assume the spindle starts at G-code X0 Y0.
        prev_x, prev_y = -x_offset, -y_offset

        for hole in holes:
            move_xy("G0", hole.x, hole.y, mc.move_feedrate)
            move_z(mc.spindle_z_pre_drill, mc.spindle_z_home, mc.move_feedrate)
            move_z(mc.spindle_z_drill, mc.spindle_z_pre_drill, job.spindle_feedrate)
            move_z(mc.spindle_z_pre_drill, mc.spindle_z_drill, job.spindle_feedrate)
            move_z(mc.spindle_z_home, mc.spindle_z_pre_drill, mc.move_feedrate)

        emit("SPINDLE_OFF")
        emit("G28")

    # Progress markers. Klipper expires an M73 value after ~5 s and falls back to byte
    # position, so markers are re-emitted at least every M73_REFRESH seconds of estimated
    # time. Without this the drill phase (few bytes, lots of time) collapses into the last
    # byte-based percent.
    output: list[str] = []
    last_percent = 0
    last_marker_time = 0.0
    for line, checkpoint in lines:
        output.append(line)
        if elapsed > 0 and checkpoint is not None and checkpoint < elapsed:
            percent = min(99, int(checkpoint / elapsed * 100))
            if percent > 0 and (percent > last_percent or checkpoint - last_marker_time >= M73_REFRESH):
                output.append(f"M73 P{percent}")
                last_percent = max(last_percent, percent)
                last_marker_time = checkpoint

    output.extend(("M400", "M73 P100", ""))
    return "\n".join(output), elapsed
