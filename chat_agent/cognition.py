"""长期认知与任务来源分开保存。只将相关、可用的短知识投影到决策输入。"""
from dataclasses import replace
from pathlib import Path
import json
import re
from uuid import uuid4

if __package__:
    from .safe_tools import clean_output, contains_secret
    from .state_store import digest, parents
    from .task_graph import fingerprint
    from .decision import isolate
    from .rederive import project as rederive
else:
    from safe_tools import clean_output, contains_secret
    from state_store import digest, parents
    from task_graph import fingerprint
    from decision import isolate
    from rederive import project as rederive


class Conflict(Exception):
    pass


def terms(text):
    words = re.findall(r"[a-z0-9_-]{2,}|[\u4e00-\u9fff]+", text.lower())
    return {word for word in words if word.isascii()} | {
        word[i:i+2] for word in words if not word.isascii() for i in range(len(word)-1)
    } - set("项目 计划 偏好 喜欢 颜色 原因 要求 通道 名称 记录 返回 之前 方案 决定 采用 选择 哪个 哪些 什么 记得 请问 我的 我们 使用 决定".split())


def declaration(text):
    """只自动采用用户明示的陈述，不把模型建议、疑问和假设当成决定。"""
    for line in re.split(r"[。\n；]", text):
        line = line.strip()
        if (not 4 <= len(line) <= 180 or re.search(r"[?？]|假如|如果|是否|能否|为什么|怎么|例如|假设|不要记住", line)):
            continue
        if re.search(r"我(?:们)?(?:决定|选择|偏好|倾向于|要求|确认|最终采用)|请记住|长期偏好|最终决定", line):
            return re.split(r"[，,](?:请|仅|只)(?:回复|回答|输出)",line)[0]
    return ""


def key_for(task, name):
    return "t:" + task + ":" + name


def display(key, node):
    """任务层只展示结构化字段。散列值和原始工具消息不作为自然语言知识。"""
    value = node["value"]
    if node["kind"] == "file":
        return key[5:]
    if key == "goal":
        return "用户目标"
    if key.startswith("read:"):
        return "读取 " + node["parents"][0][5:]
    if key.startswith("result:"):
        return "执行结论 · " + key[7:15]
    if key.endswith(":accepted"):
        return key.split(":")[-2] + (" · 入选" if value else " · 排除")
    if key.endswith(":exclude"):
        return "撤销 · " + ("、".join(value) or "无")
    if key.endswith(":limit"):
        return f'{value["group"]} · 上限 {value["maximum"]}'
    if isinstance(value, dict) and "code" in value:
        return f'{value["code"]} · {value["group"]} · {value["value"]}'
    if key.endswith(":selection"):
        return "入选 " + str(value["count"]) + " 项 · " + "、".join(value["ids"])[:120]
    return key[:100]


