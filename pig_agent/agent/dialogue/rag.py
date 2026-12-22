"""知识库。BGE-M3 稠密向量和中文 BM25 并行召回，以 RRF 融合名次并回查父块。"""

import hashlib
import json
import math
import os
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import numpy as np

from pig_agent.config import concurrency_limit, retrieval_enabled, setting
from pig_agent.clients.milvus import MilvusKnowledgeClient
from pig_agent.devices import accelerated, preference
from pig_agent.agent.state import encode


def terms(text):
    """保留 FCR、ssGBLUP 等完整词，中文连续片段拆成单字与相邻双字，索引和查询共用。"""
    tokens = []
    for word in re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.lower()):
        if word[0].isascii():
            tokens.append(word)
        else:
            tokens.extend(word)
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
    return tokens


class BM25:
    """保存每个子块的词频、长度和倒排表。查询时只累加命中词的文档贡献。"""

    def __init__(self, texts):
        """以子块为文档计算词频和平均长度，建立供 BM25 查询的倒排索引。"""
        self.lengths = []
        self.postings = {}
        for i, text in enumerate(texts):
            counts = Counter(terms(text))
            self.lengths.append(sum(counts.values()))
            for word, n in counts.items():
                self.postings.setdefault(word, []).append((i, n))
        self.average = max(1, sum(self.lengths) / len(self.lengths))

    def search(self, query, k):
        """采用 k1=1.2、b=0.75 和正值 IDF。不存在的词不产生虚假的命中。"""
        scores = Counter()
        for word in sorted(set(terms(query))):
            docs = self.postings.get(word, [])
            idf = math.log1p((len(self.lengths) - len(docs) + 0.5) / (len(docs) + 0.5))
            for i, n in docs:
                scores[i] += idf * n * 2.2 / (n + 1.2 * (0.25 + 0.75 * self.lengths[i] / self.average))
        return [i for i, _ in scores.most_common(k)]


class BGE:
    """在本机运行 BAAI/bge-m3 的稠密编码器。文档和问题使用相同版本与归一化方式。"""

    def __init__(self, config, *, download_model=False):
        """接受模型仓库名或本地目录。只有显式联网建库时才允许获取缺失的权重。"""
        self.name = setting(config, "retrieval", "model_path", "BAAI/bge-m3").strip()
        self.download_model = download_model
        self.device = preference()
        self.gpu_limit = concurrency_limit(config, "gpu_slots")
        self.batch = int(setting(config, "retrieval", "batch_size", "4"))
        if not 1 <= self.batch <= 128:
            raise ValueError("batch_size 需要在 1 至 128 之间")
        self.model = None
        self.lock = threading.Lock()
        self.diagnostics = {}

    def _load(self):
        """加载同一来源的分词器和模型，任一失败都不发布半初始化的编码器。"""
        from transformers import AutoModel, AutoTokenizer

        # 下载只提供模型名。待编码的知识正文和查询始终在本地处理。
        options = {"local_files_only": not self.download_model, "trust_remote_code": False}
        try:
            tokenizer = AutoTokenizer.from_pretrained(self.name, **options)
            model = AutoModel.from_pretrained(self.name, **options).eval()
        except OSError as exc:
            if self.download_model:
                raise RuntimeError("模型获取失败，请检查网络、磁盘空间和 [retrieval] model_path，或指定完整本地目录") from exc
            raise RuntimeError("未能加载本地模型。首次建库请加 --download-model，离线环境请设置 [retrieval] model_path") from exc
        if model.config.hidden_size != 1024:
            raise ValueError("需要 1024 维 BGE-M3 模型")
        self.tokenizer, self.model = tokenizer, model

    def encode(self, texts):
        """串行保护同一编码器的设备迁移，GPU 计算结束后释放显存供其他计算进程使用。"""
        with self.lock:
            if self.model is None:
                self._load()

            def run(device):
                """按小批量取最后一层首标记向量。只在 CUDA 上启用半精度自动混合计算。"""
                import torch

                vectors = []
                try:
                    self.model.to(device)
                    with torch.inference_mode(), torch.autocast("cuda", enabled=device == "cuda"):
                        for i in range(0, len(texts), self.batch):
                            batch = self.tokenizer(
                                texts[i : i + self.batch],
                                padding=True,
                                truncation=True,
                                max_length=1024,
                                return_tensors="pt",
                            ).to(device)
                            cls = self.model(**batch).last_hidden_state[:, 0, :].float()
                            vectors.append(torch.nn.functional.normalize(cls, dim=1).cpu().numpy())
                    return np.vstack(vectors), {
                        "model": self.name,
                        "revision": getattr(self.model.config, "_commit_hash", None),
                    }
                finally:
                    if device == "cuda":
                        self.model.cpu()
                        torch.cuda.empty_cache()

            result, self.diagnostics = accelerated(run, self.device, gpu_limit=self.gpu_limit)
            return result


