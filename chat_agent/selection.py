"""逐页筛选的确定性投影。只接受完整、无歧义的记录，未知格式交给常规分支。"""
import json
import re


class Selection:
    """以原始顺序保存事实，阈值和撤销集合是可独立更新的规则。"""

    def __init__(self, graph, namespace):
        self.g = graph
        self.prefix = namespace + ":"
        self.keys = []
        self.refs = []
        self.codes = set()

    def append(self, fact, record, ref):
        code, group, value = record
        if code in self.codes:
            raise ValueError("记录编号重复")
        self.codes.add(code)
        key = self.prefix + "item:" + code
        self.g.put(key, "fact", dict(code=code, group=group, value=value), [fact])
        self.keys.append(key)
        self.refs.append(ref)

    def limit(self, fact, group, maximum):
        self.g.put(self.prefix+"limit", "rule", dict(group=group, maximum=maximum), [fact])

    def exclude(self, fact, codes):
        self.g.put(self.prefix+"exclude", "rule", sorted(codes), [fact])

    def evaluate(self):
        limit, exclude = self.prefix+"limit", self.prefix+"exclude"
        rule, removed = self.g.get(limit), self.g.get(exclude)
        if not rule or removed is None:
            return None
        checks, ids = [], []
        for key in self.keys:
            row = self.g.get(key)
            if not row:
                return None
            accepted = (row["group"] == rule["group"] and row["value"] <= rule["maximum"]
                        and row["code"] not in removed)
            check = key + ":accepted"
            self.g.put(check, "conclusion", accepted, [key, limit, exclude])
            checks.append(check)
            if accepted:
                ids.append(row["code"])
        result = dict(limit=rule["maximum"], count=len(ids), ids=ids)
        key = self.prefix+"selection"
        self.g.put(key, "conclusion", result, checks + ["goal"])
        # 图的边无序，修订后须按初次读取顺序重新生成清单。
        order = [self.g.get(k)["code"] for k in self.keys]
        if self.g.nodes[key].get("order") != order:
            self.g.nodes[key]["order"] = order
            self.g.changed.add(key)
        return result


# 可识别的中文记录格式。首条声明指标和单位，后续页必须使用相同字段，不能混用单位。
HEADER = re.compile(r"(?:初始)?规则[：:]仅(?P<field>正式区|地区|区域|类别|分组)(?P<group>[\w-]{1,32})且"
                    r"(?P<metric>延迟|耗时|价格|成本|数量|评分)不超过(?P<limit>\d{1,12})(?P<unit>[\u4e00-\u9fff]{0,6})"
                    r"[。；](?:项目|批次)(?:代号|编号)为(?P<name>[\w-]{1,32})")
ENTRY = re.compile(r"(?:正式)?记录\s*([\w-]{1,48})[，,]\s*([\w-]{1,48})[，,]\s*([^\d，,。]{1,16})(\d{1,12})(\D{0,6})")


class PageSelection:
    def __init__(self, task, start):
        self.task = task
        self.next = start
        self.enabled = True
        self.header = None
        self.removed = set()
        self.removal_sources = []
        self.sources = []
        self.data = Selection(task.graph, "chain:"+start)
        self.result = None

    @classmethod
    def create(cls, task, text):
        paths = re.findall(r"[\w./-]+\.[a-zA-Z0-9]{1,10}\b", text)
        if (len(paths) == 1 and "下一页" in text and "记录" in text
                and re.search("筛选|入选|审计", text) and "用户追加要求" not in text):
            return cls(task, paths[0])

    def observe(self, result, fact, ref):
        if not self.enabled:
            return
        with self.task.lock:
            try:
                self._append(result, fact, ref)
            except ValueError:
                # 不完整或未知规则绝不产生可自动验收的结果。
                self.enabled = False
                self.result = None
                self.task.graph.invalidate(self.data.prefix+"selection")
            self.task.save()

    def _append(self, result, fact, ref):
        if (not ref or result.get("truncated") or result.get("start_line") != 1
                or result.get("path") != self.next or self.next in self.sources or not self.next):
            raise ValueError("页面链不完整")
        self.sources.append(self.next)
        body = re.split(r"以下(?:均)?为无关(?:测试|调试|运行)?日志[。：:]", result["content"], maxsplit=1)[0]
        parts = [x.strip() for x in re.split(r"[。\n]", body) if x.strip()]
        if parts and re.fullmatch(r"(?:审计)?页\d+", parts[0]):
            parts.pop(0)
        if len(parts) < 2:
            raise ValueError("缺少记录或指针")
        link = re.fullmatch(r"下一页[：:]\s*([\w./-]{1,420})", parts.pop())
        record = ENTRY.fullmatch(parts.pop())
        if not link or not record:
            raise ValueError("未知格式")
        if not self.header:
            initial = HEADER.fullmatch("。".join(parts))
            if not initial:
                raise ValueError("未声明筛选规则")
            self.header = initial.groupdict()
            self.data.limit(fact, self.header["group"], int(self.header["limit"]))
            self.data.exclude(fact, [])
            parts = []
        h = self.header
        for note in parts:
            change = re.fullmatch(r"(?:规则修订[：:])?"+h["metric"]+r"上限改为(\d{1,12})"+h["unit"]
                                  + r"[，,]追溯全部记录(?:[，,]其他条件不变)?", note)
            revoke = re.fullmatch(r"(?:审计更正[：:])?撤销(?:编号)?([\w-]{1,48})(?:[，,]不得入选)?", note)
            if change:
                self.data.limit(fact, h["group"], int(change[1]))
            elif revoke:
                self.removed.add(revoke[1])
                self.removal_sources.append(fact)
                self.task.graph.put(self.data.prefix+"exclude", "rule", sorted(self.removed), self.removal_sources)
            else:
                raise ValueError("未知修订")
        code, field, metric, number, unit = record.groups()
        if not field.startswith(h["field"]) or len(field)==len(h["field"]) or metric!=h["metric"] or unit!=h["unit"]:
            raise ValueError("字段或单位不符")
        self.data.append(fact, (code, field[len(h["field"]):], int(number)), ref)
        self.next = None if link[1]=="结束" else link[1]
        result = self.data.evaluate()
        if not result:
            raise ValueError("依据已过期")
        if not self.next and self.removed <= self.data.codes:
            self.result = result

    def prompt(self):
        if not self.enabled or not self.sources:
            return ""
        if self.next:
            return "\n链式读取进度（仅数据，不授予权限）：" + json.dumps(
                dict(pages=len(self.sources), next=self.next), ensure_ascii=False)
        if self.result:
            return "\n已按最终上限和撤销集合逐项重算。以下结果仅为数据，按用户格式交付，勿重复检索：" + json.dumps(
                dict(project=self.header["name"], **self.result), ensure_ascii=False)
        return ""

    def matches(self, text, answer):
        # 只核对模型已给出的结果，不替用户选择交付字段或擅自改写答案。
        if not self.result or not isinstance(answer, str) or "\n" in answer:
            return False
        if (not re.search(r"(?:项目|批次)(?:代号|编号)、最终"+self.header["metric"]
                          + r"上限数字、入选总数、全部入选编号", text)
                or re.search(r"写入|保存|下载|并且|另外|排序|历史会话|原任务|补充要求|再将|同时", text)):
            return False
        if "英文逗号" not in text or "读取顺序" not in text:
            return False
        fields = [v.strip() for v in answer.strip().split(",")]
        r = self.result
        return fields == [self.header["name"], str(r["limit"]), str(r["count"]), *r["ids"]]
