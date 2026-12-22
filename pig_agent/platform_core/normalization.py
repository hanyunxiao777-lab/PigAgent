"""Convert tool values to portable JSON without silently inventing numeric facts."""
from dataclasses import fields, is_dataclass
from datetime import date
from decimal import Decimal
from math import isfinite

from pydantic import BaseModel


def normalize_result(value, *, missing=None):
    """Strict by default. Exploratory callers may collect JSON pointers to missing values."""
    def visit(item, path, depth):
        if depth > 48:
            raise ValueError("工具结果嵌套过深或存在循环引用")
        if item is None or type(item) in (str, int, bool):
            return item
        if isinstance(item, (float, Decimal)):
            finite = item.is_finite() if isinstance(item, Decimal) else isfinite(item)
            if finite:
                return str(item) if isinstance(item, Decimal) else float(item)
            if missing is None:
                raise ValueError("正式工具结果含非有限数值")
            missing.append(path)
            return None
        if isinstance(item, date):
            return item.isoformat()
        if isinstance(item, BaseModel):
            item = item.model_dump(mode="python", exclude_unset=True)
        elif is_dataclass(item) and not isinstance(item, type):
            item = {f.name: getattr(item, f.name) for f in fields(item)}
        elif type(item).__module__.split(".")[0] == "numpy" and getattr(item, "ndim", None) == 0:
            return visit(item.item(), path, depth + 1)
        if isinstance(item, dict):
            if not all(isinstance(k, str) for k in item):
                raise ValueError("工具字段名必须为字符串")
            return {k: visit(v, path + "/" + k.replace("~", "~0").replace("/", "~1"), depth + 1)
                    for k, v in item.items()}
        if isinstance(item, (tuple, list)):
            return [visit(v, f"{path}/{i}", depth + 1) for i, v in enumerate(item)]
        raise ValueError("不支持的工具结果类型")

    return visit(value, "", 0)
