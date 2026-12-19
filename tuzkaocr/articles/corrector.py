from __future__ import annotations

import copy
import math
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from ..ort_session import run

_CANDIDATES = 8
_TAIL, _HEAD = 60, 62
_BATCH = 32
_MARKS = ("none", "rule", "gap", "column", "end")
_MAX_WORD_CHARS = 100
_SENTENCE_END = re.compile(r"[.!?:»“\"]$")
_CJK = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x20000, 0x2A6DF), (0x2A700, 0x2B73F),
        (0x2B740, 0x2B81F), (0x2B920, 0x2CEAF), (0xF900, 0xFAFF), (0x2F800, 0x2FA1F))


def _is_whitespace(char: str) -> bool:
    return char in " \t\n\r" or unicodedata.category(char) == "Zs"


def _is_control(char: str) -> bool:
    return char not in "\t\n\r" and unicodedata.category(char) in ("Cc", "Cf", "Cn", "Co")


def _is_punctuation(char: str) -> bool:
    code = ord(char)
    return (33 <= code <= 47 or 58 <= code <= 64 or 91 <= code <= 96 or 123 <= code <= 126
            or unicodedata.category(char).startswith("P"))


def _is_cjk(code: int) -> bool:
    return any(low <= code <= high for low, high in _CJK)


class WordPiece:

    def __init__(self, vocab_path: str | Path):
        tokens = Path(vocab_path).read_text(encoding="utf-8").split("\n")
        if tokens and tokens[-1] == "":
            tokens.pop()
        self._vocab = {token: index for index, token in enumerate(tokens)}
        self.pad, self.unk = self._vocab["[PAD]"], self._vocab["[UNK]"]
        self.cls, self.sep = self._vocab["[CLS]"], self._vocab["[SEP]"]
        self._cache: dict[str, list[int]] = {}

    def _words(self, text: str) -> list[str]:
        cleaned = []
        for char in text:
            code = ord(char)
            if code == 0 or code == 0xFFFD or _is_control(char):
                continue
            if _is_whitespace(char):
                cleaned.append(" ")
            elif _is_cjk(code):
                cleaned.append(f" {char} ")
            else:
                cleaned.append(char.lower())
        words, current = [], []
        for char in "".join(cleaned):
            if char.isspace():
                if current:
                    words.append("".join(current))
                    current = []
            elif _is_punctuation(char):
                if current:
                    words.append("".join(current))
                    current = []
                words.append(char)
            else:
                current.append(char)
        if current:
            words.append("".join(current))
        return words

    def _pieces(self, word: str) -> list[int]:
        cached = self._cache.get(word)
        if cached is not None:
            return cached
        ids, start = [], 0
        if len(word) > _MAX_WORD_CHARS:
            ids = [self.unk]
        else:
            while start < len(word):
                end, found = len(word), None
                while start < end:
                    piece = word[start:end] if start == 0 else "##" + word[start:end]
                    if piece in self._vocab:
                        found = self._vocab[piece]
                        break
                    end -= 1
                if found is None:
                    ids = [self.unk]
                    break
                ids.append(found)
                start = end
        if len(self._cache) < 200000:
            self._cache[word] = ids
        return ids

    def encode(self, text: str) -> list[int]:
        return [index for word in self._words(text) for index in self._pieces(word)]


def _tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _alto_lines(alto_xml: str) -> tuple[list[dict], int, int]:
    root = ET.fromstring(alto_xml.encode("utf-8"))
    page = next(element for element in root.iter() if _tag(element) == "Page")
    lines = []
    for block in root.iter():
        if _tag(block) != "TextBlock":
            continue
        for line in block.iter():
            if _tag(line) != "TextLine":
                continue
            text = " ".join(child.attrib.get("CONTENT", "") for child in line if _tag(child) == "String")
            box = [int(round(float(line.attrib[key]))) for key in ("HPOS", "VPOS", "WIDTH", "HEIGHT")]
            lines.append({"id": line.attrib["ID"], "block": block.attrib.get("ID"), "box": box, "text": text})
    return lines, int(float(page.attrib["WIDTH"])), int(float(page.attrib["HEIGHT"]))


