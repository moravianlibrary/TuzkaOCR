from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
import cv2
import numpy as np

from .reading_order import order_page, reorder_page

_GUTTER_SUPPORT = 4
_NMS_KERNEL = np.ones((5, 1), np.uint8)
_BOX_WEIGHT = float(np.float32(1.0 / 9.0))
MARK_LOW = 0.05
MARK_PEAK = 0.05
MARK_END = 0.20
MARK_MAX_WIDTH = 3.0
MARK_HEIGHT = (0.5, 2.5)
MARK_ZONE = 0.6
MARK_BAND = 0.12


@dataclass
class TextLine:
    baseline: List[Tuple[int, int]]
    polygon: List[Tuple[int, int]]
    heights: Tuple[float, float]
    large: bool = False
    mark: float = 0.0


@dataclass
class Region:
    lines: List[TextLine] = field(default_factory=list)
    polygon: List[Tuple[int, int]] = field(default_factory=list)


def _resample_baseline(xs: np.ndarray, ys: np.ndarray, max_pts: int = 10):
    if xs.size == 0:
        return None
    order = np.lexsort((ys, xs))
    xs, ys = xs[order], ys[order]
    bounds = np.concatenate(([0], np.flatnonzero(np.diff(xs)) + 1, [xs.size]))
    starts, counts = bounds[:-1], np.diff(bounds)
    ux = xs[starts]
    uy = (ys[starts + (counts - 1) // 2] + ys[starts + counts // 2]) / 2.0
    n = ux.size
    if n < 2:
        return None
    k = max(2, min(max_pts, n // 10))
    sel = np.linspace(0, n - 1, k).astype(int)
    return [(int(ux[s]), int(round(uy[s]))) for s in sel]


def _sample_heights_from_xy(ys: np.ndarray, xs: np.ndarray, asc_map: np.ndarray, desc_map: np.ndarray, percentile: float=70.0) -> Tuple[float, float]:
    if xs.size == 0:
        return (10.0, 5.0)
    ascs = np.maximum(asc_map[ys, xs], 0)
    descs = np.maximum(desc_map[ys, xs], 0)
    return (float(np.percentile(ascs, percentile)), float(np.percentile(descs, percentile)))


def _baseline_to_polygon_normal(points, asc, desc, min_asc=1.0, min_desc=1.0):
    asc = max(float(asc), min_asc)
    desc = max(float(desc), min_desc)
    if len(points) < 2:
        x, y = points[0]
        return [(x - 2, y - int(asc)), (x + 2, y - int(asc)), (x + 2, y + int(desc)), (x - 2, y + int(desc))]
    pts = np.asarray(points, dtype=np.float32)
    diffs = np.diff(pts, axis=0)
    diffs = np.vstack([diffs, diffs[-1:]])
    angles = np.pi / 2 + np.arctan2(diffs[:, 1], diffs[:, 0])
    up = pts.copy()
    up[:, 0] -= np.cos(angles) * asc
    up[:, 1] -= np.sin(angles) * asc
    down = pts.copy()
    down[:, 0] += np.cos(angles) * desc
    down[:, 1] += np.sin(angles) * desc
    poly = np.vstack([up, down[::-1]])
    return [(int(round(x)), int(round(y))) for x, y in poly]


def _region_hull(lines):
    pts = []
    for ln in lines:
        pts.extend(ln.polygon)
    if len(pts) < 3:
        return pts
    arr = np.array(pts, dtype=np.float32)
    hull = cv2.convexHull(arr)
    return [(int(p[0][0]), int(p[0][1])) for p in hull]


def _line_center_y(ln: TextLine) -> float:
    ys = [p[1] for p in ln.baseline]
    return float(np.mean(ys)) if ys else 0.0


def _line_x_range(ln: TextLine) -> Tuple[int, int]:
    xs = [p[0] for p in ln.baseline]
    return (min(xs), max(xs)) if xs else (0, 0)


def _height_and_peak_maps(maps: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    asc_map = cv2.dilate(np.ascontiguousarray(maps[:, :, 0]), _NMS_KERNEL)
    desc_map = cv2.dilate(np.ascontiguousarray(maps[:, :, 1]), _NMS_KERNEL)
    base = cv2.boxFilter(np.ascontiguousarray(maps[:, :, 2], dtype=np.float32), cv2.CV_64F, (3, 3),
                         normalize=False, borderType=cv2.BORDER_REFLECT)
    base = (base * _BOX_WEIGHT).astype(np.float32)
    dil = cv2.dilate(base, _NMS_KERNEL)
    return asc_map, desc_map, base * (base >= dil - 1e-6)


def _extract_lines(maps: np.ndarray, threshold: float = 0.25,
                   endpoint_weight: float = 1.0,
                   vertical_connection_range: int = 3) -> List[TextLine]:
    H, W = maps.shape[:2]
    asc_map, desc_map, nms = _height_and_peak_maps(maps)
    binary = ((nms - endpoint_weight * maps[:, :, 3]) > threshold).astype(np.uint8)
    if int(binary.sum()) == 0:
        return []

    structure = np.ones((vertical_connection_range, 3), np.uint8)
    dilated = cv2.dilate(binary, structure, iterations=1)
    num, labels = cv2.connectedComponents(dilated, connectivity=8)
    all_ys, all_xs = np.nonzero(binary)
    point_labels = labels[all_ys, all_xs]
    order = np.argsort(point_labels, kind="stable")
    all_ys, all_xs = all_ys[order], all_xs[order]
    cuts = np.flatnonzero(np.diff(point_labels[order])) + 1

    lines: List[TextLine] = []
    for ys, xs in zip(np.split(all_ys, cuts), np.split(all_xs, cuts)):
        if xs.size <= 5:
            continue
        baseline = _resample_baseline(xs, ys)
        if baseline is None or (baseline[-1][0] - baseline[0][0]) < 5:
            continue
        baseline[0] = (max(0, baseline[0][0] - 2), baseline[0][1])
        baseline[-1] = (min(W - 1, baseline[-1][0] + 2), baseline[-1][1])
        asc, desc = _sample_heights_from_xy(ys, xs, asc_map, desc_map, percentile=50.0)
        polygon = _baseline_to_polygon_normal(baseline, asc, desc, min_asc=1.0, min_desc=1.0)
        lines.append(TextLine(
            baseline=[(int(x), int(y)) for x, y in baseline],
            polygon=[(int(x), int(y)) for x, y in polygon],
            heights=(float(asc), float(desc)),
        ))
    return lines


def _short_mark_candidates(maps: np.ndarray, lines: List[TextLine],
                           low: float = MARK_LOW) -> List[Tuple[TextLine, dict]]:
    H, W = maps.shape[:2]
    asc_map, desc_map, nms = _height_and_peak_maps(maps)
    end_map = maps[:, :, 3]
    weak = (nms > low).astype(np.uint8)
    heights = [max(1.0, ln.heights[0] + ln.heights[1]) for ln in lines]
    median_h = float(np.median(heights)) if heights else 12.0
    taken = np.zeros((H, W), np.uint8)
    for ln in lines:
        cv2.fillPoly(taken, [np.asarray(ln.polygon, np.int32)], 1)
    reach = max(3, int(round(median_h))) | 1
    taken = cv2.dilate(taken, np.ones((3, reach), np.uint8))
    weak[taken > 0] = 0
    if int(weak.sum()) == 0:
        return []
    num, labels = cv2.connectedComponents(cv2.dilate(weak, np.ones((3, 3), np.uint8)), connectivity=8)
    all_ys, all_xs = np.nonzero(weak)
    point_labels = labels[all_ys, all_xs]
    order = np.argsort(point_labels, kind="stable")
    all_ys, all_xs = all_ys[order], all_xs[order]
    cuts = np.flatnonzero(np.diff(point_labels[order])) + 1
    out = []
    for ys, xs in zip(np.split(all_ys, cuts), np.split(all_xs, cuts)):
        vals = nms[ys, xs]
        k = int(np.argmax(vals))
        peak, py, px = float(vals[k]), int(ys[k]), int(xs[k])
        asc = float(np.median(np.maximum(asc_map[ys, xs], 0)))
        desc = float(np.median(np.maximum(desc_map[ys, xs], 0)))
        h = max(1.0, asc + desc)
        x0, x1 = int(xs.min()), int(xs.max())
        if x1 - x0 + 1 > MARK_MAX_WIDTH * h + 4:
            continue
        r = max(3, int(round(0.5 * h)))
        y0, y1 = max(0, py - 2), min(H, py + 3)
        left = float(end_map[y0:y1, max(0, x0 - r):px + 1].max())
        right = float(end_map[y0:y1, px:min(W, x1 + r + 1)].max())
        core = vals >= 0.5 * peak
        bx0, bx1 = int(xs[core].min()) - 1, int(xs[core].max()) + 1
        if bx1 - bx0 < 3:
            bx0, bx1 = bx0 - 1, bx1 + 1
        bx0, bx1 = max(0, bx0), min(W - 1, bx1)
        by = int(round(float(np.median(ys[core]))))
        baseline = [(bx0, by), (bx1, by)]
        polygon = _baseline_to_polygon_normal(baseline, asc, desc, min_asc=1.0, min_desc=1.0)
        line = TextLine(baseline=baseline, polygon=[(int(x), int(y)) for x, y in polygon],
                        heights=(asc, desc), mark=peak)
        out.append((line, {"peak": peak, "left": left, "right": right, "width": x1 - x0 + 1,
                           "height": h, "median_height": median_h}))
    return out


def _extract_short_marks(maps: np.ndarray, lines: List[TextLine]) -> List[TextLine]:
    if not lines:
        return []
    page_h = maps.shape[0]
    ys = [_line_center_y(ln) for ln in lines]
    top, bottom = min(ys), max(ys)
    out = []
    for line, f in _short_mark_candidates(maps, lines):
        rel = f["height"] / f["median_height"]
        y = line.baseline[0][1]
        reach = MARK_ZONE * f["median_height"]
        in_zone = (y <= top + reach or y >= bottom - reach
                   or y < MARK_BAND * page_h or y > (1.0 - MARK_BAND) * page_h)
        if (in_zone and f["peak"] >= MARK_PEAK and min(f["left"], f["right"]) >= MARK_END
                and MARK_HEIGHT[0] <= rel <= MARK_HEIGHT[1]):
            out.append(line)
    return out


def _merge_line_fragments(lines: List[TextLine], sep_map: np.ndarray,
                          gap_factor: float = 1.5, sep_gate: float = 0.2) -> List[TextLine]:
    n = len(lines)
    if n < 2:
        return lines
    H, W = sep_map.shape
    it = []
    for ln in lines:
        xs = [p[0] for p in ln.baseline]
        ys = [p[1] for p in ln.baseline]
        it.append({"ln": ln, "x0": min(xs), "x1": max(xs), "cy": float(np.mean(ys)),
                   "h": max(1.0, ln.heights[0] + ln.heights[1])})

    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    order = sorted(range(n), key=lambda i: (it[i]["cy"], it[i]["x0"]))
    for ii in range(n):
        i = order[ii]
        for jj in range(ii + 1, n):
            j = order[jj]
            a, b = it[i], it[j]
            if b["cy"] - a["cy"] > max(a["h"], b["h"]):
                break
            h = 0.5 * (a["h"] + b["h"])
            if abs(a["cy"] - b["cy"]) > 0.6 * h:
                continue
            lo, hi = (a, b) if a["x0"] <= b["x0"] else (b, a)
            gap = hi["x0"] - lo["x1"]
            if gap < -0.5 * h or gap > gap_factor * h:
                continue
            gx0, gx1 = int(min(lo["x1"], hi["x0"])), int(max(lo["x1"], hi["x0"]) + 1)
            cy = int(0.5 * (a["cy"] + b["cy"]))
            ry0, ry1 = max(0, cy - int(0.5 * h)), min(H, cy + int(0.5 * h) + 1)
            gx0, gx1 = max(0, gx0), min(W, gx1)
            if gx1 > gx0 and ry1 > ry0 and float(sep_map[ry0:ry1, gx0:gx1].max()) > sep_gate:
                continue
            parent[find(i)] = find(j)

    groups: dict = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(it[i])

    out: List[TextLine] = []
    for grp in groups.values():
        if len(grp) == 1:
            out.append(grp[0]["ln"])
            continue
        pts = [p for g in grp for p in g["ln"].baseline]
        xs = np.array([p[0] for p in pts]); ys = np.array([p[1] for p in pts])
        bl = _resample_baseline(xs, ys)
        if bl is None:
            out.append(max(grp, key=lambda g: g["x1"] - g["x0"])["ln"])
            continue
        asc = float(np.mean([g["ln"].heights[0] for g in grp]))
        desc = float(np.mean([g["ln"].heights[1] for g in grp]))
        poly = _baseline_to_polygon_normal(bl, asc, desc, min_asc=1.0, min_desc=1.0)
        out.append(TextLine(baseline=[(int(x), int(y)) for x, y in bl],
                            polygon=[(int(x), int(y)) for x, y in poly],
                            heights=(asc, desc)))
    return out


def _separator_penalty(baseline: List[Tuple[int, int]], shift: float,
                       x1: int, x2: int, sep_map: np.ndarray) -> float:
    H, W = sep_map.shape
    pts = np.array(baseline, dtype=np.int32).copy()
    pts[:, 1] = np.clip(pts[:, 1] + int(round(shift)), 0, H - 1)
    x_min = max(0, min(int(pts[:, 0].min()), int(x1)) - 2)
    x_max = min(W, max(int(pts[:, 0].max()), int(x2)) + 2)
    y_min = max(0, int(pts[:, 1].min()) - 1)
    y_max = min(H, int(pts[:, 1].max()) + 2)
    if x_max - x_min < 2 or y_max - y_min < 2:
        return 0.0
    crop = sep_map[y_min:y_max, x_min:x_max]
    mask = np.zeros_like(crop, dtype=np.uint8)
    local = pts.copy()
    local[:, 0] -= x_min
    local[:, 1] -= y_min
    for k in range(len(local) - 1):
        cv2.line(mask, (int(local[k][0]), int(local[k][1])),
                 (int(local[k + 1][0]), int(local[k + 1][1])), color=1, thickness=3)
    xs0 = max(0, int(x1) - x_min)
    xs1 = min(mask.shape[1], int(x2) - x_min)
    if xs1 <= xs0:
        return 0.0
    val = float((mask[:, xs0:xs1] * crop[:, xs0:xs1]).sum())
    return val / max(1.0, float(x2 - x1))


def _pair_penalty(li: TextLine, lj: TextLine, sep_map: np.ndarray) -> float:
    bi = np.asarray(li.baseline, dtype=float)
    bj = np.asarray(lj.baseline, dtype=float)
    x1 = max(bi[:, 0].min(), bj[:, 0].min())
    x2 = min(bi[:, 0].max(), bj[:, 0].max())
    if x2 - x1 <= 5:
        return 1.0
    if bi[:, 1].mean() < bj[:, 1].mean():
        p1 = _separator_penalty(li.baseline, +li.heights[1], x1, x2, sep_map)
        p2 = _separator_penalty(lj.baseline, -lj.heights[0], x1, x2, sep_map)
    else:
        p1 = _separator_penalty(li.baseline, -li.heights[0], x1, x2, sep_map)
        p2 = _separator_penalty(lj.baseline, +lj.heights[1], x1, x2, sep_map)
    return max(p1, p2)


def _cluster_regions(lines: List[TextLine], sep_map: np.ndarray,
                     paragraph_threshold: float = 0.25) -> List[List[TextLine]]:
    n = len(lines)
    if n == 0:
        return []
    if n == 1:
        return [list(lines)]
    sorted_lines = sorted(lines, key=_line_center_y)
    cys = [_line_center_y(ln) for ln in sorted_lines]
    xr = [_line_x_range(ln) for ln in sorted_lines]
    tot_h = [max(1.0, ln.heights[0] + ln.heights[1]) for ln in sorted_lines]
    median_h = float(np.median(tot_h))
    max_vgap = 3.0 * median_h

    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for i in range(n):
        xi0, xi1 = xr[i]
        cyi = cys[i]
        for j in range(i + 1, n):
            if cys[j] - cyi > max_vgap:
                break
            xj0, xj1 = xr[j]
            if min(xi1, xj1) - max(xi0, xj0) <= 5:
                continue
            if _pair_penalty(sorted_lines[i], sorted_lines[j], sep_map) < paragraph_threshold:
                union(i, j)

    groups: dict = defaultdict(list)
    for i, ln in enumerate(sorted_lines):
        groups[find(i)].append(ln)
    return list(groups.values())


def _column_order(group: List[TextLine]) -> Optional[List[TextLine]]:
    if len(group) < 6:
        return None
    xr = {id(ln): _line_x_range(ln) for ln in group}
    x0 = min(r[0] for r in xr.values()); x1 = max(r[1] for r in xr.values())
    W = x1 - x0
    if W < 40:
        return None
    heights = [max(1.0, ln.heights[0] + ln.heights[1]) for ln in group]
    median_h = float(np.median(heights))
    spanning = {id(ln) for ln in group if (xr[id(ln)][1] - xr[id(ln)][0]) > 0.7 * W}
    narrow = [ln for ln in group if id(ln) not in spanning]
    if len(narrow) < 6:
        return None

    ys = sorted((min(p[1] for p in ln.baseline), max(p[1] for p in ln.baseline), id(ln))
                for ln in narrow)
    overlapping = set()
    for a in range(len(ys)):
        for b in range(a + 1, len(ys)):
            if ys[b][0] > ys[a][1]:
                break
            overlapping.add(ys[a][2]); overlapping.add(ys[b][2])
    if len(overlapping) < 0.6 * len(narrow):
        return None

    centers = sorted((0.5 * (xr[id(ln)][0] + xr[id(ln)][1]), id(ln)) for ln in narrow)
    gap_thr = max(1.5 * median_h, 0.08 * W)
    clusters = [[centers[0]]]
    for c in centers[1:]:
        if c[0] - clusters[-1][-1][0] > gap_thr:
            clusters.append([])
        clusters[-1].append(c)
    clusters = [c for c in clusters if len(c) >= max(3, 0.15 * len(narrow))]
    if len(clusters) < 2:
        return None
    col_idx = {lid: ci for ci, cl in enumerate(clusters) for _, lid in cl}
    if len(col_idx) < 0.8 * len(narrow):
        return None
    spans = []
    for cl in clusters:
        lids = [lid for _, lid in cl]
        spans.append((min(xr[l][0] for l in lids), max(xr[l][1] for l in lids)))
    for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
        inter = max(0, min(a1, b1) - max(b0, a0))
        if inter > 0.4 * max(1, min(a1 - a0, b1 - b0)):
            return None

    def col_of(ln):
        lid = id(ln)
        if lid in col_idx:
            return col_idx[lid]
        c = 0.5 * (xr[lid][0] + xr[lid][1])
        return min(range(len(clusters)),
                   key=lambda ci: abs(np.mean([x for x, _ in clusters[ci]]) - c))

    ordered_y = sorted(group, key=_line_center_y)
    band = 0
    key = {}
    for ln in ordered_y:
        if id(ln) in spanning:
            band += 1
            key[id(ln)] = (band, -1, _line_center_y(ln))
            band += 1
        else:
            key[id(ln)] = (band, col_of(ln), _line_center_y(ln))
    return sorted(group, key=lambda ln: key[id(ln)])


def _assemble_regions(line_groups: List[List[TextLine]],
                      column_split: bool = False) -> List[Region]:
    regions = []
    for group in line_groups:
        if not group:
            continue
        ordered = (_column_order(group) if column_split else None) \
            or sorted(group, key=_line_center_y)
        regions.append(Region(lines=ordered, polygon=_region_hull(ordered)))
    return regions


def _split_bridged_columns(region: Region, sep_map: np.ndarray,
                           min_side_lines: int = 3,
                           max_bridge_frac: float = 0.25) -> List[Region]:
    lines = region.lines
    H, W = sep_map.shape
    if len(lines) < 2 * min_side_lines:
        return [region]
    x0s = [min(x for x, _ in ln.baseline) for ln in lines]
    x1s = [max(x for x, _ in ln.baseline) for ln in lines]
    ys = [y for ln in lines for _, y in ln.baseline]
    xmin, xmax = min(x0s), max(x1s)
    ymin, ymax = min(ys), max(ys)
    width = xmax - xmin
    if width < 0.55 * W or width < 2:
        return [region]

    y0, y1 = max(0, ymin), min(H, ymax + 1)
    cx0, cx1 = max(0, xmin), min(W, xmax + 1)
    if y1 - y0 < 2 or cx1 - cx0 < 4:
        return [region]
    prof = sep_map[y0:y1, cx0:cx1].sum(axis=0)
    lo, hi = int(0.25 * prof.size), int(0.75 * prof.size)
    if hi - lo < 2:
        return [region]
    gi = lo + int(np.argmax(prof[lo:hi]))
    peak = float(prof[gi])
    med = float(np.median(prof)) + 1e-6
    col_h = y1 - y0
    if peak < 0.12 * col_h or peak < 4.0 * med:
        return [region]
    g = cx0 + gi

    margin = 0.02 * width
    left, right, bridge = [], [], []
    for ln, a, b in zip(lines, x0s, x1s):
        if b <= g + margin:
            left.append(ln)
        elif a >= g - margin:
            right.append(ln)
        else:
            bridge.append(ln)
    if (len(left) < min_side_lines or len(right) < min_side_lines
            or len(bridge) > max_bridge_frac * len(lines)):
        return [region]

    out = []
    for grp in (left, right, bridge):
        if grp:
            ordered = sorted(grp, key=_line_center_y)
            out.append(Region(lines=ordered, polygon=_region_hull(ordered)))
    return out


def _gutter_maps(page_gray: np.ndarray, sep_map: np.ndarray, line_h: float):
    gray = page_gray if page_gray.dtype == np.uint8 else np.clip(page_gray, 0, 255).astype(np.uint8)
    dark = cv2.adaptiveThreshold(gray, 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(3, int(round(2.5 * line_h)))))
    printed = cv2.morphologyEx(dark, cv2.MORPH_OPEN, kernel) > 0
    sep_rules = cv2.morphologyEx((sep_map > 0.3).astype(np.uint8), cv2.MORPH_OPEN, kernel) > 0
    return printed | sep_rules, (dark > 0) & ~printed, printed


def _cut_line(ln: TextLine, x_start=None, x_end=None) -> TextLine:
    bl = np.asarray(ln.baseline, float)
    lo = bl[0, 0] if x_start is None else x_start
    hi = bl[-1, 0] if x_end is None else x_end
    pts = [(lo, float(np.interp(lo, bl[:, 0], bl[:, 1])))]
    pts += [(x, y) for x, y in bl if lo < x < hi]
    pts += [(hi, float(np.interp(hi, bl[:, 0], bl[:, 1])))]
    pts = [(int(round(x)), int(round(y))) for x, y in pts]
    poly = _baseline_to_polygon_normal(pts, ln.heights[0], ln.heights[1])
    return TextLine(baseline=pts, polygon=[(int(x), int(y)) for x, y in poly], heights=ln.heights)


def _gutter_cut_pass(lines: List[TextLine], maps: np.ndarray, page_gray: np.ndarray,
                     state: dict) -> Tuple[List[TextLine], int]:
    n = len(lines)
    H, W = maps.shape[:2]
    if n < 2 * _GUTTER_SUPPORT + 1:
        return lines, 0
    x0 = np.array([min(p[0] for p in ln.baseline) for ln in lines], float)
    x1 = np.array([max(p[0] for p in ln.baseline) for ln in lines], float)
    cy = np.array([np.mean([p[1] for p in ln.baseline]) for ln in lines], float)
    hs = np.array([max(1.0, ln.heights[0] + ln.heights[1]) for ln in lines], float)
    lh = float(np.median(hs))
    long_enough = (x1 - x0) >= 6.0 * lh
    if int(long_enough.sum()) < 2 * _GUTTER_SUPPORT:
        return lines, 0
    end_map = maps[:, :, 3]
    out: List[TextLine] = []
    n_cuts = 0
    for i, ln in enumerate(lines):
        if x1[i] - x0[i] < 3.0 * lh or hs[i] > 1.5 * lh:
            out.append(ln)
            continue
        near = long_enough & (np.abs(cy - cy[i]) <= 10.0 * lh)
        near[i] = False
        inside = near & (x1 > x0[i] + 1.5 * lh) & (x1 < x1[i] - 1.5 * lh)
        ends = np.sort(x1[inside])
        gutters = []
        k = 0
        while k < len(ends):
            m = k
            while m + 1 < len(ends) and ends[m + 1] - ends[k] <= 0.8 * lh:
                m += 1
            if m - k + 1 >= _GUTTER_SUPPORT:
                e = float(np.median(ends[k:m + 1]))
                left = inside & (np.abs(x1 - e) <= 0.8 * lh)
                right = near & (x0 >= e - 0.5 * lh) & (x0 <= e + 1.5 * lh)
                if int(right.sum()) >= _GUTTER_SUPPORT:
                    gutters.append((e, float(np.median(x0[right])), left, right))
            k = m + 1
        if not gutters:
            out.append(ln)
            continue
        if "rule" not in state:
            state["rule"], state["ink"], state["printed"] = _gutter_maps(
                page_gray, np.maximum(maps[:, :, 4], 0), lh)
        rule, ink, printed = state["rule"], state["ink"], state["printed"]
        b0 = int(max(0, np.floor(cy[i] - ln.heights[0])))
        b1 = int(min(H, np.ceil(cy[i] + ln.heights[1]) + 1))
        cuts = []
        for e, s, left, right in gutters:
            support = left | right
            a = int(max(0, np.floor(min(e, s) - 0.5 * lh)))
            b = int(min(W, np.ceil(max(e, s) + 0.5 * lh) + 1))
            y0 = int(max(0, cy[support].min() - lh))
            y1 = int(min(H, cy[support].max() + 1))
            if b - a < 1 or y1 - y0 < 1 or b1 <= b0:
                continue
            tall = rule[y0:y1, a:b]
            cover = (tall | np.roll(tall, 1, axis=1) | np.roll(tall, -1, axis=1)).mean(axis=0)
            gi = int(np.argmax(cover))
            if cover[gi] < 0.5:
                continue
            thick = printed[y0:y1, a:b].mean(axis=0) >= 0.25
            seed = [j for j in (gi, gi - 1, gi + 1) if 0 <= j < len(thick) and thick[j]]
            lo = hi = seed[0] if seed else gi
            while lo > 0 and thick[lo - 1]:
                lo -= 1
            while hi + 1 < len(thick) and thick[hi + 1]:
                hi += 1
            if seed and hi - lo + 1 > max(3, 0.5 * lh):
                continue
            g = a + gi
            if g - x0[i] < 1.5 * lh or x1[i] - g < 1.5 * lh:
                continue
            by_rule = float(rule[b0:b1, max(0, g - 1):g + 2].any(axis=1).mean()) >= 0.5
            if not by_rule:
                lo = int(max(0, g - round(0.5 * lh)))
                hi = int(min(W, g + round(0.5 * lh) + 1))
                in_grid = bool((np.abs(cy[left] - cy[i]) <= 1.6 * lh).any()
                               and (np.abs(cy[right] - cy[i]) <= 1.6 * lh).any())
                centred = bool(x0[i] > np.median(x0[left]) + 2.5 * lh
                               and x1[i] < np.median(x1[right]) - 2.5 * lh)
                across = ((x0 < g - 1.5 * lh) & (x1 > g + 1.5 * lh)
                          & (np.abs(cy - cy[i]) <= 1.6 * lh) & (np.abs(cy - cy[i]) > 0.3 * lh))
                if (hs[i] > 1.3 * lh or not in_grid or centred or bool(across.any())
                        or float(end_map[b0:b1, lo:hi].max()) < 0.2):
                    continue
            row = ink[b0:b1].any(axis=0)
            w0 = max(0, g - int(lh))
            li = np.flatnonzero(row[w0:g])
            ri = np.flatnonzero(row[g + 1:g + 1 + int(lh)])
            x_end = int(w0 + li[-1] + 1) if li.size else g
            x_start = int(g + ri[0]) if ri.size else g
            cuts.append((g, x_end, max(x_start, x_end + 1)))
        if not cuts:
            out.append(ln)
            continue
        cuts.sort()
        start = None
        for _, x_end, x_start in cuts:
            out.append(_cut_line(ln, x_start=start, x_end=x_end))
            start = x_start
        out.append(_cut_line(ln, x_start=start))
        n_cuts += len(cuts)
    return out, n_cuts


def _cut_lines_at_gutters(lines: List[TextLine], maps: np.ndarray,
                          page_gray: np.ndarray = None) -> List[TextLine]:
    if page_gray is None or page_gray.shape[:2] != maps.shape[:2]:
        return lines
    state: dict = {}
    for _ in range(6):
        lines, n_cuts = _gutter_cut_pass(lines, maps, page_gray, state)
        if not n_cuts:
            break
    return lines


def _split_bridge_runs(parts: List[Region], line_h: float) -> List[Region]:
    if len(parts) != 3:
        return parts
    bridge = sorted(parts[2].lines, key=_line_center_y)
    runs = [[bridge[0]]]
    for ln in bridge[1:]:
        if _line_center_y(ln) - _line_center_y(runs[-1][-1]) > 3.0 * line_h:
            runs.append([])
        runs[-1].append(ln)
    if len(runs) == 1:
        return parts
    return parts[:2] + [Region(lines=r, polygon=_region_hull(r)) for r in runs]


def _region_bbox(r: Region) -> Tuple[int, int, int, int]:
    pts = r.polygon if r.polygon else [p for ln in r.lines for p in ln.polygon]
    if not pts:
        return (0, 0, 0, 0)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _order_regions(regions: List[Region]) -> List[Region]:
    if not regions:
        return []
    bboxes = [_region_bbox(r) for r in regions]
    order = sorted(range(len(regions)), key=lambda i: bboxes[i][1])
    bands: List[List[int]] = []
    for i in order:
        y0, y1 = bboxes[i][1], bboxes[i][3]
        placed = False
        for band in bands:
            by0 = min(bboxes[k][1] for k in band)
            by1 = max(bboxes[k][3] for k in band)
            ov = min(y1, by1) - max(y0, by0)
            if ov > 0.5 * max(1, min(y1 - y0, by1 - by0)):
                band.append(i)
                placed = True
                break
        if not placed:
            bands.append([i])
    out = []
    for band in bands:
        widths = sorted(bboxes[i][2] - bboxes[i][0] for i in band)
        med_w = max(1.0, widths[len(widths) // 2])
        col_of = {}
        col = 0
        prev = None
        for i in sorted(band, key=lambda i: (bboxes[i][0] + bboxes[i][2]) / 2.0):
            c = (bboxes[i][0] + bboxes[i][2]) / 2.0
            if prev is not None and c - prev > 0.5 * med_w:
                col += 1
            col_of[i] = col
            prev = c
        band.sort(key=lambda i: (col_of[i], bboxes[i][1]))
        for i in band:
            out.append(regions[i])
    return out


def order_page_regions(regions: List[Region], sep_map: np.ndarray, page_gray: np.ndarray = None,
                       reading_order: str = "basic") -> List[Region]:
    if reading_order == "columns":
        return order_page(regions, sep_map, page_gray)
    return _order_regions(regions)


def maps_to_regions(maps: np.ndarray, page_gray: np.ndarray = None,
                    column_split: bool = False, reading_order: str = "basic") -> List[Region]:
    lines = _extract_lines(maps)
    if not lines:
        return []
    sep_map = np.maximum(maps[:, :, 4], 0)
    lines = _merge_line_fragments(lines, sep_map)
    columns = reading_order == "columns"
    if columns:
        lines = _cut_lines_at_gutters(lines, maps, page_gray)
    groups = _cluster_regions(lines, sep_map)
    regions = _assemble_regions(groups, column_split=column_split)
    if columns:
        line_h = float(np.median([max(1.0, ln.heights[0] + ln.heights[1]) for ln in lines]))
        regions = [r2 for r in regions
                   for r2 in _split_bridge_runs(_split_bridged_columns(r, sep_map), line_h)]
    else:
        regions = [r2 for r in regions for r2 in _split_bridged_columns(r, sep_map)]
    return order_page_regions(regions, sep_map, page_gray, reading_order)


def add_short_marks(regions: List[Region], maps: np.ndarray, page_gray: np.ndarray = None,
                    reading_order: str = "basic") -> List[Region]:
    marks = _extract_short_marks(maps, [ln for r in regions for ln in r.lines])
    if not marks:
        return regions
    regions = regions + [Region(lines=[ln], polygon=_region_hull([ln])) for ln in marks]
    sep_map = np.maximum(maps[:, :, 4], 0)
    if reading_order == "columns":
        return reorder_page(regions, sep_map, page_gray)
    return _order_regions(regions)
