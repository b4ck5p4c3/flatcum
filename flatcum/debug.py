"""Debug image generation from GCode files."""

import base64
import io
import math
import re

from PIL import Image, ImageDraw

from .config import Config
from .log import warn

# Supersampling factor for smooth anti-aliased output
_SS = 2


def generate_debug_image(
    gcode_path: str,
    output_path: str | io.BytesIO,
    config: Config,
    image_width: int | None = None,
    image_height: int | None = None,
) -> None:
    """Generate debug PNG by re-parsing the output GCode file (validates full pipeline).

    All positional data comes from the GCode itself. Only machine parameters
    (beam diameter, tool diameter) come from config.
    Colors: black = lasered, blue = drill hole, white = untouched.
    Renders at 2x resolution then downscales for smooth anti-aliased output.

    If image_width and image_height are given, the output is exactly that size.
    Board content is preserved (never cropped/distorted) and empty space is added
    to match the target aspect ratio.
    """
    beam_size = config.machine.laser_beam_diameter
    tool_d = config.machine.spindle_tool_diameter
    coord_re = re.compile(r"X([-\d.]+)\s*Y([-\d.]+)")

    # Pass 1: find coordinate bounds and extract drill positions from GCode
    max_x, max_y = float("-inf"), float("-inf")
    drill_positions: list[tuple[float, float]] = []
    in_drill = False

    with open(gcode_path) as f:
        for raw_line in f:
            line = raw_line.strip()
            if line == "USE_LASER":
                in_drill = False
            elif line == "USE_SPINDLE":
                in_drill = True
            m = coord_re.search(line)
            if m:
                x, y = float(m.group(1)), float(m.group(2))
                max_x, max_y = max(max_x, x), max(max_y, y)
                # In drill section, G0 XY moves are drill positions
                if in_drill and line.startswith("G0"):
                    drill_positions.append((x, y))

    if max_x == float("-inf"):
        warn("No coordinates found in GCode, skipping debug image")
        return

    # Bounds always include origin (0,0) so axes are visible
    margin = 1.0
    min_x = 0.0 - margin
    min_y = 0.0 - margin
    max_x += margin
    max_y += margin

    w_mm, h_mm = max_x - min_x, max_y - min_y

    if image_width and image_height:
        # Expand coordinate space to match target aspect ratio
        target_aspect = image_width / image_height
        board_aspect = w_mm / h_mm
        if board_aspect > target_aspect:
            # Board is wider than target — add space on top
            new_h = w_mm / target_aspect
            max_y = min_y + new_h
            h_mm = new_h
        else:
            # Board is taller than target — add space on right
            new_w = h_mm * target_aspect
            max_x = min_x + new_w
            w_mm = new_w
        out_w, out_h = image_width, image_height
    else:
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

    # Draw drill holes from GCode positions
    r_tool = max(2, int((tool_d / 2) / eff_res))
    for dx, dy in drill_positions:
        cx, cy = to_px(dx, dy)
        draw.ellipse([cx - r_tool, cy - r_tool, cx + r_tool, cy + r_tool], fill=(0, 0, 255))

    # Downscale with anti-aliasing
    img = img.resize((out_w, out_h), Image.LANCZOS)

    # Draw axis lines at origin after downscale for crisp 1px lines
    # (red = X-axis, green = Y-axis)
    final_res = w_mm / out_w
    def to_final_px(x: float, y: float) -> tuple[int, int]:
        return (int((x - min_x) / final_res), out_h - 1 - int((y - min_y) / final_res))
    origin_fpx = to_final_px(0, 0)
    final_draw = ImageDraw.Draw(img)
    final_draw.line([(0, origin_fpx[1]), (out_w - 1, origin_fpx[1])], fill=(255, 0, 0), width=1)
    final_draw.line([(origin_fpx[0], 0), (origin_fpx[0], out_h - 1)], fill=(0, 255, 0), width=1)

    if isinstance(output_path, str):
        img.save(output_path)
    else:
        img.save(output_path, format="PNG")


def generate_thumbnails(gcode_path: str, config: Config) -> str:
    """Generate Klipper/Mainsail thumbnail GCode comments (32x32 and 300x300).

    Returns GCode comment block to prepend to the file.
    """
    lines: list[str] = []
    for size in (32, 300):
        buf = io.BytesIO()
        # Write thumbnail to in-memory buffer
        generate_debug_image(gcode_path, buf, config, image_width=size, image_height=size)
        png_data = buf.getvalue()
        b64 = base64.b64encode(png_data).decode("ascii")
        lines.append(f"; thumbnail begin {size}x{size} {len(b64)}")
        for i in range(0, len(b64), 78):
            lines.append(f"; {b64[i:i+78]}")
        lines.append("; thumbnail end")
        lines.append("")
    return "\n".join(lines) + "\n"
