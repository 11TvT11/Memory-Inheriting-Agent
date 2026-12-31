"""Build a local paper-cut project from a confirmed UTF-8 JSON brief."""
import argparse
import html
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess

from PIL import Image, ImageChops, ImageDraw, ImageFilter, PngImagePlugin
import art
import draw

HERE=Path(__file__).resolve().parent
KEYS=('acs','kd','adr','surv','a_r','fk_r')
FPS=30


def need(ok, msg):
    if not ok: raise ValueError(msg)


def text(v, size):
    need(isinstance(v,str) and 0<len(v)<=size and all(c.isprintable() for c in v), f'Invalid text: {v!r}')
    return v


def slug(v):
    need(isinstance(v,str) and re.fullmatch(r'[a-zA-Z0-9_]{1,12}',v), f'Invalid identifier: {v!r}')
    return v


def _valid_highlight_label(label, firsts, composite):
    """Allow one axis, or a ·-joined set of the axes this player actually leads."""
    need(isinstance(label,str) and 0<len(label)<=40 and label.endswith(' #1'), 'Invalid highlight label')
    if label=='综合 #1':
        return composite
    if composite and label.startswith('综合·'):
        label=label[3:]
    parts=label[:-3].split('·')
    need(all(parts) and len(parts)==len(set(parts)), 'Highlight label repeats an axis')
    return bool(firsts) and set(parts)<=set(firsts)


def media(root, name):
    need(isinstance(name,str) and '\\' not in name, f'Use a relative path with forward slashes: {name!r}')
    p=Path(name)
    need(not p.is_absolute() and not p.drive and '..' not in p.parts, f'Unsafe input path: {name}')
    target=(root/p).resolve()
    need(target.is_relative_to(root) and target.is_file(),f'Missing or out-of-folder asset: {name}')
    return target


def image(root, name, transparent=False):
    p=media(root,name)
    with Image.open(p) as im:
        need(min(im.size)>=48 and im.width*im.height<=45_000_000, f'Unsupported image dimensions: {name}')
        if transparent: need(im.convert('RGBA').getchannel('A').getextrema()==(0,255),f'Transparent logo required: {name}')
        im.load()
    return p


def number(v): return type(v) in (int,float) and math.isfinite(v)


