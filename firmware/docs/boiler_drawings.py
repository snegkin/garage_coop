"""Чертежи модуля котла для страницы сайта «Схема и сборка».

python3 firmware/docs/boiler_drawings.py — пересобирает app/static/garage_modules/boiler/*.svg.
Разводка платы при этом проверяется: каждая цепь соединена, чужих касаний нет.
"""
import itertools
import pathlib

OUT = pathlib.Path(__file__).resolve().parents[2] / "app/static/garage_modules/boiler"

# ruff: noqa
# --- Принципиальная схема ---
L,N,PE,V5,G,S="#8a4b1f","#1769c2","#2e9e3f","#d01f1f","#222","#d98200"
o=[]
def w(c,*p,d=""): o.append(f'<polyline points="{" ".join(f"{x},{y}" for x,y in p)}" fill="none" stroke="{c}" stroke-width="2.6"{d}/>')
def dot(c,x,y): o.append(f'<circle cx="{x}" cy="{y}" r="4.5" fill="{c}"/>')
def t(x,y,s,a="start",z=15,b=0,c="#111"): o.append(f'<text x="{x}" y="{y}" text-anchor="{a}" font-size="{z}" fill="{c}"{" font-weight=\"700\"" if b else ""}>{s}</text>')
def box(x,y,W,H,f="#f6f7f9",dash=0): o.append(f'<rect x="{x}" y="{y}" width="{W}" height="{H}" rx="6" fill="{f}" stroke="#333" stroke-width="1.6"{" stroke-dasharray=\"7 5\"" if dash else ""}/>')
def pin(x,y): o.append(f'<circle cx="{x}" cy="{y}" r="5" fill="#fff" stroke="#111" stroke-width="1.8"/>')
def res(x,y,W=30,H=12): o.append(f'<rect x="{x}" y="{y}" width="{W}" height="{H}" fill="#fff" stroke="#111" stroke-width="1.8"/>')
# зоны
o.append('<rect x="8" y="292" width="742" height="560" rx="10" fill="#eef6ee"/><rect x="750" y="172" width="842" height="680" rx="10" fill="#fdf1ec"/><rect x="8" y="8" width="1584" height="164" rx="10" fill="#fdf1ec"/><rect x="8" y="172" width="742" height="120" fill="#fdf1ec"/><rect x="8" y="852" width="1584" height="190" rx="10" fill="#eef6ee"/>')
t(300,842,"Низкое напряжение: 5 В и 3,3 В",z=15,b=1,c="#2b6b36"); t(1580,842,"Сеть 230 В",a="end",z=15,b=1,c="#a33a12")
# модуль реле — корпус раньше проводов
box(620,300,310,510,"#fff",1); t(630,790,"Модуль реле,",z=13,b=1); t(630,805,"High",z=13,b=1)
# ввод
for y,c,n in((80,L,"L"),(120,N,"N"),(150,PE,"PE")): t(24,y+5,n,b=1,c=c)
t(20,40,"Ввод из щита, 230 В",b=1); t(110,167,"также на корпус котла",z=12)
w(L,(50,80),(170,80)); box(170,58,70,44,"#fff"); t(205,85,"QF1","middle",b=1); t(250,68,"автомат 6 А",z=13)
w(L,(240,80),(980,80),(980,180)); dot(L,340,80); dot(L,820,80); w(L,(820,80),(820,180)); w(L,(340,80),(340,195))
w(N,(50,120),(1360,120),(1360,785),(1400,785)); dot(N,440,120); w(N,(440,120),(440,195))
w(PE,(50,150),(1385,150),(1385,815),(1400,815)); dot(PE,1385,695); w(PE,(1385,695),(1400,695)); dot(N,1360,665); w(N,(1360,665),(1400,665))
# БП
box(290,195,200,80); t(390,230,"Блок питания","middle",b=1); t(390,250,"5 В, 2 А","middle",14)
t(326,212,"L","end",13); t(454,212,"N",z=13); t(326,270,"+","end",15); t(454,270,"−",z=15)
w(V5,(340,275),(340,410)); w(G,(440,275),(440,410)); dot(V5,340,320); dot(G,440,350); w(V5,(340,320),(620,320)); w(G,(440,350),(620,350))
# конденсатор
dot(V5,560,320); dot(G,560,350); w(V5,(560,320),(560,331)); w(G,(560,339),(560,350)); o.append('<path d="M546 331h28M546 339h28" stroke="#111" stroke-width="2.4"/>'); t(580,337,"+",z=14,b=1); t(560,311,"C5 1000 мкФ 10 В","middle",13)
# ESP
box(300,410,200,360,"#fff"); t(400,590,"WeMos S2 Mini","middle",16,1); t(400,612,"(ESP32-S2)","middle",14); t(400,660,"расположение","middle",13); t(400,676,"выводов условное","middle",13)
t(340,430,"VBUS","middle",14,1); t(440,430,"GND","middle",14,1)
for y,n in((460,"3V3"),(500,"16"),(540,"GND")): t(310,y+5,n,b=1)
for y,p,i in((440,"37","IN3"),(540,"35","IN2"),(640,"33","IN1"),(740,"18","IN4")):
    t(490,y+5,p,"end",15,1); w(S,(500,y),(620,y)); t(630,y+5,i,b=1)
