"""Exercise the configured loopback model with a disposable feed-efficiency preview."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.dialogue.react import Conversation
from pig_agent.clients import LLMClient
from pig_agent.config import setting


def ask(chat, seq, text):
    chat.checkpoint_scope = ("feed", seq)
    start = perf_counter()
    result = chat.ask(text)
    facts = result["reply"]["facts"]
    state = facts["supervisor"]
    print(json.dumps(dict(turn=seq, planner=state["planner"], waves=state["waves"],
                          intent=state["intent"], delivery=facts["delivery"],
                          seconds=round(perf_counter()-start, 2), actions=result["actions"],
                          calls=chat.last_trace["llm_calls"], input_tokens=chat.last_trace["input_tokens"],
                          output_tokens=chat.last_trace["output_tokens"]), ensure_ascii=False), flush=True)
    return result


def exercise(agent, client):
    inputs, sample = scenario("03_feed")
    base = agent.draft_plan(dict(sample["settings"], inputs=inputs))
    run = agent.preview(base["plan_id"])
    chat = Conversation(agent, run_id=run["run_id"], client=client)
    first = ask(chat, 0, "只看当前饲料效率模型的结果，说明模型和验证情况，不要修改方案或重新计算。")
    assert "plan" not in first and "GEBV" in first["answer"]
    second = ask(chat, 1, "请先检查表型质量，再追加模型对比试算，使用系统提供的候选方案，生成一份待确认的草案。")
    assert second["reply"]["facts"]["delivery"]["status"] == "WAITING_APPROVAL"
    assert second["reply"]["facts"]["supervisor"]["planner"] == "llm"
    assert "compare" in second["plan"]["changes"]["compute"]
    assert agent.store.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    # The driver approves only this synthetic preview.
    trial = agent.preview(second["plan"]["plan_id"])
    assert trial["status"] == "SUCCEEDED"
    follow = Conversation(agent, run_id=trial["run_id"], client=client)
    third = ask(follow, 2, "只比较已有的模型试算结果，列出每个模型的 RMSE 和相关系数，说明能否选出最优模型。")
    rows = agent.evidence(trial["run_id"])["trial"]["rows"]
    assert len(rows) == 5 and "plan" not in third
    assert third["reply"]["facts"]["delivery"]["status"] == "COMPLETED"
    entries = third["answer"].split("；")
    for row in rows:
        metrics = row["metrics"]
        assert metrics["covered"] == 16
        entry = next((s for s in entries if f" {row['model']}，" in s
                      and f"相关系数 {metrics['correlation']:.6g}，" in s
                      and f"RMSE {metrics['rmse']:.6g} " in s), None)
        assert entry is not None, row["step"]
        entries.remove(entry)
    status = ask(follow, 3, "查看当前运行状态")
    assert follow.last_trace["llm_calls"] == 0 and "plan" not in status


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        agent = ExampleAgent(Path(tmp))
        config = agent.store.config
        try:
            url = urlsplit(setting(config, "llm", "base_url"))
            if url.hostname not in {"localhost", "127.0.0.1", "::1"} or url.scheme != "http":
                raise ValueError("请配置本地回环模型地址")
            for section in ("domain_llm", "retrieval"):
                if setting(config, section, "enabled", "false").lower() not in {"false","0","no","off"}:
                    raise ValueError("本地测试需关闭额外模型和检索")
            client = LLMClient(config, max_retries=0)
            try:
                exercise(agent, client)
            finally:
                client.close()
        finally:
            agent.store.db.close()
