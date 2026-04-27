"""CLI entry point for flatcum."""

import argparse
import os
import re
from pathlib import Path

from .config import Config, load_config
from .debug import generate_debug_image, generate_thumbnails
from .log import error, info, set_verbose, verbose, warn
from .parsers import DrillHole, ensure_multi_polygon, parse_board_outline, parse_drill, parse_gerber
from .toolpath import (
    estimate_job_time,
    flip_geometry,
    flip_holes,
    generate_gcode,
    generate_laser_toolpath,
    order_drill_holes,
    panelize_all,
    rotate_all,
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

    # Parse board outline
    info(f"🔍 Parsing Edge_Cuts... {os.path.basename(edge_cuts_path)}")
    board_outline = parse_board_outline(edge_cuts_path)
    bounds = board_outline.bounds
    board_w = bounds[2] - bounds[0]
    board_h = bounds[3] - bounds[1]
    info(f"🔍 Parsing Edge_Cuts... {board_w:.1f} x {board_h:.1f} mm board")

    if board_w + x_off > config.machine.x_size or board_h + y_off > config.machine.y_size:
        error(
            f"Board ({board_w:.1f}x{board_h:.1f}mm) + offset ({x_off},{y_off}) "
            f"exceeds machine size ({config.machine.x_size}x{config.machine.y_size}mm)"
        )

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
                board_w = bounds[2] - bounds[0]
                board_h = bounds[3] - bounds[1]
                info(f"  Rotated board: {board_w:.1f} x {board_h:.1f} mm")
            elif transform[0] == "panelize":
                nx, ny = _parse_panel_spec(transform[1])
                gap = config.cam.panel_gap
                board_outline, copper, all_holes = panelize_all(
                    board_outline, copper, all_holes, nx, ny, gap,
                )
                bounds = board_outline.bounds
                board_w = bounds[2] - bounds[0]
                board_h = bounds[3] - bounds[1]
                info(f"  Panel: {board_w:.1f} x {board_h:.1f} mm ({nx}x{ny}, gap={gap}mm)")

        if board_w + x_off > config.machine.x_size or board_h + y_off > config.machine.y_size:
            error(
                f"Transformed board ({board_w:.1f}x{board_h:.1f}mm) + offset ({x_off},{y_off}) "
                f"exceeds machine size ({config.machine.x_size}x{config.machine.y_size}mm)"
            )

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
    gcode = generate_gcode(contours, all_holes, config, x_off, y_off)
    n_lines = gcode.count("\n") + 1

    info(f"📝 Writing {os.path.basename(output_path)}... {n_lines} lines")
    with open(output_path, "w") as f:
        f.write(gcode)

    # Thumbnails (must happen after GCode is written, since it re-parses the file)
    info("🖼️  Generating thumbnails...")
    thumb_block = generate_thumbnails(output_path, config)
    with open(output_path, "r") as f:
        original = f.read()
    with open(output_path, "w") as f:
        f.write(thumb_block)
        f.write(original)

    # Time estimate
    est = estimate_job_time(contours, all_holes, config)
    hours = int(est // 3600)
    minutes = int((est % 3600) // 60)
    seconds = int(est % 60)
    if hours > 0:
        info(f"⏱️  Estimated job time: {hours}h {minutes}m {seconds}s")
    else:
        info(f"⏱️  Estimated job time: {minutes}m {seconds}s")

    # Debug image
    if debug_path:
        info("🖼️  Generating debug image from GCode...")
        generate_debug_image(output_path, debug_path, config)
        info(f"🖼️  Saved {debug_path}")

    info("✅ Done!")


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