t(630,325,"DC+",b=1); t(630,355,"DC−",b=1)
# датчики
w(V5,(300,460),(200,460),(200,780)); w(S,(300,500),(225,500),(225,795)); w(G,(300,540),(250,540),(250,810))
res(271,465,12,30); dot(V5,277,460); dot(S,277,500); w(V5,(277,460),(277,465)); w(S,(277,495),(277,500)); t(140,440,"R5 4,7 кОм, один на всех",z=13)
for k,(y,n) in enumerate(((565,"в змеевике"),(660,"вход калорифера"),(755,"выход калорифера"))):
    box(20,y,150,70,"#fff"); t(28,y+22,f"DS18B20 №{k+1}",z=14,b=1); t(28,y+44,n,z=13)
    for j,(c,x) in enumerate(((V5,200),(S,225),(G,250))): yy=y+25+15*j; w(c,(170,yy),(x,yy)); dot(c,x,yy)
# необязательные датчики — на той же шине, пунктиром
OPT=' stroke-dasharray="8 5"'
for c,x,y0,y,xe in((V5,200,780,915,1417),(S,225,795,900,1452),(G,250,810,885,1487)): w(c,(x,y0),(x,y),(xe,y),d=OPT)
t(300,872,"Дополнительные датчики — по желанию: те же три провода 3V3, 16 и GND, отдельные выводы не нужны",z=15,b=1)
for k,n in enumerate(("подача радиаторов","обратка радиаторов","помещение","любое место","любое место")):
    x=300+260*k; box(x,955,225,70,"#fff",1); t(x+112,983,f"DS18B20 №{k+4}","middle",14,1); t(x+112,1005,n,"middle",13)
    for c,dx,y in((V5,77,915),(S,112,900),(G,147,885)): w(c,(x+dx,y),(x+dx,955),d=OPT); dot(c,x+dx,y)
# SA1
box(755,176,290,66,"#fff"); t(1053,192,"SA1 «Авто / Ручное»",z=14,b=1); t(1053,209,"2 полюса, без нуля",z=13)
for x in(820,980):
    a,m=(780,860) if x==820 else (960,1020)
    w("#111",(x,184),(a,222));
    for q in((x,184),(a,226),(m,226)): pin(*q)
t(790,218,"А",z=13); t(842,218,"Р","end",13); t(940,218,"А",z=13); t(1028,216,"Р",z=13)
# цепочка
w(L,(780,231),(780,440),(800,440))
for y,k,nm in((440,3,"макс"),(540,2,"норм"),(640,1,"мин"),(740,4,"насос")):
    box(676,y-17,48,34,"#e8eefc"); t(700,y+5,f"K{k}","middle",15,1)
    o.append(f'<path d="M724 {y}H832" stroke="#777" stroke-width="1.2" stroke-dasharray="3 3"/>')
    w("#111",(800,y),(868,y+13)); pin(800,y); pin(870,y-15); pin(870,y+15); t(880,y-20,"NO",z=12); t(880,y+31,"NC",z=12); t(790,y-9,"COM",z=12)