def prepare(file):
    root=file.resolve().parent
    d=json.loads(file.read_text(encoding='utf-8-sig'))
    need(d.get('version')==1,'Expected brief version 1')
    header=text(d['header'],30); cover=d['cover']; text(cover['title'],10); text(cover['subtitle'],10)
    axes=d['axes']; need(isinstance(axes,list) and len(axes)==6 and all(isinstance(a,dict) for a in axes),'Provide exactly six axes')
    need(len({a.get('key') for a in axes})==6,'Axis keys must be unique')
    for a in axes:
        text(a.get('key'),12); need(re.fullmatch(r'[a-z_][a-z0-9_]{1,11}',a['key']),'Invalid axis key')
        text(a['name'],8); need(a['format'] in draw.FORMATS,'Unknown display format')
    survival=axes[3]['key']=='surv'
    teams={}
    for team in d['teams']:
        k=slug(team['id']); need(len(k)<=6 and k.casefold() not in {i.casefold() for i in teams},f'Duplicate or long team ID: {k}')
        label=text(team['label'],8); need(label.isascii(),f'{k}: team label must be ASCII')
        need(team['tag'] in ('晋级','淘汰','参赛'),f'{k}: status must be explicitly confirmed')
        teams[k]={**team,'name':k}
    players={}; comp=set(); by_team={k:[] for k in teams}
    for original in d['players']:
        p=dict(original); team=p['team']; need(team in teams,f'Unknown team: {team}')
        name=slug(p['name']); uid=f'{team}/{name}'; p['id']=uid; p['ranks']=[]
        need(uid.casefold() not in {x.casefold() for x in players},f'Duplicate player: {uid}')
        vals=p['vals']; need(len(vals)==6 and all(number(v) and v>=0 for v in vals) and (not survival or vals[3]<=1), f'{uid}: invalid six scores (survival must be a fraction)')
        rank=p['compRank']; need(type(rank)==int and rank>0 and rank not in comp,f'{uid}: invalid or duplicate composite rank')
        comp.add(rank); players[uid]=p; by_team[team].append(p)
    need(all(by_team.values()) and len(players)>=4 and comp==set(range(1,len(players)+1)), 'Supply complete event data (at least 4 players), with contiguous composite ranks')
    for pool in by_team.values():
        for i,p in enumerate(sorted(pool,key=lambda p:p['compRank']),1): p['teamRank']=i
    zoom=d.get('displayScale',1); need(number(zoom) and .55<=zoom<=1,'displayScale must be between 0.55 and 1')
    scale={'cx':576,'cy':569,'normalRadius':184*zoom,'topRadius':218*zoom,'axes':[]}
    for i,a in enumerate(axes):
        vals=[p['vals'][i] for p in players.values()]; ranks={v:1+sum(x>v for x in vals) for v in vals}
        fourth={v for v in vals if ranks[v]==4}
        if fourth:
            outer=fourth.pop()
            need('outerOverride' not in a, f"{a['key']}: rank 4 exists; remove the override")
        else:
            below=[v for v in vals if ranks[v]>3]
            need(bool(below) and a.get('outerOverride')==max(below) and isinstance(a.get('tieReason'),str) and a['tieReason'].strip(),f"{a['key']}: no rank 4. Confirm the next score and supply outerOverride + tieReason")
            outer=a['outerOverride']
        low=min(vals); need(outer>low,f"{a['key']}: degenerate scale (outer must exceed minimum)")
        scale['axes'].append({'key':a['key'],'min':low,'outer':outer,'average':statistics.fmean(vals)})
        for p in players.values(): p.setdefault('ranks',[]).append(ranks[p['vals'][i]])
    order=d['selectedTeams']; need(order and len(order)==len(set(order)) and set(order)<=teams.keys(), 'selectedTeams must list valid distinct teams in playback order')
    cuts=[]; chosen=[]; frames=0
    lengths={'teamintro':72,'top1photo':72,'top1radar':90,'player':90}
    for k,n in d.get('shotFrames',{}).items():
        need(k in lengths and type(n)==int and n>=54,f'Invalid duration for {k} (minimum 54 frames)'); lengths[k]=n
    def add(kind,t,p=None):
        nonlocal frames
        cuts.append(dict(kind=kind,team=t,id=p['id'] if p else None,frame=frames,endFrame=frames+lengths[kind])); frames+=lengths[kind]
    for k in order:
        t=teams[k]; t['logoPath']=image(root,t['logo'],transparent=True); add('teamintro',k)
        for p in sorted(by_team[k],key=lambda p:p['teamRank']):
            p['hot']=p['compRank']==1 or 1 in p['ranks']; p['portraitPath']=image(root,p['portrait'])
            bg=p.get('flatBackground'); need(bg is None or len(bg)==3 and all(type(x)==int and 0<=x<=255 for x in bg),f"{p['id']}: flatBackground must be RGB bytes")
            if p['hot']:
                need(bool(p.get('highlight')),f"{p['id']}: TOP 1 requires an independent highlight photo")
                p['highlightPath']=image(root,p['highlight']); focus=p.get('highlightFocus',[.5,.4]); need(len(focus)==2 and all(number(x) and 0<=x<=1 for x in focus),f"{p['id']}: invalid highlightFocus")
                firsts=[a['name'] for a,r in zip(axes,p['ranks']) if r==1]
                labels=(['综合 #1'] if p['compRank']==1 else [])+[n+' #1' for n in firsts]
                # 同一人兼有多项第一时只用一张现场照，列出所有称号。
                titles=(['综合'] if p['compRank']==1 else [])+firsts
                label=p.get('highlightLabel','·'.join(titles)+' #1')
                p['highlightLabel']=label
                need(_valid_highlight_label(label,firsts,p['compRank']==1),
                     f"{p['id']}: highlight label {label!r} must name only this player's #1 axes {firsts or ['综合 #1']}")
                add('top1photo',k,p)
            add('top1radar' if p['hot'] else 'player',k,p); chosen.append(p)
    subject=players.get(cover['subject']); need(subject in chosen, 'Cover subject must be a player shown in this cut')
    if d.get('audio') is None:
        need('audio' in d,'Set audio to a relative path or explicit null (silent)'); audio=None
    else:
        audio=media(root,d['audio']); need(audio.suffix.lower() in ('.wav','.m4a','.mp3'), 'Use WAV, M4A, or MP3')
        q=subprocess.run(['ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=duration','-of','json',str(audio)],capture_output=True,text=True,check=True)
        streams=json.loads(q.stdout)['streams']; need(bool(streams) and float(streams[0].get('duration',0))+.001 >= frames/FPS,'Audio must cover the full timeline; prepare cuts and fades first')
    return d,header,axes,scale,teams,chosen,subject,cuts,frames,audio


