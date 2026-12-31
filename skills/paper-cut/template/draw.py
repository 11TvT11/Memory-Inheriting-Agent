"""Paper artwork fitted to the 1920x1080 stage."""
from pathlib import Path
import re
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps
import art
import art as paper

R = Image.Resampling
DARK = '#26364d'
GOLD = ['#22334a','#334965','#627476','#bba875','#ddbb80','#f3d9a4','#f8e8c1']
COOL = ['#15243c','#284364','#42647e','#68918d','#9cba9e','#c4d6ae','#e6e8c6']
FORMATS = {'decimal1':'.1f','decimal2':'.2f','decimal3':'.3f','decimal4':'.4f','percent2':'.2f'}


def matte(file, bg):
    with Image.open(file) as src:
        raw = src.convert('RGBA')
    alpha = raw.getchannel('A')
    if alpha.getextrema()[0] == 255:
        if not bg:
            raise ValueError(f'{file.name}: supply an RGBA cutout or an explicit flatBackground RGB')
        rgb = np.asarray(raw, dtype=np.int16)[:,:,:3]
        near = np.max(np.abs(rgb - bg), axis=-1) <= 6
        m = Image.fromarray(np.where(near,124,255).astype('uint8')).copy()
        w,h=m.size
        for x,y in ([(x,y) for x in (0,w-1) for y in range(h)] + [(x,y) for x in range(w) for y in (0,h-1)]):
            if m.getpixel((x,y))==124: ImageDraw.floodfill(m,(x,y),0)
        alpha=m.point(lambda x:255 if x else 0).filter(ImageFilter.GaussianBlur(.44))
        raw.putalpha(alpha)
    box=alpha.point(lambda x:255 if x>12 else 0).getbbox()
    fraction=float(np.mean(np.asarray(alpha)<12))
    if not box or not .03 < fraction < .95:
        raise ValueError(f'{file.name}: unusable alpha; transparent fraction {fraction:.3f}')
    # Preserve shoulders, trim excessive source padding, then fit on the stock.
    x,y,X,Y=box; pad=4
    return raw.crop((max(0,x-pad),max(0,y-pad),min(raw.width,X+pad),min(raw.height,Y+pad))),fraction


def bind_output(root):
    global FOLIO
    FOLIO=root/'assets'/'paper'
    FOLIO.mkdir(parents=True)


def save_image(im,key,fmt='png'):
    box=im.getchannel('A').getbbox()
    if not box: raise ValueError(f'Empty layer {key}')
    name=f'{key}.{fmt}'
    crop=im.crop(box)
    if fmt=='webp': crop.save(FOLIO/name,lossless=True,method=4)
    else: crop.save(FOLIO/name,compress_level=3)
    return {'src':'assets/paper/'+name,'x':box[0],'y':box[1]}


def fit_text(text, w, target, step=2, tracking=0):
    while (art.font('cond', target).getlength(text) + max(0,len(text)-1)*tracking) > w:
        target -= step
    return target


def logo(file, size):
    with Image.open(file) as src:
        src = src.convert('RGBA')
        src = src.crop(src.getchannel('A').getbbox())
        scale = min(size[0]/src.width, size[1]/src.height)
        return src.resize((round(src.width*scale),round(src.height*scale)),R.LANCZOS)


def light_mark(im):
    rgba=np.asarray(im); opaque=rgba[:,:,3]>170
    return bool(opaque.any() and np.median(rgba[:,:,:3][opaque].mean(axis=1))>190)


