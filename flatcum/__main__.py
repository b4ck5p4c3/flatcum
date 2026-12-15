"""CLI entry point for flatcum."""

import argparse
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from shapely import unary_union

from .config import Config, load_config
from .debug import generate_debug_image, generate_thumbnails
from .log import error, info, set_verbose, verbose, warn
from .packing import pack_designs
from .parsers import DrillHole, ensure_multi_polygon, parse_board_outline, parse_drill, parse_gerber
from .toolpath import (
    flip_geometry,
    flip_holes,
    generate_gcode,
    generate_laser_toolpath,
    order_drill_holes,
    panelize_all,
    rotate_all,
    translate_all,
)


# ── KiCad directory auto-detection ───────────────────────────────────────────


def detect_kicad_files(directory: str):
    dirpath = Path(directory)
    if not dirpath.is_dir():
        error(f"Not a directory: {directory}")

    edge_cuts = None
    f_cu = None
    b_cu = None
    drills = []

    for f in dirpath.iterdir():
        name = f.name
        if name.endswith("-Edge_Cuts.gbr"):
            edge_cuts = str(f)
        elif name.endswith("-F_Cu.gbr"):
            f_cu = str(f)
        elif name.endswith("-B_Cu.gbr"):
            b_cu = str(f)
        elif name.endswith("-PTH.drl"):
            drills.append(str(f))
        elif name.endswith("-NPTH.drl"):
            drills.append(str(f))

    if edge_cuts is None:
        error(f"No Edge_Cuts.gbr file found in {directory}")

    if f_cu and b_cu:
        warn("Both F_Cu and B_Cu found — using F_Cu. Use convert-gcode-drl with --flip for B_Cu.")

    copper = None
    is_back = False
    if f_cu:
        copper = f_cu
    elif b_cu:
        copper = b_cu
        is_back = True
    else:
        error(f"No F_Cu.gbr or B_Cu.gbr file found in {directory}")

    if not drills:
        warn("No drill files found")

    return edge_cuts, copper, drills, is_back


# ── Main pipeline ────────────────────────────────────────────────────────────


def _parse_design(
    edge_cuts_path: str,
    copper_path: str,
    drill_paths: list[str],
    flip: bool,
    ignore_via: bool,
    transforms: list[tuple] | None,
    config: Config,
):
    """Parse one design's Gerber/drill files and apply its flip + transforms.

    Returns ``(board_outline, copper, holes)`` in the design's own coordinate space
    (no placement offset, no machine-size check — those depend on layout).
    """
    # Parse board outline
    info(f"🔍 Parsing Edge_Cuts... {os.path.basename(edge_cuts_path)}")
    board_outline = parse_board_outline(edge_cuts_path)
    bounds = board_outline.bounds
    board_w = bounds[2] - bounds[0]
    board_h = bounds[3] - bounds[1]
    info(f"🔍 Parsing Edge_Cuts... {board_w:.1f} x {board_h:.1f} mm board")

    # Parse copper
    info(f"🔍 Parsing {os.path.basename(copper_path)}...")
    copper = parse_gerber(copper_path)
    n_copper = len(copper.geoms) if hasattr(copper, "geoms") else (0 if copper.is_empty else 1)
    verbose(f"{n_copper} copper regions parsed")

    # Parse drills
    all_holes: list[DrillHole] = []
    for drl_path in drill_paths:
        holes = parse_drill(drl_path)
        info(f"🔍 Parsing {os.path.basename(drl_path)}... {len(holes)} holes")
        verbose(f"  File function: {holes[0].file_function if holes else 'unknown'}")
        all_holes.extend(holes)

    # Filter vias
    if ignore_via:
        before = len(all_holes)
        all_holes = [h for h in all_holes if "ViaDrill" not in h.file_function]
        filtered = before - len(all_holes)
        if filtered:
            verbose(f"Filtered {filtered} via holes")

    # Warn about undersized holes
    tool_d = config.machine.spindle_tool_diameter
    undersized = [h for h in all_holes if h.diameter < tool_d]
    if undersized:
        warn(
            f"{len(undersized)} hole(s) have diameter smaller than tool "
            f"({tool_d}mm): {', '.join(f'{h.diameter}mm' for h in undersized)}"
        )

    # Flip
    if flip:
        verbose("Flipping board (B_Cu / --flip)")
        copper = flip_geometry(copper, board_w)
        all_holes = flip_holes(all_holes, board_w)

    # Apply transforms (rotate, panelize) in CLI order
    if transforms:
        bminx, bminy, _, _ = board_outline.bounds
        if abs(bminx) > 1e-4 or abs(bminy) > 1e-4:
            warn(f"Board origin is not at (0,0): min=({bminx:.4f}, {bminy:.4f}). "
                 "Transforms may produce unexpected results.")

        for transform in transforms:
            if transform[0] == "rotate":
                board_outline, copper, all_holes = rotate_all(board_outline, copper, all_holes)
                bounds = board_outline.bounds
                info(f"  Rotated board: {bounds[2] - bounds[0]:.1f} x {bounds[3] - bounds[1]:.1f} mm")
            elif transform[0] == "panelize":
                nx, ny = _parse_panel_spec(transform[1])
                gap = config.cam.panel_gap
                board_outline, copper, all_holes = panelize_all(
                    board_outline, copper, all_holes, nx, ny, gap,
                )
                bounds = board_outline.bounds
                info(f"  Panel: {bounds[2] - bounds[0]:.1f} x {bounds[3] - bounds[1]:.1f} mm "
                     f"({nx}x{ny}, gap={gap}mm)")

    return board_outline, copper, all_holes


