"""Inherited retrieval algorithms; compatibility only. Servora uses governed knowledge tools."""
import asyncio
import hashlib
import json
import logging
from typing import List, Any, Tuple
from core.llm_utils import create_message, extract_text_content
logger = logging.getLogger(__name__)

class RetrievalPipeline:
    async def rewrite_query(self, query: str, n: int = 3) -> List[str]:
        """
        用 LLM 将原始查询改写为 n 个不同角度的子查询。

        目的：单一查询往往只能召回某一角度的文档，
        多角度子查询并行检索后合并，显著提升召回率。

        示例：
          原始: "退款流程"
          改写: ["如何申请退款", "退款需要多少天", "退款政策是什么"]
        """
        prompt = f"""将以下用户查询改写为 {n} 个不同角度的搜索子查询，用于检索知识库。
要求：每个子查询角度不同，覆盖原始问题的不同方面。
原始查询: "{query}"
返回 JSON 数组，例如: ["子查询1", "子查询2", "子查询3"]"""
        prompt = self._clean_text(prompt)
        try:
            resp = await asyncio.wait_for(create_message(self._client,
                stage="rag.rewrite",
                model=self._model, max_tokens=512, temperature=0.3,
                messages=[{"role": "user", "content": prompt}],
            ), timeout=10)
            raw = extract_text_content(resp.content)
            s, e = raw.find("["), raw.rfind("]") + 1
            queries = json.loads(raw[s:e])
            # 原始查询也保留，去重
            return list(dict.fromkeys([query] + [q[:2000] for q in queries if isinstance(q, str) and q.strip()][:n]))
        except Exception as ex:
            logger.warning(f"查询改写失败，使用原始查询: {ex}")
            return [query]


    async def _search_uncached(self, tool_name, query, top_k, context):
        from tooling.tool_manager import ToolResult
        # 1. 查询改写：生成多角度子查询
        sub_queries = await self.rewrite_query(query, n=3)
        logger.info(f"查询改写: {query!r} → {sub_queries}")

        # 2. 并行召回：所有子查询同时检索
        recall_k = max(top_k, 5)
        tasks = [
            self.call(tool_name, {"query": q, "top_k": recall_k}, context, use_cache=True)
            for q in sub_queries
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 3. 合并去重（按内容哈希去重）
        seen, merged = set(), []
        for r in results:
            if isinstance(r, ToolResult) and r.success and isinstance(r.data, list):
                for item in r.data:
                    identity = ({k: item.get(k) for k in ("document_id", "title", "content", "chunk")}
                                if isinstance(item, dict) and "content" in item else item)
                    key = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    if key not in seen:
                        seen.add(key)
                        merged.append(item)

        if not merged:
            return ToolResult(success=False, data=[], tool_name=tool_name, error="检索无可用结果：" + "; ".join(dict.fromkeys(r.error for r in results if isinstance(r, ToolResult) and r.error)))

        # 4. 重排：用 LLM 对合并结果按相关性打分，取 Top-K
        data, reranked = await self._rerank_with_status(query, merged, top_k)
        return ToolResult(success=True, data=data, tool_name=tool_name, reranked=reranked)


    async def _rerank(self, query: str, items: List[Any], top_k: int) -> List[Any]:
        data, _ = await self._rerank_with_status(query, items, top_k)
        return data


    async def _rerank_with_status(self, query: str, items: List[Any], top_k: int) -> Tuple[List[Any], bool]:
        """
        用 LLM 对召回结果重新打分排序。

        解决问题：向量检索的相似度分数不等于"对用户有用"，
        LLM 能理解语义相关性，重排后 Top-K 质量显著提升。
        """
        if len(items) <= top_k:
            return items, False

        # 将结果序列化为文本供 LLM 评分
        items_text = "\n".join(f"{i}. {json.dumps(item, ensure_ascii=False)[:200]}"
                               for i, item in enumerate(items))
        prompt = f"""根据用户查询，对以下检索结果按相关性打分（0-10），返回 JSON 数组。
用户查询: "{query}"
检索结果:
{items_text}

返回格式（按相关性降序排列的索引列表）: [最相关的索引, ..., 最不相关的索引]
只返回 JSON 数组，不要其他文字。"""
        prompt = self._clean_text(prompt)

        try:
            resp = await asyncio.wait_for(create_message(self._client,
                stage="rag.rerank",
                model=self._model, max_tokens=2048, temperature=0.0,
                messages=[{"role": "user", "content": prompt}],
            ), timeout=30)
            if getattr(resp, "stop_reason", None) == "max_tokens":
                raise ValueError("重排输出被截断")
            raw = extract_text_content(resp.content, separator="")
            decoder = json.JSONDecoder()
            order = None
            for index, char in enumerate(raw):
                if char == "[":
                    try:
                        candidate, _ = decoder.raw_decode(raw[index:])
                    except ValueError:
                        continue
                    if isinstance(candidate, list):
                        order = candidate
                        break
            if not order or any(type(i) is not int or not 0 <= i < len(items) for i in order):
                raise ValueError("重排索引必须是非空、有效的整数列表")
            # 去重后补齐模型遗漏的索引，避免召回结果无故消失。
            order = list(dict.fromkeys(order))
            order.extend(i for i in range(len(items)) if i not in order)
            return [items[i] for i in order[:top_k]], True
        except Exception as ex:
            logger.warning("重排失败，返回原始顺序: %s", type(ex).__name__)
            return items[:top_k], False
