"""每个会话工作区独立的事务状态、事件和证据索引。原文仍由原有会话目录保存。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import re
import sqlite3
import stat
from threading import RLock
from time import time

if __package__:
    from .memory import MemoryError, _local_entry
    from .safe_tools import read_local_file, ToolError
else:
    from memory import MemoryError, _local_entry
    from safe_tools import read_local_file, ToolError


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def parents(value):
    """只接受显式给出的轮号。相似度和时间先后均不能证明依赖关系。"""
    return sorted({int(x) for x in re.split(r"[,，\s]+",value)
                   if re.fullmatch(r"[1-9][0-9]{0,8}",x)})[:8]


def dependencies(records):
    """按原始轮次关联具体证据，索引中不复制文件或网页正文。"""
    result = []
    latest = {}
    versions = {}
    for record in records:
        source = record.get("source",{})
        if source.get("kind") not in ("file","remote"):
            continue
        try:
            body = json.loads(record["content"])
            if not isinstance(body,dict) or "error" in body:
                continue
            item = dict(ref=record["result_id"],source=source,version=digest(body))
        except (KeyError,ValueError,TypeError):
            continue
        if source["kind"] == "file":
            # 同版本保留全部区间，新版本淘汰旧快照。
            path = source.get("path")
            version = body.get("file_version")
            if version and versions.get(path) != version:
                for old in [k for k in latest if k[0] == path]:
                    result[latest.pop(old)] = None
                versions[path] = version
            key = (path, source.get("start"), source.get("count"))
            if key in latest:
                result[latest[key]] = item
            else:
                latest[key] = len(result)
                result.append(item)
        else:
            result.append(item)
    return [item for item in result if item is not None]


class StateStore:
    def __init__(self,path):
        self.path = path
        self.lock = RLock()

    @contextmanager
    def transaction(self, write=False):
        # 同一执行树共享连接入口，避免检查临时日志时另一线程正好提交并移除日志。
        with self.lock, self._transaction(write) as conn:
            yield conn

    @contextmanager
    def _transaction(self, write):
        conn = None
        try:
            _local_entry(self.path.parent,stat.S_ISDIR)
            for path in (self.path,self.path.with_name(self.path.name+"-journal"),
                         self.path.with_name(self.path.name+"-wal"),self.path.with_name(self.path.name+"-shm")):
                info = _local_entry(path,stat.S_ISREG,optional=True)
                if info and info.st_nlink!=1:
                    raise MemoryError("任务数据库不能使用链接。")
            conn = sqlite3.connect(str(self.path),timeout=6)
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write:
                conn.execute("CREATE TABLE IF NOT EXISTS board(id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, at INTEGER, run TEXT, kind TEXT, version INTEGER, status TEXT)")
                conn.execute("CREATE TABLE IF NOT EXISTS facts(turn INTEGER PRIMARY KEY, refs TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS decisions(turn INTEGER PRIMARY KEY, plans TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS dependency(src INTEGER, dst INTEGER, PRIMARY KEY(src,dst))")
            yield conn
            conn.commit()
        except (sqlite3.Error,OSError,ValueError) as exc:
            raise MemoryError("任务数据库读写失败，请检查会话目录和磁盘空间。") from exc
        finally:
            if conn:
                conn.close()

    def load(self, conn, legacy):
        row = conn.execute("SELECT body FROM board WHERE id=1").fetchone()
        return json.loads(row[0]) if row else legacy()

    def read(self,legacy):
        if not self.path.exists():
            return legacy()
        with self.transaction() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='board'").fetchone():
                return legacy()
            return self.load(conn,legacy)

    def mutate(self,action,legacy,kind,run=""):
        with self.transaction(True) as conn:
            data = self.load(conn,legacy)
            action(data)
            if kind=="update":
                task = next(t for t in data["tasks"] if t["id"]==data["updates"][-1]["task"])
            else:
                task = next((t for t in reversed(data["tasks"]) if not run or t["run"]==run),{})
            fact = data.pop("_fact",None)
            if fact:
                turn = fact["turn"]
                plans = []
                for plan in fact.get("plans",[]):
                    plans.append({k:plan[k] for k in ("objective","rationale","depends_on") if k in plan})
                    for src in parents(plan.get("depends_on","")):
                        if src < turn:
                            conn.execute("INSERT OR IGNORE INTO dependency SELECT turn,? FROM decisions WHERE turn=?",
                                         (turn,src))
                conn.execute("INSERT OR REPLACE INTO decisions VALUES(?,?)",(turn,json.dumps(plans,ensure_ascii=False)))
            if fact and fact["refs"]:
                conn.execute("INSERT OR REPLACE INTO facts VALUES(?,?)",(fact["turn"],json.dumps(fact["refs"])))
            conn.execute("INSERT OR REPLACE INTO board VALUES(1,?)",(json.dumps(data,ensure_ascii=False),))
            conn.execute("INSERT INTO events(at,run,kind,version,status) VALUES(?,?,?,?,?)",
                         (int(time()),task.get("run",""),kind,data["version"],task.get("status","")))
        return data

    def events(self):
        if not self.path.exists():
            return []
        with self.transaction() as conn:
            conn.row_factory=sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY seq DESC LIMIT 80")]

    def lineage(self, value):
        """按决策依赖反向回查，只给分支少量历史依据与原文定位信息。"""
        pending = parents(value)
        if not pending or not self.path.exists():
            return []
        found = {}
        with self.transaction() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='decisions'").fetchone():
                return []
            while pending and len(found)<8:
                turn = pending.pop(0)
                if turn in found:
                    continue
                row = conn.execute("SELECT plans FROM decisions WHERE turn=?",(turn,)).fetchone()
                if row:
                    sources = [r[0] for r in conn.execute("SELECT src FROM dependency WHERE dst=? LIMIT 8",(turn,))]
                    found[turn] = dict(turn=turn,sources=sources,
                        basis=[p.get("rationale",p["objective"])[:180] for p in json.loads(row[0])][:3])
                    pending.extend(sources)
        return list(found.values())

    def stale(self,workspace,secret):
        if not self.path.exists():
            return set()
        with self.transaction() as conn:
            rows = conn.execute("SELECT turn,refs FROM facts ORDER BY turn DESC LIMIT 64").fetchall()
        changed, cache = set(), {}
        for number,raw in rows:
            for ref in json.loads(raw):
                src = ref["source"]
                if src["kind"]=="remote":
                    outdated = time()>=src["expires"]
                else:
                    key = (src["path"],src["start"],src["count"])
                    if key not in cache:
                        try:
                            cache[key] = digest(read_local_file(*key,root=workspace,secret=secret))
                        except (ToolError,TypeError,ValueError,OSError):
                            cache[key] = None
                    outdated = cache[key]!=ref["version"]
                if outdated:
                    changed.add(number)
                    break
        # 只向依赖者传播“需重新核验”，不把关联当成推导出的事实。
        if changed:
            with self.transaction() as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='dependency'").fetchone():
                    marks = ",".join("?" for _ in changed)
                    sql = ("WITH RECURSIVE affected(n) AS (SELECT turn FROM facts WHERE turn IN ("+marks+") "
                           "UNION SELECT dst FROM dependency JOIN affected ON src=n) SELECT n FROM affected")
                    changed.update(r[0] for r in conn.execute(sql,tuple(changed)))
        return changed