def sections(text):
    """按 Markdown 标题切分父段。跳过代码围栏，防止把示例命令或图形语法当作业务规则。"""
    heading = "正文"
    lines = []
    fenced = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            if re.match(r"^#{1,6}\s+", line):
                if lines:
                    yield heading, "\n".join(lines)
                heading = line.lstrip("# ").strip()
                lines = []
            elif line.strip():
                lines.append(line.strip())
    if lines:
        yield heading, "\n".join(lines)


def unit_vectors(vectors, count):
    """拒绝损坏、无穷或全零向量，确保点积就是余弦相似度。"""
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.shape != (count, 1024) or not np.isfinite(matrix).all():
        raise ValueError("向量维度、数量或数值异常")
    lengths = np.linalg.norm(matrix, axis=1, keepdims=True)
    if (lengths == 0).any():
        raise ValueError("嵌入返回了零向量")
    return matrix / lengths


_encoder_lock = threading.Lock()
_encoders = {}


def shared_encoder(config):
    """按模型路径、计算设备、批量大小和 GPU 并发上限复用权重。只共享编码器，不共享知识正文和检索快照。"""
    candidate = BGE(config)
    key = (candidate.name, candidate.device, candidate.batch, candidate.gpu_limit)
    with _encoder_lock:
        return _encoders.setdefault(key, candidate)


