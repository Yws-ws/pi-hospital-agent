"""Bounded, public-only cross-request memory for the two-turn experiment."""
import re

from .policy import DIRECTORY


# Only copy complete service questions composed of these words. Unknown text,
# names, identifiers and patient narratives fall back to public directory titles.
_PUBLIC_QUESTION = re.compile(
    r"(?:(?:请问|请|门诊|服务台|周六|周日|午间|几点|开门|开放|吗|在哪里|哪里|怎么|如何|走|"
    r"去|从|进|东门|入口|坡道|无障碍|轮椅|停车|已经挂好了|还没挂号|挂号|报到|医保|费用|药房|儿科|口腔科|全科|号源|"
    r"\b(?:where|when|is|are|the|on|open|saturday|at|noon|clinic|entrance|ramp|wheelchairs?|parking|desk|pharmacy)\b)| )+",
    re.IGNORECASE)
_CLAUSES = re.compile(r"[。！？!?；;，,\n]+|\.(?=\s|$)")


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
