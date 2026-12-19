from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from ..ort_session import ArenaPolicy, run, session_options
from .corrector import ArticleCorrector
from .decode import decode
from .features import page_features
from .paragraphs import build_paragraphs

ARTICLES_FORMAT = "tuzkaocr-articles-beta1"
_HIDDEN = 128
_WINDOW, _STRIDE = 1024, 768
_MASKED = -1e4


class ArticleDetector:

    def __init__(self, model_dir: str | Path, threads: int = 4,
                 cpu_mem_arena: bool | ArenaPolicy = True, thread_spinning: bool = True):
        model_dir = Path(model_dir)
        meta = json.loads((model_dir / "meta.json").read_text(encoding="utf-8"))
        opts = session_options(threads, 1, cpu_mem_arena, thread_spinning)
        self._run_options = ArenaPolicy.of(cpu_mem_arena).run_options()

        def load(name):
            return ort.InferenceSession(str(model_dir / name), sess_options=opts,
                                        providers=["CPUExecutionProvider"])

        self._line_encoder, self._line_edge = load("line_encoder.onnx"), load("line_edge.onnx")
        self._para_page, self._para_links = load("para_page.onnx"), load("para_links.onnx")
        self._char_ids = {char: index for index, char in enumerate(meta["char_vocab"]) if index > 1}
        self._edge_mean = np.asarray(meta["edge_mean"], dtype=np.float32)
        self._edge_scale = np.asarray(meta["edge_scale"], dtype=np.float32)
        self._taus = (float(meta["tau_seq"]), float(meta["tau_block"]))
        self._merge_tau = float(meta["merge_tau"])
        self.version = str(meta["version"])
        self._corrector = ArticleCorrector(model_dir, meta, opts, self._run_options)

    def _encode_lines(self, page: dict) -> np.ndarray:
        n = len(page["rects"])
        total = np.zeros((n, _HIDDEN), dtype=np.float32)
        counts = np.zeros((n, 1), dtype=np.float32)
        for start in range(0, n, _STRIDE):
            end = min(n, start + _WINDOW)

            def cut(array, dtype):
                return np.ascontiguousarray(array[start:end]).astype(dtype, copy=False)

            total[start:end] += run(self._line_encoder, ["line_hidden"], {
                "geometry": cut(page["geometry"], np.float32),
                "roles": cut(page["roles"], np.float32),
                "block_features": cut(page["block"], np.float32),
                "line_visual": cut(page["line_visual"], np.float32),
                "chars": cut(page["chars"], np.int64),
                "position": cut(page["position"], np.float32),
                "crops": 1.0 - cut(page["crops"], np.float32) / 255.0,
                "crop_width": cut(page["crop_width"], np.int64),
            }, self._run_options)[0]
            counts[start:end] += 1
        return total / np.maximum(counts, 1)

    def _edge_probabilities(self, page: dict, hidden: np.ndarray) -> np.ndarray:
        if not len(page["edge_i"]):
            return np.zeros(0, dtype=np.float32)
        logits = run(self._line_edge, ["logits"], {
            "line_hidden": hidden,
            "edge_index": np.stack((page["edge_i"], page["edge_j"]), axis=1).astype(np.int64),
            "edge_features": ((page["edge_features"] - self._edge_mean) / self._edge_scale).astype(np.float32),
        }, self._run_options)[0].reshape(-1)
        return 1.0 / (1.0 + np.exp(-logits))

    def _paragraph_scores(self, paragraphs: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        n = paragraphs["n"]
        hidden, types = run(self._para_page, None, {"feats": paragraphs["feats"]},
                            self._run_options)
        prob = np.exp(types - types.max(axis=1, keepdims=True))
        prob = prob / prob.sum(axis=1, keepdims=True)
        cumulative = np.cumsum(prob[:, 1] + prob[:, 4])
        between = np.clip(cumulative[:, None] - cumulative[None, :], 0, None)
        before = np.tril(np.ones_like(between), k=-1)
        extra = np.stack((np.log1p(between) * before, before, (between < 0.5) * before), axis=-1)
        pair = np.concatenate((paragraphs["pair"], extra), axis=-1).astype(np.float32)
        ante, parent = run(self._para_links, None, {"hidden": hidden, "pair": pair},
                           self._run_options)
        ante, parent = ante.copy(), parent.copy()
        diagonal = np.arange(n)
        ante[diagonal, diagonal] = _MASKED
        parent[diagonal, diagonal] = _MASKED
        return types, ante, parent

    def detect(self, img_bgr: np.ndarray, alto_xml: str) -> list[dict]:
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 else img_bgr
        page = page_features(gray, alto_xml, self._char_ids)
        if page is None:
            return []
        hidden = self._encode_lines(page)
        edge_prob = self._edge_probabilities(page, hidden)
        paragraphs = build_paragraphs(page, hidden, edge_prob)
        types, ante, parent = self._paragraph_scores(paragraphs)
        units = decode(page, paragraphs, edge_prob, types, ante, parent, self._taus, self._merge_tau)
        units = self._corrector.correct(gray, alto_xml, units)
        text = dict(zip(page["line_ids"], page["texts"]))
        by_key = {unit["key"]: unit for unit in units}
        for unit in units:
            unit["text"] = " ".join(text[line] for line in unit["line_ids"])
            head = by_key.get(unit["heading"])
            unit["title"] = " ".join(text[line] for line in head["line_ids"]) if head else None
        return units
