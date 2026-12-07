from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import Counter

import cv2
import numpy as np

from ..layout.reading_order import detect_rules

ROLE_NAMES = ("body", "heading", "header", "footer", "page_number", "other")
_PUNCT_END = ".!?:;\"»”’"
_HYPHENS = "-‐‑‒–—"
_QUOTES = "\"'«»“”„‟‘’"
_NON_BODY = {"heading", "header", "footer", "page_number"}
_EDGE_DEPTH = 4
_CROP_H, _CROP_W = 24, 384
_CROP_PAD = 0.25
_N_EDGE_VISUAL = 12


def _tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _role(role: str) -> str:
    return role if role in ROLE_NAMES[:-1] else "other"


def parse_alto(xml: str) -> tuple[tuple[int, int], list[dict], list[dict]]:
    root = ET.fromstring(xml.encode("utf-8"))
    tags = {}
    for element in root.iter():
        if _tag(element) == "StructureTag":
            tags[element.attrib.get("ID", "")] = element.attrib.get("LABEL", "body")
    page = next((element for element in root.iter() if _tag(element) == "Page"), None)
    if page is None:
        raise ValueError("ALTO has no Page element")
    size = (int(float(page.attrib["WIDTH"])), int(float(page.attrib["HEIGHT"])))
    blocks, lines = [], []
    for element in page.iter():
        if _tag(element) != "TextBlock":
            continue
        attrs = element.attrib
        index = len(blocks)
        members = []
        for line in element.iter():
            if _tag(line) != "TextLine":
                continue
            la = line.attrib
            refs = la.get("TAGREFS", "").split()
            words = [child.attrib.get("CONTENT", "") for child in line.iter() if _tag(child) == "String"]
            members.append(len(lines))
            lines.append({
                "rect": (float(la.get("HPOS", 0)), float(la.get("VPOS", 0)),
                         float(la.get("WIDTH", 0)), float(la.get("HEIGHT", 0))),
                "text": " ".join(words).strip(),
                "raw_role": tags.get(refs[0], "body") if refs else "body",
                "block": index,
                "line_id": la.get("ID", f"line-{len(lines)}"),
            })
        counts = Counter(lines[i]["raw_role"] for i in members)
        blocks.append({
            "role": counts.most_common(1)[0][0] if counts else "body",
            "hpos": float(attrs.get("HPOS", 0)),
            "vpos": float(attrs.get("VPOS", 0)),
            "width": float(attrs.get("WIDTH", 0)),
            "height": float(attrs.get("HEIGHT", 0)),
            "lines": members,
        })
    for line in lines:
        line["role"] = _role(line["raw_role"])
    return size, blocks, lines


def _column_bands(blocks: list[dict]) -> dict[int, int]:
    body = [i for i, block in enumerate(blocks) if block["role"] not in _NON_BODY]
    parent = {i: i for i in body}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for position, i in enumerate(body):
        left = blocks[i]["hpos"]
        right = left + blocks[i]["width"]
        for j in body[position + 1:]:
            other_left = blocks[j]["hpos"]
            other_right = other_left + blocks[j]["width"]
            if max(left, other_left) < min(right, other_right):
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[rb] = ra
    return {i: find(i) for i in body}


def _candidate_edges(blocks: list[dict], lines: list[dict], median_height: float):
    bits = {}

    def add(i, j, bit):
        if i < j:
            bits[(i, j)] = bits.get((i, j), 0) | bit

    for index in range(len(lines) - 1):
        add(index, index + 1, 1)
    nonempty = [(index, block["lines"]) for index, block in enumerate(blocks) if block["lines"]]
    by_block = dict(nonempty)
    for block_index, indices in nonempty:
        for next_block in range(block_index + 1, min(len(blocks), block_index + _EDGE_DEPTH + 1)):
            next_indices = by_block.get(next_block)
            if next_indices:
                add(indices[-1], next_indices[0], 2)
        block = blocks[block_index]
        left, right = block["hpos"], block["hpos"] + block["width"]
        bottom = block["vpos"] + block["height"]
        for next_block, next_indices in nonempty:
            if next_block <= block_index:
                continue
            other = blocks[next_block]
            top = other["vpos"]
            if top > bottom + 3.0 * median_height or top < bottom:
                continue
            other_left, other_right = other["hpos"], other["hpos"] + other["width"]
            if max(left, other_left) < min(right, other_right):
                add(indices[0], next_indices[0], 4)
    return sorted(bits), bits


