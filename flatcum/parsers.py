"""Gerber (via pygerber) and Excellon drill parsers → Shapely geometry."""

import math
import re
from dataclasses import dataclass

from pygerber.gerberx3.api._v2 import GerberFile
from pygerber.gerberx3.state_enums import Polarity
from shapely import unary_union
from shapely.affinity import translate as shapely_translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.validation import make_valid

from .log import error


# ── Helpers ──────────────────────────────────────────────────────────────────


def _vec2_to_tuple(v) -> tuple[float, float]:
    return (float(v.x.as_millimeters()), float(v.y.as_millimeters()))


def _aperture_to_shape(aperture) -> Polygon | None:
    cls_name = type(aperture).__name__

    if cls_name == "Circle2":
        d = float(aperture.diameter.as_millimeters())
        return Point(0, 0).buffer(d / 2, resolution=32) if d > 0 else None
    elif cls_name == "Rectangle2":
        w = float(aperture.x_size.as_millimeters())
        h = float(aperture.y_size.as_millimeters())
        return box(-w / 2, -h / 2, w / 2, h / 2) if w > 0 and h > 0 else None
    elif cls_name == "Obround2":
        w = float(aperture.x_size.as_millimeters())
        h = float(aperture.y_size.as_millimeters())
        if w <= 0 or h <= 0:
            return None
        r = min(w, h) / 2
        inner = box(-(w / 2 - r), -(h / 2 - r), (w / 2 - r), (h / 2 - r))
        return inner.buffer(r, resolution=32)
    elif cls_name == "Polygon2":
        d = float(aperture.outer_diameter.as_millimeters())
        n = int(aperture.number_vertices)
        rot = float(aperture.rotation) if hasattr(aperture, "rotation") else 0.0
        if d <= 0 or n < 3:
            return None
        r = d / 2
        angles = [(2 * math.pi * i / n + math.radians(rot)) for i in range(n)]
        return Polygon([(r * math.cos(a), r * math.sin(a)) for a in angles])
    return None


def _aperture_width(aperture) -> float:
    cls_name = type(aperture).__name__
    if cls_name in ("Circle2", "NoCircle2"):
        d = float(aperture.diameter.as_millimeters())
        return d if d > 0 else 0.0
    elif cls_name == "Rectangle2":
        return min(
            float(aperture.x_size.as_millimeters()),
            float(aperture.y_size.as_millimeters()),
        )
    # Fallback: try get_stroke_width() for any aperture type
    if hasattr(aperture, "get_stroke_width"):
        try:
            return float(aperture.get_stroke_width().as_millimeters())
        except Exception:
            pass
    return 0.0


def _arc_to_segments(
    start: tuple[float, float],
    end: tuple[float, float],
    center: tuple[float, float],
    clockwise: bool,
) -> list[tuple[float, float]]:
    """Convert an arc to line segments (~1° per segment)."""
    cx, cy = center
    sx, sy = start
    ex, ey = end

    r = (math.hypot(sx - cx, sy - cy) + math.hypot(ex - cx, ey - cy)) / 2
    if r < 1e-9:
        return [end]

    start_angle = math.atan2(sy - cy, sx - cx)
    end_angle = math.atan2(ey - cy, ex - cx)

    if clockwise:
        if end_angle >= start_angle:
            end_angle -= 2 * math.pi
    else:
        if end_angle <= start_angle:
            end_angle += 2 * math.pi

    sweep = abs(end_angle - start_angle)
    n_segments = max(2, int(math.degrees(sweep)))

    points = []
    for i in range(1, n_segments + 1):
        t = i / n_segments
        angle = start_angle + t * (end_angle - start_angle)
        points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    points[-1] = end
    return points


def ensure_multi_polygon(geom) -> MultiPolygon:
    if geom.is_empty:
        return MultiPolygon()
    if isinstance(geom, Polygon):
        return MultiPolygon([geom])
    if isinstance(geom, MultiPolygon):
        return geom
    polys = [g for g in geom.geoms if isinstance(g, Polygon)]
    return MultiPolygon(polys) if polys else MultiPolygon()


# ── Gerber parsing ───────────────────────────────────────────────────────────


