"""账户工作区内的显式长期偏好。只允许类型化的非授权字段。"""
import re


def components(store):
    with store.reader() as con:
        row = con.execute("SELECT value FROM agent_preferences WHERE id=?", ("pca",)).fetchone()
    return row[0] if row and type(row[0]) is int and 1 <= row[0] <= 100 else None


def command(store, text):
    if text == "/memory":
        value = components(store)
        return f"默认 PCA 主成分数为 {value}。" if value else "未设置 PCA 偏好。"
    match = re.fullmatch(r"/memory pca ([1-9][0-9]?|100)", text)
    if not match and text != "/memory clear":
        raise ValueError("支持 /memory、/memory pca 1至100、/memory clear")
    with store.write() as con:
        if match:
            value = int(match[1])
            con.execute("INSERT INTO agent_preferences (id,value) VALUES (?,?) "
                        "ON DUPLICATE KEY UPDATE value=?", ("pca", value, value))
            return f"已保存 PCA 主成分数偏好 {value}，仅用于推荐。"
        con.execute("DELETE FROM agent_preferences WHERE id=?", ("pca",))
    return "已清除 PCA 偏好。"