def _marks(gray: np.ndarray, lines: list[dict]) -> dict[str, str]:
    height = float(np.median([line["box"][3] for line in lines])) if lines else 1.0
    steps = []
    for a, b in zip(lines, lines[1:]):
        overlap = min(a["box"][0] + a["box"][2], b["box"][0] + b["box"][2]) - max(a["box"][0], b["box"][0])
        if b["box"][1] > a["box"][1] and overlap > 0:
            steps.append(b["box"][1] - a["box"][1])
    pitch = float(np.median(steps)) if steps else height
    out = {}
    for a, b in zip(lines, lines[1:]):
        ax, ay, aw, ah = a["box"]
        bx, by, bw, bh = b["box"]
        overlap = min(ax + aw, bx + bw) - max(ax, bx)
        if by <= ay or overlap < 0.5 * min(aw, bw):
            out[b["id"]] = "column"
            continue
        x0, x1 = max(0, min(ax, bx)), min(gray.shape[1], max(ax + aw, bx + bw))
        y0, y1 = int(ay + 0.8 * ah), int(by + 0.2 * bh)
        if y1 - y0 >= 3 and x1 - x0 > 20:
            crop = gray[max(0, ay):min(gray.shape[0], by + bh), x0:x1]
            level, _ = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            dark = (gray[y0:y1, x0:x1] < level).astype(np.uint8)
            dark = cv2.dilate(dark, np.ones((3, 1), np.uint8))
            kernel = np.ones((1, int(max(0.12 * (x1 - x0), 2 * height))), np.uint8)
            if cv2.morphologyEx(dark, cv2.MORPH_OPEN, kernel).any():
                out[b["id"]] = "rule"
                continue
        if by - ay > 1.6 * pitch:
            out[b["id"]] = "gap"
    return out


def _is_article(unit: dict) -> bool:
    return (unit.get("type") or "article") == "article"


def _atoms(lines: list[dict], units: list[dict], mark: dict[str, str]) -> list[dict]:
    owner = {line_id: index for index, unit in enumerate(units) for line_id in unit["line_ids"]}
    runs: list[dict] = []
    for line in lines:
        index = owner.get(line["id"])
        if index is None:
            continue
        if runs and runs[-1]["unit"] == index and runs[-1]["block"] == line["block"]:
            runs[-1]["lines"].append(line["id"])
        else:
            runs.append({"unit": index, "block": line["block"], "lines": [line["id"]],
                         "body": _is_article(units[index])})
    out = []
    for run in runs:
        parts = [[run["lines"][0]]]
        for line_id in run["lines"][1:]:
            if run["body"] and mark.get(line_id) == "rule":
                parts.append([line_id])
            else:
                parts[-1].append(line_id)
        out.extend({**run, "lines": part, "mark": mark.get(part[0])} for part in parts)
    return out


def _blocks(lines: list[dict], units: list[dict], atoms: list[dict], width: int, height: int) -> list[dict]:
    box = {line["id"]: line["box"] for line in lines}
    text = {line["id"]: line["text"] for line in lines}
    out, between = [], Counter()
    for index, atom in enumerate(atoms):
        if not atom["body"]:
            kind = units[atom["unit"]].get("type") or "article"
            between["title" if kind in ("heading", "section_heading")
                    else "furniture" if kind == "page_furniture" else "ad"] += 1
            continue
        x0 = min(box[i][0] for i in atom["lines"])
        y0 = min(box[i][1] for i in atom["lines"])
        x1 = max(box[i][0] + box[i][2] for i in atom["lines"])
        y1 = max(box[i][1] + box[i][3] for i in atom["lines"])
        following = atoms[index + 1]["mark"] if index + 1 < len(atoms) else "end"
        out.append({
            "unit": atom["unit"], "lines": atom["lines"],
            "box": [x0 / width, y0 / height, x1 / width, y1 / height],
            "mark": atom["mark"] or "none", "mark_after": following or "none",
            "n_lines": len(atom["lines"]), "has_title": bool(units[atom["unit"]].get("heading")),
            "text": " ".join(text[i] for i in atom["lines"]), "seen": dict(between),
        })
        between = Counter()
    return out