def _extract_region_points(
    region_cmd, offset: tuple[float, float] = (0.0, 0.0)
) -> list[tuple[float, float]]:
    points = []
    if not hasattr(region_cmd, "command_buffer"):
        return points

    ox, oy = offset
    for cmd in region_cmd.command_buffer:
        cls_name = type(cmd).__name__
        if cls_name == "Line2":
            if not points:
                sp = _vec2_to_tuple(cmd.start_point)
                points.append((sp[0] + ox, sp[1] + oy))
            ep = _vec2_to_tuple(cmd.end_point)
            points.append((ep[0] + ox, ep[1] + oy))
        elif cls_name in ("Arc2", "CCArc2"):
            start = _vec2_to_tuple(cmd.start_point)
            end = _vec2_to_tuple(cmd.end_point)
            center = _vec2_to_tuple(cmd.center_point)
            start = (start[0] + ox, start[1] + oy)
            end = (end[0] + ox, end[1] + oy)
            center = (center[0] + ox, center[1] + oy)
            if not points:
                points.append(start)
            points.extend(_arc_to_segments(start, end, center, cls_name == "Arc2"))
    return points


def _render_macro_commands(cmd_buf, flash_point: tuple[float, float]):
    """Render a macro aperture at flash_point. Internal coords are relative to (0,0)."""
    sub_geoms = []
    for cmd in cmd_buf:
        cls_name = type(cmd).__name__
        if cls_name == "Flash2":
            pt = _vec2_to_tuple(cmd.flash_point)
            shape = _aperture_to_shape(cmd.aperture)
            if shape is not None:
                sub_geoms.append(shapely_translate(shape, xoff=pt[0], yoff=pt[1]))
        elif cls_name == "Line2":
            start = _vec2_to_tuple(cmd.start_point)
            end = _vec2_to_tuple(cmd.end_point)
            width = _aperture_width(cmd.aperture)
            if width > 0:
                sub_geoms.append(LineString([start, end]).buffer(width / 2, cap_style="round"))
        elif cls_name == "Region2":
            pts = _extract_region_points(cmd)
            if len(pts) >= 3:
                try:
                    poly = make_valid(Polygon(pts))
                    if not poly.is_empty:
                        sub_geoms.append(poly)
                except Exception:
                    pass

    if not sub_geoms:
        return None
    return shapely_translate(unary_union(sub_geoms), xoff=flash_point[0], yoff=flash_point[1])


def parse_gerber(filepath: str) -> MultiPolygon:
    """Parse a Gerber file → Shapely MultiPolygon of copper regions."""
    gerber = GerberFile.from_file(filepath)
    parsed = gerber.parse()

    dark_geoms = []
    clear_geoms = []

    for cmd in parsed._command_buffer:
        cls_name = type(cmd).__name__
        polarity = cmd.polarity if hasattr(cmd, "polarity") else Polarity.Dark
        is_dark = polarity in (Polarity.Dark, Polarity.DarkRegion)
        target = dark_geoms if is_dark else clear_geoms

        if cls_name == "Flash2":
            pt = _vec2_to_tuple(cmd.flash_point)
            if type(cmd.aperture).__name__ == "Macro2":
                geom = _render_macro_commands(cmd.aperture.command_buffer, pt)
                if geom is not None and not geom.is_empty:
                    target.append(geom)
            else:
                shape = _aperture_to_shape(cmd.aperture)
                if shape is not None:
                    target.append(shapely_translate(shape, xoff=pt[0], yoff=pt[1]))

        elif cls_name == "Line2":
            start = _vec2_to_tuple(cmd.start_point)
            end = _vec2_to_tuple(cmd.end_point)
            width = _aperture_width(cmd.aperture)
            if width > 0:
                target.append(LineString([start, end]).buffer(width / 2, cap_style="round"))

        elif cls_name in ("Arc2", "CCArc2"):
            start = _vec2_to_tuple(cmd.start_point)
            end = _vec2_to_tuple(cmd.end_point)
            center = _vec2_to_tuple(cmd.center_point)
            pts = [start] + _arc_to_segments(start, end, center, cls_name == "Arc2")
            width = _aperture_width(cmd.aperture)
            if width > 0:
                target.append(LineString(pts).buffer(width / 2, cap_style="round"))

        elif cls_name == "Region2":
            pts = _extract_region_points(cmd)
            if len(pts) >= 3:
                try:
                    poly = make_valid(Polygon(pts))
                    if not poly.is_empty:
                        target.append(poly)
                except Exception:
                    pass

    if not dark_geoms:
        return MultiPolygon()

    result = unary_union(dark_geoms)
    if not result.is_valid:
        result = make_valid(result)
    if clear_geoms:
        clear = unary_union(clear_geoms)
        if not clear.is_valid:
            clear = make_valid(clear)
        result = result.difference(clear)

    return ensure_multi_polygon(result)


