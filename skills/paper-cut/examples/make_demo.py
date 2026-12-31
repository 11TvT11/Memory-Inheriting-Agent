"""Create a fictional six-player fixture; no external images, logos or data."""
import argparse
import json
from pathlib import Path
from PIL import Image, ImageDraw


def fixture(out):
    out.mkdir(parents=True,exist_ok=False)
    teams=[]; players=[]
    scores=[(248,1.25,153,.351,.34,.185),(243,1.18,151,.393,.44,.157),
            (240,1.12,145,.315,.37,.169),(240,1.09,137,.299,.31,.135),
            (224,.91,124,.275,.23,.099),(171,.76,103,.181,.09,.034)]
    for j,team in enumerate(('PINE','KITE')):
        name=team.lower()+'-mark.png'; im=Image.new('RGBA',(240,240)); d=ImageDraw.Draw(im)
        shape=[(120,19),(220,80),(193,188),(120,221),(42,185),(22,83)] if j else [(120,17),(215,203),(26,203)]
        d.polygon(shape,fill=('#9785c2' if j else '#99bb72'),outline='#fcf1d9',width=10)
        d.polygon([(120,71),(159,117),(120,165),(81,117)],fill='#233c57'); im.save(out/name)
        teams.append(dict(id=team,label=team,tag='晋级' if not j else '参赛',logo=name))
    for i,(name,val) in enumerate(zip(('ALTO','BRIO','COVE','DUNE','ECHO','FERN'),scores)):
        im=Image.new('RGBA',(600,680)); d=ImageDraw.Draw(im); col=['#304d70','#39596e','#346861','#67608b','#34476b','#617286'][i]
        d.polygon([(31,675),(68,495),(169,430),(238,401),(361,401),(451,439),(535,503),(577,675)],fill=col)
        d.polygon([(233,325),(370,320),(372,434),(312,502),(223,429)],fill='#a67961')
        d.ellipse((159,102,444,429),fill='#cf9f7f'); d.ellipse((149,77+i*5,455,223),fill='#2f2636')
        d.polygon([(166,158),(173,283),(236,164),(344,180),(435,241),(447,132)],fill='#2f2636')
        for x in (249,354):
            d.ellipse((x-22,234,x+22,255),fill='#ebc2a2'); d.ellipse((x-6,235,x+7,255),fill='#302a33')
        d.line((286,332,327,327),fill='#845d53',width=7); d.line((82,548,213,472,311,547,391,478,525,556),fill='#a4bfb5',width=12)
        pic=name.lower()+'.png'; im.save(out/pic)
        p=dict(team='PINE' if i<3 else 'KITE',name=name,vals=list(val),compRank=i+1,portrait=pic)
        if i<2:
            h=Image.new('RGB',(1200,800),'#263f5b'); hd=ImageDraw.Draw(h)
            for x in range(-150,1500,160):hd.line((x,800,x+580,0),fill='#3f6284',width=26)
            hd.polygon([(0,418),(418,492),(492,760),(0,655)],fill='#172839',outline='#91b095',width=11)
            h.paste(im,(464,44),im); p['highlight']=name.lower()+'-feature.png'; h.save(out/p['highlight'])
        players.append(p)
    axes=[dict(key=k,name=n,format=f) for k,n,f in zip(('acs','kd','adr','surv','a_r','fk_r'),('ACS','KD','ADR','存活率','回合助攻','回合首杀'),('decimal1','decimal2','decimal1','percent2','decimal4','decimal4'))]
    axes[0].update(outerOverride=224,tieReason='合成样例：240 并列第 3，无第 4，使用下一档 224。')
    d=dict(version=1,header='纸雕联赛 | 合成样例',axes=axes,teams=teams,players=players,selectedTeams=['PINE','KITE'],audio=None,displayScale=.60,
           cover=dict(title='纸雕联赛',subtitle='六维总览',subject='PINE/ALTO'))
    (out/'brief.json').write_text(json.dumps(d,ensure_ascii=False,indent=2)+'\n',encoding='utf8')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('out',type=Path); fixture(p.parse_args().out)