def _text_features(text_i: str, text_j: str, median_height: float) -> list[float]:
    left = text_i.rstrip()
    right = text_j.lstrip()
    last = left[-1] if left else ""
    first = right[0] if right else ""
    first_token = right.split(maxsplit=1)[0] if right else ""
    letters_i = [c for c in left if c.isalpha()]
    letters_j = [c for c in right if c.isalpha()]
    return [
        float(bool(last) and last in _PUNCT_END),
        float(bool(last) and last in _HYPHENS),
        float(last == ","),
        float(last.isalpha()),
        float(last.isdigit()),
        float(first.isupper()),
        float(first.islower()),
        float(first.isdigit()),
        float(bool(first) and first in _QUOTES),
        float(bool(first) and first in _HYPHENS),
        float(first_token.endswith(",")),
        float(first_token.endswith(".")),
        sum(c.isupper() for c in letters_i) / max(1, len(letters_i)),
        sum(c.isupper() for c in letters_j) / max(1, len(letters_j)),
        math.log1p(len(text_i) / median_height),
        math.log1p(len(text_j) / median_height),
    ]


def _edge_features(blocks, lines, pairs, bits, size, median_height) -> np.ndarray:
    width, height = map(float, size)
    bands = _column_bands(blocks)
    sizes = [len(block["lines"]) for block in blocks]
    rows = []
    for i, j in pairs:
        li, lj = lines[i], lines[j]
        bi, bj = li["block"], lj["block"]
        xi, yi, wi, hi = li["rect"]
        xj, yj, wj, hj = lj["rect"]
        center_i, center_j = xi + wi * .5, xj + wj * .5
        intersection = max(0.0, min(xi + wi, xj + wj) - max(xi, xj))
        overlap = intersection / max(1e-3, min(max(wi, 0.0), max(wj, 0.0)))
        gap_x = max(0.0, max(xi, xj) - min(xi + wi, xj + wj))
        gap_y = max(0.0, max(yi, yj) - min(yi + hi, yj + hj))
        bit = bits[(i, j)]
        page_x_i, page_x_j = center_i / max(width, 1.0), center_j / max(width, 1.0)
        page_y_i, page_y_j = (yi + hi * .5) / max(height, 1.0), (yj + hj * .5) / max(height, 1.0)
        size_i, size_j = sizes[bi], sizes[bj]
        row = [
            (center_j - center_i) / median_height,
            (yj - yi) / median_height,
            math.hypot(gap_x, gap_y) / median_height,
            overlap,
            float(bi == bj),
            float(bi in bands and bj in bands and bands[bi] == bands[bj]),
            float(bool(bit & 1)), float(bool(bit & 2)), float(bool(bit & 4)),
            hj / max(hi, 1e-3),
            (xj - blocks[bj]["hpos"]) / median_height,
            wi / max(blocks[bi]["width"], 1.0),
            float(j - i - 1), float(max(0, bj - bi - 1)),
            math.log1p(size_i), math.log1p(size_j), math.log((size_j + 1.0) / (size_i + 1.0)),
            page_x_i, page_y_i, page_x_j, page_y_j, page_x_j - page_x_i, page_y_j - page_y_i,
            (bj - bi) / max(1, len(blocks) - 1),
        ]
        for role in (li["role"], lj["role"], _role(blocks[bi]["role"]), _role(blocks[bj]["role"])):
            row.extend(float(role == candidate) for candidate in ROLE_NAMES)
        row.extend(_text_features(li["text"], lj["text"], median_height))
        rows.append(row)
    return np.asarray(rows, dtype=np.float32).reshape((len(pairs), 24 + 24 + 16))