def team_arts(teams):
    result={}
    for team in teams:
        key=team['name']; qualified=team['tag']=='晋级'; file=team['logoPath']
        assert file.is_file()
        mark=paper.blank()
        big=logo(file,(448,426))
        x=567-big.width//2; y=558-big.height//2
        matte=art.alpha_at(big,x=x,y=y)
        rim=matte.filter(ImageFilter.MaxFilter(19))
        paper.sheet(mark,rim,'#f8efda',29,7,14,13,.54,'#c8c8b0')
        paper.shadow(mark,matte,'#84765c',0,1,1,.69)
        mark.alpha_composite(big,(x,y))
        tab=paper.blank()
        paper.cut(tab,[(1063,358),(1750,316),(1808,361),(1794,690),(1635,725),(1387,728),(1379,734),(1092,758),(1053,685)],'#f7efda',18,9,14,19,.32)
        title=team['label']; fs=fit_text(title,624,264,tracking=8)
        art.txt(tab,title,1430,520-round(art.font('cond',fs).getbbox(title)[3]*.43),fs,DARK,'cond','center',tracking=8)
        status=paper.blank()
        paper.cut(status,[(1360,744),(1772,710),(1815,750),(1797,873),(1357,890),(1324,839)],
                  '#b7cb90' if qualified else '#d6cab3',31,9,12,14,.34)
        art.txt(status,team['tag'],1571,770,69,'#213934' if qualified else '#443b31','cn-bold','center',tracking=9)
        stamp=paper.blank()
        # The team identity follows the portrait instead of being stuck on the outgoing sheet.
        paper.cut(stamp,[(1154,106),(1350,96),(1363,105),(1358,169),(1141,177),(1132,150)],'#eee5ce',26,4,6,8,.25)
        small=logo(file,(54,49)); xx, yy=1172-small.width//2,137-small.height//2
        mm=art.alpha_at(small,x=xx,y=yy).filter(ImageFilter.MaxFilter(5))
        if light_mark(small):
            paper.sheet(stamp,art.mask_ellipse(1172,137,31,26),'#385274',17,1,2,2,.28,'#a49982')
        else:
            paper.apply(stamp,mm,'#b5aa92',None)
        stamp.alpha_composite(small,(xx,yy))
        art.txt(stamp,key,1222,115,32,DARK,'cond',tracking=3)
        result[key]={'mark':save_image(mark,f'{key}-cut-mark'),'title':save_image(tab,f'{key}-team-title'),
                     'status':save_image(status,f'{key}-status'),'stamp':save_image(stamp,f'{key}-stamp')}
    return result


def player_arts(player, scale, axes, prov):
    team,name,hot=player['team'],player['name'],player['hot']; uid=player['id']; tag=f'{team}-{name}'
    assert re.fullmatch(r'[A-Za-z0-9_-]+',tag),tag
    path=player['portraitPath']
    raw,removed=matte(path,player.get('flatBackground'))
    width=round(719*raw.width/raw.height)
    height=719 if width<=773 else round(719*773/width); width=min(773,width)
    px,py=round(1483.5-width/2),929-height
    colored=art.pil_ink(raw,(width,height),GOLD if hot else COOL,[0,.17,.31,.49,.69,.88,1])
    gray=np.asarray(raw.resize(colored.size,R.LANCZOS).convert('L'))
    colored=paper.ink_screen(colored,gray,.13)
    cutout=paper.blank()
    rim=art.alpha_at(colored,x=px,y=py).filter(ImageFilter.MaxFilter(23))
    paper.shadow(cutout,rim,'#12162e',14,18,15,.68)
    paper.shadow(cutout,rim,'#476387',6,8,2,1)
    paper.apply(cutout,rim,'#f6ecd6',2,1.2)
    cutout.alpha_composite(colored,(px,py))
    face=save_image(cutout,tag+'-portrait','webp')
    strip=paper.blank()
    paper.cut(strip,[(1131,825),(1219,808),(1230,813),(1582,772),(1593,777),(1745,759),(1755,782),(1753,944),(1537,969),(1539,965),(1299,986),(1296,992),(1145,998)],'#f5ebd3',29,8,13,14,.34)
    name_width=528
    fs=fit_text(name.upper(),name_width,119 if len(name)<=5 else 96 if len(name)<=6 else 85,tracking=2)
    art.txt(strip,name.upper(),1171,841 if fs>74 else 848,fs,DARK,'cond',tracking=2)
    art.txt(strip,f"综合 #{player['compRank']}",1657,921,27,'#544427' if hot else '#36534d','cn-bold','center')
    title=save_image(strip,tag+'-name','webp')
    outer=scale['topRadius' if hot else 'normalRadius']
    nr=[(v-a['min'])/(a['outer']-a['min']) for a,v in zip(scale['axes'],player['vals'])]
    assert all((v>1)==(r<=3) for v,r in zip(nr,player['ranks']))
    pts=art.hexpts(scale['cx'],scale['cy'],outer,nr)
    # Give the rescaled scores room even on normal-size Top-2/3 outliers.
    pos=([(576,151,'center'),(260,397,'right'),(268,695,'right'),(882,695,'left'),(882,397,'left')] if hot else
         [(576,235,'center'),(335,415,'right'),(320,673,'right'),(805,673,'left'),(805,415,'left')])
    pos.insert(3,(576,839 if hot else 812,'center'))
    stats=[]; numbers=[]
    for i,((x,y,align),axis) in enumerate(zip(pos,axes)):
        value=format(player['vals'][i]*(100 if axis['format']=='percent2' else 1),FORMATS[axis['format']])+('%' if axis['format']=='percent2' else ''); numbers.append(value); layer=paper.blank(); first=player['ranks'][i]==1
        art.txt(layer,axis['name']+('  #1' if first else ''),x,y,24,'#775120' if first else '#55594f','cn-bold',align)
        art.txt(layer,value,x,y+34,46,'#232b3d','serif',align)
        stats.append(save_image(layer,f'{tag}-stat-{i}'))
    prov['roster'].append({'id':uid,'portrait':player['portrait'],'removedBackdropFraction':removed,
                           'values':numbers,'axisRanks':player['ranks'],'radii':nr,'outerRadiusPx':outer,
                           'radarPixels':[[round(x,3),round(y,3)] for x,y in pts]})
    return {'portrait':face,'name':title,'stats':stats}


