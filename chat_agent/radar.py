"""执行层的选手名单核查与剪纸视频清单生成。只处理本地数据。"""
import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path
from uuid import uuid4

if __package__:
    from .safe_tools import Approval, ToolError, _tool, _safe_path, contains_secret
    from .paper_cut import _read, _directory, _validate_asset, MEDIA_IMAGE, MEDIA_AUDIO, MAX_PLAYERS
else:
    from safe_tools import Approval, ToolError, _tool, _safe_path, contains_secret
    from paper_cut import _read, _directory, _validate_asset, MEDIA_IMAGE, MEDIA_AUDIO, MAX_PLAYERS


def field(description):
    return {"type":"string","description":description}


common = dict(csv_path=field("工作区内号角选手 CSV 相对路径，优先用 players 文件"),
              portraits=field("选手照片根目录，下面按队名分目录"),
              logos=field("各队队标所在目录"))
CHECK = _tool("check_roster", "逐行匹配选手CSV、队名和照片文件名，返回实名缺失清单及没有成绩的队伍。只读，路径相对工作区。",
              common, ["csv_path","portraits"])
PREPARE = _tool("prepare_radar", "按号角CSV生成真实 paper-cut brief，自动核对照片、队标，按 ACS/KD/KDA/A÷ROUND/ADR/FK÷ROUND 分别取第一并加综合第一，兼项合并。仅写新清单，随后 run_paper_cut build 必须 assets='.'。",
    dict(common, highlights=field("单项第一和综合第一现场照目录"),
         order={"type":"array","items":{"type":"string"},"description":"队名按实际播放顺序，逆序要求先倒序再传入"},
         qualified={"type":"array","items":{"type":"string"},"description":"晋级队名，其他为淘汰"},
         champion=field("用户指定的综合第一选手名，其他人保留原表相对顺序"),
         title=field("封面标题"),subtitle=field("封面副标题"),audio=field("工作区相对音频路径，明确静音可传空字符串")),
    ["csv_path","portraits","logos","highlights","order","qualified","champion","title","subtitle","audio"])


def directory(root, name, secret):
    if not isinstance(name,str) or contains_secret(name,secret):
        raise ToolError("素材路径无效。")
    return _directory(_safe_path(root,name)[0])


def images(root, folder, secret):
    files = {}
    for path in folder.iterdir():
        if path.suffix.lower() not in MEDIA_IMAGE or path.name.startswith("."):
            continue
        if not re.fullmatch(r"[\w -]{1,64}",path.stem):
            continue
        key = path.stem.casefold()
        if key in files:
            raise ToolError("同名图片不唯一，请确认：" + path.stem)
        files[key] = path.relative_to(root).as_posix()
    return files


def match(root, index, name, secret):
    path = index.get(name.casefold())
    if path:
        _validate_asset(root,path,MEDIA_IMAGE,secret)
    return path


def roster(ctx, args, create=False):
    root, secret = ctx.root, ctx.secret
    try:
        source, rel = _safe_path(root,args["csv_path"])
        if source.suffix.lower() != ".csv" or contains_secret(rel,secret):
            raise ToolError("只接受工作区普通 CSV。")
        raw = _read(source, 512*1024)
        text = raw.decode("utf-8-sig")
        if contains_secret(text,secret):
            raise ToolError("输入疑似含凭据。")
        rows = list(csv.DictReader(io.StringIO(text)))
        if not 1 <= len(rows) <= MAX_PLAYERS:
            raise ToolError("选手人数超出可核查范围。")
        folder = directory(root,args["portraits"],secret)
        teams = {d.name.upper():d.name for d in folder.iterdir() if re.fullmatch(r"[A-Za-z0-9_]{1,6}",d.name) and d.is_dir()}
        pools, players, missing, seen = {}, [], [], set()
        for row in rows:
            player = row["选手"].strip()
            pair = player.rsplit(None,1)
            if len(pair)==2:
                name, team = pair
            else:
                candidates = [k for k in teams if player.upper().endswith(k)]
                if len(candidates)!=1:
                    raise ToolError("选手与队名无法唯一拆分，请改用带空格的 players CSV。")
                team = candidates[0]
                name = player[:-len(team)]
            team = team.upper()
            if not re.fullmatch(r"[A-Z0-9_]{1,6}",team) or not re.fullmatch(r"[a-zA-Z0-9_]{1,12}",name):
                raise ToolError("选手或队伍标识不符合模板。")
            key = team+"/"+name
            if key.casefold() in seen:
                raise ToolError("CSV 中选手重复。")
            seen.add(key.casefold())
            if team not in pools:
                pools[team] = images(root,directory(root,(folder/teams[team]).relative_to(root).as_posix(),secret),secret) if team in teams else {}
            path = match(root,pools[team],name,secret)
            if not path:
                missing.append(key)
            players.append(dict(name=name,team=team,portrait=path))
        logos = {}
        if args.get("logos"):
            index = images(root,directory(root,args["logos"],secret),secret)
            logos = {t:match(root,index,t,secret) for t in (pools.keys() if create else pools.keys() | teams.keys())}
        fact = dict(csv_path=rel, total=len(rows),matched=len(rows)-len(missing),missing=missing,
                    teams=len(pools),without_scores=sorted(teams.keys()-pools.keys()),
                    logos_checked=bool(logos),logo_count=sum(bool(v) for v in logos.values()),missing_logos=sorted(t for t in logos if not logos[t]))
        result = dict(audit=fact, source_version=hashlib.sha256(raw).hexdigest(),
                      files=[p["portrait"] for p in players if p["portrait"]])
        if not create:
            return result
        if missing or not logos or fact["missing_logos"]:
            raise ToolError("素材不齐，先调用 check_roster 核实。")
        return prepare(ctx,args,players,rows,logos,fact,source,raw)
    except (KeyError,IndexError,TypeError,ValueError,ArithmeticError,AttributeError,csv.Error,OSError) as exc:
        raise ToolError("请检查号角 CSV 表头、数值、队名和素材路径：" + type(exc).__name__) from None


