"""Bounded, public-only cross-request memory and the first public subject."""
import re

from .policy import DIRECTORY


# Only copy complete service questions composed of these words. Unknown text,
# names, identifiers and patient narratives fall back to public directory titles.
_PUBLIC_QUESTION = re.compile(
    r"(?:(?:请问|请|门诊|服务台|周六|周日|午间|几点|开门|开放|吗|在哪里|哪里|怎么|如何|走|"
    r"去|从|进|东门|入口|坡道|无障碍|轮椅|停车|有没有|可以|代步|设备|的|借用?|不用|爬楼梯|路线|"
    r"已经挂好了|还没挂号|挂号|报到|医保|费用|药房|儿科|口腔科|全科|号源|"
    r"\b(?:where|when|is|are|the|on|open|saturday|at|noon|clinic|entrance|ramp|wheelchairs?|parking|desk|pharmacy)\b)| )+",
    re.IGNORECASE)
_CLAUSES = re.compile(r"[。！？!?；;，,\n]+|\.(?=\s|$)")


def first_subject(question, topics, clarification):
    # 轮椅、坡道、停车共用一个目录 ID。首问退出两轮窗口后，只保留固定意图词，不复制原文。
    labels = {"轮椅": "轮椅|wheelchair", "坡道": "坡道|无障碍|ramp|accessible",
              "停车": "停车|parking", "入口": "入口|东门|entrance|gate", "位置": "哪里|在哪|怎么走|where",
              "开放时间": "时间|几点|开放|open|hours", "号源": "号源|有号|余号|slots?",
              "挂号": "挂号|register", "报到": "报到|check.in", "费用": "费用|多少钱|fee|cost"}
    focus = [label for label, pattern in labels.items() if re.search(pattern, question, re.I)]
    return {"topics": topics, "focus": focus[:3], "askedAbout": clarification}


def returns_to_first(question):
    return bool(re.search(
        r"(?:回到|回去说|回头说|再说|再讲|再问|继续|重提)(?:一下)?(?:我|咱们)?(?:最开始|刚开始|最初|最早|一开始|第一个|第一条|第一轮|开头)"
        r"|(?:最开始|刚开始|最初|最早|一开始|第一个|第一条|第一轮|开头)(?:我)?(?:问的|说的|的?(?:那个)?(?:问题|话题|事))"
        r"|\b(?:first|original|initial) (?:question|topic|issue)\b", question, re.I))


def public_exchange(question, reply, topics, language, clarification):
    """Store matched question clauses and verified answer excerpts, never free text."""
    titles = "、".join(DIRECTORY[key]["title"] for key in topics) or "就医流程"
    questions = [part.strip() for part in _CLAUSES.split(question) if _PUBLIC_QUESTION.fullmatch(part.strip())]
    public_clauses = set()
    for key in topics:
        for field in (("text_en", "brief_en") if language == "en" else ("text", "brief")):
            public_clauses.update(s.strip() for s in _CLAUSES.split(DIRECTORY[key].get(field, "")) if s.strip())
    answers = [part.strip() for part in _CLAUSES.split(reply) if part.strip() in public_clauses]
    answer = "；".join(dict.fromkeys(answers)) or "答复涉及：" + titles
    if clarification:
        answer += "（客服曾追问：" + clarification + "）"
    return {"question": "；".join(dict.fromkeys(questions)) or "咨询：" + titles,
            "answer": answer, "topics": topics, "askedAbout": clarification}


def fold_history(archive, exchanges):
    topics = [*archive.get("answeredPublicTopics", []), *(key for e in exchanges for key in e["topics"])]
    asked = [*archive.get("askedAbout", []), *(e["askedAbout"] for e in exchanges if e["askedAbout"])]
    return {"answeredPublicTopics": list(reversed(list(dict.fromkeys(reversed(topics)))[:4])),
            "askedAbout": list(dict.fromkeys(asked))}