def hero_arts(player, template):
    name=player['name']; file=player['highlightPath']; key=player['id'].replace('/','-')
    assert file.is_file()
    photo=paper.blank()
    shape=[(664,143),(1823,114),(1879,162),(1875,854),(1761,988),(1367,992),(1356,986),(759,1001),(661,914),(625,612),(635,342)]
    m=art.mask_poly(shape); rim=m.filter(ImageFilter.MaxFilter(19))
    paper.sheet(photo,rim,'#f3e7c6',50,8,12,17,.43)
    x,y,r,b=m.getbbox(); scene=art.cover(Image.open(file).convert('RGB'),r-x,b-y,*player.get('highlightFocus',[.5,.4]))
    gray=ImageOps.autocontrast(scene.convert('L'),cutoff=.55)
    c=art.pil_ink(gray.convert('RGB'),scene.size,['#14203a','#2a4160','#536c78','#ac9766','#e6c88b','#f8e5b5'],[0,.23,.40,.56,.78,1])
    c=paper.ink_screen(c,np.asarray(gray),.14).convert('RGBA'); c.putalpha(m.crop((x,y,r,b)))
    photo.alpha_composite(c,(x,y))
    title=paper.blank()
    paper.cut(title,[(72,382),(559,343),(641,393),(634,644),(503,666),(486,661),(94,691),(81,654)],'#f3edda',22,8,11,13,.32)
    # 姓名与多项第一分区排版，按实际字宽缩放，避免伸入人物照片。
    fs=fit_text(name.upper(),470,165,tracking=2)
    art.txt(title,name.upper(),112,423,fs,DARK,'cond',tracking=2)
    label=player['highlightLabel']
    size=34
    while size>12 and art.font('cn-bold',size).getlength(label)>472:
        size-=1
    art.txt(title,label,119,587,size,'#544427','cn-bold')
    paper.cut(title,[(89,261),(274,257),(307,302),(282,345),(90,351),(72,320)],'#d6b264',7,5,9,11,.36)
    art.txt(title,'TOP 1',187,280,55,'#342c1a','cond','center',tracking=1.5)
    for x,y,r in [(539,242,29),(159,769,25),(571,771,17)]:
        art.star(title,x+4,y+4,r,'#b6a379'); art.star(title,x,y,r,'#cda852',.22)
    return {**template, 'photo':save_image(photo,key+'-event','webp'),
            'name':save_image(title,key+'-event-title')}