def _line_inputs(rects, order, roles, line_block, texts, size, char_ids) -> dict:
    n = len(rects)
    width, height = max(float(size[0]), 1.0), max(float(size[1]), 1.0)
    x, y, w, h = rects.T
    lh = np.maximum(h, 1.0)
    x0, y0 = x / width, y / height
    x1, y1 = (x + w) / width, (y + h) / height
    geometry = np.stack((x0, y0, x1, y1, w / lh, h / lh, lh / height), axis=1).astype(np.float32)
    rank_source = order.astype(np.float32)
    low, high = float(rank_source.min(initial=0.0)), float(rank_source.max(initial=0.0))
    rank = (rank_source - low) / max(1.0, high - low)
    position = np.stack((x0, y0, x1, y1, rank), axis=1).astype(np.float32)
    role_onehot = np.zeros((n, 6), dtype=np.float32)
    role_onehot[:, 5] = 1.0
    for role_id, name in enumerate(ROLE_NAMES[:-1]):
        mask = roles == name
        role_onehot[mask, 5] = 0.0
        role_onehot[mask, role_id] = 1.0
    block_features = np.zeros((n, 4), dtype=np.float32)
    for block in np.unique(line_block):
        members = np.flatnonzero(line_block == block)
        members = members[np.argsort(rank_source[members], kind="mergesort")]
        count = len(members)
        for place, line in enumerate(members):
            block_features[line] = (
                float(place == 0),
                float(place == count - 1),
                float(place / max(1, count - 1)),
                float(math.log1p(count) / math.log(129.0)),
            )
    chars = np.zeros((n, 2, 32), dtype=np.uint16)
    for index, text in enumerate(texts):
        for side, snippet in enumerate((text[:32], text[-32:])):
            for place, char in enumerate(snippet):
                chars[index, side, place] = char_ids.get(char, 1)
    return {"geometry": geometry, "roles": role_onehot, "block": block_features,
            "position": position, "chars": chars}


def _clip_rect(rect, width: int, height: int) -> tuple[int, int, int, int]:
    x, y, w, h = map(float, rect)
    x0 = max(0, min(width, int(math.floor(x))))
    y0 = max(0, min(height, int(math.floor(y))))
    x1 = max(x0, min(width, int(math.ceil(x + w))))
    y1 = max(y0, min(height, int(math.ceil(y + h))))
    return x0, y0, x1, y1


def _profile_values(binary_crop: np.ndarray) -> tuple[float, float, float]:
    if binary_crop.size == 0:
        return 0.0, 0.0, 0.0
    profile = binary_crop.sum(axis=1).astype(np.float64)
    if not np.any(profile):
        return 0.0, 0.0, 0.0
    active = np.flatnonzero(profile > profile.max() * 0.02)
    ink_h = float(active[-1] - active[0] + 1) if len(active) else 0.0
    cdf = np.cumsum(profile)
    total = float(cdf[-1])
    q50 = int(np.searchsorted(cdf, total * 0.50, side="left"))
    q90 = int(np.searchsorted(cdf, total * 0.90, side="left"))
    return ink_h, float(binary_crop.mean()), float(max(0, q90 - q50))


def _stroke_width(distance: np.ndarray, binary_crop: np.ndarray) -> float:
    if binary_crop.size == 0:
        return 0.0
    ink = binary_crop != 0
    if not np.any(ink):
        return 0.0
    return float(2.0 * distance[ink].mean())


