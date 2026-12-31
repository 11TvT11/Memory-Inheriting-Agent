"""Portable, deterministic paper artwork helpers, extracted from the approved 02 project."""
import os
from pathlib import Path
from functools import lru_cache
from math import cos, sin, radians, hypot
import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont
SIZE = (1920, 1080)
R = Image.Resampling
FONTROOT = Path(os.environ.get('PAPER_FONT_DIR', r'C:\Windows\Fonts'))

def hexpts(x, y, r, values=None):
    if values is None:
        values = (1,)*6
    return [(x+r*n*cos(radians(-90-60*i)), y+r*n*sin(radians(-90-60*i)))
            for i,n in enumerate(values)]


def rgb(k): return ImageColor.getrgb(k) if isinstance(k, str) else k


def mask_poly(points, size=SIZE):
    # Rasterize only the relevant bounding rectangle at 3× for clean diagonal edges.
    x0 = max(0, int(min(x for x,_ in points))-3)
    y0 = max(0, int(min(y for _,y in points))-3)
    x1 = min(size[0], int(max(x for x,_ in points))+5)
    y1 = min(size[1], int(max(y for _,y in points))+5)
    w,h = x1-x0,y1-y0
    out = Image.new('L', size)
    if w>0 and h>0:
        m = Image.new('L',(3*w,3*h))
        ImageDraw.Draw(m).polygon([((x-x0)*3,(y-y0)*3) for x,y in points],fill=255)
        out.paste(m.resize((w,h),R.LANCZOS),(x0,y0))
    return out


def mask_ellipse(cx,cy,rx,ry):
    return mask_poly([(cx+rx*cos(radians(a)),cy+ry*sin(radians(a))) for a in range(0,360,2)])


def tint(im, mask, colour): im.paste(colour,(0,0),mask)


def poly(im, pts, col): tint(im, mask_poly(pts, im.size), col)


def ln(im, pts, colour, w=1): ImageDraw.Draw(im,'RGBA').line(pts, fill=colour, width=w, joint='curve')


def loop(im, pts, colour, w=1): ln(im, [*pts,pts[0]], colour,w)


def dash(im, pts, colour, w=2, on=8, off=7, closed=True):
    phase=0
    for (ax,ay),(bx,by) in zip(pts, pts[1:]+([pts[0]] if closed else [])):
        dx,dy=bx-ax,by-ay
        length=hypot(dx,dy)
        j=-phase
        while j<length:
            a=max(j,0); b=min(j+on,length)
            if b>a:
                ln(im, [(ax+dx*a/length,ay+dy*a/length),(ax+dx*b/length,ay+dy*b/length)],colour,w)
            j+=on+off
        phase=(phase+length)%(on+off)


def offset_mask(m, dx, dy):
    q=Image.new('L',m.size)
    q.paste(m,(dx,dy))
    return q


@lru_cache(maxsize=80)
def font(key, size):
    filenames={'cn':'msyh.ttc','cn-bold':'msyhbd.ttc','bold':'arialbd.ttf','con':'consola.ttf',
               'mono':'consolab.ttf','cond':'impact.ttf','bahn':'bahnschrift.ttf','serif':'georgiab.ttf','serif-italic':'georgiai.ttf'}
    f=ImageFont.truetype(str(FONTROOT/filenames[key]), size)
    if key == 'bahn':
        try: f.set_variation_by_name('Bold')
        except OSError: pass
    return f


def txt(im,s,x,y,size=30,ink='#f9f5e8',key='bahn',align='left',tracking=0,stroke=0,stroke_fill=None):
    """x and y specify the horizontal anchor and top of the ink, not the baseline."""
    f=font(key,size); d=ImageDraw.Draw(im)
    l,t,r,b=f.getbbox(s,stroke_width=stroke)
    if tracking:
        width=sum(f.getlength(ch) for ch in s)+tracking*(len(s)-1)
        start=x-width*(.5 if align=='center' else 1 if align=='right' else 0)
        for ch in s:
            d.text((start,y-t),ch,font=f,fill=ink,stroke_width=stroke,stroke_fill=stroke_fill)
            start+=f.getlength(ch)+tracking
        return width
    start=x-(r-l)*(.5 if align=='center' else 1 if align=='right' else 0)
    d.text((start-l,y-t),s,font=f,fill=ink,stroke_width=stroke,stroke_fill=stroke_fill)
    return r-l


