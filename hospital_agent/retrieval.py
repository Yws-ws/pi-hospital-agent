"""Resolve explicit references against public service goals. Never index patient content."""
import logging
import re

from .policy import DIRECTORY

log = logging.getLogger("uvicorn.error")
MODEL_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
REVISIT = re.compile(r"回到|再说|继续说|再讲|之前的|回头说|重提|\bback to\b|\brevisit\b", re.I)

# 生成和检索共用同一套公开目标。别名只参与检索，不扩大允许写入记忆的值域。
GOALS = {
    **{k: [entry["title"]] for k, entry in DIRECTORY.items()},
    "travel": ["轮椅借用", "无障碍坡道", "停车位置", "医院入口"],
    "registration": ["挂号流程", "报到流程"],
    "insurance": ["医保结算", "挂号费用"],
    "pharmacy": ["药房位置", "药师服务时间"],
    **{k: [DIRECTORY[k]["title"], name + "位置"]
       for k, name in (("pediatrics", "儿科"), ("dental", "口腔科"), ("general", "全科"))},
}
ALIASES = {
    "轮椅借用": ("轮椅", "代步设备", "代步工具", "行动辅助设备", "wheelchair", "mobility aid"),
    "无障碍坡道": ("坡道", "不用走楼梯的坡道", "ramp"),
    "停车位置": ("停车", "停放车辆", "车子停哪儿", "parking"),
    "医院入口": ("医院大门", "入口", "entrance"),
    "医保结算": ("医保", "社保卡怎么报销", "insurance"),
    "挂号费用": ("挂号费", "挂号多少钱", "registration fee"),
    "药房位置": ("药房", "在哪里取药", "pharmacy"),
    "服务时间": ("门诊几点开门", "opening hours"),
}
PHRASES = {phrase: goal for group in GOALS.values() for goal in group
           for phrase in (goal, *ALIASES.get(goal, ()))}
# 短别名仅用于字面匹配，避免“医保”等短词把含糊的设备问题拉向无关主题。
VECTOR_PHRASES = {p: g for p, g in PHRASES.items() if p == g or len(p) >= 4}


def named_goals(question):
    text = question.casefold()
    matches = [p for p in PHRASES if p in text]
    # “药师服务时间”优先于其中的“服务时间”。
    return {PHRASES[p] for p in matches if not any(p != q and p in q for q in matches)}


def best_goal(scores):
    # 同一目标的多个别名只占一个名次。比较整个目录，不能强行把无关问题归给仅有的历史目标。
    top = {}
    for goal, score in zip(VECTOR_PHRASES.values(), scores, strict=True):
        top[goal] = max(top.get(goal, -1), float(score))
    (goal, score), (_, second) = sorted(top.items(), key=lambda pair: pair[1], reverse=True)[:2]
    return goal if score >= 0.70 and score - second >= 0.10 else None


def load_search():
    """Load once at startup from a local snapshot. No model downloads during service."""
    try:
        from huggingface_hub import snapshot_download
        from sentence_transformers import SentenceTransformer

        path = snapshot_download(MODEL_ID, local_files_only=True)
        model = SentenceTransformer(path, device="cpu", local_files_only=True)
        vectors = model.encode(list(VECTOR_PHRASES), normalize_embeddings=True, show_progress_bar=False)
    except Exception:
        log.warning("memory_search mode=labels reason=local_model_unavailable")
        return None

    def search(text):
        # 归一化向量的点积就是余弦相似度。只缓存目录向量，查询向量随本次调用释放。
        vector = model.encode(text, normalize_embeddings=True, show_progress_bar=False)
        return best_goal(vectors @ vector)

    log.info("memory_search mode=local_vectors")
    return search
