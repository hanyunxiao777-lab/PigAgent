"""计算工具共享的身份、规则和结果校验。所有业务阈值都由调用方提供。"""

import hashlib
import json
import math
import operator
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from functools import wraps
from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import load_matrix

# 选留名额与更新头数共用同一种十进制取整约定，恰好半头时向上取整。
ROUNDING = {"up": ROUND_CEILING, "down": ROUND_FLOOR, "nearest": ROUND_HALF_UP}


def tool(func):
    """包装第 08–16 项，将可预期的数据缺项转成 BLOCKED，保留函数签名与说明。"""

    @wraps(func)
    def execute(*args, **kwargs):
        """合并工具原始输出与统一状态，配置错误限于本次调用，不影响其他分支。"""
        try:
            if type(kwargs.get("preview", False)) is not bool:
                raise ValueError("preview 必须为布尔值")
            payload = func(*args, **kwargs)
            # 数值溢出不可作为有效结果传给下游，Python 调用和 JSON 命令行遵循相同规则。
            json.dumps(payload, allow_nan=False)
        except (
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            FileNotFoundError,
            ImportError,
            np.linalg.LinAlgError,
        ) as exc:
            payload = {"status": "BLOCKED", "issues": [str(exc)]}
        report = {
            "tool_id": func.__name__,
            "version": "1.0",
            "status": "SUCCEEDED",
            "issues": [],
            **payload,
        }
        # 直接调用工具和通过网站调度时返回同一份业务判断。
        from pig_agent.agent.planning.business_validation import outcome
        report["business"] = outcome(report, preview=kwargs.get("preview", False))
        return report

    return execute


def digest(value):
    """对算法参数和上游结果生成稳定标识，不依赖 Python 进程内哈希值。"""
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def number(x, field="数值"):
    """拒绝布尔、文本、缺失和无穷值。0 仍是合法的输入。"""
    if type(x) not in (float, int) or not math.isfinite(x):
        raise ValueError(f"{field} 需要有限数值")
    return float(x)


def count(x, field="数量"):
    """检查名额、上限和周期基数均为非负整数，禁止用布尔值充当名额。"""
    if type(x) is not int or x < 0:
        raise ValueError(f"{field} 需要非负整数")
    return x


def ids(values, label="个体"):
    """返回保持原始顺序的非空唯一编号清单，拒绝字符串被拆成单字。"""
    if (
        not isinstance(values, (list, tuple))
        or not values
        or not all(isinstance(x, str) and x.strip() for x in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f"{label}清单为空、重复或编号无效")
    return list(values)


def matrix(path, preview, *, final=True):
    """按文件摘要读矩阵。预览输入不得用于正式运算，最终矩阵必须通过最终质控。"""
    meta, data = load_matrix(Path(path))
    if type(preview) is not bool or (meta["preview"] and not preview):
        raise ValueError("预览输入仅可执行预览")
    if final and (meta["tool_id"] != "genotype_qc" or meta.get("stage") != "final"):
        raise ValueError("需要最终质控产物")
    ids([s.animal_id for s in data.samples], "样本对应的个体")
    return meta, data


OPS = {
    ">=": operator.ge,
    "≥": operator.ge,
    "<=": operator.le,
    "≤": operator.le,
    "=": operator.eq,
    ">": operator.gt,
    "<": operator.lt,
    "!=": operator.ne,
}


def evaluate(row, rules, mode="AND", units=None):
    """逐条记录命中依据并按三值逻辑合并。AND 存在假即假，OR 存在真即真。

    缺少任一必要输入时返回未知，除非其他已知条件足以确定结论。
    """
    if mode not in ("AND", "OR") or not rules:
        raise ValueError("需要非空条件与 AND/OR 组合方式")
    details = []
    for rule in rules:
        field, op, limit = rule["field"], rule["op"], rule["value"]
        if op not in OPS or type(limit) not in (str, bool, int, float):
            raise ValueError("条件缺少有效比较符或阈值")
        if type(limit) in (int, float):
            number(limit, field)
        if units is not None and rule.get("unit") != units.get(field):
            raise ValueError(f"{field} 的单位不匹配")
        value = row.get(field)
        match = None
        if value is not None:
            if type(limit) in (int, float):
                value, limit = number(value, field), number(limit, field)
            elif op not in ("=", "!=") or type(value) != type(limit):
                raise ValueError(f"{field} 比较值类型不一致")
            match = OPS[op](value, limit)
        details.append({"rule": rule, "actual": value, "match": match})
    checks = [d["match"] for d in details]
    decisive = mode == "OR"
    result = decisive if decisive in checks else (None if None in checks else not decisive)
    return result, details