def parse_board_outline(filepath: str) -> Polygon:
    """Parse Edge_Cuts Gerber → board outline Polygon (supports arcs)."""
    gerber = GerberFile.from_file(filepath)
    parsed = gerber.parse()

    segments = []
    for cmd in parsed._command_buffer:
        cls_name = type(cmd).__name__
        if cls_name == "Line2":
            segments.append((_vec2_to_tuple(cmd.start_point), _vec2_to_tuple(cmd.end_point)))
        elif cls_name in ("Arc2", "CCArc2"):
            start = _vec2_to_tuple(cmd.start_point)
            end = _vec2_to_tuple(cmd.end_point)
            center = _vec2_to_tuple(cmd.center_point)
            arc_pts = [start] + _arc_to_segments(start, end, center, cls_name == "Arc2")
            for i in range(len(arc_pts) - 1):
                segments.append((arc_pts[i], arc_pts[i + 1]))

    if not segments:
        error("No segments found in Edge_Cuts file")

    # Order segments into contour
    EPS = 1e-4
    remaining = list(segments)
    contour = [remaining[0][0], remaining[0][1]]
    remaining.pop(0)

    while remaining:
        found = False
        for i, (s, e) in enumerate(remaining):
            last = contour[-1]
            if abs(last[0] - s[0]) < EPS and abs(last[1] - s[1]) < EPS:
                contour.append(e)
                remaining.pop(i)
                found = True
                break
            elif abs(last[0] - e[0]) < EPS and abs(last[1] - e[1]) < EPS:
                contour.append(s)
                remaining.pop(i)
                found = True
                break
        if not found:
            break

    if len(contour) < 3:
        error("Edge_Cuts does not form a valid polygon")

    poly = Polygon(contour)
    if not poly.is_valid:
        poly = make_valid(poly)
        if isinstance(poly, MultiPolygon):
            poly = max(poly.geoms, key=lambda p: p.area)
    return poly


# ── Excellon drill parser ────────────────────────────────────────────────────


@dataclass
class DrillHole:
    x: float
    y: float
    diameter: float
    file_function: str = ""


def parse_drill(filepath: str) -> list[DrillHole]:
    """Parse Excellon drill file. Errors on non-circular holes (slots/routes)."""
    holes = []
    tools: dict[str, float] = {}
    tool_aper_functions: dict[str, str] = {}
    current_tool: str | None = None
    file_function = ""
    pending_aper_function = ""
    is_metric = True
    in_header = False

    with open(filepath) as f:
        lines = f.readlines()

    for line in lines:
        line = line.strip()
        if not line:
            continue

        if line.startswith(";") and "TF.FileFunction" in line:
            parts = line.split(",")
            if len(parts) >= 2:
                file_function = ",".join(parts[1:]).strip()
            continue
        if line.startswith(";") and "TA.AperFunction" in line:
            parts = line.split(",")
            if len(parts) >= 2:
                pending_aper_function = ",".join(parts[1:]).strip()
            continue
        if line.startswith(";"):
            continue

        if line == "M48":
            in_header = True
            continue
        if line == "%":
            in_header = False
            continue
        if line in ("M30", "M00"):
            break

        # Detect non-circular holes
        for slot_cmd in ("G85", "M15", "M16", "M17"):
            if line.startswith(slot_cmd):
                error(
                    f"Non-circular hole detected in {filepath}: '{line}'\n"
                    "  The spindle can only plunge-drill, not mill slots or routes."
                )

        if line.startswith("METRIC"):
            is_metric = True
            continue
        if line.startswith("INCH"):
            is_metric = False
            continue
        if line.startswith(("G90", "G05", "FMAT")):
            continue

        # Tool definition
        if in_header and re.match(r"T\d+C", line):
            m = re.match(r"T(\d+)C([\d.]+)", line)
            if m:
                d = float(m.group(2))
                tools[m.group(1)] = d if is_metric else d * 25.4
                if pending_aper_function:
                    tool_aper_functions[m.group(1)] = pending_aper_function
                    pending_aper_function = ""
            continue

        # Tool selection
        m = re.match(r"^T(\d+)$", line)
        if m:
            current_tool = m.group(1)
            continue

        # Drill coordinate
        m = re.match(r"X([-\d.]+)Y([-\d.]+)", line)
        if m and current_tool:
            x, y = float(m.group(1)), float(m.group(2))
            if not is_metric:
                x *= 25.4
                y *= 25.4
            aper_fn = tool_aper_functions.get(current_tool, file_function)
            holes.append(DrillHole(x=x, y=y, diameter=tools.get(current_tool, 0.0), file_function=aper_fn))

    return holes