def check_readouts(layer, manifest, out):
    for rec in manifest['roster']:
        need(all(225<=x<=927 and 209<=y<=929 for x,y in rec['radarPixels']),f"{rec['id']}: radar exceeds the paper texture, reduce displayScale or adapt the layout")
        m=Image.new('L',art.SIZE); pen=ImageDraw.Draw(m)
        pen.polygon(rec['radarPixels'],fill=255); pen.polygon(art.hexpts(576,569,rec['outerRadiusPx']), fill=255)
        stock=Image.new('L',art.SIZE); ImageDraw.Draw(stock).polygon([(76,145),(1052,115),(1073,994),(86,1008)],fill=255)
        # Compare actual alpha, not just label bounding boxes, against both polygon and margin.
        m=ImageChops.lighter(m.filter(ImageFilter.MaxFilter(9)),ImageChops.invert(stock))
        for entry in layer['players'][rec['id']]['stats']:
            with Image.open(out/entry['src']) as im:
                x,y=entry['x'],entry['y']; w,h=im.size
                need(not ImageChops.multiply(im.getchannel('A'),m.crop((x,y,x+w,y+h))).getbbox(),f"{rec['id']}: radar collides with labels or paper edge; reduce both display radii or adapt layout, never clamp scores")


def make_cover(d,axes,scale,subject,out):
    size=(2560,1440); center=(1808,710); r=318
    im=art.paper('#e6decb',44,size,1.25).convert('RGBA')
    def plate(points,col,seed): art.cut(im,points,col,seed,12,19,24,.41)
    plate([(1066,305),(1295,145),(2319,83),(2473,257),(2510,1184),(2328,1325),(1250,1355),(1060,1171)],'#889c7d',36)
    plate([(1112,204),(1466,112),(2259,111),(2440,220),(2458,1112),(2317,1283),(1367,1312),(1093,1136)],'#253b57',51)
    disk=art.mask_poly([(center[0]+501*math.cos(i*math.pi/90),center[1]+512*math.sin(i*math.pi/90)) for i in range(180)], size)
    art.sheet(im,disk,'#36526e',18,4,8,22,.45,'#223951')
    plate([(83,177),(304,166),(313,172),(1038,146),(1138,217),(1165,1205),(1102,1277),(845,1298),(101,1301),(74,1131)],'#f4eedc',72)
    plate([(146,755),(319,736),(886,724),(922,760),(919,945),(887,973),(161,986),(132,953)],'#a8b895',21)
    def fitted(s,x,y,fs,w,ink):
        while art.font('cn-bold',fs).getlength(s)>w: fs-=2
        art.txt(im,s,x,y,fs,ink,'cn-bold')
    fitted(d['header'],160,263,52,900,'#263b56')
    art.ln(im,[(164,351),(1040,351)],'#a58c60',3)
    fitted(d['cover']['title'],143,432,311,950,'#1e354f')
    fitted(d['cover']['subtitle'],175,754,201,695,'#253b57')
    fitted(f"{len(d['selectedTeams'])} 支战队 · {sum(p['team'] in d['selectedTeams'] for p in d['players'])} 名选手",164,1057,58,900,'#405449')
    n=[(v-a['min'])/(a['outer']-a['min']) for v,a in zip(subject['vals'],scale['axes'])]
    for x,y in art.hexpts(0,0,1,n):
        if x: r=min(r,(420 if x>0 else 488)/abs(x))
        if y: r=min(r,(389 if y>0 else 500)/abs(y))
    need(r>=120,'Cover requires a custom layout for these extreme values; do not clip scores')
    verts=art.hexpts(*center,r,n)
    base=art.hexpts(*center,r)
    plate(base,'#758b7d',31)
    plate(verts,'#dbb96d' if subject['hot'] else '#a6bf89',62)
    for s in (.25,.5,.75,1): art.loop(im,art.hexpts(*center,r*s),'#8d845d',3)
    for p in base: art.ln(im,[center,p],'#8d845d',2)
    for x,y in verts: ImageDraw.Draw(im).ellipse((x-6,y-6,x+6,y+6),fill='#fff0c8')
    labels=[(1808,143,'center'),(1290,451,'right'),(1290,919,'right'),(1808,1138,'center'),(2235,919,'left'),(2235,451,'left')]
    for a,(x,y,align) in zip(axes,labels): art.txt(im,a['name'],x,y,37,'#f4ead1','cn-bold',align)
    art.txt(im,subject['name'].upper()+' / '+subject['team'],2340,1217,43,'#f4ead1','cond','right',tracking=3)
    png=PngImagePlugin.PngInfo(); png.add(b'sRGB',b'\x00'); png.add_itxt('Radar',json.dumps({'id':subject['id'],'vals':subject['vals'],'scale':scale},ensure_ascii=False))
    im.convert('RGB').save(out/'cover.png',pnginfo=png)
    im.convert('RGB').resize((320,180),art.R.LANCZOS).save(out/'cover-thumb.png')


