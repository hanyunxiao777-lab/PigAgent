from functools import lru_cache


@lru_cache(maxsize=1)
def public_index():
    from pig_agent.agent.ingestion.library import LIBRARY, knowledge_files
    from pig_agent.agent.dialogue.rag import BM25, sections
    rows = [(path.name, title, text) for path in knowledge_files(list(LIBRARY["knowledge"]))
            for title, text in sections(path.read_text(encoding="utf8"))]
    return rows, BM25([title+" "+body for _,title,body in rows])


def references(tools):
    terms = {"run_pca":"主成分 PCA", "genotype_qc":"芯片质控", "fit_model":"育种值 评估",
             "compute_index":"选择指数", "match_pairs":"选配", "compute_replacements":"后备更新",
             "impute":"基因型填充", "compare_models":"验证集 模型比较", "cull_animals":"淘汰"}
    query = " ".join(terms[t] for t in sorted(set(tools)) if t in terms)
    rows, index = public_index()
    hits = []
    for i in index.search(query, 12):
        source, section, body = rows[i]
        if any(term in section + body for term in query.split()):
            hits.append(dict(source=source, section=section))
        if len(hits) == 2:
            break
    return hits


def explain(codes):
    from pig_agent.agent.diagnostics.rules import REMEDIES
    return [dict(code=code, advice=REMEDIES[code]) for code in sorted(set(codes)) if code in REMEDIES]


def run(turn):
    if turn.search is None:
        return {"retrieval": "DISABLED"}
    evidence = turn.search(turn.text[:2000])
    return {"retrieval": evidence["status"], "hits": len(evidence["hits"]), "evidence": evidence}
