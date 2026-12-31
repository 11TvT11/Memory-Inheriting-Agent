"""公开参数由各工具的参数定义声明，私有参数仅由宿主代码注入。"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

if __package__:
    from .radar import CHECK, PREPARE, roster
    from .tool_results import READ_RESULT_TOOL
    from .dev_tools import WRITE_TOOL, write_code, EDIT_TOOL, TEST_TOOL, edit_code, run_project_tests
    from .haojiao_schedule import HAOJIAO_SCHEDULE_TOOL, read_haojiao_schedule
    from .local_skills import LIST_SKILLS_TOOL, READ_SKILL_TOOL, list_local_skills, read_local_skill
    from .paper_cut import PAPER_CUT_TOOL, run_paper_cut
    from .safe_tools import CLI_TOOL, COPY_EXTERNAL_TOOL, FILE_TOOL, ToolError, copy_external_readonly, read_local_file, run_cli
    from .schedule import SCHEDULE_TOOL, read_schedule
    from .schedule_answer import supplemental_schedule_answer
    from .table_tools import TABLE_TOOL, TableError, extract_web_table
    from .table_tools.calculations import quantitative
    from .web_fetch import FETCH_TOOL, read_web_page
    from .web_search import WEB_SEARCH_TOOL, web_search
else:
    from radar import CHECK, PREPARE, roster
    from tool_results import READ_RESULT_TOOL
    from dev_tools import WRITE_TOOL, write_code, EDIT_TOOL, TEST_TOOL, edit_code, run_project_tests
    from haojiao_schedule import HAOJIAO_SCHEDULE_TOOL, read_haojiao_schedule
    from local_skills import LIST_SKILLS_TOOL, READ_SKILL_TOOL, list_local_skills, read_local_skill
    from paper_cut import PAPER_CUT_TOOL, run_paper_cut
    from safe_tools import CLI_TOOL, COPY_EXTERNAL_TOOL, FILE_TOOL, ToolError, copy_external_readonly, read_local_file, run_cli
    from schedule import SCHEDULE_TOOL, read_schedule
    from schedule_answer import supplemental_schedule_answer
    from table_tools import TABLE_TOOL, TableError, extract_web_table
    from table_tools.calculations import quantitative
    from web_fetch import FETCH_TOOL, read_web_page
    from web_search import WEB_SEARCH_TOOL, web_search


@dataclass(frozen=True)
class ToolSpec:
    schema: dict
    invoke: Callable
    record: bool = False


@dataclass
class ToolContext:
    secret: str
    root: Path
    approve: Optional[Callable]
    policy: str
    user_text: str
    cache: dict
    result_store: object

    def private_args(self):
        return dict(secret=self.secret, root=self.root, approve=self.approve)


def _table(ctx, args):
    results, user_text = ctx.cache, ctx.user_text
    if len(args.keys() & {"url", "html_file"}) != 1:
        return {"error": "请选择 url 或 html_file 其中一个；本地文件不需要网址。"}
    quoted_files = re.findall(r'["“「`](?!https?://)([^\r\n"”」`]+\.html?)["”」`]', user_text, flags=re.IGNORECASE)
    if "html_file" in args:
        name = args["html_file"]
        if not isinstance(name, str) or not 1 <= len(name) <= 2048:
            return {"error": "请提供本地 HTML 的完整路径或文件名。"}
        if quoted_files:
            specified = name in quoted_files
        else:
            specified = bool(re.search(rf"(?<![\w./\\:-]){re.escape(name)}(?![\w./\\:-])", user_text))
        if not specified:
            return {"error": "请在当前消息中用引号明确标出本地 HTML 的完整路径或文件名。"}
    elif quoted_files:
        return {"error": "用户提供了本地 HTML。请用原路径作为 html_file，不要猜测网址。"}
    key = json.dumps(args, sort_keys=True)
    if key not in results:
        try:
            private = {"task": user_text} if quantitative(user_text) else {}
            if ctx.policy != "project":
                private["workspace"] = ctx.root
            results[key] = extract_web_table(**args, **private)
        except TableError as exc:
            results[key] = {"error": str(exc)}
    return results[key]


class ToolRegistry:
    def __init__(self, specs):
        self.entries = {}
        for spec in specs:
            function = spec.schema["function"]
            name = function["name"]
            fields = function["parameters"]["properties"]
            if name in self.entries or set(fields) & {"secret", "api_key", "approve", "root", "policy"}:
                raise ValueError(f"重复工具或受保护参数: {name}")
            self.entries[name] = spec

    @property
    def schemas(self):
        return [spec.schema for spec in self.entries.values()]

    def needs_receipt(self, name):
        spec = self.entries.get(name)
        return bool(spec and spec.record)

    def execute(self, call, ctx):
        function = call.get("function")
        if call.get("type") != "function" or not isinstance(function, dict):
            return {"error": "无效的工具调用。"}
        name = function.get("name")
        try:
            args = json.loads(function["arguments"])
        except (KeyError, ValueError, TypeError):
            return {"error": "工具参数必须是有效 JSON。"}
        if not isinstance(args, dict):
            return {"error": "工具参数必须为 JSON 对象。"}
        spec = self.entries.get(name) if isinstance(name, str) else None
        if spec is None:
            return {"error": "工具不存在。"}
        params = spec.schema["function"]["parameters"]
        if not set(params.get("required", ())) <= args.keys() <= params["properties"].keys():
            return {"error": "工具参数不符合允许的字段；不能额外传入命令、权限或审批。"}
        try:
            return spec.invoke(ctx, args)
        except ToolError as exc:
            return {"error": str(exc)}


REGISTRY = ToolRegistry([
    ToolSpec(READ_RESULT_TOOL, lambda c, a: c.result_store.read(**a)),
    ToolSpec(WEB_SEARCH_TOOL, lambda c, a: web_search(**a, api_key=c.secret)),
    ToolSpec(FETCH_TOOL, lambda c, a: read_web_page(**a, api_key=c.secret)),
    ToolSpec(HAOJIAO_SCHEDULE_TOOL, lambda c, a: read_haojiao_schedule(**a, api_key=c.secret)),
    ToolSpec(SCHEDULE_TOOL, lambda c, a: read_schedule(**a, secret=c.secret)),
    ToolSpec(TABLE_TOOL, _table, record=True),
    ToolSpec(CHECK, roster),
    ToolSpec(PREPARE, lambda c,a: roster(c,a,True), record=True),
    ToolSpec(FILE_TOOL, lambda c, a: read_local_file(**a, secret=c.secret, root=c.root)),
    ToolSpec(CLI_TOOL, lambda c, a: run_cli(**a, **c.private_args()), record=True),
    ToolSpec(COPY_EXTERNAL_TOOL, lambda c, a: copy_external_readonly(**a, **c.private_args()), record=True),
    ToolSpec(WRITE_TOOL, lambda c, a: write_code(**a, policy=c.policy, **c.private_args()), record=True),
    ToolSpec(EDIT_TOOL, lambda c, a: edit_code(**a, policy=c.policy, **c.private_args()), record=True),
    ToolSpec(TEST_TOOL, lambda c, a: run_project_tests(**a, **c.private_args()), record=True),
    ToolSpec(LIST_SKILLS_TOOL, lambda c, a: list_local_skills(**a, secret=c.secret)),
    ToolSpec(READ_SKILL_TOOL, lambda c, a: read_local_skill(**a, secret=c.secret)),
    ToolSpec(PAPER_CUT_TOOL, lambda c, a: run_paper_cut(**a, **c.private_args()), record=True),
])


def verified_answer(turn):
    """实时输出与历史对话共用同一套专项回答生成逻辑。"""
    return supplemental_schedule_answer(turn)
