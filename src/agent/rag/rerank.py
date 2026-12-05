from __future__ import annotations

from functools import lru_cache


@lru_cache(maxsize=1)
def get_reranker() -> FlagReranker:
    """
    初始化并缓存重排序模型。
    避免每次请求都重新加载模型。
    """
    import torch
    from FlagEmbedding import FlagReranker

    device = "mps" if torch.backends.mps.is_available() else "cpu"

    return FlagReranker(
        "BAAI/bge-reranker-v2-m3",
        devices=[device],
        use_fp16=False,
    )


def rerank(
    query: str,
    candidates: list[dict],
    top_n: int = 5,
) -> list[dict]:
    """
    对 Milvus 召回的候选文档进行重排序。

    candidates 格式：
    [
        {
            "id": "chunk-001",
            "text": "文档内容",
            "source": "document.pdf"
        }
    ]
    """
    if not candidates or top_n <= 0:
        return []

    model = get_reranker()

    # 将问题和每个候选文档组成一对
    pairs = [[query, item["text"]] for item in candidates]

    # 一次批量计算相关性分数
    raw_scores = model.compute_score(pairs)
    try:
        scores = list(raw_scores)
    except TypeError:
        scores = [raw_scores]
    if len(scores) != len(candidates):
        raise ValueError("重排序评分数量与候选数量不一致")

    # 结合原始文档信息，保留来源和 ID
    results = [
        {
            **item,
            "rerank_score": float(score),
        }
        for item, score in zip(candidates, scores)
    ]

    # 分数从高到低排序
    results.sort(
        key=lambda x: x["rerank_score"],
        reverse=True,
    )

    return results[:top_n]