def prepare(ctx,args,players,rows,logos,fact,source,raw):
    root,secret = ctx.root,ctx.secret
    order,qualified = args["order"],args["qualified"]
    if not isinstance(order,list) or not isinstance(qualified,list) or len(order)!=len(logos) or set(order)!=set(logos) or not set(qualified)<=set(order):
        raise ToolError("播放顺序必须与 CSV 中队伍逐一对应，表中队伍：" + ",".join(logos))
    for p,row in zip(players,rows):
        rounds = int(row["ROUND"])
        if rounds<=0:
            raise ToolError("回合数须为正数。")
        def rate(key):
            value = row[key].strip()
            return 0 if value in ("-","'-") else int(value)/rounds
        p["vals"] = [float(row["ACS"]),float(row["KD"]),float(row["KDA"]),rate("A"),float(row["ADR"]),rate("FK")]
        if not all(math.isfinite(v) and v>=0 for v in p["vals"]):
            raise ToolError("六维数值无效。")
    champion = [p for p in players if p["name"].casefold()==args["champion"].casefold()]
    if len(champion)!=1:
        raise ToolError("综合第一未唯一匹配。")
    first = champion[0]
    for rank,p in enumerate([first]+[p for p in players if p!=first],1):
        p["compRank"]=rank
    axes,leaders = [], {"综合":first["name"]}
    hot = [first]
    for i,(key,name,digits) in enumerate(zip(("acs","kd","kda","a_r","adr","fk_r"),
            ("ACS","KD","KDA","回合助攻","ADR","回合首杀"),(1,2,2,3,1,3))):
        axis = dict(key=key,name=name,format="decimal"+str(digits))
        values = sorted([p["vals"][i] for p in players],reverse=True)
        if values[2]==values[3]:
            lower = [v for v in values if v<values[2]]
            if not lower:
                raise ToolError("数据不足，无法绘制外圈。")
            axis.update(outerOverride=lower[0],tieReason="第三名处并列，取下一档作为外圈")
        axes.append(axis)
        winners = [p for p in players if p["vals"][i]==values[0]]
        leaders[name] = [p["name"] for p in winners]
        for p in winners:
            if p not in hot:
                hot.append(p)
    if len(hot)>7:
        raise ToolError("并列导致第一名超过七位，请确认取舍。")
    photos = images(root,directory(root,args["highlights"],secret),secret)
    for p in hot:
        p["highlight"]=match(root,photos,p["name"],secret)
        if not p["highlight"]:
            raise ToolError("缺少独立高光照片："+p["name"])
    audio = args["audio"] or None
    if audio:
        _validate_asset(root,audio,MEDIA_AUDIO,secret)
    brief = dict(version=1,header=args["title"],axes=axes,selectedTeams=order,players=players,
        teams=[dict(id=t,label=t,tag="晋级" if t in qualified else "淘汰",logo=logos[t]) for t in order],
        shotFrames=dict(teamintro=72,top1photo=72,top1radar=90,player=60),audio=audio,
        cover=dict(title=args["title"],subtitle=args["subtitle"],subject=first["team"]+"/"+first["name"]))
    data=json.dumps(brief,ensure_ascii=False,indent=2)
    if contains_secret(data,secret):
        raise ToolError("清单疑似含凭据。")
    rel="radar-"+uuid4().hex[:12]
    target=_safe_path(root,rel,new=True)[0]/"brief.json"
    effect="仅新建视频清单。输入 "+fact["csv_path"]+"；播放顺序 "+",".join(order)+"；晋级 "+",".join(qualified)+"；音频 "+str(audio)+"；各项第一 "+json.dumps(leaders,ensure_ascii=False)
    if not ctx.approve or ctx.approve(Approval("prepare_radar",str(target),effect)) is not True:
        return dict(status="denied")
    if _read(source,512*1024)!=raw:
        raise ToolError("源表已变化，需重新核对。")
    target.parent.mkdir()
    target=_safe_path(root,rel+"/brief.json",new=True)[0]
    with target.open("x",encoding="utf8") as f:
        f.write(data)
    return dict(status="created",path=rel+"/brief.json",assets=".",audit=fact,leaders=leaders,
                source_version=hashlib.sha256(raw).hexdigest(),
                highlights=[p["name"] for p in hot],order=order,message="清单已生成。用 run_paper_cut build，brief 为 path，assets 必须为 .，再按返回 job_id 渲染。")