def _rule_thickness(binary: np.ndarray, y: float, x0: float, x1: float, lh: float) -> float:
    height, width = binary.shape
    left = max(0, min(width, int(math.floor(x0))))
    right = max(left, min(width, int(math.ceil(x1))))
    center = int(round(y))
    radius = max(2, int(math.ceil(1.5 * lh)))
    top, bottom = max(0, center - radius), min(height, center + radius + 1)
    if right <= left or bottom <= top:
        return 0.0
    counts = binary[top:bottom, left:right].sum(axis=1).astype(np.float32)
    peak = float(counts.max(initial=0.0))
    if peak <= 0:
        return 0.0
    floor = max(1.0, 0.25 * peak)
    active = np.flatnonzero(counts >= floor)
    if not len(active):
        return 0.0
    nearest = int(active[np.argmin(np.abs(active - (center - top)))])
    lo = hi = nearest
    while lo > 0 and counts[lo - 1] >= floor:
        lo -= 1
    while hi + 1 < len(counts) and counts[hi + 1] >= floor:
        hi += 1
    return float(hi - lo + 1)


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _rules_between(rules, rect_i, rect_j, block_top_j: float, lh: float) -> list:
    xi, yi, wi, hi = map(float, rect_i)
    xj, yj, wj, hj = map(float, rect_j)
    if yj >= yi + hi:
        low, high = yi + hi, yj
    else:
        low, high = block_top_j - 3.0 * lh, block_top_j
    required = 0.30 * max(1.0, min(max(0.0, wi), max(0.0, wj)))
    return [rule for rule in rules
            if low <= rule[0] <= high
            and _overlap(rule[1], rule[2], xi, xi + wi) >= required
            and _overlap(rule[1], rule[2], xj, xj + wj) >= required]


def _vertical_between(rules, rect_i, rect_j) -> bool:
    xi, yi, wi, hi = map(float, rect_i)
    xj, yj, wj, hj = map(float, rect_j)
    if xi + wi <= xj:
        left_edge, right_edge = xi + wi, xj
    elif xj + wj <= xi:
        left_edge, right_edge = xj + wj, xi
    else:
        return False
    for x, y0, y1 in rules:
        if (left_edge <= x <= right_edge and _overlap(y0, y1, yi, yi + hi) > 0
                and _overlap(y0, y1, yj, yj + hj) > 0):
            return True
    return False


def _gap_ink_band(binary: np.ndarray, rect_i, rect_j) -> float:
    xi, yi, wi, hi = map(float, rect_i)
    xj, yj, wj, hj = map(float, rect_j)
    if yi + hi < yj:
        y0, y1 = yi + hi, yj
    elif yj + hj < yi:
        y0, y1 = yj + hj, yi
    else:
        return 0.0
    if _overlap(xi, xi + wi, xj, xj + wj) > 0:
        x0, x1 = max(xi, xj), min(xi + wi, xj + wj)
    else:
        x0, x1 = min(xi, xj), max(xi + wi, xj + wj)
    height, width = binary.shape
    left, top, right, bottom = _clip_rect((x0, y0, x1 - x0, y1 - y0), width, height)
    if right <= left or bottom <= top:
        return 0.0
    return float(binary[top:bottom, left:right].mean(axis=1).max(initial=0.0))


def _block_extents(rects: np.ndarray, line_block: np.ndarray) -> dict:
    extents = {}
    for rect, block in zip(rects, line_block):
        x, y, w, h = map(float, rect)
        box = extents.get(block)
        if box is None:
            extents[block] = [x, y, x + w, y + h]
        else:
            box[0], box[1] = min(box[0], x), min(box[1], y)
            box[2], box[3] = max(box[2], x + w), max(box[3], y + h)
    return extents


def _frames(box, h_rules, v_rules, lh: float) -> list:
    x0, y0, x1, y1 = box
    width, height = max(1.0, x1 - x0), max(1.0, y1 - y0)
    side_options = []
    for side, rules in (("top", h_rules), ("bottom", h_rules), ("left", v_rules), ("right", v_rules)):
        candidates = []
        for rule_index, (pos, span0, span1) in enumerate(rules):
            if side == "top" and 0.0 <= y0 - pos <= 1.5 * lh:
                coverage, distance = _overlap(span0, span1, x0, x1) / width, abs(y0 - pos)
            elif side == "bottom" and 0.0 <= pos - y1 <= 1.5 * lh:
                coverage, distance = _overlap(span0, span1, x0, x1) / width, abs(pos - y1)
            elif side == "left" and 0.0 <= x0 - pos <= 1.5 * lh:
                coverage, distance = _overlap(span0, span1, y0, y1) / height, abs(x0 - pos)
            elif side == "right" and 0.0 <= pos - x1 <= 1.5 * lh:
                coverage, distance = _overlap(span0, span1, y0, y1) / height, abs(pos - x1)
            else:
                continue
            if coverage >= 0.30:
                candidates.append((distance, rule_index))
        candidates.sort()
        side_options.append([item[1] for item in candidates[:5]] or [-1])
    h_top, h_bottom, v_left, v_right = side_options
    options = []
    for top in h_top:
        for bottom in h_bottom:
            for left in v_left:
                for right in v_right:
                    selected = (top, right, bottom, left)
                    if sum(value >= 0 for value in selected) < 3:
                        continue
                    if top >= 0 and bottom >= 0 and h_rules[top][0] >= h_rules[bottom][0]:
                        continue
                    if left >= 0 and right >= 0 and v_rules[left][0] >= v_rules[right][0]:
                        continue
                    distances = []
                    if top >= 0:
                        distances.append(abs(y0 - h_rules[top][0]))
                    if bottom >= 0:
                        distances.append(abs(h_rules[bottom][0] - y1))
                    if left >= 0:
                        distances.append(abs(x0 - v_rules[left][0]))
                    if right >= 0:
                        distances.append(abs(v_rules[right][0] - x1))
                    options.append((-sum(value >= 0 for value in selected), sum(distances), selected))
    options.sort()
    return [row[2] for row in options]


