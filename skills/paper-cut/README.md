# paper-cut｜立体剪纸制作包

## 怎么用

把目录交给制作助手，明确指定「阅读 `SKILL.md`，按 paper-cut 做这场赛事」。也可自行用本地命令跑模板。目录可整体复制；这不是已注册的 DSH 插件，也不是「零」内核的已加载制作技能。

- [SKILL.md](<SKILL.md>)：触发条件、开工判断、施工与验收顺序。
- [素材清单与输入格式](<references/inputs.md>)：要准备什么，数据如何装入模板。
- [制作和验收手册](<references/production.md>)：美术做法、镜头节奏、覆盖层、返工判据和原案例。
- [模板入口](<template/build.py>)、[样例生成器](<examples/make_demo.py>)：将相同流程用于另一批素材，不硬绑原队伍、音乐或名次。
- [已验证的合成样例](<examples/verified/README.md>)：直接看样片、封面和三种转场的解码关键帧。

## 快速开始（PowerShell，当前目录是本 Skill）

本地依赖：Python 3.12（Pillow、NumPy，建议在自己的虚拟环境准备），常用 Windows 字体（微软雅黑、Impact、Arial、Consolas、Georgia、Bahnschrift），Node.js 22+，FFmpeg/FFprobe、HyperFrames 及可启动的 Edge/Chrome。字体目录可用 `PAPER_FONT_DIR` 指定。GSAP 需指定合法取得的本地 `gsap.min.js`，不会自动下载或附送第三方运行时；当前测试用 GSAP 3.14.2、HyperFrames 0.8.194。需要安装依赖时，先按所在环境规则自行准备，不修改助手配置。示例数据及图片均为独立生成的虚构演示素材，没有真实选手。

```powershell
$gsap = 'C:/path/to/gsap.min.js'  # 改为本机现有文件
python -B examples/make_demo.py .qa/input
python -B template/build.py .qa/input/brief.json .qa/project --preflight
python -B template/build.py .qa/input/brief.json .qa/project --gsap $gsap
Set-Location .qa/project
node verify.cjs
$env:DO_NOT_TRACK = '1'
# 如有需要，把本机 Chromium 浏览器路径提供给 HyperFrames：
# $env:HYPERFRAMES_BROWSER_PATH = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
npx --offline hyperframes@0.8.194 check .
npx --offline hyperframes@0.8.194 snapshot --at 5.4,5.7,6.5,10.7,10.97,11.9,13.3,13.57,14.9
# 仅对合成自检素材或已批准直出的真实任务渲染；其他情形先看样。
npx --offline hyperframes@0.8.194 render . --experimental-fast-capture=false --workers 2 --fps 30 --quality looks --strict --no-best-effort --output paper-cut.mp4
ffprobe -v error -show_entries stream=codec_name,width,height,avg_frame_rate,nb_frames -of compact paper-cut.mp4
```

本地插件若有自己的 launcher，用已经确认的版本与调用方式；`--offline` 需要本机已有这个 CLI 缓存，缓存缺失不是数据错，也不要用陌生版本硬跑过。结果包括新工程、`cover.png`、`cover-thumb.png`、纸层素材、`assets/provenance.json`（真值和素材来源）、`qa-plan.json`（跑 `node verify.cjs` 后生成）。固定输出 1920×1080 / 30fps、原生封面 2560×1440。未带音轨是样例的有意设定，不等于真实任务默认静音。

## 换到自己的赛事

1. 复制样例输入结构，换成已确认的**全赛**数据及本地素材，按 [输入格式](<references/inputs.md>) 填好。不要直接把示例照片、队徽、成绩用到真实片。
2. 先预检，再输出到新目录。已有项目不会覆盖。若报越界与标签碰撞，先缩小 `displayScale` 或重排构图，别裁掉实际半径。
3. 根据 `qa-plan.json` 的帧号抽图（秒数＝帧号 ÷ 30），结合 [制作和验收手册](<references/production.md>) 看完再渲染。校验器检查图形数学与素材存在性；不能代替对导出画面的目视核验。
4. 最终文件应有可复查的真实读数、总帧数和封面缩略图；无真实试听只写技术音频结果。若要保留旧片完全相同的音轨，应核验剪点、时长和时间戳后单独复用/比对音流，不直接假定模板自动保持原 AAC 包。