for y in(440,540): w(L,(875,y+15),(912,y+15),(912,y+55),(780,y+55),(780,y+100),(795,y+100))
for y,x in((425,1140),(525,1180),(625,1220)):
    w(L,(875,y),(1400,y)); w(L,(x,370),(x,y)); dot(L,x,y)
w(L,(960,231),(960,832),(775,832),(775,740),(795,740)); w(L,(875,755),(1400,755)); w(L,(1020,231),(1020,755)); dot(L,1020,755)
# LW26
w(L,(860,231),(860,270),(1120,270)); box(1120,235,125,135,"#fff"); t(1182,262,"SA2 LW26","middle",15,1); t(1182,281,"запасное ручное","middle",13); t(1182,298,"0-1-2-3","middle",13)
for x,n in((1140,"макс"),(1180,"норм"),(1222,"мин")): t(x,362,n,"middle",12)
# клеммы и снабберы
for y,n,k in((425,"X3",3),(525,"X2",2),(625,"X1",1),(755,"X4",4)):
    pin(1250,y); t(1250,y-11,n,"middle",14,1)
    s=y+35 if y!=755 else 790
    if y==625: s=655
    dot(L,1275,y); w(L,(1275,y),(1275,s),(1283,s)); res(1283,s-6); w("#111",(1313,s),(1326,s)); o.append(f'<path d="M1326 {s-10}v20M1333 {s-10}v20" stroke="#111" stroke-width="2.4"/>'); w(N,(1333,s),(1360,s)); dot(N,1360,s)
    t(1262,s+20,f"R{k} C{k}",z=13)
box(1400,395,185,320,"#fff"); t(1575,560,"Калорифер","end",16,1); t(1575,580,"Sonniger","end",14)
for y,n in((425,"макс"),(525,"норм"),(625,"мин"),(665,"N"),(695,"PE")): t(1410,y+5,n)
box(1400,735,185,95,"#fff"); t(1575,790,"Насос","end",16,1)
for y,n in((755,"L"),(785,"N"),(815,"PE")): t(1410,y+5,n)
wiring='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 1050" font-family="Arial,\'Liberation Sans\',sans-serif">'+"".join(o)+'</svg>'

# --- Насосы 2–4, по желанию: ещё один такой же модуль реле ---
o=[]
o.append('<rect x="8" y="8" width="462" height="444" rx="10" fill="#eef6ee"/><rect x="470" y="8" width="722" height="444" rx="10" fill="#fdf1ec"/>')
box(300,85,310,345,"#fff",1); t(310,418,"Второй модуль реле, High",z=13,b=1)
box(30,85,140,345,"#fff"); t(100,395,"WeMos S2 Mini","middle",15,1)
for y,p,c in((120,"VBUS",V5),(150,"GND",G)): t(160,y+5,p,"end",15,1); w(c,(170,y),(300,y)); t(310,y+5,"DC+" if c==V5 else "DC−",b=1)
t(480,34,"Фаза после QF1, мимо SA1",b=1,c=L); w(L,(480,50),(500,50),(500,370))
t(30,34,"Низкое напряжение",b=1,c="#2b6b36")
w(N,(760,50),(1000,50),(1000,405)); t(750,55,"N","end",b=1,c=N); w(PE,(760,75),(1025,75),(1025,370)); t(750,80,"PE","end",b=1,c=PE)
for k,(y,p) in enumerate(((210,"7"),(290,"9"),(370,"11"))):
    t(160,y+5,p,"end",15,1); w(S,(170,y),(300,y)); t(310,y+5,f"IN{k+1}",b=1)
    box(360,y-17,48,34,"#e8eefc"); t(384,y+5,f"K{k+5}","middle",15,1); o.append(f'<path d="M408 {y}H545" stroke="#777" stroke-width="1.2" stroke-dasharray="3 3"/>')
    w(L,(500,y),(515,y)); k<2 and dot(L,500,y); w("#111",(520,y),(562,y+13)); pin(520,y); pin(565,y-15); pin(565,y+15)
    t(522,y-10,"COM","middle",12); t(574,y-18,"NO",z=12); t(574,y+31,"NC",z=12)
    w(L,(570,y+15),(1050,y+15)); pin(700,y+15); t(700,y+4,f"X{k+5}","middle",14,1)
    dot(L,740,y+15); w(L,(740,y+15),(740,y+35),(760,y+35)); res(760,y+29); w("#111",(790,y+35),(803,y+35)); o.append(f'<path d="M803 {y+25}v20M810 {y+25}v20" stroke="#111" stroke-width="2.4"/>'); w(N,(810,y+35),(1050,y+35)); dot(N,1000,y+35); t(752,y+56,f"R{k+6} C{k+6}",z=13)
    box(1050,y-8,130,62,"#fff"); t(1170,y+12,f"Насос {k+2}","end",15,1); t(1058,y+20,"L",z=13); t(1058,y+40,"N",z=13)
    w(PE,(1025,y),(1050,y)); k<2 and dot(PE,1025,y); t(1058,y+4,"PE",z=11)