def _visual_features(gray, rects, line_block, roles, edge_i, edge_j, page_width: float):
    image_h, image_w = gray.shape
    positive = rects[:, 3][rects[:, 3] > 0]
    lh = max(1.0, float(np.median(positive)) if len(positive) else 1.0)
    binary = cv2.adaptiveThreshold(gray, 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    distance = cv2.distanceTransform(binary, cv2.DIST_L2, 3)
    h_rules = [tuple(map(float, rule)) for rule in detect_rules(page_gray=gray, lh=lh)]
    v_rules = [tuple(map(float, rule))
               for rule in detect_rules(page_gray=np.ascontiguousarray(gray.T), lh=lh)]

    n = len(rects)
    stroke = np.zeros(n, dtype=np.float32)
    ink_h = np.zeros(n, dtype=np.float32)
    density = np.zeros(n, dtype=np.float32)
    xheight = np.zeros(n, dtype=np.float32)
    indent = np.zeros(n, dtype=np.float32)
    first_glyph = np.zeros(n, dtype=np.float32)
    extents = _block_extents(rects, line_block)
    for index, rect in enumerate(rects):
        x0, y0, x1, y1 = _clip_rect(rect, image_w, image_h)
        crop = binary[y0:y1, x0:x1]
        line_ink_h, line_density, line_xheight = _profile_values(crop)
        ink_h[index] = line_ink_h / lh
        density[index] = line_density
        xheight[index] = line_xheight / lh
        stroke[index] = _stroke_width(distance[y0:y1, x0:x1], crop)
        indent[index] = max(0.0, float(rect[0]) - extents[line_block[index]][0]) / lh
        glyph_right = min(float(rect[0] + rect[2]), float(rect[0]) + 1.5 * lh)
        gx0, gy0, gx1, gy1 = _clip_rect((rect[0], rect[1], glyph_right - rect[0], rect[3]), image_w, image_h)
        first_glyph[index] = _profile_values(binary[gy0:gy1, gx0:gx1])[0] / lh
    body = roles == "body"
    body_strokes = stroke[body & (stroke > 0)]
    if not len(body_strokes):
        body_strokes = stroke[stroke > 0]
    stroke = stroke / max(1e-3, float(np.median(body_strokes)) if len(body_strokes) else 1.0)
    line_visual = np.column_stack((stroke, ink_h, density, xheight, indent, first_glyph)).astype(np.float32)

    frames = {block: _frames(box, h_rules, v_rules, lh) for block, box in extents.items()}
    framed = np.asarray([bool(frames[block]) for block in line_block], dtype=np.float32)
    edge_visual = np.zeros((len(edge_i), _N_EDGE_VISUAL), dtype=np.float32)
    for index, (i, j) in enumerate(zip(edge_i.tolist(), edge_j.tolist())):
        rect_i, rect_j = rects[i], rects[j]
        candidates = _rules_between(h_rules, rect_i, rect_j, extents[line_block[j]][1], lh)
        if candidates:
            longest = max(candidates, key=lambda rule: (rule[2] - rule[1], -abs(rule[0] - (rect_i[1] + rect_i[3]))))
            edge_visual[index, 0] = 1.0
            edge_visual[index, 1] = max(0.0, longest[2] - longest[1]) / max(1.0, page_width)
            edge_visual[index, 2] = _rule_thickness(binary, longest[0], longest[1], longest[2], lh) / lh
        edge_visual[index, 3] = float(_vertical_between(v_rules, rect_i, rect_j))
        edge_visual[index, 4] = _gap_ink_band(binary, rect_i, rect_j)
        edge_visual[index, 5] = framed[i]
        edge_visual[index, 6] = framed[j]
        edge_visual[index, 7] = float(any(left == right for left in frames[line_block[i]]
                                          for right in frames[line_block[j]]))
        edge_visual[index, 8] = stroke[j] - stroke[i]
        edge_visual[index, 9] = ink_h[j] / max(1e-3, ink_h[i])
        edge_visual[index, 10] = xheight[j] / max(1e-3, xheight[i])
        edge_visual[index, 11] = indent[j]
    return line_visual, edge_visual


def _line_crops(gray: np.ndarray, rects: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    crops = np.full((len(rects), _CROP_H, _CROP_W), 255, dtype=np.uint8)
    widths = np.ones(len(rects), dtype=np.int64)
    image_h, image_w = gray.shape
    for index, rect in enumerate(rects):
        x, y, w, h = map(float, rect)
        pad = _CROP_PAD * max(0.0, h)
        x0 = max(0, min(image_w, int(math.floor(x))))
        x1 = max(x0, min(image_w, int(math.ceil(x + w))))
        y0 = max(0, min(image_h, int(math.floor(y - pad))))
        y1 = max(y0, min(image_h, int(math.ceil(y + h + pad))))
        if x1 <= x0 or y1 <= y0:
            continue
        crop = gray[y0:y1, x0:x1]
        target = max(1, int(round(crop.shape[1] * _CROP_H / max(1, crop.shape[0]))))
        interpolation = cv2.INTER_AREA if crop.shape[0] > _CROP_H else cv2.INTER_LINEAR
        resized = cv2.resize(crop, (target, _CROP_H), interpolation=interpolation)
        stored = min(_CROP_W, target)
        crops[index, :, :stored] = resized[:, :stored]
        widths[index] = stored
    return crops, widths


def page_features(gray: np.ndarray, alto_xml: str, char_ids: dict[str, int]) -> dict | None:
    size, blocks, lines = parse_alto(alto_xml)
    if not lines:
        return None
    heights = [line["rect"][3] for line in lines if line["rect"][3] > 0]
    median_height = max(float(np.median(heights)) if heights else 1.0, 1e-3)
    pairs, bits = _candidate_edges(blocks, lines, median_height)
    rects = np.asarray([line["rect"] for line in lines], dtype=np.float32).reshape((-1, 4))
    line_block = np.asarray([line["block"] for line in lines], dtype=np.int32)
    roles = np.asarray([line["role"] for line in lines])
    texts = [line["text"] for line in lines]
    order = np.arange(len(lines), dtype=np.int32)
    edge_i = np.asarray([pair[0] for pair in pairs], dtype=np.int64)
    edge_j = np.asarray([pair[1] for pair in pairs], dtype=np.int64)
    page = _line_inputs(rects, order, roles, line_block, texts, size, char_ids)
    page["line_visual"], edge_visual = _visual_features(
        gray, rects, line_block, roles, edge_i, edge_j, float(size[0]))
    page["crops"], page["crop_width"] = _line_crops(gray, rects)
    page.update(
        size=size,
        rects=rects,
        order=order,
        line_block=line_block.astype(np.int64),
        line_ids=[line["line_id"] for line in lines],
        texts=texts,
        edge_i=edge_i,
        edge_j=edge_j,
        edge_type=np.asarray([bits[pair] for pair in pairs], dtype=np.uint8),
        edge_features=np.concatenate(
            (_edge_features(blocks, lines, pairs, bits, size, median_height), edge_visual), axis=1),
    )
    return page
