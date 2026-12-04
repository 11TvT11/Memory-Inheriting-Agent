# 零 · 本地 DeepSeek Agent

一个 Python 通用 Agent，采用《无畏契约》零（Cypher）的轻人设。提供本地网页和命令行，支持流式回复、可续接会话、联网查询、表格提取，以及逐次审批的开发工具。会话记忆保存在本地文件中，不需要数据库、LangChain 或 LangGraph。

## 开始使用（Windows PowerShell）

需要 Python 3.8 或以上。在项目根目录运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

如果已经有 `.env`，跳过复制，直接打开它。从 [DeepSeek 开放平台](https://platform.deepseek.com/api_keys) 获取密钥，在 `.env` 填入 `DEEPSEEK_API_KEY`。真实密钥不要提交到 Git；进程环境变量优先于 `.env`。也可通过 `DEEPSEEK_MODEL` 指定模型，默认使用 [DeepSeek 官方文档](https://api-docs.deepseek.com/) 中的 `deepseek-flash`。

### 本地聊天网页

在项目根目录启动服务：

```powershell
.\.venv\Scripts\python.exe -m chat_agent.web
```

浏览器打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。左侧可以新建或切换会话，右侧显示历史和流式回复。`Enter` 发送，`Shift+Enter` 换行。网页与终端共用 `memory/`，但请避免同时在两处向同一个会话发送消息。服务只监听本机，`Ctrl+C` 停止；端口占用时可附加 `--port 8766`。未配置密钥时仍可打开页面预览，不能发送消息。

打开会话后，右上角的「新建分支」会复制当前已保存的聊天原文、目标和情景记忆，切换至新编号；母本与分支以后独立更新。「删除会话」需确认，仅把该会话移到 `memory/trash/` 并从活跃索引移除，网页不提供恢复；已有分支不受影响。

网页中的写入和测试操作需要在弹窗里逐次批准，拒绝或超时均不会执行。不要把本地服务转发到公网或共享给其他用户。

### 命令行

在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -m chat_agent
```

也可以用 `.\.venv\Scripts\python.exe .\chat_agent\__main__.py` 直接运行入口文件；如果用编辑器的运行按钮，请选用项目 `.venv` 里的 Python 解释器。

启动后会列出保存过的会话。按回车或输入 `/new` 新建；输入 `会话:01` 继续编号为 01 的会话。聊天中也可以用 `会话:02` 切换，`/sessions` 列出会话，`/new` 或 `/reset` 新建而不删除旧会话，`/exit` 退出。各会话的记忆相互独立，旧版本未落盘的历史无法恢复。

终端会实时显示 DeepSeek 返回的文本。表格工具等参数接收完整才执行；中途断开的回复不写入原文，也不提交本轮待写的目标更新。

## 三层记忆

| 层 | 文件 | 用法 |
| --- | --- | --- |
| 目标记忆 | `memory/sessions/<编号>/goal.md` | AI 通过 `save_session_goal` 选择性记录用户明确的目标、约束、已确认决定和进展。只在有更新时写入，并在终端提示。 |
| 情景记忆 | `memory/sessions/<编号>/episodes/*.md` | 每次压缩生成一份合并后的摘要；续聊只加载最新摘要，不把所有旧摘要重复拼接。 |
| 总记忆 | `memory/INDEX.md` | 列出会话编号、目标、状态、更新时间，以及目标、摘要和原文文件的链接；索引不发给模型。 |

代理最多携带最近 **10 个完整问答轮**。超过轮数或 **约 10,000 个输入 token** 时，调用 DeepSeek 把已完成历史压入当前会话的情景摘要。如果本轮工具结果仍太大，按完整调用批次压缩其模型可见内容，再继续本轮；必要时压缩已有摘要的临时副本，或为超长提问生成工作摘要。实际用户原文和工具记录不变。已压缩的本轮在完成后会并入本会话情景记忆。10K 是本地估算；摘要请求失败时不会覆盖已有原文。

完整问答和工具记录存在 `memory/sessions/<编号>/raw/*.json`，压缩后仍留在本地，不会在后续聊天请求中作为已压缩原文重放。生成摘要时，待压缩轮次仍会发送给 DeepSeek；`memory/` 默认不提交 Git，但本地文件未加密，请不要在对话中输入密钥或敏感凭据。

## 联网搜索、文件查看与 CLI 审批

可以直接在聊天里说「搜索 Python pathlib 官方文档」「查看 README.md 的第 10–20 行」「列出项目文件」或「在工作区创建一个空的 notes.md」。由 DeepSeek 选择工具，不需要输入 shell 命令。

- **联网搜索和网页核对** (`web_search`、`read_web_page`)：先搜索公开来源，再读相关页面的正文片段。搜索词和网页 URL 会发送给 DeepSeek 的官方接口；不开放本地、内网或凭据地址。需要查询「这几天的比赛日程」时，默认按北京时间查含今天的五天，优先核对号角；号角未能核实时可补查 VLR.gg 或官方赛程，分别标明来源。不会把赛程问题当作选手统计或 CSV 导出。
- **文件查看** (`read_local_file`)：只读项目内的 UTF-8 文本，单次最多 80 行且最多返回 1,800 字符。禁止工作区外路径、隐藏文件、会话记忆、链接及识别到的凭据文件。读取的片段会提供给 DeepSeek；凭据检测是辅助防护，不保证识别所有敏感数据。
- **受控 CLI** (`run_cli`)：只读操作包括列目录、查看文件信息、查询 Python 或 Git 版本。创建单层目录或空 `.txt` / `.md` 文件时，会展示操作、绝对目标和影响。终端版只接受交互终端中的 `YES`；网页版须点击「批准本次操作」。每次单独确认，不会覆盖已有文件。
- **编写代码** (`edit_code`)：在允许的项目源码和测试文件中创建文件或替换一处精确匹配的文本；实际写入前显示差异，要求单次批准。不能借此修改安全策略、审批逻辑或受保护的启动入口。
- **测试** (`run_project_tests`)：单独批准后，只运行固定的项目 Python `unittest discover -s tests`，不接收命令、参数或路径。测试会以当前本机用户权限执行工作区代码，并非额外的沙箱；只批准你信任的代码。终端版仍需输入 `YES`。
- **拒绝执行**：CLI 不允许任意命令、脚本、管道、删除、改权限或安装软件；这些操作不会弹出「确认后放行」。工具输出不作为命令执行。

## 用本地技能制作视频

「零」能发现 `skills/<名称>/SKILL.md` 并读取工作流，但只执行代码中注册的工具，不会运行技能文档里的任意命令。目前已接入 `paper-cut`，适用于《无畏契约》等赛事的六轴立体剪纸雷达，不是通用视频生成器。

- **试样**：「用 paper-cut 的虚构素材构建一份样例」。批准后生成独立工程和封面，得到 `job_id`。看完后可对零说「渲染这个任务 `<job_id>`」，并单独批准渲染。
- **真实项目**：按 [素材与输入合同](<skills/paper-cut/references/inputs.md>) 准备全赛六轴原始数据、排名、出片队徽和肖像、封面标题及音轨（或明确静音）。把清单及素材放在 `imports/` 的项目目录下，例如 `imports/my-event/brief.json`，告诉零「用 paper-cut 预检这份清单」。预检、构建和渲染分别审批；不会编造缺失数据或自动下载素材。
- **结果**：生成物位于 `outputs/paper-cut/`。只有固定的本地渲染与技术核对完成后，才会报告已导出 MP4。依赖不足、浏览器无法运行或检查失败时，只交付已完成的阶段。不会替你安装软件或更改 DSH 配置。

## 用聊天提取赛事表格

启动后直接发送自然语言请求，例如：

- `把 https://www.vlr.gg/event/stats/2766/valorant-champions-2026 的选手统计提取成表格，先给我看前 10 行。`
- `提取 https://web.haojiao.cc/wiki/tour/t2Ud5pOQlscKLbRC/x58jnA1dv1CyStZm 的选手数据。`

DeepSeek 会自行决定是否调用 `extract_web_table`，把你提供的 URL 传给 Python。无需输入特殊命令；其他赛事只要使用同一类链接也可以提取。这不是通用网页爬虫，目前只支持 VLR.gg 的赛事 Stats 页和号角的赛事详情页。

- **VLR.gg**：读取当前 Stats 页面和 URL 所指定筛选条件下的选手统计，保留页面提供的选手、队伍、特工和指标。
- **号角**：先用 `urllib` 读取网页源码；源码没有表格时，再尝试启动独立的 Edge 无头实例。它不会接管你已经打开的浏览器。可以明确要求「选手数据」或「积分榜」；未指定则依次尝试「数据」和「排名」。积分榜只读网页当前展示的阶段，不会遍历所有阶段。网址可打开不代表赛事数据可匿名读取；如果站点拒绝访问、没有数据或浏览器无法启动，工具会返回原因。
- 完整的提取结果保存到项目的 `exports/`，格式为可用 Excel 打开的 UTF-8 CSV。模型只收到有限的行数作为表格预览、总行数和 CSV 路径，不应根据预览推断没有读取的行。网页预览会作为工具结果发送给 DeepSeek。

如果是在之前已搭好的环境中升级，请先重新执行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。只有自动渲染号角网页时才需要本机安装 Microsoft Edge。

### 从本地 HTML 提取表格

VLR.gg 的 Stats 页和号角赛事页都支持直接读取已保存的 HTML，不需要原网址。提取的是保存时文件里已有的表格，不会联网重新获取数据。

1. 在浏览器中打开对应的表格：VLR.gg 选「Stats」，号角选「数据」或「排名」。如果已保存含表格的 HTML，直接跳到第 4 步。
2. 可用浏览器「另存为」保存整页。若要只保存表格所在节点，在 `F12` →「元素」（Elements）里查找 VLR.gg 的 `#st-table` 或号角的 `#tour_detail_page`，右键 →「复制」→「复制 outerHTML」。号角的「查看网页源代码」只有未渲染的网页外壳。
3. 把复制的内容以 UTF-8 保存成 `.html`。如果你已用浏览器「另存为」保存了包含表格的网页，就直接使用该文件，不必重新保存。
4. 在聊天中直接给绝对路径，例如 `"C:\赛事资料\号角.html" 提取表格`。也可把文件放在项目的 `imports/` 里，再说 `用「号角.html」提取表格`。无需提供原网址；如果只想提取「选手数据」或「积分榜」，可以一并指定。

Agent 只解析当前消息中明确指定的本地 HTML，不访问赛事网站、不执行文件中的脚本，也不启动浏览器。如果文件里只有网页外壳、没有渲染后的表格，则无法提取。完整 HTML 不会发给 DeepSeek，但聊天请求和提取出的表格预览会发送给 DeepSeek。

## 项目结构

```text
chat_agent/
  __main__.py      # 命令行入口，读取配置
  agent.py         # DeepSeek 流式对话、工具调用与上下文预算
  memory.py        # 编号会话、Markdown 记忆与原文归档
  safe_tools.py    # 工作区文本读取、CLI 白名单与审批校验
  web_search.py    # DeepSeek 官方搜索接口
  web_fetch.py     # 公开网页正文核对
  haojiao_schedule.py # 号角公开比赛日历读取
  schedule.py      # VLR.gg 近期赛程备用来源
  dev_tools.py     # 逐次审批的代码改动与固定测试
  web.py           # 仅本机监听的网页服务
  web_static/      # 聊天界面（HTML、CSS、JavaScript）
  table_tools/     # 网页提取、站点适配与 CSV 导出
  __init__.py
tests/             # 离线测试
imports/           # 可选：手动保存的网页 HTML，不提交到 Git
exports/           # 运行后生成，不提交到 Git
.env.example       # 密钥配置模板
.gitignore         # 排除实际密钥、虚拟环境和缓存
requirements.txt   # Python 依赖
```

## 跑测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

离线测试覆盖会话与记忆、流式工具调用、安全校验、表格提取，以及本机网页接口、会话隔离和审批超时。不访问外部网络，不需要真实密钥。