def build(file, out, gsap, preflight=False):
    d,header,axes,scale,teams,chosen,subject,cuts,frames,audio=prepare(file)
    target=out.resolve()
    need(not target.exists(),f'Output must be a new directory: {target}')
    if preflight:
        for p in chosen: draw.matte(p['portraitPath'],p.get('flatBackground'))
        print(f'Preflight OK: {len(chosen)} rendered players, {len(cuts)} shots, {frames} frames; no output written.'); return
    need(gsap and gsap.is_file() and 'GSAP' in gsap.read_text(encoding='utf-8')[:512], 'Supply a local GSAP distribution with --gsap')
    target.mkdir(parents=True,exist_ok=False)
    draw.bind_output(target)
    stock=json.loads((HERE/'stock.json').read_text(encoding='utf-8'))
    for group in stock.values():
        for item in group.values():
            shutil.copyfile(HERE/'stock'/item['src'],target/'assets'/'paper'/item['src'])
            item['src']='assets/paper/'+item['src']
    manifest={'scale':scale,'sourceBrief':file.name,'roster':[],'highlights':{p['id']:p['highlight'] for p in chosen if p['hot']}}
    hdr=art.blank(); art.txt(hdr,header,89,56,28,draw.DARK,'cn-bold',tracking=2)
    layer={'shared':{**stock['shared'],'header':draw.save_image(hdr,'series-mark')},'intro':stock['intro'],'radar':scale,
           'teams':draw.team_arts([teams[t] for t in d['selectedTeams']]),'players':{},'hero':{}}
    for p in chosen:
        layer['players'][p['id']]=draw.player_arts(p,scale,axes,manifest)
        if p['hot']: layer['hero'][p['id']]=draw.hero_arts(p,stock['hero'])
    check_readouts(layer,manifest,target)
    event={'fps':FPS,'frames':frames,'cuts':cuts,'players':[{k:p[k] for k in ('id','team','name','vals','ranks','hot','teamRank','compRank')} for p in chosen]}
    for path,var,data in [('event.js','PAPER_EVENT',event),('assets/layers.js','DRGPaperArt',layer)]:
        (target/path).write_text('window.'+var+'='+json.dumps(data,ensure_ascii=False,separators=(',',':'))+';\n',encoding='utf-8')
    (target/'assets/provenance.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    for f in ('stage.js','radar-paper.js','choreography.js','page-edge.js','verify.cjs'): shutil.copyfile(HERE/f,target/f)
    (target/'lib').mkdir(); shutil.copyfile(gsap,target/'lib/gsap.min.js')
    audio_tag=''
    if audio:
        name='bed'+audio.suffix.lower(); shutil.copyfile(audio,target/'assets'/name)
        audio_tag=f'<audio id="bed" class="clip" src="assets/{name}" data-start="0" data-duration="{frames/FPS:.6f}" data-track-index="1"></audio>'
    index=(HERE/'index.html.in').read_text(encoding='utf-8').replace('@DURATION@',f'{frames/FPS:.6f}').replace('@AUDIO@',audio_tag).replace('@TITLE@',html.escape(header))
    (target/'index.html').write_text(index,encoding='utf-8')
    (target/'hyperframes.json').write_text('{"authoringSkill":"general-video"}\n',encoding='utf-8')
    make_cover(d,axes,scale,subject,target)
    print(f'Built {len(chosen)} players, {len(cuts)} shots, {frames} frames; run node verify.cjs in the new project.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('brief',type=Path); parser.add_argument('out',type=Path)
    parser.add_argument('--gsap',type=Path); parser.add_argument('--preflight',action='store_true')
    args=parser.parse_args()
    try: build(args.brief,args.out,args.gsap,args.preflight)
    except (ValueError,KeyError,TypeError,OSError,subprocess.CalledProcessError) as e: parser.exit(2,f'Paper-cut: {e}\n')
