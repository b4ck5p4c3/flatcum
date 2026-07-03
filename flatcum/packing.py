"""Greedy shelf packing for arranging multiple designs on the machine bed.

Given each design's bounding box, arrange them into rows (shelves) separated by
``gap`` and pick the arrangement that best matches the requested objective:

- ``x``      → minimize total width used
- ``y``      → minimize total height used
- ``square`` → make the combined bounding box as close to square as possible

Designs whose orientation is not pinned (``allow_rotate=True``) may be rotated
90 degrees (width/height swapped) if it helps. This is a heuristic packer, not an
optimal one — which is plenty for the handful of small PCBs typical here.
"""

_EPS = 1e-6


def _pack_with_width(items, w_budget: float, gap: float):
    """Shelf-pack ``items`` into rows no wider than ``w_budget``.

    ``items`` is a list of ``(idx, w, h, allow_rotate)`` in placement order.
    Returns ``(placements, total_w, total_h)`` where ``placements[idx] = (x, y, rotated)``,
    or ``None`` if some item cannot fit the width budget in any orientation.
    """
    placements: dict[int, tuple[float, float, bool]] = {}
    cursor_x = 0.0
    row_y = 0.0
    row_h = 0.0
    total_w = 0.0

    for idx, w, h, rot in items:
        # Candidate orientations that fit the width budget at all.
        cands = [(w, h, False)]
        if rot:
            cands.append((h, w, True))
        cands = [c for c in cands if c[0] <= w_budget + _EPS]
        if not cands:
            return None

        fits = [c for c in cands if cursor_x + c[0] <= w_budget + _EPS]
        if not fits:
            # Nothing fits the current row (cursor_x > 0 here) — start a new row.
            row_y += row_h + gap
            cursor_x = 0.0
            row_h = 0.0
            fits = cands  # every candidate fits at x=0 since c[0] <= budget

        iw, ih, rotated = min(fits, key=lambda c: c[1])  # least row-height growth
        placements[idx] = (cursor_x, row_y, rotated)
        total_w = max(total_w, cursor_x + iw)
        cursor_x += iw + gap
        row_h = max(row_h, ih)

    total_h = row_y + row_h
    return placements, total_w, total_h


def _score(objective: str, bw: float, bh: float):
    """Lower is better. Second element is a tie-breaker."""
    if objective == "x":
        return (bw, bh)
    if objective == "y":
        return (bh, bw)
    # square
    return (abs(bw - bh), max(bw, bh))


def pack_designs(
    sizes: list[tuple[float, float]],
    allow_rotate: list[bool],
    bed_w: float,
    bed_h: float,
    gap: float,
    objective: str,
) -> list[tuple[float, float, bool]] | None:
    """Arrange designs on a ``bed_w`` x ``bed_h`` bed.

    Returns a list (parallel to ``sizes``) of ``(dx, dy, rotated)`` placements, or
    ``None`` if no arrangement fits the bed.
    """
    n = len(sizes)
    if n == 0:
        return []

    # Sort by largest dimension first (standard shelf-packing heuristic).
    order = sorted(range(n), key=lambda i: -max(sizes[i]))
    items = [(i, sizes[i][0], sizes[i][1], allow_rotate[i]) for i in order]

    # Lower bound: the width budget must be at least the narrowest orientation of the
    # widest item, else that item never fits.
    def min_width(i: int) -> float:
        w, h = sizes[i]
        return min(w, h) if allow_rotate[i] else w

    w_lo = max((min_width(i) for i in range(n)), default=0.0)

    # Candidate width budgets: single-item widths and cumulative sums (the points where
    # the number of items per row changes), plus the full bed width.
    widths = [max(sizes[i]) for i in range(n)]
    cands: set[float] = {bed_w}
    running = 0.0
    for k, val in enumerate(sorted(widths, reverse=True)):
        running += val + (gap if k > 0 else 0.0)
        cands.add(running)
    cands.update(widths)

    best = None
    best_score = None
    for w_budget in sorted(cands):
        if w_budget < w_lo - _EPS or w_budget > bed_w + _EPS:
            continue
        result = _pack_with_width(items, w_budget, gap)
        if result is None:
            continue
        placements, bw, bh = result
        if bw > bed_w + _EPS or bh > bed_h + _EPS:
            continue
        score = _score(objective, bw, bh)
        if best_score is None or score < best_score:
            best_score = score
            best = placements

    if best is None:
        return None

    return [best[i] for i in range(n)]