pumps='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 460" font-family="Arial,\'Liberation Sans\',sans-serif">'+"".join(o)+'</svg>'

# --- Давление и проток, по желанию ---
o=[]
o.append('<rect x="8" y="8" width="1064" height="454" rx="10" fill="#eef6ee"/>')
t(200,34,"Только низкое напряжение",b=1,c="#2b6b36")
box(30,50,140,390,"#fff"); t(100,425,"WeMos S2 Mini","middle",15,1)
for y,p in((85,"VBUS"),(160,"3"),(235,"GND"),(290,"3V3"),(350,"5")): t(160,y+5,p,"end",15,1)
box(740,55,300,205,"#fff"); t(1025,90,"Датчик давления","end",16,1); t(1025,112,"0,5–4,5 В, питание 5 В","end",13)
for y,n in((85,"+5 В"),(160,"выход"),(235,"минус")): t(752,y+5,n)
box(740,285,300,155,"#fff",1); t(1025,315,"Датчик протока","end",16,1); t(1025,337,"счётчик импульсов","end",13)
for y,n in((305,"+5 В"),(350,"выход"),(400,"минус")): t(752,y+5,n)
w(V5,(170,85),(740,85)); w(G,(170,235),(740,235))
# делитель
w(S,(170,160),(520,160)); w(S,(570,160),(740,160)); res(520,153,50,14); t(545,143,"R9 10 кОм","middle",13)
dot(S,430,160); w(S,(430,160),(430,175)); res(423,175,14,40); w(G,(430,215),(430,235)); dot(G,430,235); t(445,200,"R10 10 кОм",z=13)
dot(S,300,160); w(S,(300,160),(300,190)); o.append('<path d="M286 190h28M286 198h28" stroke="#111" stroke-width="2.4"/>'); w(G,(300,198),(300,235)); dot(G,300,235); t(322,200,"C9 0,1 мкФ",z=13)
# проток
w(S,(170,350),(520,350)); w(S,(548,350),(740,350)); o.append('<path d="M520 337v26L546 350z" fill="#fff" stroke="#111" stroke-width="2"/><path d="M548 336v28" stroke="#111" stroke-width="2.4"/>'); t(534,384,"VD1 1N5819","middle",13); t(534,400,"полоской к датчику","middle",12)
w(V5,(170,290),(430,290),(430,298)); res(423,298,14,38); w(S,(430,336),(430,350)); dot(S,430,350); t(445,322,"R11 4,7 кОм",z=13)
dot(V5,690,85); w(V5,(690,85),(690,305),(740,305)); dot(G,650,235); w(G,(650,235),(650,400),(740,400))
t(200,408,"Реле протока (контакт):",z=14,b=1); t(200,428,"между выводом 5 и GND, с R11, без VD1 и +5 В",z=14)
loop='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1080 470" font-family="Arial,\'Liberation Sans\',sans-serif">'+"".join(o)+'</svg>'