class KnowledgeBase:
    """工作空间内的只读检索快照。构建完成后原子替换索引，避免查询读到半个文件。"""

    def __init__(self, root, config, encoder=None, *, download_model=False, resources=None):
        """读取分块与召回配置。默认仅使用本地模型，也可注入相同接口的编码器。"""
        # 命令行建库、搜索和直接调用共用此入口。关闭时在创建编码器和访问索引前退出。
        if not retrieval_enabled(config):
            raise ValueError("RAG 已关闭，建库或搜索前请将 [retrieval] enabled 设为 true，并检查环境变量 PIGAGENT_RETRIEVAL_ENABLED")
        self.milvus = MilvusKnowledgeClient(config)
        # 本地与远端使用不同的快照，切换开关时不会读到另一后端的向量或授权信息。
        self.remote = self.milvus.options is not None
        self.path = Path(root) / (f"knowledge.{self.milvus.target}.npz" if self.remote else "knowledge.npz")
        # 显式下载使用独立实例，避免普通查询继承联网权限。编码器内部的锁保护并发推理。
        self.encoder = encoder or (BGE(config, download_model=True) if download_model else shared_encoder(config))
        self.resources = resources
        self.k = int(setting(config, "retrieval", "retrieval_k", "10"))
        self.m = int(setting(config, "retrieval", "candidate_m", "3"))
        self.parent = int(setting(config, "retrieval", "parent_chunk_size", "1200"))
        self.child = int(setting(config, "retrieval", "child_chunk_size", "300"))
        self.overlap = int(setting(config, "retrieval", "chunk_overlap", "50"))
        if not 0 < self.m <= self.k or not 0 <= self.overlap < self.child <= self.parent:
            raise ValueError("分块长度、重叠或召回数量配置无效")
        self._snapshot = None
        self._lock = threading.Lock()

    def build(self, paths, *, allow_llm=False):
        """仅索引显式选择的 UTF-8 文本。每次全量构建独立版本，并保存允许外发的范围。"""
        if type(allow_llm) is not bool:
            raise TypeError("授权标记必须为布尔值")
        parents, children = [], []
        seen = set()
        for path in map(Path, paths):
            if path.suffix.lower() not in (".md", ".txt") or not path.is_file():
                raise ValueError("知识文件必须是 Markdown 或 TXT")
            text = path.read_text(encoding="utf-8-sig")
            checksum = hashlib.sha256(text.encode()).hexdigest()
            if checksum in seen:
                continue
            seen.add(checksum)
            for title, body in sections(text):
                for offset in range(0, len(body), self.parent):
                    chunk = body[offset : offset + self.parent]
                    index = len(parents)
                    parents.append(
                        dict(
                            source=path.name, version=checksum, section=title, offset=offset, text=chunk
                        )
                    )
                    for j in range(0, len(chunk), self.child - self.overlap):
                        children.append(
                            dict(parent=index, text=title + "\n" + chunk[j : j + self.child])
                        )
                        if j + self.child >= len(chunk):
                            break
        if not children:
            raise ValueError("没有可用的知识正文")
        from pig_agent.devices import resource_scope
        with resource_scope(self.resources):
            vectors = unit_vectors(self.encoder.encode([c["text"] for c in children]), len(children))
        meta = dict(
            version=uuid4().hex,
            allow_llm=allow_llm,
            encoder=self.encoder.name,
            revision=self.encoder.diagnostics.get("revision"),
            parents=parents,
            children=children,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(meta["version"] + ".npz")
        try:
            if self.remote:
                # 先写独立远端版本。失败不会替换当前本地索引，旧请求仍可使用原版本。
                self.milvus.build(meta["version"], vectors)
                np.savez_compressed(tmp, meta=encode(meta))
            else:
                np.savez_compressed(tmp, meta=encode(meta), vectors=vectors)
            os.replace(tmp, self.path)
        finally:
            # 失败的临时文件可能含有未授权的知识正文，不将其残留在工作空间。
            tmp.unlink(missing_ok=True)
        return dict(
            version=meta["version"],
            parents=len(parents),
            children=len(children),
            allow_llm=allow_llm,
            **self.encoder.diagnostics,
        )

    def _load(self):
        """按文件变化重载父子块和词频索引，单次请求固定使用同一份快照。"""
        with self._lock:
            stamp = self.path.stat()
            signature = (stamp.st_mtime_ns, stamp.st_size, stamp.st_ino)
            if self._snapshot is None or self._snapshot[0] != signature:
                with np.load(self.path, allow_pickle=False) as data:
                    meta = json.loads(str(data["meta"]))
                    children = meta["children"]
                    vectors = None if self.remote else unit_vectors(data["vectors"], len(children))
                if meta["encoder"] != self.encoder.name:
                    raise ValueError("嵌入模型已更换，请重新建库")
                self._snapshot = (signature, meta, vectors, BM25([c["text"] for c in children]))
            return self._snapshot[1:]

    def search(self, query, *, for_llm=False):
        """并发执行 BGE-M3 和 BM25，按倒数名次和融合并去重父块。无额外重排模型。"""
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("查询长度应为 1 至 2000 个字符")
        meta, vectors, sparse = self._load()
        if for_llm and meta.get("allow_llm") is not True:
            raise PermissionError("本知识库仅供本地检索，未授权将片段传给 LLM")
        with ThreadPoolExecutor(max_workers=1) as pool:
            keywords = pool.submit(sparse.search, query, self.k)
            from pig_agent.devices import resource_scope
            with resource_scope(self.resources):
                vector = unit_vectors(self.encoder.encode([query]), 1)[0]
            if meta["revision"] != self.encoder.diagnostics.get("revision"):
                raise ValueError("嵌入权重版本已更换，请重新建库")
            if self.remote:
                dense = self.milvus.search(meta["version"], vector, len(meta["children"]), self.k)
            else:
                dense = np.argsort(-(vectors @ vector), kind="stable")[: self.k].tolist()
            lexical = keywords.result()
        scores = Counter()
        for ranking in (dense, lexical):
            for rank, i in enumerate(ranking, 1):
                scores[i] += 1 / (60 + rank)
        hits = []
        used = set()
        # RRF 即使无关也会排出名次。交给模型前要求命中至少一个有意义的词组或术语。
        # 保留本地人工搜索的纯语义候选，避免主动查资料时损失同义词召回。
        keywords = {word for word in terms(query) if len(word) > 1}
        for i, score in scores.most_common(self.k):
            if for_llm and not keywords.intersection(terms(meta["children"][i]["text"])):
                continue
            child = meta["children"][i]
            parent = child["parent"]
            if parent in used:
                continue
            used.add(parent)
            hits.append(
                dict(
                    **meta["parents"][parent],
                    parent_id=parent,
                    score=score,
                    dense_rank=dense.index(i) + 1 if i in dense else None,
                    bm25_rank=lexical.index(i) + 1 if i in lexical else None,
                )
            )
            if len(hits) == self.m:
                break
        return dict(index_version=meta["version"], hits=hits, **self.encoder.diagnostics)
