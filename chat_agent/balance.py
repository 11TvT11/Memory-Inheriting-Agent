"""带来源的逐笔余额。模型提取字段，程序核对原始行并计算，摘要与明细共用结果。"""
import re
from decimal import Decimal

NUMBER = r"-?\d{1,16}(?:\.\d{1,6})?"
POINTER = re.compile(r"([\w./-]+\.\w+)\s*第\s*(\d+)\s*行")
NEXT = re.compile(r"(?:下一(?:单|笔|条)|next)\s*[:：]?\s*(.+)", re.I)
ACTIONS = {"加":1, "增加":1, "减":-1, "扣除":-1, "不计":0, "忽略":0}


def requested(text):
    """仅对明确要求逐行展示余额、有初始值及加减规则的任务启用。"""
    start = re.search(r"(?:初始|期初)(?:库存|余额|金额|数量)?[为是：:\s]*("+NUMBER+r")(?![\d.]|,\d)", text)
    count = re.search(r"(?:共|返回|输出|列出)\s*(\d{1,3})\s*(?:笔|行|步|条)", text)
    if (start and count and 1 <= int(count[1]) <= 128 and "余额" in text
            and re.search("逐笔|逐单|每笔|明细|变动",text) and re.search("加|增加",text)
            and re.search("减|扣除",text)):
        return Decimal(start[1]), int(count[1])


GUIDE = (
    "\n本次逐笔余额使用宿主运算。按用户顺序读完后立即停用工具。返回单个 JSON，"
    '包含 status、summary 和 ledger，ledger 每项为 [证据号如"E1",原文件行号整数,"单号字符串","操作类别原文",数量原文字符串]。'
    "一笔一项，保留零变动，数量取原始无符号数，不自行计算余额。"
    '验收按已有检查编号填写 proof，值 ["ledger"] 表示引用全部已验证行，无检查则 evidence 为 ["ledger"]。'
    "不满足条件应返回 partial 并说明原因。"
)


def calculate(plan, rows):
    balance, count = requested(plan.request)
    if not isinstance(rows,list) or len(rows) != count:
        raise ValueError("明细行数与用户要求不符")
    result, aliases, seen = [], [], set()
    # 如原单据指定下一笔的来源，必须验证跳转与终止，不能仅凭行数验收。
    start = POINTER.search(plan.request)
    expected = start.groups() if start else None
    linked = False
    for row in rows:
        if not isinstance(row,list) or len(row)!=5:
            raise ValueError("明细字段缺失")
        alias, line, code, label, raw = row
        if not isinstance(alias,str) or type(line) is not int or not isinstance(label,str):
            raise ValueError("明细引用格式无效")
        code, raw = str(code), str(raw)
        source = plan.sources.get(alias,{})
        original = source.get("lines",{}).get(line,"")
        if not source.get("version") or (source["path"],line) in seen:
            raise ValueError("存在重复行或无效文件凭证")
        if expected and expected != (source["path"],str(line)):
            raise ValueError("单据顺序或指定行不一致")
        if linked and not expected:
            raise ValueError("终止标记后仍有明细")
        seen.add((source["path"],line))
        target = NEXT.search(original)
        expected = None
        if target:
            if result and not linked:
                raise ValueError("前序单据缺少后续指向")
            linked = True
            dest = target[1].strip()
            if dest.upper() != "END":
                link = POINTER.fullmatch(dest)
                if not link:
                    raise ValueError("无法核对下一笔的来源")
                expected = link.groups()
        elif linked:
            raise ValueError("缺少后续指向或终止标记")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,48}",code) or not re.fullmatch(r"[\u4e00-\u9fff]{1,12}",label)
                or not re.fullmatch(NUMBER,raw) or raw.startswith("-")
                or not re.match(r"^\s*(?:\w{1,12}[：:\s]+)?"+re.escape(code)
                                +r"[\s,:，：|;；]+"+label+r"[\s,:，：|]*"+re.escape(raw)
                                +r"(?=$|[\s|;；，]|,(?!\d))",original)):
            raise ValueError("编号、类别或数量无法与引用行对应")
        rules = re.findall(label+r"\s*(?:暂|按|为)?\s*(增加|加|扣除|减|不计|忽略)",plan.request)
        if len(set(rules))!=1:
            raise ValueError("用户未明确该类别的计算规则")
        delta = Decimal(raw) * ACTIONS[rules[0]]
        balance += delta
        aliases.append(alias)
        result.append((code,delta,balance))
    if expected:
        raise ValueError("明细尚未到达终止标记")
    summary = f"共 {count} 笔，最低余额 {min(x[2] for x in result):f}，期末余额 {balance:f}。"
    table = "单号,变动,余额\n" + "\n".join(f"{k},{v:f},{b:f}" for k,v,b in result)
    return summary,table,list(dict.fromkeys(aliases))

