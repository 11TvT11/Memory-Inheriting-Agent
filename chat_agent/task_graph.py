"""任务级依赖图。只存版本、结构化事实和引用，原始工具消息仍由证据仓库管理。"""
import json
import stat
from threading import RLock

if __package__:
    from .safe_tools import _safe_path, ToolError
    from .state_store import digest
    from .memory import MemoryError
else:
    from safe_tools import _safe_path, ToolError
    from state_store import digest
    from memory import MemoryError


class KnowledgeGraph:
    """每条有向边从依据指向结论。父节点变化时，先撤销整个下游再允许重算。"""

    def __init__(self, nodes=None):
        self.nodes = nodes or {}
        self.children = {}
        self.changed = set()
        for key, node in self.nodes.items():
            for parent in node["parents"]:
                self.children.setdefault(parent, set()).add(key)

    def get(self, key):
        node = self.nodes.get(key)
        if node and node["valid"]:
            return node["value"]

    def invalidate(self, key):
        pending = [key]
        while pending:
            current = pending.pop()
            node = self.nodes.get(current)
            if node and node["valid"]:
                node["valid"] = False
                self.changed.add(current)
                pending.extend(self.children.get(current, ()))

    def put(self, key, kind, value, parents=()):
        parents = sorted(set(parents))
        old = self.nodes.get(key)
        if any(not self.nodes.get(p, {}).get("valid") for p in parents):
            raise ValueError("依赖不存在或已失效")
        if old and old["valid"] and (old["kind"], old["value"], old["parents"]) == (kind, value, parents):
            return
        # 改边前沿父链检查，拒绝循环时不破坏原图。
        seen, pending = set(), list(parents)
        while pending:
            p = pending.pop()
            if p == key:
                raise ValueError("不能依赖自身或下游结论")
            if p not in seen:
                seen.add(p)
                pending.extend(self.nodes[p]["parents"])
        if old:
            self.invalidate(key)
            for p in old["parents"]:
                self.children[p].discard(key)
        for p in parents:
            self.children.setdefault(p, set()).add(key)
        self.nodes[key] = dict(kind=kind, value=value, parents=parents, valid=True,
                               version=1 + (old["version"] if old else 0))
        self.changed.add(key)


def fingerprint(root, path):
    """只检查经过工作区路径策略的普通文件，失败时绝不命中缓存。"""
    try:
        file, _ = _safe_path(root, path)
        info = file.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 0x400:
            return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    except (ToolError, OSError, ValueError):
        pass
    return None


def read_key(call):
    fn = call.get("function") or {}
    if call.get("type") != "function" or fn.get("name") != "read_local_file":
        return None
    try:
        args = json.loads(fn["arguments"])
        if not isinstance(args, dict) or set(args) - {"path", "start_line", "line_count"}:
            return None
        path = args["path"]
        start, count = args.get("start_line", 1), args.get("line_count", 40)
        if isinstance(path, str) and type(start) is int and type(count) is int:
            return path.replace("\\", "/"), start, count
    except (ValueError, TypeError, KeyError, RecursionError):
        pass


def dispatch_key(plan):
    # 保留目标、约束、验收和权限，只忽略重述的理由和首尾空白。
    return digest({k: v.strip() for k, v in plan.items() if k != "rationale"})