# --- Монтажная плата 24x18 отверстий ---
COL={"V3":"#c2188f","D":"#d98200","G":"#222","V5":"#d01f1f","I1":"#1769c2","I2":"#7a3fc0","I3":"#0c8f8f","I4":"#2e9e3f","P2":"#8a5a2b","P3":"#5b6b7a","P4":"#a0467a","A":"#3b7a57","F":"#4a5fb0"}
R=["39","37","35","33","18","16","GND","VBUS"]; Lf=["EN","3","5","7","9","11","12","3V3"]
# внутренние ряды: не паяются, на чертеже — серым
IR=["40","38","36","34","21","17","GND","15"]; IL=["1","2","4","6","8","10","13","14"]
use={"37":"I3","35":"I2","33":"I1","18":"I4","16":"D","GND":"G","VBUS":"V5","3V3":"V3","7":"P2","9":"P3","11":"P4","3":"A","5":"F"}
pads={}   # отверстие -> (цепь, подпись)
for i,n in enumerate(R): pads[17,7+i]=(use.get(n),n)
for i,n in enumerate(Lf): pads[8,7+i]=(use.get(n),n)
for k in range(3):
    for j,(n,s) in enumerate((("V3","3V3"),("D","данные"),("G","GND"))): pads[3,1+6*k+2*j]=(n,s)