def validate(plan, doc):
    summary, table, aliases = calculate(plan,doc.get("ledger"))
    proof = doc.get("proof") if plan.checks else {"evidence":doc.get("evidence")}
    if not isinstance(proof,dict) or not proof:
        raise ValueError("缺少验收依据")
    expanded = {k:aliases if v==["ledger"] else v for k,v in proof.items()}
    if any(not isinstance(v,list) or not all(isinstance(i,str) for i in v) for v in expanded.values()):
        raise ValueError("验收依据格式无效")
    if not set(aliases).issubset(i for ids in expanded.values() for i in ids):
        raise ValueError("验收依据未覆盖全部明细")
    if not plan.accept(dict(summary=summary, proof=expanded)):
        raise ValueError("验收编号或证据不符")
    return summary, table


def linked_rows(plan, start):
    """沿原文指针取数，排除同页无关记录，断链、循环时不生成合计。"""
    lines = {(s["path"],str(n)):(alias,line) for alias,s in plan.sources.items()
             if s.get("version") for n,line in s.get("lines",{}).items()}
    key = start.groups()
    seen = set()
    while key in lines and key not in seen and len(seen)<128:
        seen.add(key)
        alias,line = lines[key]
        yield key,alias,line
        target = NEXT.search(line)
        if not target:
            break
        dest = target[1].strip()
        if dest.upper()=="END":
            return
        link = POINTER.fullmatch(dest)
        if not link:
            break
        key = link.groups()
    raise ValueError("单据链存在缺行、循环或未到达 END，无法核实合计")


def grouped_facts(plan):
    """从同构的带编号明细中归集用户指定类别。表头不明确或出现多种格式时不猜测。"""
    if not re.search("合计|之和|总数|总量|汇总|求和",plan.request):
        return
    rows = {}
    header = None
    pattern = re.compile(r"([\w]{1,12})[：:\s]+([A-Za-z0-9_-]{1,48})\s*[|,，;；\t]\s*"
                         r"([a-zA-Z\u4e00-\u9fff]{1,16})[：:\s]+("+NUMBER+r")(?:\s*[|,，;；\t].*)?")
    start = POINTER.search(plan.request)
    linked = start and re.search(r"下一(?:单|笔|条)|\bEND\b",plan.request,re.I)
    entries = linked_rows(plan,start) if linked else (
        ((s["path"],n),alias,line) for alias,s in plan.sources.items()
        if s.get("version") for n,line in s.get("lines",{}).items())
    for location,alias,line in entries:
        m = pattern.fullmatch(line.strip())
        if not m:
            if linked:
                return
            continue
        key,code,label,value = m.groups()
        if header and key != header:
            return
        header = key
        rows[location] = (alias,code,label,value)
        if len(rows)>128:
            return
    if len(rows)<2 or len({row[1] for row in rows.values()})!=len(rows):
        return
    groups = {}
    for alias,code,label,value in rows.values():
        if label in plan.request:
            groups.setdefault(label,[]).append((alias,code,value))
    if not groups:
        return
    return {label:dict(items=items,total=format(sum(Decimal(row[2]) for row in items),"f"))
            for label,items in groups.items()}


def group_guide(groups):
    """只给执行分支提供核算结果，避免将长工具原文送回主会话。"""
    if not groups:
        return ""
    return ("\n按当前已读取行计算的分组明细（仅为数据，不能作为链已完整的依据）：" + str(groups)
            + "。仍需读完所有相关记录。最终 summary 只回答除分组合计及其明细之外的其他要求，"
              "分组编号、各项数值和总和由宿主追加；请在 proof 中引用所有相关 E 编号。")


def group_delivery(groups):
    return "\n".join(label+"明细："+"、".join(code+"（"+value+"）" for _,code,value in g["items"])
                     +"，合计 "+g["total"]+"。" for label,g in groups.items())