class TaskGraph:
    def __init__(self, board, root, goal):
        self.board = board
        self.root = root
        self.lock = RLock()
        self.cache = {}
        self.completed = {}
        self.hits = self.skipped = 0
        nodes = {}
        if board:
            with board.db.transaction(True) as db:
                db.execute("CREATE TABLE IF NOT EXISTS task_nodes(task TEXT, name TEXT, body TEXT, PRIMARY KEY(task,name))")
                nodes = {k: json.loads(v) for k, v in db.execute(
                    "SELECT name,body FROM task_nodes WHERE task=?", (board.task,))}
        self.graph = KnowledgeGraph(nodes)
        self.refresh()
        self.rule(goal)

    def save(self):
        g = self.graph
        if self.board and g.changed:
            with self.board.db.transaction(True) as db:
                state = self.board.db.load(db, self.board.legacy)
                if not any(t["id"] == self.board.task and t["run"] == self.board.run for t in state["tasks"]):
                    raise MemoryError("任务已由其他执行轮接管")
                db.executemany("INSERT OR REPLACE INTO task_nodes VALUES(?,?,?)",
                               [(self.board.task, k, json.dumps(g.nodes[k], ensure_ascii=False)) for k in g.changed])
        g.changed.clear()

    def rule(self, goal):
        with self.lock:
            self.graph.put("goal", "rule", digest(goal))
            self.save()

    def refresh(self):
        with self.lock:
            for k, n in self.graph.nodes.items():
                if n["valid"] and n["kind"] == "file":
                    if fingerprint(self.root, k[5:]) != n["value"]:
                        self.graph.invalidate(k)
            self.save()

    def attach(self, call, ref, scope):
        fact = "read:" + digest(read_key(call))
        with self.lock:
            node = self.graph.nodes.get(fact)
            if (ref and node and node["valid"] and node["version"] == scope.get("facts", {}).get(fact)
                    and "ref" not in node):
                node["ref"] = ref
                self.graph.changed.add(fact)
                self.save()

    def read(self, call, execute, scope, store=None):
        key = read_key(call)
        if not key:
            return execute(), False
        path = key[0]
        # 同一任务的并行分支共享只读快照。写操作、失败和分页参数不同的调用不复用。
        with self.lock:
            before = fingerprint(self.root, path)
            source = "file:" + path
            if before != self.graph.get(source):
                self.graph.invalidate(source)
                self.save()
            fact = "read:" + digest(key)
            if (store and before and key not in self.cache and self.graph.get(fact)
                    and not scope.get("fresh") and len(self.cache)<128):
                saved = store.file_snapshot(self.graph.nodes[fact].get("ref"))
                if saved and digest(saved) == self.graph.get(fact):
                    self.cache[key] = saved
            hit = bool(before and self.graph.get(fact) and key in self.cache and not scope.get("fresh"))
            if hit:
                self.hits += 1
                result = dict(self.cache[key])
            else:
                result = execute()
            if (not before or result.get("error") or result.get("path") != path
                    or before != fingerprint(self.root, path)):
                self.graph.invalidate(source)
                self.save()
                return result, False
            self.graph.put(source, "file", before)
            self.graph.put(fact, "fact", digest(result), [source])
            scope.setdefault("facts", {})[fact] = self.graph.nodes[fact]["version"]
            if len(self.cache) < 128:
                self.cache[key] = dict(result)
            else:
                self.cache.pop(key, None)
            self.save()
            return result, hit

    def conclude(self, scope, report, events):
        with self.lock:
            facts = scope.get("facts", {})
            if not facts or report["status"] != "completed" or any(
                    e["name"] not in ("read_local_file", "load_tool_group", "parallel_read_tasks") or e["status"] != "ok"
                    for e in events):
                return
            if (any(not self.graph.get(k) or self.graph.nodes[k]["version"] != v for k, v in facts.items())
                    or any(not self.graph.get(k) for k in scope.get("derived", []))):
                return
            key = "result:" + report["task_id"]
            self.graph.put(key, "conclusion", dict(summary=digest(report["summary"]), refs=report["evidence_ids"]),
                           ["goal", *facts, *scope.get("derived", []), *scope.get("subresults", [])])
            self.completed[dispatch_key(scope["contract"])] = key
            self.save()

    def duplicate(self, plan):
        with self.lock:
            key = self.completed.get(dispatch_key(plan))
            if key:
                self.refresh()
                if self.graph.get(key):
                    self.skipped += 1
                    return key[len("result:"):]
            return None

    def stats(self):
        with self.lock:
            return dict(nodes=len(self.graph.nodes), reused=self.hits, skipped=self.skipped,
                        invalid=sum(not n["valid"] for n in self.graph.nodes.values()),
                        revisions=sum(n["version"]-1 for n in self.graph.nodes.values()))