def _finalize_and_write(
    board_outline,
    copper,
    all_holes: list[DrillHole],
    config: Config,
    output_path: str,
    x_off: float,
    y_off: float,
    debug_path: str | None,
) -> None:
    """Compute clearance, generate/write GCode + thumbnails, estimate time, debug image."""
    # Clip & compute clearance
    copper = ensure_multi_polygon(copper.intersection(board_outline))
    if copper.is_empty:
        error("No copper geometry within board outline after clipping")

    clearance = ensure_multi_polygon(board_outline.difference(copper))
    if clearance.is_empty:
        warn("No clearance areas to laser (board is entirely copper)")

    # Generate toolpaths
    info("🔥 Generating laser toolpath...")
    contours = generate_laser_toolpath(clearance, config)
    info(f"🔥 Generating laser toolpath... {len(contours)} contours")

    if all_holes:
        info(f"🔩 Optimizing drill order... {len(all_holes)} holes")
        all_holes = order_drill_holes(all_holes)

    # GCode
    gcode, est = generate_gcode(contours, all_holes, config, x_off, y_off)
    n_lines = gcode.count("\n") + 1

    info(f"📝 Writing {os.path.basename(output_path)}... {n_lines} lines")
    with open(output_path, "w") as f:
        f.write(gcode)

    # Thumbnails (must happen after GCode is written, since it re-parses the file)
    info("🖼️  Generating thumbnails...")
    thumb_block = generate_thumbnails(output_path, config)
    with open(output_path, "r") as f:
        original = f.read()

    hours = int(est // 3600)
    minutes = int((est % 3600) // 60)
    seconds = int(est % 60)
    if hours > 0:
        duration = f"{hours}h {minutes}m {seconds}s"
    else:
        duration = f"{minutes}m {seconds}s"

    with open(output_path, "w") as f:
        f.write(f"; generated by flatcum 0.1 on {datetime.now().strftime("%Y-%m-%d at %H:%M:%S")}\n\n")
        f.write(thumb_block)
        f.write(original)
        f.write(f"; estimated printing time (normal mode) = {duration}\n")

    info(f"⏱️  Estimated job time: {duration}")

    # Debug image
    if debug_path:
        info("🖼️  Generating debug image from GCode...")
        generate_debug_image(output_path, debug_path, config)
        info(f"🖼️  Saved {debug_path}")

    info("✅ Done!")


def run_pipeline(
    config: Config,
    edge_cuts_path: str,
    copper_path: str,
    drill_paths: list[str],
    output_path: str,
    flip: bool = False,
    ignore_via: bool = False,
    debug_path: str | None = None,
    x_offset: float | None = None,
    y_offset: float | None = None,
    transforms: list[tuple] | None = None,
) -> None:
    x_off = x_offset if x_offset is not None else config.machine.x_offset
    y_off = y_offset if y_offset is not None else config.machine.y_offset

    board_outline, copper, all_holes = _parse_design(
        edge_cuts_path, copper_path, drill_paths, flip, ignore_via, transforms, config,
    )

    bounds = board_outline.bounds
    board_w = bounds[2] - bounds[0]
    board_h = bounds[3] - bounds[1]
    if board_w + x_off > config.machine.x_size or board_h + y_off > config.machine.y_size:
        error(
            f"Board ({board_w:.1f}x{board_h:.1f}mm) + offset ({x_off},{y_off}) "
            f"exceeds machine size ({config.machine.x_size}x{config.machine.y_size}mm)"
        )

    _finalize_and_write(board_outline, copper, all_holes, config, output_path, x_off, y_off, debug_path)


# ── Multi-design pipeline ────────────────────────────────────────────────────


def _rect_separation(b1, b2) -> float | None:
    """Edge-to-edge clearance between two axis-aligned bounding boxes.

    Returns ``None`` if they overlap, else the minimum separation distance (mm).
    """
    dx = max(0.0, b2[0] - b1[2], b1[0] - b2[2])
    dy = max(0.0, b2[1] - b1[3], b1[1] - b2[3])
    if dx == 0.0 and dy == 0.0:
        return None
    if dx > 0.0 and dy > 0.0:
        return math.hypot(dx, dy)
    return max(dx, dy)


def _warn_overlaps(placed: list[dict], gap: float) -> None:
    for i in range(len(placed)):
        for j in range(i + 1, len(placed)):
            bi = placed[i]["outline"].bounds
            bj = placed[j]["outline"].bounds
            ni, nj = placed[i]["name"], placed[j]["name"]
            sep = _rect_separation(bi, bj)
            if sep is None:
                warn(f"Designs '{ni}' and '{nj}' overlap")
            elif sep < gap - 1e-6:
                warn(f"Designs '{ni}' and '{nj}' are {sep:.2f}mm apart, "
                     f"closer than panel_gap ({gap}mm)")


def run_multi_pipeline(
    config: Config,
    designs: list[dict],
    output_path: str,
    pack: str,
    x_offset: float | None = None,
    y_offset: float | None = None,
    debug_path: str | None = None,
) -> None:
    x_off = x_offset if x_offset is not None else config.machine.x_offset
    y_off = y_offset if y_offset is not None else config.machine.y_offset

    # Parse every design in its own coordinate space.
    parsed: list[dict] = []
    for d in designs:
        name = os.path.basename(os.path.normpath(d["dir"]))
        info(f"📂 [{name}]")
        edge_cuts, copper_path, drills, is_back = detect_kicad_files(d["dir"])
        info(f"📂 Detected: {os.path.basename(copper_path)} ({'B_Cu' if is_back else 'F_Cu'})")
        outline, copper, holes = _parse_design(
            edge_cuts, copper_path, drills, d["flip"] or is_back, d["ignore_via"],
            d["transforms"], config,
        )
        parsed.append({"spec": d, "name": name, "outline": outline, "copper": copper, "holes": holes})

    # Determine placement mode: every project pinned (explicit x/y) or none (auto-pack).
    for p in parsed:
        x, y = p["spec"]["x"], p["spec"]["y"]
        if (x is None) != (y is None):
            error(f"Project '{p['name']}' must specify both --x and --y, or neither")
    pinned = [p["spec"]["x"] is not None for p in parsed]
    if all(pinned):
        mode = "explicit"
    elif not any(pinned):
        mode = "auto"
    else:
        error("Placement is all-or-nothing: either every project has --x/--y (explicit) "
              "or none do (auto-pack)")

    gap = config.cam.panel_gap
    placed: list[dict] = []

    if mode == "explicit":
        info("📐 Placing designs at explicit coordinates...")
        for p in parsed:
            outline, copper, holes = translate_all(
                p["outline"], p["copper"], p["holes"], p["spec"]["x"], p["spec"]["y"],
            )
            placed.append({"name": p["name"], "outline": outline, "copper": copper, "holes": holes})
        _warn_overlaps(placed, gap)
    else:
        bed_w = config.machine.x_size - x_off
        bed_h = config.machine.y_size - y_off
        sizes, allow_rotate = [], []
        for p in parsed:
            b = p["outline"].bounds
            sizes.append((b[2] - b[0], b[3] - b[1]))
            allow_rotate.append(not p["spec"]["rotate_pinned"])
        info(f"📐 Packing {len(parsed)} designs (objective={pack}, gap={gap}mm, "
             f"bed={bed_w:.1f}x{bed_h:.1f}mm)...")
        placements = pack_designs(sizes, allow_rotate, bed_w, bed_h, gap, pack)
        if placements is None:
            error(
                f"Could not fit {len(parsed)} designs on the {bed_w:.1f}x{bed_h:.1f}mm bed "
                f"(objective={pack}). Reduce designs, allow rotation (drop -r), or free up "
                "the bed via --x-offset/--y-offset."
            )
        for p, (dx, dy, rotated) in zip(parsed, placements):
            outline, copper, holes = p["outline"], p["copper"], p["holes"]
            if rotated:
                outline, copper, holes = rotate_all(outline, copper, holes)
            outline, copper, holes = translate_all(outline, copper, holes, dx, dy)
            placed.append({"name": p["name"], "outline": outline, "copper": copper, "holes": holes})
            info(f"  {p['name']} @ ({dx:.1f}, {dy:.1f}){' rotated 90°' if rotated else ''}")

    # Combine all placed designs into one geometry set.
    combined_outline = unary_union([pl["outline"] for pl in placed])
    combined_copper = ensure_multi_polygon(unary_union([pl["copper"] for pl in placed]))
    combined_holes: list[DrillHole] = []
    for pl in placed:
        combined_holes.extend(pl["holes"])

    b = combined_outline.bounds
    info(f"📐 Total layout size: {b[2] - b[0]:.1f} x {b[3] - b[1]:.1f} mm "
         f"({len(placed)} designs)")
    if b[2] + x_off > config.machine.x_size or b[3] + y_off > config.machine.y_size:
        error(
            f"Combined layout ({b[2]:.1f}x{b[3]:.1f}mm) + offset ({x_off},{y_off}) "
            f"exceeds machine size ({config.machine.x_size}x{config.machine.y_size}mm)"
        )

    _finalize_and_write(
        combined_outline, combined_copper, combined_holes, config, output_path,
        x_off, y_off, debug_path,
    )


# ── CLI ──────────────────────────────────────────────────────────────────────


class _AppendTransform(argparse.Action):
    """Custom action that records transforms in CLI order."""

    def __call__(self, parser, namespace, values, option_string=None):
        if not hasattr(namespace, "transforms") or namespace.transforms is None:
            namespace.transforms = []
        if option_string in ("--rotate", "-r"):
            namespace.transforms.append(("rotate",))
        elif option_string in ("--panelize", "-p"):
            namespace.transforms.append(("panelize", values))


def _parse_panel_spec(spec: str) -> tuple[int, int]:
    m = re.match(r"^(\d+)x(\d+)$", spec)
    if not m:
        error(f"Invalid panelize format '{spec}', expected NxM (e.g., 3x1)")
    nx, ny = int(m.group(1)), int(m.group(2))
    if nx < 1 or ny < 1:
        error(f"Panel dimensions must be >= 1, got {nx}x{ny}")
    return nx, ny


# ── convert-multi argument parsing ───────────────────────────────────────────
#
# argparse cannot express a repeating "positional + its own options" grammar, so
# convert-multi is parsed by hand: a leading global block, then one block per
# project directory (a bare, non-option token starts a new block).

_MULTI_HELP = """\
usage: flatcum convert-multi CONFIG [global opts] DIR [opts] [DIR [opts] ...]

Combine multiple KiCad project directories into a single GCode job.

Global options (before the first project directory):
  -o, --output FILE     Output .gcode file (required)
  --pack {x,y,square}   Auto-pack objective when no project sets --x/--y (default: square)
  --x-offset MM         Whole-layout X offset on the machine bed
  --y-offset MM         Whole-layout Y offset on the machine bed
  --debug IMAGE         Generate a debug PNG from the output GCode
  -v, --verbose         Verbose output

Per-project options (after each project DIR):
  --x MM, --y MM        Explicit bottom-left placement (both required together)
  -r[=DEG], --rotate[=DEG]
                        Rotate in 90-deg steps (DEG in 0/90/180/270, bare = 90).
                        Presence pins orientation (packer won't auto-rotate it).
  -p NxM, --panelize=NxM
                        Tile this design in an NxM grid
  --flip                Flip this design on X (for B_Cu)
  --ignore-via          Drop via holes for this design

Placement is all-or-nothing: either EVERY project sets --x/--y (explicit
placement, with overlap/gap warnings) or NONE do (automatic packing).
"""

# Options that consume the following token as their value (used to find block
# boundaries while splitting). Attached forms (--pack=x, -r=90) are self-contained.
_MULTI_VALUE_FLAGS = {
    "-o", "--output", "--pack", "--x-offset", "--y-offset", "--debug",
    "--x", "--y", "-p", "--panelize",
}


def _expand_eq(tokens: list[str]) -> list[str]:
    """Split ``--flag=value`` long-option tokens into two tokens."""
    out: list[str] = []
    for t in tokens:
        if t.startswith("--") and "=" in t:
            k, v = t.split("=", 1)
            out.extend((k, v))
        else:
            out.append(t)
    return out


def _parse_multi_args(tokens: list[str]):
    if not tokens or tokens[0] in ("-h", "--help"):
        print(_MULTI_HELP)
        raise SystemExit(0)

    config_path = tokens[0]
    rest = tokens[1:]

    global_block: list[str] = []
    project_blocks: list[list[str]] = []
    current: list[str] | None = None
    i = 0
    while i < len(rest):
        t = rest[i]
        if t.startswith("-"):
            target = current if current is not None else global_block
            target.append(t)
            if t in _MULTI_VALUE_FLAGS:
                if i + 1 >= len(rest):
                    error(f"Option {t} expects a value")
                target.append(rest[i + 1])
                i += 2
            else:
                i += 1
        else:
            current = [t]
            project_blocks.append(current)
            i += 1

    g = _parse_multi_global(global_block)
    specs = [_parse_multi_project(b) for b in project_blocks]
    return config_path, g, specs


def _parse_multi_global(gtokens: list[str]) -> dict:
    gtokens = _expand_eq(gtokens)
    g = {"output": None, "pack": "square", "x_offset": None, "y_offset": None,
         "debug": None, "verbose": False}
    i = 0
    while i < len(gtokens):
        t = gtokens[i]
        if t in ("-o", "--output"):
            g["output"] = gtokens[i + 1]; i += 2
        elif t == "--pack":
            g["pack"] = gtokens[i + 1]; i += 2
        elif t == "--x-offset":
            g["x_offset"] = float(gtokens[i + 1]); i += 2
        elif t == "--y-offset":
            g["y_offset"] = float(gtokens[i + 1]); i += 2
        elif t == "--debug":
            g["debug"] = gtokens[i + 1]; i += 2
        elif t in ("-v", "--verbose"):
            g["verbose"] = True; i += 1
        else:
            error(f"Unknown global option '{t}' "
                  "(global options must come before the first project directory)")
    if g["output"] is None:
        error("convert-multi: missing required -o/--output")
    if g["pack"] not in ("x", "y", "square"):
        error(f"Invalid --pack '{g['pack']}', expected x, y, or square")
    return g


def _parse_multi_project(ptokens: list[str]) -> dict:
    path = ptokens[0]
    spec = {"dir": path, "x": None, "y": None, "flip": False, "ignore_via": False,
            "transforms": [], "rotate_pinned": False}
    i = 1
    while i < len(ptokens):
        t = ptokens[i]
        if t == "--x":
            spec["x"] = float(ptokens[i + 1]); i += 2
        elif t == "--y":
            spec["y"] = float(ptokens[i + 1]); i += 2
        elif t.startswith("--x="):
            spec["x"] = float(t.split("=", 1)[1]); i += 1
        elif t.startswith("--y="):
            spec["y"] = float(t.split("=", 1)[1]); i += 1
        elif t in ("-p", "--panelize"):
            spec["transforms"].append(("panelize", ptokens[i + 1])); i += 2
        elif t.startswith("--panelize=") or t.startswith("-p="):
            spec["transforms"].append(("panelize", t.split("=", 1)[1])); i += 1
        elif t in ("-r", "--rotate"):
            _add_rotation(spec, 90); i += 1
        elif t.startswith("-r=") or t.startswith("--rotate="):
            _add_rotation(spec, t.split("=", 1)[1]); i += 1
        elif t == "--flip":
            spec["flip"] = True; i += 1
        elif t == "--ignore-via":
            spec["ignore_via"] = True; i += 1
        else:
            error(f"Unknown option '{t}' for project '{path}'")
    return spec


def _add_rotation(spec: dict, deg) -> None:
    try:
        deg = int(deg)
    except (TypeError, ValueError):
        error(f"Invalid rotation '{deg}', expected 0, 90, 180, or 270")
    if deg not in (0, 90, 180, 270):
        error(f"Invalid rotation {deg}, expected 0, 90, 180, or 270")
    spec["rotate_pinned"] = True
    for _ in range(deg // 90):
        spec["transforms"].append(("rotate",))


def _run_convert_multi(tokens: list[str]) -> None:
    config_path, g, specs = _parse_multi_args(tokens)
    set_verbose(g["verbose"])
    if not specs:
        error("convert-multi requires at least one project directory")
    config = load_config(config_path)
    run_multi_pipeline(
        config=config,
        designs=specs,
        output_path=g["output"],
        pack=g["pack"],
        x_offset=g["x_offset"],
        y_offset=g["y_offset"],
        debug_path=g["debug"],
    )


def _add_common_args(p):
    p.add_argument("-o", "--output", required=True, help="Output .gcode file")
    p.add_argument("--ignore-via", action="store_true", help="Ignore via drill holes")
    p.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    p.add_argument("--debug", metavar="IMAGE", help="Generate debug PNG from output GCode")
    p.add_argument("--x-offset", type=float, help="Board X offset on machine (mm)")
    p.add_argument("--y-offset", type=float, help="Board Y offset on machine (mm)")
    p.add_argument("--rotate", "-r", nargs=0, action=_AppendTransform,
                   help="Rotate board 90 degrees (order matters with --panelize)")
    p.add_argument("--panelize", "-p", metavar="NxM", action=_AppendTransform,
                   help="Panelize board in NxM grid (e.g., 3x1)")
    p.set_defaults(transforms=[])


def main() -> None:
    # convert-multi has a repeating "DIR + its options" grammar that argparse cannot
    # express, so intercept it and hand-parse (see _parse_multi_args).
    if sys.argv[1:2] == ["convert-multi"]:
        _run_convert_multi(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(
        prog="flatcum",
        description="FlatCAM-like toolset for laser PCB manufacturing GCode generation",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # convert-gcode-drl
    p_gcode = subparsers.add_parser("convert-gcode-drl", help="Convert Gerber/drill files to GCode")
    p_gcode.add_argument("config", help="Path to config.json")
    p_gcode.add_argument("edge_cuts", help="Path to Edge_Cuts .gbr file")
    p_gcode.add_argument("copper", help="Path to copper layer .gbr file")
    p_gcode.add_argument("drills", nargs="+", help="Path(s) to .drl drill file(s)")
    p_gcode.add_argument("--flip", action="store_true", help="Flip board on X axis (for B_Cu)")
    _add_common_args(p_gcode)

    # convert-kicad
    p_kicad = subparsers.add_parser("convert-kicad", help="Convert KiCad project directory to GCode")
    p_kicad.add_argument("config", help="Path to config.json")
    p_kicad.add_argument("kicad_dir", help="Path to KiCad directory with .gbr/.drl files")
    _add_common_args(p_kicad)

    # convert-multi (hand-parsed; see _parse_multi_args)
    p_multi = subparsers.add_parser(
        "convert-multi", add_help=False,
        help="Combine multiple KiCad projects into one GCode job (use -h for its options)",
    )
    p_multi.add_argument("multi_args", nargs=argparse.REMAINDER)

    # debug
    p_debug = subparsers.add_parser("debug", help="Generate debug PNG from existing GCode file")
    p_debug.add_argument("config", help="Path to config.json")
    p_debug.add_argument("gcode", help="Path to .gcode file")
    p_debug.add_argument("-o", "--output", required=True, help="Output .png file")
    p_debug.add_argument("-v", "--verbose", action="store_true", help="Verbose output")

    args = parser.parse_args()

    set_verbose(args.verbose)

    config = load_config(args.config)

    if args.command == "convert-gcode-drl":
        run_pipeline(
            config=config,
            edge_cuts_path=args.edge_cuts,
            copper_path=args.copper,
            drill_paths=args.drills,
            output_path=args.output,
            flip=args.flip,
            ignore_via=args.ignore_via,
            debug_path=args.debug,
            x_offset=args.x_offset,
            y_offset=args.y_offset,
            transforms=args.transforms,
        )

    elif args.command == "convert-kicad":
        edge_cuts, copper, drills, is_back = detect_kicad_files(args.kicad_dir)
        info(f"📂 Detected: {os.path.basename(copper)} ({'B_Cu' if is_back else 'F_Cu'})")
        for d in drills:
            info(f"📂 Detected: {os.path.basename(d)}")
        run_pipeline(
            config=config,
            edge_cuts_path=edge_cuts,
            copper_path=copper,
            drill_paths=drills,
            output_path=args.output,
            flip=is_back,
            ignore_via=args.ignore_via,
            debug_path=args.debug,
            x_offset=args.x_offset,
            y_offset=args.y_offset,
            transforms=args.transforms,
        )

    elif args.command == "debug":
        info(f"🖼️  Generating debug image from {os.path.basename(args.gcode)}...")
        generate_debug_image(args.gcode, args.output, config)
        info(f"🖼️  Saved {args.output}")
        info("✅ Done!")


if __name__ == "__main__":
    main()
