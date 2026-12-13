"""为 BGE-M3 提供可切换的 Milvus 稠密向量库，文档正文及 BM25 留在本机。"""

import re
from contextlib import contextmanager

from ..config import setting
from .database import connection_options, namespace


class MilvusKnowledgeClient:
    """用随机版本隔离建库与查询。发布新快照前不会改动旧版本的向量。"""

    def __init__(self, config):
        """校验启用状态和专用集合名，仅在实际建库或查询时建立网络连接。"""
        self.options = connection_options(config, "milvus")
        if self.options is None:
            return
        self.collection = setting(config, "milvus", "collection_name").strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,254}", self.collection):
            raise ValueError("请为 [milvus] collection_name 指定合法的专用集合名称")
        self.target = namespace(self.options["host"], self.options["port"],
                                self.options["database"], self.collection)

    @contextmanager
    def connection(self):
        """为本次请求建立短连接并释放。驱动异常可能带地址或认证信息，统一改为脱敏错误。"""
        from pymilvus import MilvusClient
        from pymilvus.exceptions import MilvusException

        opts = self.options
        try:
            client = MilvusClient(uri=f"http://{opts['host']}:{opts['port']}", user=opts["username"],
                                  password=opts["password"], db_name=opts["database"], timeout=10)
            try:
                yield client
            finally:
                client.close()
        except (MilvusException, OSError) as exc:
            raise RuntimeError(f"Milvus 操作失败（{type(exc).__name__}），请检查服务、权限与集合") from None

    def build(self, version, vectors):
        """首次创建专用集合，分批写入向量和版本号。拒绝发布只写入部分子块的索引。"""
        with self.connection() as client:
            if not client.has_collection(self.collection, timeout=10):
                client.create_collection(collection_name=self.collection, dimension=1024, id_type="string",
                                         max_length=64, metric_type="COSINE", enable_dynamic_field=True,
                                         timeout=60)
            for start in range(0, len(vectors), 256):
                records = [{"id": f"{version}_{i}", "version": version, "vector": vectors[i].tolist()}
                           for i in range(start, min(start + 256, len(vectors)))]
                result = client.insert(collection_name=self.collection, data=records, timeout=30)
                if result["insert_count"] != len(records):
                    raise RuntimeError("Milvus 未完整写入本次向量，保留原索引")
            client.flush(self.collection, timeout=60)
            client.load_collection(self.collection, timeout=60)

    def search(self, version, vector, count, limit):
        """限定已发布版本，验证返回主键与子块范围，避免错配历史知识或其他工作空间。"""
        if not re.fullmatch("[0-9a-f]{32}", version):
            raise ValueError("知识库版本无效")
        size = min(limit, count)
        with self.connection() as client:
            hits = client.search(collection_name=self.collection, data=[vector.tolist()],
                                 filter=f'version == "{version}"', limit=size, consistency_level="Strong",
                                 search_params={"metric_type": "COSINE"}, timeout=15)[0]
        indices = []
        for hit in hits:
            prefix, _, key = str(hit["id"]).partition("_")
            if prefix != version or not key.isdigit() or not 0 <= int(key) < count:
                raise ValueError("Milvus 返回的子块编号与本地索引不匹配")
            indices.append(int(key))
        if len(set(indices)) != size:
            raise ValueError("Milvus 索引缺失或不完整，请重新建库")
        return indices
