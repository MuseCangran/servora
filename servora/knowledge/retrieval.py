"""Retrieval algorithms independent of tool dispatch. No model or network rewrite calls."""

import hashlib
import math
import re
from collections import Counter


def tokens(text):
    return re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*|[\u4e00-\u9fff]", text.casefold())


class HashEmbedding:
    """Explicit CPU/offline feature-hash baseline, NOT a pretrained semantic model."""

    version = "hash-token-256-v1"

    def __call__(self, texts):
        vectors = []
        for text in texts:
            vector = [0.0] * 256
            for token in tokens(text):
                h = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16)
                vector[h % 256] += 1 if h & 256 else -1
            norm = math.sqrt(sum(x * x for x in vector)) or 1
            vectors.append([x / norm for x in vector])
        return vectors


class ChromaIndex:
    def __init__(self, path, embedding=None, collection="servora-knowledge"):
        import chromadb

        self.client = chromadb.PersistentClient(
            path=str(path), settings=chromadb.Settings(anonymized_telemetry=False)
        )
        self.embedding = embedding
        self.version = embedding.version if embedding else "chroma-default-MiniLM-L6-v2"
        self.collection = self.client.get_or_create_collection(
            name=collection,
            metadata={"hnsw:space": "cosine", "embedding_version": self.version},
        )
        if self.collection.metadata.get("embedding_version") != self.version:
            raise ValueError("embedding_version_mismatch_rebuild_in_new_collection")

    def upsert(self, chunks):
        if not chunks:
            return
        args = dict(
            ids=[c["id"] for c in chunks],
            documents=[c["text"] for c in chunks],
            metadatas=[{"tenant": c["tenant_id"], "chunk_id": c["id"]} for c in chunks],
        )
        if self.embedding:
            args["embeddings"] = self.embedding(args["documents"])
        self.collection.upsert(**args)

    def search(self, query, allowed_ids, top_k):
        if not allowed_ids:
            return []
        # ACL/status filtering occurs BEFORE vector ranking, not after top-k truncation.
        args = dict(
            where={"chunk_id": {"$in": list(allowed_ids)}},
            n_results=min(top_k, len(allowed_ids)),
        )
        if self.embedding:
            args["query_embeddings"] = self.embedding([query])
        else:
            args["query_texts"] = [query]
        result = self.collection.query(**args)
        return result["ids"][0]

    def replace(self, records):
        # Memory index contents are derived; callers hold the memory writer lock.
        ids = self.collection.get(include=[])["ids"]
        if ids:
            self.collection.delete(ids=ids)
        self.upsert(
            [
                {
                    "id": r["id"],
                    "text": r["key"] + " " + r["value"],
                    "tenant_id": r["scope"]["tenant_id"],
                }
                for r in records
            ]
        )


def bm25(query, documents):
    terms = tokens(query)
    counts = {id_: Counter(tokens(text)) for id_, text in documents.items()}
    n = len(counts)
    avg = sum(sum(c.values()) for c in counts.values()) / max(n, 1) or 1
    scores = {}
    for id_, c in counts.items():
        score = 0.0
        for term in terms:
            df = sum(term in other for other in counts.values())
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            tf = c[term]
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * sum(c.values()) / avg))
        scores[id_] = score
    return sorted(scores, key=lambda i: (-scores[i], i))


def rrf(rankings, k=60):
    scores = Counter()
    for ranking in rankings:
        for rank, id_ in enumerate(dict.fromkeys(ranking), 1):
            scores[id_] += 1 / (k + rank)
    return sorted(scores, key=lambda i: (-scores[i], i))


class Retriever:
    def __init__(self, index, reranker=None):
        self.index = index
        self.reranker = reranker or lexical_rerank

    def search(self, text, chunks, mode="dense", top_k=5):
        if mode not in {"dense", "hybrid", "rerank"}:
            raise ValueError("unknown_retrieval_mode")
        if not 1 <= top_k <= 20:
            raise ValueError("invalid_top_k")
        docs = {c["id"]: c["text"] for c in chunks}
        dense = self.index.search(text, docs, min(20, len(docs))) if docs else []
        ranking = dense if mode == "dense" else rrf([dense, bm25(text, docs)[:20]])
        if mode == "rerank":
            ranking = self.reranker(text, ranking, docs)
        return ranking[:top_k]


def lexical_rerank(query, ranking, documents):
    """Optional deterministic exact-token coverage reranker; no hidden LLM cost."""
    wanted = set(tokens(query))
    return sorted(
        ranking,
        key=lambda i: (-len(wanted & set(tokens(documents[i]))), ranking.index(i)),
    )


class LazyChromaIndex:
    """Do not open Chroma or download embeddings during unrelated order runs."""

    def __init__(self, path, embedding=None, collection="servora-knowledge"):
        self.path, self.embedding, self.name = path, embedding, collection
        self.version = embedding.version if embedding else "chroma-default-MiniLM-L6-v2"
        self._index = None

    def _get(self):
        if self._index is None:
            self._index = ChromaIndex(self.path, self.embedding, self.name)
        return self._index

    def upsert(self, chunks):
        if chunks:
            return self._get().upsert(chunks)

    def search(self, *args):
        return self._get().search(*args)

    def replace(self, records):
        return self._get().replace(records)


class CachedMiniLMEmbedding:
    """Pinned local Chroma ONNX model, CPU-only. Never downloads or falls back."""

    def __init__(self, model_dir=None):
        from pathlib import Path

        self.directory = (
            Path(model_dir)
            if model_dir
            else Path.home() / ".cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx"
        )
        files = [self.directory / name for name in ("model.onnx", "tokenizer.json")]
        if not all(p.is_file() for p in files):
            raise FileNotFoundError(
                "cached_minilm_model_required_no_automatic_download"
            )
        self.hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files
        }
        self.version = (
            "minilm-onnx-cpu-v1-"
            + self.hashes["model.onnx"][:12]
            + "-"
            + self.hashes["tokenizer.json"][:12]
        )
        self._function = None

    def __call__(self, texts):
        if self._function is None:
            import onnxruntime as ort
            from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2
            from tokenizers import Tokenizer

            function = ONNXMiniLM_L6_V2(preferred_providers=["CPUExecutionProvider"])
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            options.inter_op_num_threads = 1
            function.model = ort.InferenceSession(
                str(self.directory / "model.onnx"),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            tokenizer = Tokenizer.from_file(str(self.directory / "tokenizer.json"))
            tokenizer.enable_truncation(max_length=256)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]", length=256)
            function.tokenizer = tokenizer
            self._function = function
        return self._function._forward(texts).tolist()