def cover(im, w,h,fx=.5,fy=.5):
    iw,ih=im.size; sc=max(w/iw,h/ih); cw,ch=w/sc,h/sc
    x=(iw-cw)*fx; y=(ih-ch)*fy
    return im.resize((w,h),R.LANCZOS,box=(x,y,x+cw,y+ch))


def alpha_at(im,size=SIZE,x=0,y=0):
    m=Image.new('L',size);m.paste(im.getchannel('A'),(x,y));return m


def pil_ink(img,size,inks,breaks):
    """Colorize luma into specified ramps. Returns RGBA if given RGBA."""
    img=img.resize(size,R.LANCZOS)
    a=np.asarray(img.convert('L'),dtype=np.float32)/255
    out=np.stack([np.interp(a,breaks,[rgb(k)[i] for k in inks]) for i in range(3)],axis=2).astype(np.uint8)
    q=Image.fromarray(out)
    if img.mode=='RGBA': q.putalpha(img.getchannel('A'))
    return q


def paper(colour, seed, size=SIZE, level=1.0):
    w,h=size; g=np.random.default_rng(seed)
    coarse=g.normal(128,8,(max(3,h//46),max(3,w//46))).clip(0,255).astype(np.uint8)
    mill=np.asarray(Image.fromarray(coarse).resize(size,R.BICUBIC),dtype=np.float32)-128
    fibers=g.normal(0,2.3,(h,w))*level + .38*mill
    a=np.array(rgb(colour),dtype=np.float32)+fibers[...,None]
    return Image.fromarray(np.uint8(a.clip(0,255)))


def star(im,x,y,r,col,skinny=.22):
    d=r*skinny
    poly(im,[(x,y-r),(x+d,y-d),(x+r,y),(x+d,y+d),(x,y+r),(x-d,y+d),(x-r,y),(x-d,y-d)],col)


def blank(): return Image.new('RGBA', SIZE)


def apply(im, mask, color, seed=None, grain=1):
    box = mask.getbbox()
    if not box: return
    l,t,r,b = box
    tex = (paper(color, seed, (r-l,b-t), grain).convert('RGBA') if seed is not None
           else Image.new('RGBA', (r-l,b-t), color))
    tex.putalpha(mask.crop(box))
    im.alpha_composite(tex, (l,t))


def shadow(im, m, color, dx, dy, blur, op):
    out=offset_mask(m,dx,dy)
    if blur:
        out=out.filter(ImageFilter.GaussianBlur(blur))
    apply(im,out.point(lambda x: round(x*op)),color)


def sheet(im,m,c,seed,dx=7,dy=12,blur=13,op=.32,edge='#d5c6a8'):
    shadow(im,m,'#423721',dx+5,dy+4,blur,op)
    shadow(im,m,'#66503b',max(2,dx//3),max(3,dy//2),2,.28)
    shadow(im,m,edge,2,4,0,.99)
    apply(im,m,c,seed,1.19)
    return m


def cut(im, points, c, seed, *args):
    return sheet(im,mask_poly(points,im.size),c,seed,*args)


def ink_screen(portrait, grey, amount):
    yy,xx=np.mgrid[:grey.shape[0],:grey.shape[1]]
    dat=np.asarray(portrait).copy()
    dots=(((xx+2*(yy//6))%6-2.5)**2+((yy%6)-2.5)**2<2.8) & (grey<161)
    dat[:,:,:3][dots]=np.uint8(dat[:,:,:3][dots]*(1-amount))
    return Image.fromarray(dat)


def radar_num(p, i):
    v=p['vals'][i]
    return f'{v*100:.2f}%' if i==3 else format(v,['.1f','.2f','.1f','.2f','.4f','.4f'][i])
