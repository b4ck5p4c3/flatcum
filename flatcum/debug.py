"""Debug image generation from GCode files."""

import math
import re

from PIL import Image, ImageDraw

from .config import Config
from .log import warn
from .parsers import DrillHole

# Supersampling factor for smooth anti-aliased output
_SS = 2


def generate_debug_image(
    gcode_path: str,
    output_path: str,
    config: Config,
    holes: list[DrillHole] | None = None,
) -> None:
    """Generate debug PNG by re-parsing the output GCode file (validates full pipeline).

    Colors: black = lasered, green = required hole, blue = tool hole, white = untouched.
    Renders at 2x resolution then downscales for smooth anti-aliased output.
    """
    beam_size = config.machine.laser_beam_diameter
    coord_re = re.compile(r"X([-\d.]+)\s*Y([-\d.]+)")

    # Pass 1: find coordinate bounds
    min_x, min_y = float("inf"), float("inf")
    max_x, max_y = float("-inf"), float("-inf")

    with open(gcode_path) as f:
        for line in f:
            m = coord_re.search(line)
            if m:
                x, y = float(m.group(1)), float(m.group(2))
                min_x, min_y = min(min_x, x), min(min_y, y)
                max_x, max_y = max(max_x, x), max(max_y, y)

    if min_x == float("inf"):
        warn("No coordinates found in GCode, skipping debug image")
        return

    margin = 1.0
    min_x -= margin
    min_y -= margin
    max_x += margin
    max_y += margin

    w_mm, h_mm = max_x - min_x, max_y - min_y
    out_w = int(math.ceil(w_mm / beam_size))
    out_h = int(math.ceil(h_mm / beam_size))

    # Cap output size
    if out_w * out_h > 100_000_000:
        s = math.sqrt(100_000_000 / (out_w * out_h))
        out_w, out_h = int(out_w * s), int(out_h * s)

    # Render at supersampled resolution
    ss_w, ss_h = out_w * _SS, out_h * _SS
    eff_res = w_mm / ss_w

    img = Image.new("RGB", (ss_w, ss_h), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    def to_px(x: float, y: float) -> tuple[int, int]:
        return (int((x - min_x) / eff_res), ss_h - 1 - int((y - min_y) / eff_res))

    line_width = max(1, round(beam_size / eff_res))

    # Pass 2: draw laser paths from GCode
    cur_x, cur_y = 0.0, 0.0
    laser_on = False
    in_drill = False

    with open(gcode_path) as f:
        for raw_line in f:
            line = raw_line.strip()
            if line == "USE_LASER":
                in_drill = False
                continue
            if line == "USE_SPINDLE":
                in_drill = True
                laser_on = False
                continue
            if line.startswith("LASER_SET"):
                laser_on = True
                continue
            if line == "LASER_OFF":
                laser_on = False
                continue

            m = coord_re.search(line)
            if m:
                nx, ny = float(m.group(1)), float(m.group(2))
                if laser_on and not in_drill:
                    draw.line([to_px(cur_x, cur_y), to_px(nx, ny)], fill=(0, 0, 0), width=line_width)
                cur_x, cur_y = nx, ny

    # Draw drill holes: green = required hole diameter, blue = tool diameter
    if holes:
        x_off = config.machine.x_offset
        y_off = config.machine.y_offset
        tool_d = config.machine.spindle_tool_diameter
        for h in holes:
            cx, cy = to_px(h.x + x_off, h.y + y_off)
            # Green circle: required hole diameter
            r_req = max(3, int((h.diameter / 2) / eff_res))
            draw.ellipse([cx - r_req, cy - r_req, cx + r_req, cy + r_req], fill=(0, 180, 0))
            # Blue circle: actual tool diameter (overlaid on top)
            r_tool = max(2, int((tool_d / 2) / eff_res))
            draw.ellipse([cx - r_tool, cy - r_tool, cx + r_tool, cy + r_tool], fill=(0, 0, 255))

    # Downscale with anti-aliasing
    img = img.resize((out_w, out_h), Image.LANCZOS)
    img.save(output_path)
