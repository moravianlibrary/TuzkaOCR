from __future__ import annotations

import numpy as np

from .paragraphs import SENTENCE_END

TYPES = ("article", "heading", "advertisement", "page_furniture")
_NEGATIVE_EDGE = 0.20
_RUN_ON_MAX_AD = 0.3
_FURNITURE_CUT = 0.95
_MASKED = -1e4


def _root(parent, item):
    while parent[item] != item:
        parent[item] = parent[parent[item]]
        item = parent[item]
    return item


def _cluster(n: int, src, dst, prob: np.ndarray, thresholds: np.ndarray) -> np.ndarray:
    if n == 0:
        return np.zeros(0, dtype=np.int32)
    parent = np.arange(n, dtype=np.int32)
    sizes = np.ones(n, dtype=np.int32)
    negative = [set() for _ in range(n)]
    for index in np.flatnonzero(prob < _NEGATIVE_EDGE):
        left, right = int(src[index]), int(dst[index])
        if left != right:
            negative[left].add(right)
            negative[right].add(left)
    for edge in np.argsort(-prob, kind="mergesort"):
        if float(prob[edge]) < thresholds[edge]:
            continue
        left, right = _root(parent, int(src[edge])), _root(parent, int(dst[edge]))
        if left == right or right in negative[left]:
            continue
        if sizes[left] < sizes[right]:
            left, right = right, left
        parent[right] = left
        sizes[left] += sizes[right]
        neighbors = (negative[left] | negative[right]) - {left, right}
        for neighbor in neighbors:
            negative[neighbor].discard(left)
            negative[neighbor].discard(right)
            negative[neighbor].add(left)
        negative[left] = neighbors
        negative[right].clear()
    labels = np.asarray([_root(parent, item) for item in range(n)], dtype=np.int32)
    unique = {value: index for index, value in enumerate(sorted(set(labels.tolist())))}
    return np.asarray([unique[value] for value in labels], dtype=np.int32)


def _run_on_pairs(page: dict) -> list[tuple[int, int]]:
    texts, rect = page["texts"], page["rects"]
    order = np.argsort(page["order"], kind="stable")
    pairs = []
    for i, j in zip(order[:-1], order[1:]):
        a, b = texts[i].strip(), texts[j].strip()
        if len(a) < 4 or not b or not b[0].islower():
            continue
        if a[-1] in SENTENCE_END and not a.endswith("-"):
            continue
        if a[-1].isdigit():
            continue
        below = 0 < rect[j][1] - rect[i][1] < 2.5 * max(rect[i][3], rect[j][3])
        overlap = min(rect[i][0] + rect[i][2], rect[j][0] + rect[j][2]) - max(rect[i][0], rect[j][0])
        if below and overlap > 0.5 * min(rect[i][2], rect[j][2]):
            pairs.append((int(i), int(j)))
    return pairs


def _softmax(logits: np.ndarray) -> np.ndarray:
    z = np.exp(logits - logits.max(axis=1, keepdims=True))
    return z / z.sum(axis=1, keepdims=True)


def _decode_lines(page: dict, edge_prob: np.ndarray, type_logits: np.ndarray,
                  pointer_logits: np.ndarray, taus: tuple[float, float]) -> list[dict]:
    n = len(page["rects"])
    raw = _softmax(type_logits)
    type_prob = np.stack((raw[:, 0], raw[:, 1] + raw[:, 4], raw[:, 2], raw[:, 3]), axis=1)
    kind = type_prob.argmax(axis=1)
    ei, ej = page["edge_i"], page["edge_j"]
    linked = [(i, j) for i, j in _run_on_pairs(page)
              if max(type_prob[i, 2] + type_prob[i, 3], type_prob[j, 2] + type_prob[j, 3]) < _RUN_ON_MAX_AD]
    if linked:
        chain = np.arange(n)
        for i, j in linked:
            chain[chain == chain[j]] = chain[i]
        for c in np.unique(chain[[j for _, j in linked]]):
            members = np.flatnonzero(chain == c)
            type_prob[members] = type_prob[members].mean(axis=0)
        kind = type_prob.argmax(axis=1)
    prob = np.where((kind[ei] == 1) == (kind[ej] == 1), edge_prob, 0.0)
    sure = type_prob[:, 3] >= _FURNITURE_CUT
    prob = np.where(sure[ei] == sure[ej], prob, 0.0)
    thresholds = np.where((page["edge_type"] & 1) != 0, taus[0], taus[1])
    clusters = _cluster(n, ei, ej, prob, thresholds).copy()
    for i, j in linked:
        if kind[i] != 3 and clusters[i] != clusters[j]:
            clusters[clusters == clusters[j]] = clusters[i]
    groups = {}
    for i, c in enumerate(clusters):
        groups.setdefault(int(c), []).append(i)
    groups = sorted(groups.values(), key=lambda g: g[0])
    group_of = np.zeros(n, dtype=np.int64)
    group_kind = []
    for g, members in enumerate(groups):
        group_of[members] = g
        group_kind.append(int(type_prob[members].sum(axis=0).argmax()))
    group_kind = np.asarray(group_kind)
    logits = pointer_logits.astype(np.float64).copy()
    logits[:, :n] = np.where((group_kind[group_of] == 1)[None, :], logits[:, :n], _MASKED)
    logits -= logits.max(axis=1, keepdims=True)
    probs = np.exp(logits) / np.exp(logits).sum(axis=1, keepdims=True)
    onehot = np.zeros((n, len(groups)))
    onehot[np.arange(n), group_of] = 1.0
    votes = probs[:, :n] @ onehot
    units = []
    for g, members in enumerate(groups):
        unit = {"key": f"u{g + 1}", "type": TYPES[group_kind[g]], "heading": None,
                "line_ids": [page["line_ids"][i] for i in members]}
        if group_kind[g] != 3:
            score = votes[members].sum(axis=0)
            score[g] = 0.0
            best = int(score.argmax())
            if score[best] > probs[members, n].sum():
                unit["heading"] = f"u{best + 1}"
        units.append(unit)
    return units


