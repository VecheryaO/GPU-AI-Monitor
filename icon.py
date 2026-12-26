"""Render the repository's simple chip mark into a Windows multi-size icon."""
from pathlib import Path
from PIL import Image,ImageDraw

def make_icon():
    scale=4; size=256*scale
    im=Image.new('RGBA',(size,size));mask=Image.new('L',(size,size));d=ImageDraw.Draw(mask)
    box=tuple(v*scale for v in (12,12,244,244));d.rounded_rectangle(box,radius=54*scale,fill=255)
    gradient=Image.new('RGBA',(size,size));g=ImageDraw.Draw(gradient)
    for y in range(size):
        t=y/(size-1);a=(102,217,255);b=(8,120,219)
        g.line((0,y,size,y),fill=tuple(round(a[i]*(1-t)+b[i]*t) for i in range(3))+(255,))
    im.paste(gradient,(0,0),mask);d=ImageDraw.Draw(im);ink='#063b62'
    def line(points,color,width):
        pts=[(x*scale,y*scale) for x,y in points];d.line(pts,fill=color,width=width*scale,joint='curve')
        for x,y in (pts[0],pts[-1]):d.ellipse((x-width*scale/2,y-width*scale/2,x+width*scale/2,y+width*scale/2),fill=color)
    for n in (85,128,171):
        line([(n,51),(n,75)],ink,10);line([(n,181),(n,205)],ink,10)
        line([(51,n),(75,n)],ink,10);line([(181,n),(205,n)],ink,10)
    d.rounded_rectangle(tuple(v*scale for v in (67,67,189,189)),radius=22*scale,fill=ink)
    line([(84,143),(108,143),(126,101),(147,159),(161,130),(176,130)],'#e6faff',10)
    im=im.resize((256,256),Image.Resampling.LANCZOS)
    path=Path(__file__).resolve().parent/'assets'/'app.ico'
    im.save(path,format='ICO',sizes=[(s,s) for s in (16,24,32,48,64,128,256)])
    return path

if __name__=='__main__':print(make_icon())