class Cognition:
    def __init__(self, board):
        self.board = board
        self.db = board.db
        self.secret = board.secret
        self.used = []
        self.used_versions = {}
        self.used_epochs = {}
        self.links = []

    @staticmethod
    def setup(db):
        db.execute("CREATE TABLE IF NOT EXISTS knowledge(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS recall_usage(turn INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS reviews(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS knowledge_history(seq INTEGER PRIMARY KEY, id TEXT, body TEXT)")

    @staticmethod
    def save(db, table, row):
        sql = {"knowledge":"INSERT OR REPLACE INTO knowledge VALUES(?,?)",
               "reviews":"INSERT OR REPLACE INTO reviews VALUES(?,?)"}
        # 同一事务中先归档被替换的版本，历史表不参与召回。
        archive = {"knowledge":"INSERT INTO knowledge_history(id,body) SELECT id,body FROM knowledge WHERE id=?",
                   "reviews":"INSERT INTO knowledge_history(id,body) SELECT id,body FROM reviews WHERE id=?"}
        db.execute(archive[table], (row["id"],))
        db.execute(sql[table], (row["id"], json.dumps(row, ensure_ascii=False)))

    def capture(self, turn, text, answer, contracts, reports, records):
        task = self.board.task
        direct = declaration(text)
        items = []
        if direct and not contains_secret(direct, self.secret):
            items.append(dict(kind="preference" if re.search("偏好|倾向",direct) else "decision",
                              text=direct, status="stated", parents=[], refs=[]))
        # 未验证、已停止和部分结果不提升为知识候选。
        if contracts and reports and all(
                r.get("status","completed") == "completed" and r.get("fresh_evidence", r.get("evidence_ids"))
                and r.get("verified_operations", 1) > 0 and not r.get("stop_reason") for r in reports):
            # 推断只能作为待确认候选。原文和执行轨迹不写入长期知识。
            summary = isolate(answer, records)
            if summary != answer or len(summary)>160 or contains_secret(summary,self.secret):
                summary = ""
            objective = contracts[-1]["objective"]
            paths = re.findall(r"[a-zA-Z0-9_./-]+\.[a-zA-Z0-9]{1,10}",objective)
            subject = "、".join(dict.fromkeys(paths))[:65] or objective[:65]
            reason = contracts[-1].get("rationale","")
            title = subject + " · 历史结论 " + summary if summary else subject + " · " + reason[:90]
            items.append(dict(kind="decision", from_task=True, text=clean_output(title,self.secret,220),status="pending",
                              parents=list(self.used),refs=list(dict.fromkeys(
                                  ref for r in reports for ref in r.get("fresh_evidence", r.get("evidence_ids",[]))))))
        if not items and not self.used:
            return
        with self.db.transaction(True) as db:
            self.setup(db)
            rows = self.read(db, "knowledge")
            if self.used:
                used = self.used_versions
                db.execute("INSERT OR REPLACE INTO recall_usage VALUES(?,?)",(turn,json.dumps(used)))
            dependent = set(n for c in contracts for n in parents(c.get("depends_on","")))
            for i, item in enumerate(items):
                key = f"m:{turn}:{i}"
                if key in rows:
                    continue
                if item["status"] == "pending":
                    item["parents"].extend(r["id"] for r in rows.values() if r["turn"] in dependent)
                    if direct and i:
                        item["parents"].append(f"m:{turn}:0")
                    item["parents"] = list(dict.fromkeys(item["parents"]))[:12]
                item["basis"] = {k:self.used_epochs.get(k,rows[k].get("epoch",0)) for k in item["parents"] if k in rows}
                item.update(id=key, turn=turn, task=task, revision=1, original=item["text"])
                self.save(db,"knowledge",item)

    @staticmethod
    def read(db, table):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            return {}
        query = {"knowledge":"SELECT id,body FROM knowledge","reviews":"SELECT id,body FROM reviews"}
        return {key:json.loads(body) for key,body in db.execute(query[table])}

    def _nodes(self, db, task):
        result = {}
        if not task or not db.execute("SELECT 1 FROM sqlite_master WHERE name='task_nodes'").fetchone():
            return result
        for key, raw in db.execute("SELECT name,body FROM task_nodes WHERE task=?", (task,)):
            n = json.loads(raw)
            value = n["value"]
            refs = value.get("refs", []) if isinstance(value, dict) else []
            if n.get("ref"):
                refs = [n["ref"]]
            valid = n["valid"]
            if n["kind"] == "file":
                valid = valid and fingerprint(self._root(), key[5:]) == value
            uid = key_for(task,key)
            result[uid] = dict(id=uid, task=task, kind=n["kind"], text=display(key,n),
                               revision=n["version"], value=value, order=n.get("order"), parents=[key_for(task,k) for k in n["parents"]],
                               refs=refs, status="observed" if valid else "stale")
        return result

    def _root(self):
        return Path(self.board.workspace)

    @staticmethod
    def propagate(rows, invalid):
        children = {}
        for row in rows.values():
            for parent in row["parents"]:
                children.setdefault(parent, []).append(row["id"])
        todo = list(invalid)
        while todo:
            for child in children.get(todo.pop(), []):
                if child not in invalid:
                    invalid.add(child)
                    todo.append(child)
        return invalid

    def resolve(self, db, stale):
        rows = self.read(db,"knowledge")
        reviews = self.read(db,"reviews")
        invalid = {r["id"] for r in rows.values() if r["status"] in ("denied","removed") or r["turn"] in stale}
        affected = {r["turn"] for r in rows.values() if r.get("edited") or r["status"]=="denied"}
        for r in reviews.values():
            if r["status"]=="denied" or r.get("edited"):
                affected.add(r["turn"])
                for row in rows.values():
                    if row["task"] == r["task"] and row["kind"]=="decision" and row.get("from_task"):
                        invalid.add(row["id"])
        for row in rows.values():
            if row.get("source") and reviews.get(row["source"],{}).get("status")=="denied":
                invalid.add(row["id"])
            # 自由文本没有可执行的推导规则。仅当新依据逐字包含完整断言时保留直接摘录。
            if any(rows.get(k,{}).get("epoch",0)!=row.get("basis",{}).get(k,0)
                   and row["text"] not in re.split(r"[。；\n]",rows.get(k,{}).get("text","")) for k in row["parents"]):
                invalid.add(row["id"])
        self.propagate(rows, invalid)
        for key in invalid:
            if key in rows and rows[key]["status"]!="denied":
                rows[key]["status"]="stale"
        affected.update(rows[k]["turn"] for k in invalid if k in rows)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='recall_usage'").fetchone():
            for number, raw in db.execute("SELECT turn,body FROM recall_usage"):
                if any(k in invalid or k not in rows or rows[k]["revision"]!=v
                       for k,v in json.loads(raw).items()):
                    affected.add(number)
        return rows, reviews, affected

    def project(self, snapshot, question, stale):
        with self.db.transaction() as db:
            rows, _, affected = self.resolve(db, stale)
        # 被否定的内容仍可从原会话追溯，不能继续以旧问答的形式喂给模型。
        if affected:
            masked = [(n,[dict(role="user",content="此轮知识已更新"),dict(role="assistant",content="以有效知识为准。")])
                      if n in affected else (n,pair) for n,pair in snapshot.turns]
            removed = [value for r in rows.values() if r["turn"] in affected and (r["turn"] or r.get("edited") or r["status"] in ("denied","stale"))
                       for value in (r["original"],r["text"])]
            summary = snapshot.summary
            for old in removed:
                if old:
                    summary = summary.replace(old,"[已撤回]")
            if snapshot.compacted_through and any(n <= snapshot.compacted_through for n in affected):
                # 摘要可能已改写旧说法，只移除与已撤回主题相交的句子。
                retired = set().union(*(terms(old) for old in removed))
                summary = "".join(part for part in re.split(r"(?<=[。；\n])",summary)
                                  if not (terms(part) & retired))
            state = None if snapshot.last_turn in affected else snapshot.task_state
            snapshot = replace(snapshot,turns=masked,summary=summary,task_state=state)
        query = terms(question)
        matches = []
        for r in rows.values():
            if r["status"] not in ("confirmed","stated"):
                continue
            overlap = query & terms(r["text"])
            if overlap - {"划我","仅回","回复","收到","只回","txt","json","csv"}:
                matches.append((len(overlap), r["revision"], r["turn"], r["id"]))
        self.used = []
        notes = []
        for _,_,_,key in sorted(matches,reverse=True):
            row = rows[key]
            if row["text"] in notes:
                continue
            self.used.append(key)
            notes.append(row["text"])
            if len(notes)==3:
                break
        if re.search(r"原因|为什么|为何|依据|推导",question):
            # 只沿已声明的依据向上走，最多两跳，与直接命中共用三条配额。
            frontier = self.used[:]
            for _ in range(2):
                next_keys = []
                for child in frontier:
                    for key in rows[child]["parents"]:
                        if key not in rows or key in self.used or len(notes)>=3:
                            continue
                        if rows[key]["status"] in ("confirmed","stated"):
                            notes.append(rows[key]["text"])
                            self.used.append(key)
                            next_keys.append(key)
                frontier = next_keys
        # 只投影本次已选节点间的关系，以局部序号代替内部编号和证据正文。
        # 请求期间可能有人修改图谱，记录实际送入模型的版本。
        self.used_versions = {k:rows[k]["revision"] for k in self.used}
        self.used_epochs = {k:rows[k].get("epoch",0) for k in self.used}
        self.links = [(i+1,self.used.index(p)+1) for i,k in enumerate(self.used)
                      for p in rows[k]["parents"] if p in self.used]
        return snapshot, notes

    def view(self, task=None):
        stale = self.db.stale(self._root(), self.secret) if self.db.path.exists() else set()
        with self.db.transaction(True) as db:
            self.setup(db)
            rows,reviews,_ = self.resolve(db,stale)
            tasks = {t["id"]:dict(id=t["id"], title=t["goal"][:70], turn=t.get("turn",0))
                     for t in reversed(self.db.load(db,self.board.legacy)["tasks"])}
            for r in rows.values():
                if r["task"]:
                    tasks.setdefault(r["task"],dict(id=r["task"],title=r["text"][:70],turn=r["turn"]))
            if task is None:
                task = next(iter(tasks),None)
            nodes = rederive(self._nodes(db,task),reviews,display)
            rows = {k:r for k,r in rows.items() if r["status"]!="stale"}
            for r in rows.values():
                r.pop("original",None)
                r["links"] = []
                if task and r["task"] == task:
                    refs = set(r["refs"])
                    r["links"] = [n["id"] for n in nodes.values() if refs.intersection(n["refs"])]
                    if r.get("source") in nodes:
                        r["links"] = [r["source"]]
                    if not r["links"] and key_for(task,"goal") in nodes:
                        r["links"] = [key_for(task,"goal")]
            return dict(tasks=list(tasks.values()),task=task,knowledge=list(rows.values()),nodes=list(nodes.values()))

    def edit(self, data):
        action = data.get("action")
        key = data.get("id")
        if action not in ("confirm","deny","edit","add") or not isinstance(key,str):
            raise ValueError("无效的知识操作")
        text = data.get("text","")
        if action in ("edit","add") and (not isinstance(text,str) or not 1<=len(text.strip())<=220
                or re.search(r"[\ud800-\udfff]",text) or contains_secret(text,self.secret)):
            raise ValueError("请输入 1 至 220 字且不含凭据的知识")
        with self.db.transaction(True) as db:
            self.setup(db)
            rows = self.read(db,"knowledge")
            if action=="add":
                basis = data.get("parent")
                if basis is not None and (not isinstance(basis,str) or basis not in rows
                        or rows[basis]["status"] not in ("confirmed","stated")
                        or rows[basis]["revision"]!=data.get("parent_revision")):
                    raise Conflict("依据已变化，请重新选择已确认的知识")
                self.save(db,"knowledge",dict(id="m:"+uuid4().hex,task="",turn=0,kind="conclusion" if basis else "preference",
                          text=text.strip(),original=text.strip(),status="confirmed",revision=1,
                          parents=[basis] if basis else [],refs=[],
                          basis={basis:rows[basis].get("epoch",0)} if basis else {}))
                return
            layer = "knowledge"
            row = rows.get(key)
            # 从任意一层编辑同一个来源，都通过同一条修订路径，防止两边分别保留不同值。
            if row and row.get("source"):
                if row["revision"] != data.get("revision") or row["status"]=="removed":
                    raise Conflict("知识已更新，请刷新后再操作")
                key = row["source"]
                linked = rederive(self._nodes(db,row["task"]),self.read(db,"reviews"),display).get(key)
                if not linked:
                    raise Conflict("任务来源已变化")
                review = self.read(db,"reviews").get(key,{})
                data = dict(data, version=linked["revision"],revision=review.get("revision",0))
            if key.startswith("t:"):
                task = key.split(":")[1]
                node = rederive(self._nodes(db,task), self.read(db,"reviews"),display).get(key)
                if not node or node["revision"]!=data.get("version") or node["status"]=="stale":
                    raise Conflict("来源已变化，请刷新图谱")
                layer = "reviews"
                row = self.read(db,layer).get(key)
                if not row or row["version"]!=node["source_version"]:
                    turn = next((t.get("turn",0) for t in self.db.load(db,self.board.legacy)["tasks"] if t["id"]==task),0)
                    row = dict(id=key, task=task, version=node["source_version"], text=node["text"],revision=0,turn=turn)
                elif not row.get("edited"):
                    row["text"] = node["text"]
            if not row or row["revision"] != data.get("revision") or row.get("status")=="removed":
                raise Conflict("知识已更新，请刷新后再操作")
            if action=="edit" and text.strip()!=row["text"]:
                row.update(text=text.strip(),edited=True,epoch=row.get("epoch",0)+1)
            row.update(revision=row["revision"]+1,status="denied" if action=="deny" else "confirmed")
            self.save(db,layer,row)
            if layer=="reviews":
                # 修订事件是唯一来源。重新生成可计算的新清单并覆盖旧版，丢弃无法继续推导的结果。
                projected = rederive(self._nodes(db,task),self.read(db,"reviews"),display)
                for old in rows.values():
                    if old.get("source") and old["task"]==task and old["source"] not in projected:
                        old.update(status="removed", revision=old["revision"]+1)
                        self.save(db,"knowledge",old)
                for n in projected.values():
                    if n["status"]=="recomputed" and n["id"].endswith(":selection"):
                        uid = "m:"+digest(n["id"])
                        if rows.get(uid,{}).get("text")==n["text"] and rows[uid]["status"]=="confirmed":
                            continue
                        self.save(db,"knowledge",dict(id=uid,source=n["id"],task=task,turn=row["turn"],
                                  kind="correction",text=n["text"],original=n["text"],epoch=rows.get(uid,{}).get("epoch",0)+1,
                                  revision=rows.get(uid,{}).get("revision",0)+1,status="confirmed",refs=n["refs"],parents=[]))
            if layer=="reviews" and (row.get("edited") or "m:"+digest(key) in rows):
                uid = "m:"+digest(key)
                self.save(db,"knowledge",dict(id=uid,source=key,task=task,turn=row["turn"],kind="correction",
                          text=row["text"],original=node["text"],epoch=rows.get(uid,{}).get("epoch",0)+1,
                          revision=rows.get(uid,{}).get("revision",0)+1,
                          status=row["status"],refs=node["refs"],parents=[]))
