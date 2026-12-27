"""在内存中的表格上计算可核对的统计量，不读取模型指定的路径。"""
import re
from decimal import Decimal, localcontext


def quantitative(task):
    return re.search(r"最高|最低|最大|最小|前[两一二三\d]|排名|排序|分差|总和|合计|求和|总计|top\b|\b(sum|max|min|rank)\b", task, re.I)


def rectangular(columns, rows):
    return (isinstance(columns, list) and 1 <= len(columns) <= 100
            and all(isinstance(c, str) and c.strip() for c in columns)
            and len(set(columns)) == len(columns) and isinstance(rows, list) and bool(rows)
            and all(isinstance(r, list) and len(r) == len(columns)
                    and all(type(v) in (str, int, float, bool, type(None)) for v in r) for r in rows))


def statistics(columns, rows, task):
    """只对明确点名且数值完整的列计算。保留条件和行号，避免误用其他筛选范围。"""
    if not quantitative(task) or not rectangular(columns, rows) or any(len(c) > 80 for c in columns):
        return []
    groups = [({}, list(range(len(rows))))]
    for i, col in enumerate(columns):
        if col not in task or col.lower() not in ("状态", "区域", "分组", "组别", "status", "group", "region"):
            continue
        values = {r[i] for r in rows}
        if len(values) <= 12:
            matches = [v for v in values if isinstance(v, str) and v and v in task]
            if len(matches) == 1:
                groups.append(({col: matches[0]}, [j for j,r in enumerate(rows) if r[i] == matches[0]]))
                break
    output = []
    for i, col in enumerate(columns):
        if col.casefold() not in task.casefold() or not all(re.fullmatch(r"[+-]?\d{1,20}(?:\.\d{1,12})?", str(r[i]).strip()) for r in rows):
            continue
        numbers = [Decimal(str(r[i]).strip()) for r in rows]
        for condition, indices in groups:
            ranked = sorted(indices, key=numbers.__getitem__, reverse=True)
            def evidence(j):
                return {"row_number": j+1, "value": str(numbers[j]),
                        "cells": {k:v for k,v in zip(columns[:12], rows[j]) if len(str(v)) <= 60}}
            with localcontext() as ctx:
                ctx.prec = 48
                item = dict(column=col, where=condition, count=len(indices),
                            sum=str(sum(numbers[j] for j in indices)),
                            top_two=[evidence(j) for j in ranked[:2]], minimum=evidence(ranked[-1]))
                if len(ranked) > 1:
                    item["top_gap"] = str(numbers[ranked[0]] - numbers[ranked[1]])
            output.append(item)
        if len(output) >= 2:
            break
    return output


def compact_table(data):
    """只合并类型和值均相同的列，行号和原始表保留供回查。"""
    cols, rows = data.get("columns"), data.get("rows")
    if (data.get("preview_truncated") is not False or not rectangular(cols, rows) or len(rows) < 2
            or data.get("row_count") != len(rows) or "constant_columns" in data):
        return data
    constants = {col: rows[0][i] for i,col in enumerate(cols)
                 if all(type(row[i]) is type(rows[0][i]) and row[i] == rows[0][i] for row in rows)}
    if not constants:
        return data
    keep = [i for i,col in enumerate(cols) if col not in constants]
    return dict(data, columns=[cols[i] for i in keep], constant_columns=constants,
                rows=[[r[i] for i in keep] for r in rows])