def _merge_parts(units: list[dict], page: dict, paragraphs: dict, ante: np.ndarray, tau: float) -> list[dict]:
    n, para_of = paragraphs["n"], paragraphs["para_of"]
    line_index = {line: i for i, line in enumerate(page["line_ids"])}
    unit_paragraphs = [sorted({int(para_of[line_index[line]]) for line in unit["line_ids"]}) for unit in units]
    unit_of_para = np.full(n, -1)
    for u, unit in enumerate(units):
        for line in unit["line_ids"]:
            k = para_of[line_index[line]]
            if unit_of_para[k] < 0:
                unit_of_para[k] = u
    target = list(range(len(units)))

    def root(u):
        while target[u] != u:
            u = target[u]
        return u

    first = {}
    for u, unit in enumerate(units):
        if unit["type"] != "article":
            continue
        for k in unit_paragraphs[u]:
            if k in first and first[k] != u:
                a, b = root(u), root(first[k])
                if a != b:
                    target[max(a, b)] = min(a, b)
            else:
                first.setdefault(k, u)
    for u, unit in enumerate(units):
        if unit["type"] != "article" or target[u] != u:
            continue
        k = unit_paragraphs[u][0]
        if k == 0:
            continue
        row = ante[k].astype(np.float64).copy()
        row[k:n] = _MASKED
        row = np.exp(row - row.max())
        row /= row.sum()
        j = int(row[:n].argmax())
        v = unit_of_para[j]
        if v >= 0:
            v = root(v)
        if row[j] >= tau and v >= 0 and v != u and units[v]["type"] == "article":
            target[u] = v
    merged = {u: unit for u, unit in enumerate(units) if root(u) == u}
    for u, unit in enumerate(units):
        r = root(u)
        if r != u:
            merged[r]["line_ids"] = merged[r]["line_ids"] + unit["line_ids"]
            for other in units:
                if other.get("heading") == unit["key"]:
                    other["heading"] = merged[r]["key"]
    return list(merged.values())


def _fold_ad_titles(units: list[dict]) -> list[dict]:
    by_key = {u["key"]: u for u in units}
    governed = {}
    for u in units:
        if u.get("heading") in by_key:
            governed.setdefault(u["heading"], []).append(u)
    drop = set()
    for key, children in governed.items():
        head = by_key[key]
        if head["type"] != "heading" or any(c["type"] != "advertisement" for c in children):
            continue
        if len(children) == 1:
            children[0]["line_ids"] = head["line_ids"] + children[0]["line_ids"]
            drop.add(key)
        else:
            head["type"] = "advertisement"
        for c in children:
            c["heading"] = head.get("heading") if key in drop else None
    for u in units:
        if u["type"] == "advertisement" and u.get("heading") in by_key and by_key[u["heading"]]["type"] != "heading":
            u["heading"] = None
    return [u for u in units if u["key"] not in drop]


def decode(page: dict, paragraphs: dict, edge_prob: np.ndarray, types: np.ndarray, ante: np.ndarray,
           parent: np.ndarray, taus: tuple[float, float], merge_tau: float) -> list[dict]:
    para_of, n = paragraphs["para_of"], paragraphs["n"]
    lines = len(para_of)
    size = np.bincount(para_of, minlength=n).astype(np.float64)
    pointer = np.concatenate((parent[para_of][:, :n][:, para_of] - np.log(size[para_of])[None, :],
                              parent[para_of][:, n:]), axis=1)
    same = np.concatenate((para_of[:, None] == para_of[None, :], np.zeros((lines, 1), dtype=bool)), axis=1)
    pointer = np.where(same, _MASKED, pointer)
    clipped = np.clip(edge_prob.astype(np.float64), 1e-6, 1 - 1e-6)
    line_prob = 1.0 / (1.0 + np.exp(-np.log(clipped / (1 - clipped))))
    units = _decode_lines(page, line_prob, types[para_of], pointer, taus)
    return _fold_ad_titles(_merge_parts(units, page, paragraphs, ante, merge_tau))
