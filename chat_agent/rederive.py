"""按依赖顺序重算任务结论。没有可验证推导规则的旧结论从有效视图删除。"""
import re
from collections import deque
from hashlib import sha256


def parse_edit(key, text, value):
    """解析界面展示的字段；自由文本修订可独立保留，但不得冒充可计算的数值。"""
    if key.endswith(":limit"):
        m = re.fullmatch(r"([\w-]+)\s*·\s*上限\s*(\d{1,12})", text)
        if m:
            return dict(group=m[1], maximum=int(m[2]))
    elif key.endswith(":exclude"):
        m = re.fullmatch(r"撤销\s*·\s*([\w、-]+)", text)
        if m:
            return [] if m[1]=="无" else m[1].split("、")
    elif key.endswith(":accepted"):
        m = re.fullmatch(r"([\w-]+)\s*·\s*(入选|排除)", text)
        if m and m[1]==key.split(":")[-2]:
            return m[2]=="入选"
    elif isinstance(value,dict) and "code" in value:
        m = re.fullmatch(r"([\w-]+)\s*·\s*([\w-]+)\s*·\s*(\d{1,12})", text)
        if m and m[1]==value["code"]:
            return dict(code=m[1],group=m[2],value=int(m[3]))
    return None


def calculate(key, node, nodes):
    if key.endswith(":accepted"):
        parents = [nodes[k]["value"] for k in node["parents"]]
        item = next((v for v in parents if isinstance(v,dict) and "code" in v),None)
        limit = next((v for v in parents if isinstance(v,dict) and "maximum" in v),None)
        exclude = next((v for v in parents if isinstance(v,list)),None)
        if item and limit and exclude is not None:
            return (item["group"]==limit["group"] and item["value"]<=limit["maximum"]
                    and item["code"] not in exclude)
    if key.endswith(":selection"):
        checks = {k.split(":")[-2]:nodes[k]["value"] for k in node["parents"] if k.endswith(":accepted")}
        order = node.get("order")
        if not order or set(checks)!=set(order) or not all(type(v) is bool for v in checks.values()):
            return None
        limit = nodes.get(key[:-9]+"limit",{}).get("value")
        if isinstance(limit,dict) and "maximum" in limit:
            ids = [k for k in order if checks[k]]
            return dict(count=len(ids),ids=ids,limit=limit["maximum"])


def project(nodes, reviews, display):
    """按拓扑顺序传播，不修改原始文件和执行档案。布尔假值本身也是有效结论。"""
    children = {}
    degree = {}
    for key, n in nodes.items():
        degree[key] = len(n["parents"])
        for p in n["parents"]:
            children.setdefault(p,[]).append(key)
    todo = deque(k for k in nodes if not degree[k])
    changed, removed = set(), set()
    while todo:
        key = todo.popleft()
        n = nodes[key]
        review = reviews.get(key)
        if review and review["version"]!=n["revision"]:
            review = None
        if review:
            n["review"] = review["revision"]
        # 将上游修订纳入页面版本，防止旧页面覆盖规则变化后重算出的结论。
        n["source_version"] = n["revision"]
        basis = [(p, nodes[p]["revision"], nodes[p].get("review",0)) for p in n["parents"]]
        n["revision"] = sha256(repr((n["source_version"],basis)).encode()).hexdigest()
        if any(p in removed or nodes[p]["status"] in ("denied","stale") for p in n["parents"]):
            removed.add(key)
        elif n["status"]=="stale":
            removed.add(key)
        elif review and review["status"]=="denied":
            n.update(status="denied",review=review["revision"])
        elif review and review.get("edited"):
            n.update(text=review["text"],status="confirmed",review=review["revision"])
            n["value"] = parse_edit(key,n["text"],n["value"])
            changed.add(key)
        elif any(p in changed for p in n["parents"]):
            value = calculate(key,n,nodes)
            if value is None:
                removed.add(key)
            else:
                n.update(value=value,status="confirmed" if review and review["text"]==display(key,dict(n,value=value)) else "recomputed")
                n["text"] = display(key,n)
                changed.add(key)
        elif review:
            n.update(status="confirmed",review=review["revision"])
        for child in children.get(key,[]):
            degree[child]-=1
            if degree[child]==0:
                todo.append(child)
    for key in removed | {k for k,v in degree.items() if v}:
        nodes.pop(key,None)
    for node in nodes.values():
        node.pop("value",None)
        node.pop("order",None)
    return nodes