for y,n,s in((3,"I3","IN3"),(5,"I2","IN2"),(7,"I1","IN1"),(9,"I4","IN4"),(11,"G","DC−"),(13,"V5","DC+"),(15,"V5","+5 В"),(17,"G","−")): pads[22,y]=(n,s)
for k in range(3): pads[7,10+k]=(f"P{k+2}",f"насос {k+2}")  # по желанию
pads[7,8]=("A","давление"); pads[7,9]=("F","проток")
pads[7,2]=("V3","R5"); pads[7,5]=("D","R5"); pads[19,15]=("V5","C5+"); pads[19,17]=("G","C5−")
W=[*((f"P{k+2}",(8,10+k),(7,10+k)) for k in range(3)),("A",(8,8),(7,8)),("F",(8,9),(7,9)),("I3",(17,8),(18,8),(18,3),(22,3)),("I2",(17,9),(19,9),(19,5),(22,5)),("I1",(17,10),(20,10),(20,7),(22,7)),("I4",(17,11),(21,11),(21,9),(22,9)),
("V5",(17,14),(22,14)),("V5",(22,13),(22,15)),("V5",(19,14),(19,15)),
("G",(17,13),(20,13),(20,12),(22,12),(22,11)),("G",(17,13),(15,13),(15,17),(22,17)),("G",(15,17),(3,17)),("G",(4,17),(4,5)),("G",(3,5),(4,5)),("G",(3,11),(4,11)),
("V3",(8,14),(6,14),(6,1),(3,1)),("V3",(6,7),(3,7)),("V3",(6,13),(3,13)),("V3",(6,2),(7,2)),
("D",(17,12),(15,12),(15,6),(5,6)),("D",(5,3),(5,15),(3,15)),("D",(3,3),(5,3)),("D",(5,9),(3,9)),("D",(7,5),(7,6))]
def cells(p):
    s=[]
    for a,b in zip(p,p[1:]):
        assert a[0]==b[0] or a[1]==b[1]
        n=max(abs(a[0]-b[0]),abs(a[1]-b[1])); s+=[(a[0]+(b[0]-a[0])*i//n,a[1]+(b[1]-a[1])*i//n) for i in range(n+1)]
    return s
# --- проверка: замыкания и обрывы ---
cs=[(n,p,cells(p)) for n,*p in W]; cross=[]
for n,p,c in cs:
    for h in c:
        assert 1<=h[0]<=24 and 1<=h[1]<=18
        assert h not in pads or pads[h][0]==n,("чужая точка",n,h,pads.get(h))
for (n,p,c),(m,q,e) in itertools.combinations(cs,2):
    if n==m: continue
    for h in set(c)&set(e):
        assert h not in p and h not in q,("касание",n,m,h); cross.append(h)
    ed=lambda c:{frozenset(x) for x in zip(c,c[1:])}
    assert not ed(c)&ed(e)
par={}
def f(x):
    while par.setdefault(x,x)!=x: x=par[x]
    return x
for n,p,c in cs:
    for h in c: par[f((n,h))]=f((n,c[0]))
for n in COL:
    g=[h for h,(m,_) in pads.items() if m==n]; assert len({f((n,h)) for h in g})==1,("обрыв",n); print(n,"точек",len(g),"— одна цепь")
print("скрещиваний без контакта:",len(cross),"; чужих касаний нет")
joints=set()
for n,p,c in cs:
    for h in (p[0],p[-1]):
        if h not in pads: joints.add((h,n))
P=40
def draw(back):
    o=[]; X=lambda c:(170+((25-c) if back else c)*P); Y=lambda r:(20+r*P)
    T=lambda x,y,s,a="middle",z=15,b=0,c="#111":o.append(f'<text x="{x}" y="{y}" text-anchor="{a}" font-size="{z}" fill="{c}" paint-order="stroke" stroke="{"#f3e9d2" if back else "none"}" stroke-width="{5 if back else 0}"{" font-weight=\"700\"" if b else ""}>{s}</text>')
    def rect(c1,r1,c2,r2,fill,st="#333",extra=""):
        x=min(X(c1),X(c2)); o.append(f'<rect x="{x}" y="{Y(r1)}" width="{abs(X(c2)-X(c1))}" height="{(r2-r1)*P}" rx="7" fill="{fill}" stroke="{st}" stroke-width="1.6" {extra}/>')
    rect(0.1,0,24.9,19,"#f3e9d2" if back else "#e9f0e4")
    for c in range(1,25):
        T(X(c),Y(0)+13,"ABCDEFGHIJKLMNOPQRSTUVWX"[c-1],z=12,c="#555")
        for r in range(1,19): o.append(f'<circle cx="{X(c)}" cy="{Y(r)}" r="4" fill="#fff" stroke="#aaa"/>')
    for r in range(1,19): T(X(0.45) if not back else X(24.55),Y(r)+4,r,z=11,c="#555")
    dash='stroke-dasharray="6 5" fill-opacity="0"' if back else ''
    for k in range(3): rect(1.4,0.45+6*k,4.35,6+6*k,"#bfe0c4",extra=dash)
    rect(20.7,2.1,23.6,13.95,"#bfe0c4",extra=dash); rect(20.7,14.05,23.6,18,"#f3c6c0",extra=dash)
    rect(7.5,4,17.5,17.5,"#d9cdf0",extra=dash+(' fill-opacity=".85"' if not back else '')); rect(11,14.7,14,17.9,"#ccc",extra=dash)
    if not back:
        T(X(12.5),Y(9),"WeMos S2 Mini",z=15,b=1); T(X(12.5),Y(9.6),"паять только",z=14); T(X(12.5),Y(10.1),"крайние ряды",z=14); T(X(12.5),Y(16.4),"USB",z=16,b=1); T(X(12.5),Y(4.8),"антенна",z=14)
        rect(6.65,2.5,7.35,4.5,"#e8d3a0"); o.append(f'<circle cx="{X(19)}" cy="{Y(16)}" r="60" fill="#9fc3e6" stroke="#333" fill-opacity=".9"/>')
    for n,*p in W: o.append(f'<polyline points="{" ".join(f"{X(a)},{Y(b)}" for a,b in p)}" fill="none" stroke="{COL[n]}" stroke-width="{6 if back else 2}" stroke-linejoin="round" stroke-linecap="round" {"" if back else "stroke-dasharray=\"5 5\" opacity=\".75\""}/>')
    if back:
        for h in sorted(set(cross)):  # верхний провод — мостиком, чтобы было видно: контакта нет
            n=next(n for n,p,c in cs if h in c and (h[0]-1,h[1]) in c and (h[0]+1,h[1]) in c); x,y=X(h[0]),Y(h[1])
            o.append(f'<path d="M{x-11} {y}H{x+11}" stroke="#f3e9d2" stroke-width="16"/><path d="M{x} {y-20}V{y+20}" stroke="{COL[next(m for m,p,c in cs if h in c and m!=n)]}" stroke-width="6"/><path d="M{x-14} {y}a14 14 0 0 1 28 0" fill="none" stroke="{COL[n]}" stroke-width="6"/>')
        for h,n in sorted(joints): o.append(f'<circle cx="{X(h[0])}" cy="{Y(h[1])}" r="8" fill="{COL[n]}"/>')
    for (c,r),(n,s) in pads.items():
        o.append(f'<circle cx="{X(c)}" cy="{Y(r)}" r="{10 if n else 7}" fill="{COL.get(n,"#fff")}" stroke="#111" stroke-width="1.6"/>')
        if c in(8,17):
            i=9 if c==8 else 16; right=(c==8)!=back; inner=(IL if c==8 else IR)[r-7]
            o.append(f'<circle cx="{X(i)}" cy="{Y(r)}" r="6" fill="#ddd" stroke="#888" stroke-width="1.2"/>')
            T(X(i)+(14 if right else -14),Y(r)+5,s,"start" if right else "end",14,bool(n))
            T(X(i)+(62 if right else -62),Y(r)+5,inner,"start" if right else "end",12,c="#777")
        elif c==3:
            if not back: T(162,Y(r)+5,s,"end",15,1,COL[n])
            else: T(X(2.4),Y(r)+5,s,"start",14,1,COL[n])
        elif c==22:
            if not back: T(1180,Y(r)+5,s,"start",15,1,COL[n])
            else: T(X(22.6),Y(r)+5,s,"end",14,1,COL[n])
        elif c==7 and r>=8:
            if not back: o.append(f'<text x="{X(c)-14}" y="{Y(r)+4}" text-anchor="end" font-size="12" font-weight="700" fill="{COL[n]}" paint-order="stroke" stroke="#e9f0e4" stroke-width="5">{s}</text>')
        elif s=="C5+": T(X(c)+16,Y(r)+6,"+",z=20,b=1)
        elif s=="C5−": T(X(c)+16,Y(r)+6,"−",z=20,b=1)
    if not back:
        T(X(7),Y(1.55),"R5",z=14,b=1); T(X(19),Y(16)+5,"C5",z=16,b=1)
        for k,s in enumerate(("Датчик 1","Датчик 2","Датчик 3")): T(162,Y(2+6*k)+5,s,"end",14)
        T(162,Y(18)+2,"№4–8 —","end",13); T(162,Y(18)+18,"параллельно","end",13)
        T(1180,Y(1.7)+5,"К модулю реле","start",14,1); T(1180,Y(16)+5,"От блока 5 В","start",14)
    return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="60 0 1240 790" font-family="Arial,\'Liberation Sans\',sans-serif">'+"".join(o)+'</svg>'

SNUBBER = '''<svg viewBox="0 0 560 120" xmlns="http://www.w3.org/2000/svg" font-family="Arial"><path d="M20 60H130M230 60H290" stroke="#8a4b1f" stroke-width="4"/><path d="M400 60H540" stroke="#1769c2" stroke-width="4"/><rect x="130" y="42" width="100" height="36" rx="8" fill="#e8d3a0" stroke="#111" stroke-width="2"/><rect x="290" y="25" width="110" height="70" rx="5" fill="#f2d24b" stroke="#111" stroke-width="2"/><text x="180" y="66" text-anchor="middle" font-size="15">100 Ом 2 Вт</text><text x="345" y="57" text-anchor="middle" font-size="15">0,1 мкФ</text><text x="345" y="77" text-anchor="middle" font-size="15">X2</text><text x="20" y="45" font-size="15">к X1…X4</text><text x="540" y="45" text-anchor="end" font-size="15">к N</text><rect x="100" y="12" width="330" height="96" rx="16" fill="none" stroke="#555" stroke-width="2" stroke-dasharray="7 5"/></svg>'''

OUT.mkdir(parents=True, exist_ok=True)
for name, text in (("wiring", wiring), ("pumps", pumps), ("loop", loop), ("board-top", draw(False)), ("board-back", draw(True)), ("snubber", SNUBBER)):
    (OUT / f"{name}.svg").write_text(text + "\n", encoding="utf-8")
