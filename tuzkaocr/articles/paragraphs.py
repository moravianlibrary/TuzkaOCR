from __future__ import annotations

import math

import numpy as np

SENTENCE_END = '.!?:;"”“»«)]…'
N_FEATURES = 12 + 12 + 6 + 256


def _runs_on(a: str, b: str) -> bool:
    a, b = a.strip(), b.strip()
    if len(a) < 4 or not b or not b[0].islower():
        return False
    return a.endswith("-") or (a[-1] not in SENTENCE_END and not a[-1].isdigit())


def detect_paragraphs(rect: np.ndarray, block: np.ndarray, order: np.ndarray, texts: list[str]) -> np.ndarray:
    para = np.zeros(len(rect), dtype=np.int64)
    current = -1
    for b in np.unique(block):
        members = np.flatnonzero(block == b)
        members = members[np.argsort(order[members], kind="stable")]
        x0, x1, h = rect[members, 0], rect[members, 0] + rect[members, 2], rect[members, 3]
        line_h = float(np.median(h)) if len(h) else 1.0
        left, right = np.percentile(x0, 20), np.percentile(x1, 80)
        prev = None
        for k, i in enumerate(members):
            start = prev is None
            if not start:
                dy = rect[i, 1] - rect[prev, 1]
                jump = dy < -0.5 * line_h or abs(rect[i, 0] - rect[prev, 0]) > 0.6 * rect[prev, 2]
                gap = dy > 1.9 * max(line_h, rect[prev, 3])
                indent = x0[k] > left + 0.6 * line_h
                short_prev = x1[k - 1] < right - 1.5 * line_h
                start = jump or gap or indent or short_prev
                if start and not jump and not gap and _runs_on(texts[prev], texts[i]):
                    start = False
            if start:
                current += 1
            para[i] = current
            prev = i
    return para


def join_lines(texts: list[str]) -> str:
    out = ""
    for t in texts:
        t = t.strip()
        if out.endswith("-") and t[:1].islower():
            out = out[:-1] + t
        else:
            out = (out + " " + t).strip()
    return out


def build_paragraphs(page: dict, hidden: np.ndarray, edge_prob: np.ndarray) -> dict:
    rect = page["rects"].astype(np.float64)
    order, block = page["order"], page["line_block"]
    para_of = detect_paragraphs(rect, block, order, page["texts"])
    ids = np.unique(para_of)
    ids = ids[np.argsort([order[para_of == p].min() for p in ids], kind="stable")]
    remap = {int(p): k for k, p in enumerate(ids)}
    para_of = np.asarray([remap[int(p)] for p in para_of])
    n = len(ids)
    width, height = float(page["size"][0]), float(page["size"][1])
    median_h = max(float(np.median(rect[:, 3])), 1.0)
    members = [np.flatnonzero(para_of == k) for k in range(n)]
    members = [m[np.argsort(order[m], kind="stable")] for m in members]
    feats = np.zeros((n, N_FEATURES), dtype=np.float32)
    box = np.zeros((n, 4), dtype=np.float32)
    for k, m in enumerate(members):
        r = rect[m]
        x0, y0, x1, y1 = r[:, 0].min(), r[:, 1].min(), (r[:, 0] + r[:, 2]).max(), (r[:, 1] + r[:, 3]).max()
        box[k] = (x0, y0, x1 - x0, y1 - y0)
        same_block = rect[block == block[m[0]]]
        bx0, bx1 = same_block[:, 0].min(), (same_block[:, 0] + same_block[:, 2]).max()
        text = join_lines([page["texts"][i] for i in m])
        digits = sum(c.isdigit() for c in text) / max(1, len(text))
        feats[k, :12] = (x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height, math.log1p(len(m)),
                         float(r[:, 3].mean()) / median_h, (r[0, 0] - bx0) / median_h,
                         r[-1, 2] / max(1.0, bx1 - bx0), abs((x0 + x1) / 2 - (bx0 + bx1) / 2) / width,
                         k / max(1, n), math.log1p(len(text)) / 6, digits)
        visual = page["line_visual"][m]
        feats[k, 12:18], feats[k, 18:24] = visual.mean(axis=0), visual.max(axis=0)
        feats[k, 24:30] = page["roles"][m].mean(axis=0)
        feats[k, 30:158], feats[k, 158:286] = hidden[m].mean(axis=0), hidden[m[0]]
    xc, yc = box[:, 0] + box[:, 2] / 2, box[:, 1] + box[:, 3] / 2
    overlap = np.clip(np.minimum(box[None, :, 0] + box[None, :, 2], box[:, None, 0] + box[:, None, 2])
                      - np.maximum(box[None, :, 0], box[:, None, 0]), 0, None)
    overlap = overlap / np.maximum(np.minimum(box[None, :, 2], box[:, None, 2]), 1.0)
    rank = np.arange(n, dtype=np.float32)
    link = np.zeros((n, n), dtype=np.float32)
    if len(edge_prob):
        a, b = para_of[page["edge_i"]], para_of[page["edge_j"]]
        np.maximum.at(link, (a, b), edge_prob)
        np.maximum.at(link, (b, a), edge_prob)
    dx, dy = (xc[None, :] - xc[:, None]) / width, (yc[None, :] - yc[:, None]) / height
    drank = rank[None, :] - rank[:, None]
    first_block = block[[m[0] for m in members]]
    pair = np.stack((dx, dy, np.abs(dx), np.abs(dy), overlap, drank / max(1, n),
                     np.log(np.maximum(box[None, :, 2], 1) / np.maximum(box[:, None, 2], 1)),
                     (first_block[None, :] == first_block[:, None]).astype(np.float32),
                     link, (drank == -1).astype(np.float32)), axis=-1).astype(np.float32)
    return {"n": n, "para_of": para_of, "members": members, "feats": feats, "pair": pair}