def _pair_features(blocks: list[dict], i: int, j: int) -> list[float]:
    a, b = blocks[j], blocks[i]
    middle = blocks[j + 1:i]
    seen = {key: sum(block["seen"].get(key, 0) for block in blocks[j + 1:i + 1])
            for key in ("title", "ad", "furniture")}
    units = [block["unit"] for block in blocks[j:i + 1]]
    end, start = a["text"].rstrip(), b["text"].lstrip()
    values = [
        a["unit"] == b["unit"], (i - j) / _CANDIDATES, i - j == 1,
        sum(u != v for u, v in zip(units, units[1:])) / _CANDIDATES,
        *(min(seen[key], 3) / 3 for key in ("title", "ad", "furniture")),
        *(b["mark"] == mark for mark in _MARKS[:4]), *(a["mark_after"] == mark for mark in _MARKS),
        *b["box"], *a["box"], b["box"][0] - a["box"][0], b["box"][1] - a["box"][3],
        b["box"][2] - b["box"][0], a["box"][2] - a["box"][0],
        math.log1p(a["n_lines"]) / 5, math.log1p(b["n_lines"]) / 5, b["has_title"], a["has_title"],
        all(block["unit"] != b["unit"] for block in blocks[:i]),
        all(block["unit"] != a["unit"] for block in middle),
        end.endswith(("-", "=", "¬")), bool(_SENTENCE_END.search(end)),
        start[:1].islower(), start[:1].isdigit(), start[:1] in "—–-",
    ]
    return [float(value) for value in values]


class ArticleCorrector:

    def __init__(self, model_dir: str | Path, meta: dict, opts: ort.SessionOptions,
                 run_options: ort.RunOptions | None = None):
        model_dir = Path(model_dir)
        self._session = ort.InferenceSession(str(model_dir / "corrector.onnx"), sess_options=opts,
                                             providers=["CPUExecutionProvider"])
        self._run_options = run_options
        self._tokens = WordPiece(model_dir / "corrector_vocab.txt")
        self._keep, self._join = float(meta["corrector_keep"]), float(meta["corrector_join"])

    def _probabilities(self, blocks: list[dict], pairs: list[tuple[int, int]]) -> tuple[np.ndarray, np.ndarray]:
        encoded = [self._tokens.encode(block["text"]) for block in blocks]
        rows = [[self._tokens.cls] + encoded[j][-_TAIL:] + [self._tokens.sep] + encoded[i][:_HEAD] + [self._tokens.sep]
                for i, j in pairs]
        features = np.asarray([_pair_features(blocks, i, j) for i, j in pairs], dtype=np.float32)
        out = []
        for start in range(0, len(rows), _BATCH):
            chunk = rows[start:start + _BATCH]
            width = max(len(row) for row in chunk)
            ids = np.full((len(chunk), width), self._tokens.pad, dtype=np.int64)
            types = np.zeros_like(ids)
            for n, row in enumerate(chunk):
                ids[n, :len(row)] = row
                types[n, row.index(self._tokens.sep) + 1:len(row)] = 1
            out.append(run(self._session, ["prob"], {
                "ids": ids, "types": types, "mask": (ids != self._tokens.pad).astype(np.int64),
                "feats": features[start:start + _BATCH],
            }, self._run_options)[0].reshape(-1))
        return np.concatenate(out), features[:, 0] > 0.5

    def correct(self, gray: np.ndarray, alto_xml: str, units: list[dict]) -> list[dict]:
        lines, width, height = _alto_lines(alto_xml)
        atoms = _atoms(lines, units, _marks(gray, lines))
        blocks = _blocks(lines, units, atoms, width, height)
        if len(blocks) < 2:
            return units
        pairs = [(i, j) for i in range(len(blocks)) for j in range(max(0, i - _CANDIDATES), i)]
        probabilities, same_unit = self._probabilities(blocks, pairs)
        best: dict[int, tuple[float, int]] = {}
        for (i, j), probability, same in zip(pairs, probabilities, same_unit):
            margin = float(probability) - (self._keep if same else self._join)
            if margin > best.get(i, (0.0, -1))[0]:
                best[i] = (margin, j)
        group: list[int] = []
        for i in range(len(blocks)):
            group.append(group[best[i][1]] if i in best else i)
        members: dict[int, list[dict]] = {}
        for block, index in zip(blocks, group):
            members.setdefault(index, []).append(block)
        out = [copy.deepcopy(unit) for unit in units if not _is_article(unit)]
        for n, parts in enumerate(members.values()):
            heading = next((units[part["unit"]].get("heading") for part in parts
                            if units[part["unit"]].get("heading")), None)
            out.append({**units[parts[0]["unit"]], "key": f"g{n}", "heading": heading,
                        "line_ids": [line_id for part in parts for line_id in part["lines"]]})
        position = {line["id"]: index for index, line in enumerate(lines)}
        out.sort(key=lambda unit: min(position.get(line_id, len(lines)) for line_id in unit["line_ids"]))
        renamed = {unit["key"]: f"u{index + 1}" for index, unit in enumerate(out)}
        for unit in out:
            unit["key"] = renamed[unit["key"]]
            unit["heading"] = renamed.get(unit["heading"])
        return out
