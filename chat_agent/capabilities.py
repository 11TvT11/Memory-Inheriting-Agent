"""执行者按需选择能力。目录只决定模型能看到的定义，不改变注册表和审批边界。"""
import json
from pathlib import Path

if __package__:
    from . import prompts
    from .safe_tools import PROJECT_ROOT
else:
    import prompts
    from safe_tools import PROJECT_ROOT

GROUPS = {
    "files": ("查看目录、读文件、文件属性、创建与导入", "read_local_file run_cli copy_external_readonly"),
    "web": ("联网搜索与网页读取", "web_search read_web_page"),
    "events": ("比赛赛程、网页表格计算与导出", "read_schedule read_haojiao_schedule extract_web_table"),
    "code": ("新建或修改代码与项目测试", "write_code edit_code run_project_tests"),
    "skills": ("枚举技能、按名称读取技能说明", "list_local_skills read_local_skill"),
    "video": ("剪纸视频检查、构建和渲染", "run_paper_cut"),
    "history": ("历史检索、原文回查与目标记录", "search_history read_tool_result save_session_goal"),
}
INDEX = {name: group for group, (_, names) in GROUPS.items() for name in names.split()}
LOADER = {"type": "function", "function": {
    "name": "load_tool_group",
    "description": "加载一组或多组操作定义，下轮再调用。"+ "；".join(k+"="+v[0] for k,v in GROUPS.items()),
    "parameters": {"type":"object", "properties":{"groups":{"type":"array","items":{
        "type":"string","enum":list(GROUPS)},"minItems":1,"maxItems":len(GROUPS)}},
        "required":["groups"],"additionalProperties":False}}}


class Catalog:
    def __init__(self, schemas, history=False):
        self.schemas = schemas
        self.groups = {"history"} if history else set()

    def visible(self):
        return [LOADER] + [s for s in self.schemas if INDEX.get(s["function"]["name"]) in self.groups]

    def prompt(self, base):
        hint = "先用 load_tool_group 按需加载能力，可以多次追加。"
        if self.groups:
            hint = "已加载 " + "、".join(sorted(self.groups)) + "，直接调用已有工具，缺少其他能力时再用 load_tool_group。"
        parts = [prompts.CORE, hint + "技能先列目录再读取具体说明。"]
        if self.groups & {"files","code"}:
            parts.append(prompts.DEVELOPMENT)
        if self.groups & {"events","web"}:
            parts.append(prompts.RESEARCH)
        if "events" in self.groups:
            parts.append(prompts.SCHEDULE)
        if "video" in self.groups:
            parts.append(prompts.VIDEO)
        return base.replace(prompts.SYSTEM_PROMPT, "\n\n".join(parts), 1)

    def load(self, fn):
        try:
            args = json.loads(fn["arguments"])
            names = args["groups"]
            if (set(args) == {"groups"} and isinstance(names,list) and 1 <= len(names) <= len(GROUPS)
                    and all(isinstance(n,str) and n in GROUPS for n in names)):
                self.groups.update(names)
                return {"loaded":sorted(self.groups)}
        except (TypeError, KeyError, ValueError):
            pass
        return {"error":"请提供有效分类列表。"}


def receipt(name, result, workspace):
    """仅从宿主工具的固定输出字段核验产物，忽略模型文字和网页正文。"""
    if not isinstance(result,dict) or "error" in result:
        return
    key = {"write_code":"path","edit_code":"path","run_cli":"path","copy_external_readonly":"destination",
           "extract_web_table":"csv_path"}.get(name)
    if name=="run_paper_cut":
        key="delivered" if result.get("delivered") else "mp4_path"
    if not key or (key in ("path","destination") and result.get("status") not in ("created","updated","copied")):
        return
    value = result.get(key)
    if not isinstance(value,str) or not value:
        return
    try:
        base = PROJECT_ROOT if key=="csv_path" else Path(workspace).resolve()
        target = (base/value).resolve(strict=True)
        relative = target.relative_to(base)
        if target.is_file():
            return dict(path=str(relative), root="project" if key=="csv_path" else "workspace", bytes=target.stat().st_size, kind="file")
        if target.is_dir():
            return dict(path=str(relative), kind="directory")
    except (OSError, ValueError, RuntimeError):
        return
