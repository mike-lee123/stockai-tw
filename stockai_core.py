"""StockAI 台股雲端版：資料下載、SQLite 快取與所有計算（不含畫面）。

由 StockAI Taiwan 3.3.2 本機版移植，選股、評分與回測公式沿用原版。
畫面在 streamlit_app.py。本檔會被 import 一次，背景更新執行緒與狀態都放在這裡。
"""
import collections
import contextlib
import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date as Date20
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from statistics import median

import pandas as pd
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

HERE = Path(__file__).resolve().parent
SEED = HERE / "stockai_seed.zip"
WORK = Path(tempfile.gettempdir()) / "stockai_cloud"
DB20 = WORK / "tw_history.sqlite3"
TW = timezone(timedelta(hours=8), "Asia/Taipei")
KEEP = re.compile(r"[1-9]\d{3}|00\d{2,4}[A-Z]?")


class TaiwanTLS(HTTPAdapter):
    """證交所憑證缺 Subject Key Identifier，Python 3.13 起的嚴格模式會拒絕。
    這裡只關掉該項格式檢查，憑證鏈與網域仍照常驗證。"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except ImportError:
            pass
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


web = requests.Session()
web.headers["User-Agent"] = "Mozilla/5.0"
web.mount("https://", TaiwanTLS())

status = {"ready": False, "busy": False, "note": "啟動中", "errors": [], "revision": 0, "checked": ""}


def nowtw():
    return datetime.now(TW)


# ───────────── 資料庫與資料包 ─────────────
SCHEMA = """
create table if not exists prices(code text,day text,o real,h real,l real,c real,v integer,src text,primary key(code,day)) without rowid;
create table if not exists universe(code text primary key,name text,day text,c real,v integer,pct real);
create table if not exists metadata(k text primary key,v text);
create table if not exists industries23(code text primary key,industry text,updated text);
create table if not exists flows23(code text,day text,foreign_net integer,trust_net integer,dealer_net integer,total integer,buy integer,sell integer,primary key(code,day)) without rowid;
create table if not exists fixed24(day text,market text,source text,stamp text,payload text,primary key(day,market));
create table if not exists vwap29(day text,code text,avgprice real,primary key(day,code));
create table if not exists gaps30(code text,day text,primary key(code,day)) without rowid;
"""
TABLES = ["prices", "universe", "metadata", "industries23", "flows23", "fixed24", "vwap29"]


@contextlib.contextmanager
def store20():
    with contextlib.closing(sqlite3.connect(DB20, timeout=60)) as db:
        with db:
            yield db


def build_db():
    """第一次啟動時，把資料包展開成 SQLite。同一份資料包不重複展開。"""
    global DB20
    WORK.mkdir(parents=True, exist_ok=True)
    tag = hashlib.md5(SEED.read_bytes()).hexdigest()[:12] if SEED.exists() else "empty"
    DB20 = WORK / f"tw_{tag}.sqlite3"
    if DB20.exists():
        return
    tmp = WORK / f"build_{time.time_ns()}.sqlite3"
    with contextlib.closing(sqlite3.connect(tmp)) as db:
        db.execute("pragma synchronous=off")
        db.executescript(SCHEMA)
        if SEED.exists():
            with zipfile.ZipFile(SEED) as z:
                for t in TABLES:
                    if t + ".parquet" not in z.namelist():
                        continue
                    df = pd.read_parquet(io.BytesIO(z.read(t + ".parquet")))
                    df = df.astype(object).where(df.notna(), None)
                    db.executemany(f"insert or replace into {t}({','.join(df.columns)}) values({','.join('?' * len(df.columns))})",
                                   df.itertuples(index=False, name=None))
                    del df
        db.execute("create index if not exists byday on prices(day)")
        db.commit()
        db.execute("pragma journal_mode=WAL")
    tmp.replace(DB20)


def export_seed():
    """把目前資料庫匯出成資料包（zip 內為 parquet），可放回 GitHub 取代舊檔。"""
    out = io.BytesIO()
    since = str(nowtw().date() - timedelta(days=760))
    with store20() as db, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for t in TABLES:
            where = f" where day>='{since}' or code like '^%' order by code,day" if t == "prices" else ""
            df = pd.read_sql(f"select * from {t}{where}", db)
            if t == "prices":
                for c in "ohlc":
                    df[c] = df[c].round(4)
            buf = io.BytesIO()
            df.to_parquet(buf, index=False, compression="zstd", compression_level=15)
            z.writestr(t + ".parquet", buf.getvalue())
    return out.getvalue()


# ───────────── 原版函式（公式未改） ─────────────
US30={'^SOX':'費城半導體','^DJI':'道瓊工業','^GSPC':'標普 500','^IXIC':'那斯達克','^RUT':'羅素 2000','^VIX':'VIX 恐慌指數'}
ALL30={**US30,'^TWII':'台灣加權'}
lock30=threading.Lock()
state30={'busy':False,'current':'','fail':[],'finished':''}


def geturl(url):
    r=web.get(url,timeout=(5,25))
    r.raise_for_status()
    return r


def number(x):
    v=float(str(x).strip().replace(",","").replace("−","-"))
    if not math.isfinite(v):raise ValueError()
    return v


def calendar20(us=False):
    import pandas as pd
    t=pd.Timestamp.now(tz='America/New_York' if us else 'Asia/Taipei')
    d=t.date()-timedelta(days=int(t.strftime('%H:%M')<('16:00' if us else '13:30')))
    while d.weekday()>4:d-=timedelta(days=1)
    return str(d),str(d-timedelta(days=(d.weekday()-4)%7))


@lru_cache(maxsize=8000)
def friday20(day):
    x=Date20.fromisoformat(day)
    return str(x+timedelta(days=4-x.weekday()))


def kd20(bars,fri):
    w=[]
    for day,h,l,c in bars:
        if day>fri:break
        key=friday20(day)
        if not w or w[-1][0]!=key:w.append([key,h,l,c,day])
        else:
            z=w[-1]
            z[1:]=max(z[1],h),min(z[2],l),c,day
    if len(w)<10 or w[-1][0]!=fri:return None
    k=d=50.
    cross=[]
    for i in range(8,len(w)):
        block=w[i-8:i+1]
        hi=max(z[1] for z in block);lo=min(z[2] for z in block)
        pk,pd_=k,d
        k=(2*k+(100*(w[i][3]-lo)/(hi-lo) if hi>lo else 50))/3
        d=(2*d+k)/3
        cross.append(pk<=pd_ and k>d)
    return dict(k=k,d=d,prevK=pk,prevD=pd_,cross=cross[-1],recent=any(cross[-3:]),date=w[-1][-1])


def days23(db):
    return [x[0] for x in db.execute("select p.day from prices p join universe u using(code) where p.day<=u.day group by p.day having count(*)>=(select count(*)*0.7 from universe) order by p.day desc limit 41")]


def industry23(m):
    raw=geturl('https://isin.twse.com.tw/isin/C_public.jsp?strMode='+('2' if m=='TW' else '4')).content
    doc=BeautifulSoup(raw.decode('cp950','replace'),'html.parser')
    result=[]
    for tr in doc.find_all('tr'):
        a=[td.get_text(strip=True) for td in tr.find_all('td')]
        if len(a)<6 or not a[5].startswith('ES') or not a[4]:continue
        k=re.match(r'([1-9]\d{3})(?!\d)',a[0])
        if k:result.append((k[1]+'.'+m,a[4].replace('臺','台'),nowtw().date().isoformat()))
    return result


def parse23(data,m,day):
    def same(v):
        t=re.sub(r'\D','',str(v))
        return day.replace('-','') in t or str(int(day[:4])-1911)+day[5:7]+day[8:] in t
    result={}
    for table in data.get('tables') or [data]:
        stamp=data.get('date') or table.get('date') or data.get('reportDate')
        if not same(stamp or table.get('title','')):continue
        for row in table.get('data',[]):
            try:
                a=[BeautifulSoup(str(t),'html.parser').get_text(strip=True) if '<' in str(t) else str(t).strip() for t in row]
                if not re.fullmatch('[1-9][0-9]{3}',a[0]):continue
                def n(i):return int(a[i].replace(',','').replace('−','-').replace(' ',''))
                if m=='TW' and len(a) in (19,20):
                    f,t,d,total=n(4),n(10),n(11),n(18)
                    buy,sell=n(2)+n(8)+n(12)+n(15),n(3)+n(9)+n(13)+n(16)
                elif m=='TWO' and len(a) in (24,25):
                    f,t,d,total=n(4),n(13),n(22),n(23)
                    buy,sell=n(2)+n(11)+n(20),n(3)+n(12)+n(21)
                else:continue
                if f+t+d!=total or buy-sell!=total or min(buy,sell)<0:continue
                code=a[0]+'.'+m
                result[code]=(code,day,f,t,d,total,buy,sell)
            except (IndexError,ValueError,TypeError):continue
    return list(result.values())


def fetch23(m,day):
    url='https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999&date='+day.replace('-','') if m=='TW' else 'https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&id=&response=json&date='+day.replace('-','%2F')
    return parse23(geturl(url).json(),m,day)


def avg23(v):return sum(v)/len(v) if v else None


def analyse23(db):
    days=days23(db)
    u=list(db.execute('select u.code,u.name,u.day,u.c,u.v,u.pct,i.industry from universe u left join industries23 i using(code)'))
    if not days or not u or days[0]!=u[0][2]:return dict(rows=[],days=[])
    flows={(r[0],r[1]):r[2:] for r in db.execute('select * from flows23 where day>=?',(days[min(4,len(days)-1)],))}
    out=[]
    for code,name,day,c,v,pct,sector in u:
        b={r[0]:r[1:] for r in db.execute('select day,o,h,l,c,v from prices where code=? and day between ? and ?',(code,days[-1],day))}
        bar=b.get(day)
        def ret(n):
            if len(days)>n and days[n] in b and b[days[n]][3]>0:return (c/b[days[n]][3]-1)*100
        def amount(i,j):
            block=[b[t][3]*b[t][4] for t in days[i:j] if t in b]
            return sum(block) if len(block)==j-i else None
        prior=avg23([b[t][4] for t in days[1:21]]) if len(days)>=21 and all(t in b for t in days[1:21]) else None
        loc=(c-bar[2])/(bar[1]-bar[2])*100 if bar and bar[1]>bar[2] else None
        flow=flows.get((code,day),(None,)*6)
        five=[flows[code,t][3] for t in days[:5] if (code,t) in flows]
        out.append(dict(code=code,name=name,industry=sector,c=c,pct=pct,vol=v,ratio=v/prior if prior else None,loc=loc,change5=ret(5),change20=ret(20),
            money=[amount(0,1),amount(1,2),amount(0,5),amount(5,10),amount(0,20),amount(20,40)],
            pressure=100*flow[3]/v if flow[3] is not None and v>0 else None,foreign=flow[0],trust=flow[1],dealer=flow[2],net=flow[3],buy=flow[4],sell=flow[5],net5=sum(five) if len(five)==5 else None))
    return dict(rows=out,days=days)


def fday24():
    t=nowtw()
    day=t.date()-timedelta(days=int(t.strftime('%H:%M')<'14:31'))
    while day.weekday()>4:day-=timedelta(days=1)
    return str(day)


def stamp24(raw):
    a=re.search(r'(?<!\d)(20\d{2}|1\d{2})[年./-]?(\d{1,2})[月./-]?(\d{1,2})(?!\d)',str(raw))
    if not a:return ''
    y,m,d=map(int,a.groups())
    try:return str(Date20(y+1911 if y<1911 else y,m,d))
    except ValueError:return ''


def parse24(fields,rows):
    aliases=dict(zip("Code Name TradePrice TradeVolume Transaction TradeValue BidVolume AskVolume".split(),"代號 名稱 成交價 成交量 成交筆數 成交金額 未成交買量 未成交賣量".split()))
    fields=[aliases.get(str(f).strip(),str(f).replace('最後揭示買進委託數量','未成交買量').replace('最後揭示賣出委託數量','未成交賣量').replace('最後揭示買進量','未成交買量').replace('最後揭示賣出量','未成交賣量').replace('未成交買進股數','買進股數').replace('未成交賣出股數','賣出股數')) for f in fields]
    names=[re.sub(r'[\s：:()（）,]','',str(k)) for k in fields]
    def col(*keys):
        for key in keys:
            for i,x in enumerate(names):
                if x==key or x in (key+'張',key+'股',key+'仟股',key+'千股',key+'元',key+'筆',key+'交易單位',key+'單位'):return i
    idx=[col(*keys) for keys in [('證券代號','股票代號','代號','代碼','證券代碼'),('證券名稱','股票名稱','名稱','股票簡稱'),('成交價','成交價格','定價','收盤價'),('成交數量','成交量','成交張數','成交仟股','成交股數'),('成交筆數','筆數'),('成交金額','成交值'),('委買未成交張數','委買未成交','委買未成交量','最後揭示買量','最後買量','買進餘量','未成交買進量','未成交買張數','最後揭示買進量','買進股數','最後揭示買進數量','未成交買張','最後買進數量','未成交買進張數','買量','未成交買量','未成交買進數量','買進數量'),('委賣未成交張數','委賣未成交','委賣未成交量','最後揭示賣量','最後賣量','賣出餘量','未成交賣出量','未成交賣張數','最後揭示賣出量','賣出股數','最後揭示賣出數量','未成交賣張','最後賣出數量','未成交賣出張數','賣量','未成交賣量','未成交賣出數量','賣出數量')]]
    if idx[0]==None or idx[3]==None or idx[6]==None or idx[7]==None:return []
    def value(z):
        try:
            a=number(str(z).replace(' ',''))
            if a>=0:return a
        except Exception:pass
    out={}
    for row in rows:
        vals=[str(row[i]).strip().strip('="') if i!=None and i<len(row) else '' for i in idx]
        code,name=vals[:2]
        if not re.fullmatch(r'[0-9]{4,6}[A-Z]?',code):continue
        price,vol,count,amount,buy,sell=map(value,vals[2:])
        if vol==None and buy==None and sell==None:continue
        units=['股' if '股數' in names[i] or names[i].endswith('股') and not names[i].endswith(('千股','仟股')) else '交易單位' for i in (idx[3],idx[6],idx[7])]
        delta=buy-sell if None not in (buy,sell) and units[1]==units[2] else None
        out[code]=dict(code=code,name=name,price=price or None,vol=vol,count=count,amount=amount,buy=buy,sell=sell,delta=delta,units=units)
    return list(out.values())


def read24(data,day):
    if '零股' in str(data.get('title','')):return []
    combined={}
    for table in data.get('tables') or [data]:
        if '零股' in str(table.get('title','')):continue
        dated=dated272(table.get('fields') or data.get('fields',[]),table.get('data',[]),day)
        if dated is not None:
            combined.update((x['code'],x) for x in dated)
            continue
        if (stamp24(table.get('date')) or stamp24(table.get('title')) or stamp24(data.get('date')) or stamp24(data.get('title')))!=day:continue
        out=parse24(table.get('fields') or data.get('fields',[]),table.get('data',[]))
        combined.update((x['code'],x) for x in out)
    return list(combined.values())


def merge27(*sets):
    d={}
    for rows in sets:
        for row in rows:d[row['code']]=row
    return list(d.values())


def dated272(fields,rows,day):
    ix=next((i for i,k in enumerate(fields) if str(k).strip() in ('資料日期','日期','交易日期','Date','TradeDate')),None)
    if ix is None:return None
    return parse24(fields,[r for r in rows if len(r)>ix and stamp24(r[ix])==day])


def otc272(data,day):
    if not isinstance(data,list) or not data:return []
    keys=list(data[0])
    names={'Date':'資料日期','TradeDate':'資料日期','SecuritiesCompanyCode':'代號','SecuritiesCompanyName':'名稱','SecurityCode':'代號','SecurityName':'名稱','TradingVolume':'成交張數','TradingShares':'成交股數','UnmatchedBidVolume':'委買未成交張數','UnmatchedAskVolume':'委賣未成交張數','UnfilledBuyVolume':'委買未成交張數','UnfilledSellVolume':'委賣未成交張數'}
    rows=[[r.get(k) for k in keys] for r in data]
    out=dated272([names.get(k,k) for k in keys],rows,day)
    if out:return out
    spec=web.get('https://www.tpex.org.tw/openapi/swagger.json',timeout=(4,10)).json()
    def resolve(node):
        if '$ref' in node:
            path=node['$ref'].split('/')[1:]
            node=spec
            for part in path:node=node[part]
        return node
    content=spec['paths']['/tpex_off_market']['get']['responses']['200']['content']
    schema=resolve(next(iter(content.values()))['schema'])
    props=resolve(schema.get('items',schema))['properties']
    fields=[resolve(props.get(k,{})).get('description') or names.get(k,k) for k in keys]
    return dated272(fields,rows,day) or []


def csv27(content,day):
    try:text=content.decode('utf-8-sig')
    except UnicodeDecodeError:text=content.decode('cp950','replace')
    data=list(csv.reader(io.StringIO(text)))
    for i,r in enumerate(data[:16]):
        if len(r)<4:continue
        title=' '.join(' '.join(z) for z in data[:i+1])
        if '零股' in title:continue
        dated=dated272(r,data[i+1:],day)
        if dated is not None:return dated
        if stamp24(title)!=day:continue
        rows=parse24(r,data[i+1:])
        if rows:return rows
    return []


def fetch24(m,day,ref,notes):
    if m=='TW':
        url='https://www.twse.com.tw/rwd/zh/afterTrading/BFT41U?selectType=ALLBUT0999&response=json&date='+day.replace('-','')
        candidates=[url,url.replace('ALLBUT0999','ALL'),url.replace('/rwd/zh/afterTrading/','/exchangeReport/')]
    else:
        url='https://www.tpex.org.tw/www/zh-tw/afterTrading/post?response=json&date='+day.replace('-','%2F')
        candidates=['https://www.tpex.org.tw/web/stock/aftertrading/off_market/fixp_result.php?l=zh-tw&o=data',url,'https://www.tpex.org.tw/openapi/v1/tpex_off_market',url.replace('post?', 'post?type=EW&')]
    if m=='TWO' and day!=fday24():
        roc=str(int(day[:4])-1911)+day[4:].replace('-','%2F')
        candidates=[url,url.replace('post?', 'post?type=EW&'),'https://www.tpex.org.tw/web/stock/aftertrading/off_market/fixp_result.php?l=zh-tw&o=json&d='+roc]
    best=[]
    errors=[]
    for u in candidates+[url.replace('response=json','response=csv')]:
        try:
            r=web.get(u,timeout=(4,10))
            r.raise_for_status()
            if 'response=csv' in u or 'o=data' in u:batch=csv27(r.content,day)
            elif 'tpex_off_market' in u:batch=otc272(r.json(),day)
            else:batch=read24(r.json(),day)
            if not batch:errors.append('日期或欄位不符、無資料')
            best=merge27(batch,best)
            if not need26(best,ref):break
        except Exception as exc:errors.append(str(getattr(getattr(exc,'response',None),'status_code',None) or type(exc).__name__))
    if errors and need26(best,ref):notes.append(m+' 官方來源：'+'、'.join(dict.fromkeys(errors)))
    return best


def save24(db,day,m,src,rows):
    db.execute('insert or replace into fixed24 values(?,?,?,?,?)',(day,m,src,nowtw().isoformat(timespec='seconds'),json.dumps(rows,ensure_ascii=False,allow_nan=False)))


def reference26(db,day,m):
    return {x[0].split('.')[0] for x in db.execute("select code from universe where day=? and code like ? union select code from prices where day=? and code like ?",(day,'%.'+m,day,'%.'+m)) if re.fullmatch(r'(?!00)[0-9]{4}',x[0].split('.')[0])}


def count26(rows,ref):
    codes={x['code'] for x in rows if re.fullmatch(r'(?!00)\d{4}',x['code'])}
    return len(codes&ref) if ref else len(codes)


def need26(rows,ref):
    return not ref or count26(rows,ref)<len(ref)


def alt26(day,m):
    url='https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockAfterHoursFixedPriceTrading&start_date='+day+'&end_date='+day
    raw=geturl(url).json()
    fields='代號 名稱 成交價 成交量 成交筆數 成交金額 未成交買量 未成交賣量'.split()
    keys='stock_id stock_name price volume trading_turnover trading_money unfilled_buy_volume unfilled_sell_volume'.split()
    return parse24(fields,[[x.get(k,'') for k in keys] for x in raw.get('data',[]) if x.get('date')==day and x.get('market')==('twse' if m=='TW' else 'tpex')])


def calendar28(db,n):
    return [r[0] for r in db.execute("select day from prices where day<=? and (code like '%.TW' or code like '%.TWO') group by day having count(*)>=500 order by day desc limit ?",(fday24(),n))]


def prices28(db,days):
    if not days:return {}
    out=collections.defaultdict(dict)
    for c,d,o,close,v in db.execute("select code,day,o,c,v from prices where day between ? and ?",(min(days),max(days))):
        if re.fullmatch(r'(?!00)[0-9]{4}\.TW(?:O)?',c):out[d][c]=(o,close,v)
    return out


def score29(db,days,results,px,eligible):
    if not days:return
    hist=calendar28(db,len(days)+20)
    bars=collections.defaultdict(dict)
    for code,d,h,v in db.execute("select code,day,h,v from prices where day between ? and ?",(min(hist),max(hist))):
        bars[d][code]=(h,v)
    avgs={}
    if db.execute("select 1 from sqlite_master where name='vwap29'").fetchone():
        avgs={(d,k):a for d,k,a in db.execute('select day,code,avgprice from vwap29 where day between ? and ?',(min(days),max(days)))}
    hits={(r['day'],r['code']+'.'+r['m']) for r in results}
    for r in results:
        d=r['day'];k=r['code']+'.'+r['m'];i=hist.index(d)
        c,v=px[d][k][1:]
        prior=hist[i+1:i+21]
        highs=[bars[t].get(k,(None,None))[0] for t in prior]
        vols=[bars[t].get(k,(None,None))[1] for t in prior[:5]]
        ceiling=max(highs) if len(highs)==20 and all(x and x>0 for x in highs) else None
        mul=v*5/sum(vols) if len(vols)==5 and all(x and x>0 for x in vols) else None
        avg=avgs.get((d,k))
        streak=all((t,k) in hits for t in prior[:2]) if len(prior)>=2 and all((t,k) in eligible for t in prior[:2]) else None
        def step(x,levels):return sum(5 for t in levels if x>=t)
        parts=[step(r['power'],[5,10,20,30,50]),step(r['buy'],[100,500,1000]),step(mul,[1.2,1.5,2]) if mul!=None else None,
               20*int(round(c,4)>round(ceiling,4)) if ceiling else None,10*int(c>avg) if avg else None,15*int(streak) if streak!=None else None]
        earned=sum(x or 0 for x in parts)
        cap=sum(w for w,x in zip([25,15,15,20,10,15],parts) if x!=None)
        r.update(parts=parts,score=earned,cap=cap,band='90–100' if earned>=90 else '80–89' if earned>=80 else '70–79' if earned>=70 else '低於 70',
                 multiple=round(mul,4) if mul!=None else None,high20=round(ceiling,4) if ceiling else None,vwap=round(avg,5) if avg else None)


def calc28(db,days,market,lots,ratio):
    requested=days
    days=calendar28(db,len(days)+2) if days else []
    eligible=set()
    px=prices28(db,days)
    results=[];coverage=[]
    for i,d in enumerate(days):
        nxt=days[i-1] if i else None
        for m in (['TW','TWO'] if market=='all' else [market]):
            ref={k.split('.')[0] for k in px[d] if k.endswith('.'+m)}
            r=db.execute('select payload from fixed24 where day=? and market=?',(d,m)).fetchone()
            batch={x['code']:x for x in json.loads(r[0]) if x['code'] in ref} if r else {}
            cov=dict(day=d,m=m,total=len(ref),matched=len(batch),eligible=0,signals=0)
            coverage.append(cov)
            for code,x in batch.items():
                k=code+'.'+m
                _,c,v=px[d][k]
                if not c or not v or c<=0 or v<=0 or x.get('buy') is None or x.get('sell') is None:continue
                u=x.get('units') or []
                if len(u)!=3 or not set(u)<=set(['股','交易單位']):continue
                buy=x['buy']/(1000 if u[1]=='股' else 1)
                sell=x['sell']/(1000 if u[2]=='股' else 1)
                strength=(buy-sell)*100000/v
                cov['eligible']+=1;eligible.add((d,k))
                if buy<=sell or buy<lots or strength<ratio:continue
                cov['signals']+=1
                o,z,_=px.get(nxt,{}).get(k,(None,None,None))
                state='待次日' if not nxt else '缺行情' if not z or z<=0 else '已結算'
                def pct(a,b):return round((a/b-1)*100,6) if a and b and min(a,b)>0 else None
                results.append(dict(day=d,m=m,code=code,name=x.get('name') or '',buy=buy,sell=sell,power=round(strength,4),close=round(c,4),next=nxt,opening=round(o,4) if o else None,end=round(z,4) if z else None,gap=pct(o,c),ret=pct(z,c),intraday=pct(z,o),state=state))
    score29(db,requested,results,px,eligible)
    days=requested
    results=[x for x in results if x['day'] in days]
    coverage=[x for x in coverage if x['day'] in days]
    results.sort(key=lambda x:(x['day'],x['score'],x['power'],x['buy']),reverse=True)
    def stats(key):
        a=[r[key] for r in results if r[key]!=None]
        return dict(n=len(a),up=sum(t>0 for t in a),flat=a.count(0),avg=sum(a)/len(a) if a else None)
    return dict(rows=results,coverage=coverage,days=days,ret=stats('ret'),intraday=stats('intraday'),gap=stats('gap'))


def end30(k):
    if k=='^TWII' or k.endswith(('.TW','.TWO')):return calendar20()[0]
    import pandas as pd
    t=pd.Timestamp.now(tz='America/New_York')
    d=t.date()-timedelta(days=int(t.strftime('%H:%M')<'16:30'))
    while d.weekday()>4:d-=timedelta(days=1)
    return str(d)


def gaps30(db,k):
    db.execute('create table if not exists gaps30(code text,day text,primary key(code,day)) without rowid')
    return [x[0] for x in db.execute('select day from gaps30 where code=? and day<=? order by day',(k,end30(k)))]


def good30(o,h,l,c):
    return all(math.isfinite(v) for v in (o,h,l,c)) and 0<l<=min(o,c)<=max(o,c)<=h


def twse30(days):
    """證交所加權指數官方開高低收：{日期:(開,高,低,收)}。"""
    out={}
    for ym in sorted({(d.year,d.month) for d in days}):
        x=web.get('https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST',params=dict(date='%d%02d01'%ym,response='json'),headers={'User-Agent':'Mozilla/5.0'},timeout=20)
        x.raise_for_status()
        for t,*v in x.json().get('data') or []:
            y,m,d=map(int,t.split('/'))
            out[Date20(y+1911,m,d)]=tuple(float(z.replace(',','')) for z in v[:4])
    return out


def fill30(k,ticker,have,nulls,start,end):
    """Yahoo 日線缺日時以 5 分 K 補值；回傳（補值列, 仍缺日期）。

    have：{已有正式日線的日期:收盤價}；nulls：Yahoo 有列出但數值為空的日期。
    """
    since=max(start,end-timedelta(days=45))
    nulls={d for d in nulls if d>=since}
    try:
        m=ticker.history(start=str(since),end=str(end+timedelta(days=1)),interval='5m',auto_adjust=False,prepost=False,timeout=20,raise_errors=True)
        m=m[['Open','High','Low','Close']].dropna()
        if m.empty:raise ValueError('empty')
    except Exception:return [],sorted(nulls)
    meta=ticker.get_history_metadata() or {}
    sessions={d:g for d,g in m.groupby(m.index.date) if since<=d<=end}
    # 5 分 K 正常但當天沒有交易，視為休市而非缺資料。
    first=min(sessions,default=end)
    missing=sorted({d for d in sessions if d not in have}|{d for d in nulls if d<first})
    known=sorted(set(sessions)|set(have))
    rows=[];left=[]
    if k=='^TWII' and missing:
        # 5 分 K 不含 13:30 收盤撮合，Yahoo 前收也可能是舊值，加權只採證交所官方數字。
        try:official=twse30(missing)
        except Exception:official={}
        for d in missing:
            v=official.get(d)
            if v and good30(*v):rows.append((k,str(d),*v,0,'TWSE'))
            else:left.append(d)
        return rows,left
    for d in missing:
        g=sessions.get(d)
        if g is None:left.append(d);continue
        o,h,l,last=float(g.Open.iloc[0]),float(g.High.max()),float(g.Low.min()),float(g.Close.iloc[-1])
        c=None;later=[x for x in known if x>d]
        try:
            if later:
                # 次一交易日圖表的 chartPreviousClose 即為當日正式收盤價。
                ticker.history(start=str(later[0]),end=str(later[0]+timedelta(days=1)),interval='1d',auto_adjust=False,timeout=20)
                c=float((ticker.get_history_metadata() or {})['chartPreviousClose'])
            else:
                import pandas as pd
                t=meta['regularMarketTime']
                t=t if isinstance(t,pd.Timestamp) else pd.Timestamp(t,unit='s',tz='UTC')
                t=t.tz_convert(m.index.tz)
                # 最新一日須確認行情已走完最後一根，避免把盤中價當收盤。
                if t.date()!=d or t<g.index[-1]:left.append(d);continue
                c=float(meta['regularMarketPrice'])
        except Exception:
            if not later:left.append(d);continue
        # 與最後一根 5 分 K 差距過大，或等於更早某日收盤，代表來源給了別天的價格，改用 5 分 K 收盤。
        if c is None or not math.isfinite(c) or abs(c/last-1)>.003 or any(x<d and abs(c/v-1)<1e-6 for x,v in have.items()):c=last
        h=max(h,c);l=min(l,c)
        if good30(o,h,l,c):rows.append((k,str(d),o,h,l,c,0,'Yahoo5m'))
        else:left.append(d)
    return rows,left


def refresh30():
    if not lock30.acquire(False):return
    state30.update(busy=True,fail=[],current='準備行情')
    try:
        for k in ALL30:
            state30['current']=ALL30[k]
            try:
                import yfinance as yf
                end=Date20.fromisoformat(end30(k))
                with store20() as db:
                    n,last=db.execute('select count(*),max(day) from prices where code=?',(k,)).fetchone()
                start=end-timedelta(days=21*366) if n<4800 else min(end,Date20.fromisoformat(last))-timedelta(days=45)
                ticker=yf.Ticker(k)
                df=ticker.history(start=str(start),end=str(end+timedelta(days=1)),interval='1d',auto_adjust=False,timeout=20,raise_errors=True,keepna=True)
                batch=[];have={};nulls=set()
                for t,o,h,l,c in df[['Open','High','Low','Close']].itertuples(name=None):
                    if not start<=t.date()<=end:continue
                    if good30(o,h,l,c):
                        batch.append((k,str(t.date()),o,h,l,c,0,'Yahoo'));have[t.date()]=c
                    else:nulls.add(t.date())
                if not batch:raise ValueError('empty')
                rows,left=fill30(k,ticker,have,nulls-set(have),start,end)
                with store20() as db:
                    gaps30(db,k)
                    # 正式日線一律覆蓋補值；補值只寫入本次沒有正式日線的日期。
                    db.executemany('insert or replace into prices values(?,?,?,?,?,?,?,?)',batch+rows)
                    db.execute('delete from gaps30 where code=?',(k,))
                    stored={x[0] for x in db.execute('select day from prices where code=? and day>=?',(k,str(start)))}
                    db.executemany('insert into gaps30 values(?,?)',[(k,str(d)) for d in left if str(d) not in stored])
            except Exception as exc:state30['fail'].append(k+' '+type(exc).__name__)
    finally:
        state30.update(busy=False,current='',finished=nowtw().strftime('%m/%d %H:%M'))
        lock30.release()


def bars30(db,k,period='D'):
    a=[];gaps=gaps30(db,k);seen=''
    for d,o,h,l,c,src in db.execute('select day,o,h,l,c,src from prices where code=? and day<=? order by day',(k,end30(k))):
        if not all(v and v>0 and math.isfinite(v) for v in (o,h,l,c)):continue
        group=d if period=='D' else Date20.fromisoformat(d).isocalendar()[:2] if period=='W' else d[:7]
        if a and group==last:
            x=a[-1];x.update(d=d,h=max(h,x['h']),l=min(l,x['l']),c=c)
        else:
            a.append(dict(d=d,o=o,h=h,l=l,c=c))
            lack=[g for g in gaps if seen<g<d] if seen else []
            if lack:a[-1]['gap']=lack
        if src=='Yahoo5m' and period=='D':a[-1]['est']=True
        last=group;seen=d
    return a


def indicators30(a):
    k=d=50.;fast=slow=signal=gain=loss=0.
    for i,x in enumerate(a):
        c=x['c'];prev=a[i-1]['c'] if i else c
        x['pct']=(c/prev-1)*100 if i and not x.get('gap') else None
        for n in (5,20,60,240):
            x['ma'+str(n)]=sum(y['c'] for y in a[i+1-n:i+1])/n if i+1>=n else None
        fast=fast+(c-fast)*2/13 if i else c
        slow=slow+(c-slow)*2/27 if i else c
        dif=fast-slow;signal+=(dif-signal)*.2
        if i>=33:x.update(dif=dif,dea=signal,hist=dif-signal)
        up=max(c-prev,0);down=max(prev-c,0)
        if i<=14:gain+=up/14;loss+=down/14
        else:gain=(gain*13+up)/14;loss=(loss*13+down)/14
        if i>=14:x['rsi']=100*gain/(gain+loss) if gain+loss else 50
        if i>=8:
            chunk=a[i-8:i+1];lo=min(y['l'] for y in chunk);hi=max(y['h'] for y in chunk)
            k=(2*k+(100*(c-lo)/(hi-lo) if hi>lo else 50))/3;d=(2*d+k)/3
            x.update(k=k,slow=d)
        x['trend']='資料不足'
        if i>=20:
            prior=a[i-20:i]
            top=max(y['h'] for y in prior);bottom=min(y['l'] for y in prior)
            square=(math.floor(math.sqrt(median(y['c'] for y in prior)))+1)**2
            x.update(top=top,bottom=bottom,square=square,br=c>top and c>=square)
        if i>=59:
            x['trend']='多頭' if c>x['ma20']>x['ma60'] else '空頭' if c<x['ma20']<x['ma60'] else '震盪'
    return a


def align30(us,tw,signal,n,gaps=()):
    import bisect
    dates=[x['d'] for x in us]
    result=[]
    for i in range(max(1,len(tw)-n),len(tw)):
        prev,target=tw[i-1],tw[i]
        j=bisect.bisect_left(dates,target['d'])-1
        if j<1 or dates[j]<prev['d']:continue
        x=us[j]
        if target.get('gap') or any(x['d']<g<target['d'] for g in gaps):continue
        if x['pct'] is None and signal in ('up','down'):continue
        if not {'all':True,'up':(x['pct'] or 0)>0,'down':(x['pct'] or 0)<0,'bull':x['trend']=='多頭','bear':x['trend']=='空頭','box':x.get('br',False)}[signal]:continue
        result.append(dict(us=x['d'],pct=x['pct'],day=target['d'],prior=prev['d'],gap=100*(target['o']/prev['c']-1),ret=100*(target['c']/prev['c']-1),oc=100*(target['c']/target['o']-1)))
    return result[::-1]


def test30(code:str='^SOX',signal:str='up',n:int=60,score:int=70):
    if code not in US30 or signal not in ('all','up','down','bull','bear','box') or n not in (20,60,120) or score not in (0,50,60,70,80,90):raise ValueError('參數錯誤')
    with store20() as db:
        us=indicators30(bars30(db,code)[-800:])
        tw=bars30(db,'^TWII')
        days=calendar28(db,n+1)
        # Local trading calendar remains usable even without the benchmark.
        cal=[dict(d=d,c=1,o=1) for d in reversed(days)]
        gaps=gaps30(db,code)
        pairs=align30(us,cal,signal,n,gaps)
        match={x['prior']:x for x in pairs}
        rows=[];covered=set()
        if match:
            res=calc28(db,days,'all',100,5)
            covered={v['day'] for v in res['coverage'] if v['matched'] and v['day'] in match}
            for r in res['rows']:
                p=match.get(r['day'])
                if p and r['score']>=score and r['next']==p['day'] and r['ret']!=None:
                    rows.append(dict(us=p['us'],pct=p['pct'],day=p['day'],prior=r['day'],stock=r['code']+' '+r['name'],points=str(r['score'])+'/'+str(r['cap']),gap=r['gap'],ret=r['ret'],oc=r['intraday']))
        return dict(index=align30(us,tw,signal,n,gaps),stocks=rows,tw=tw[-1]['d'] if tw else None,covered=len(covered),matched=len(match))


# ───────────── 全市場日線：官方指定日期報表 ─────────────
def plain(x):
    return re.sub(r"<[^>]*>|\s", "", str(x))


def fetch_prices(m, day):
    """回傳當日普通股清單；休市回傳空清單，格式不符則丟出例外。"""
    if m == "TW":
        url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999&date=" + day.replace("-", "")
    else:
        url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?response=json&date=" + day.replace("-", "%2F")
    data = geturl(url).json()
    for table in data.get("tables") or []:
        names = [plain(f) for f in table.get("fields") or []]

        def col(*keys):
            return next((names.index(k) for k in keys if k in names), None)

        ix = [col("證券代號", "代號"), col("證券名稱", "名稱"), col("開盤價", "開盤"), col("最高價", "最高"), col("最低價", "最低"),
              col("收盤價", "收盤"), col("成交股數"), col("成交金額", "成交金額(元)"), col("漲跌價差", "漲跌")]
        if None in ix or not table.get("data"):
            continue
        if str(data.get("date")) != day.replace("-", ""):
            raise ValueError("報表日期不符")
        sign = col("漲跌(+/-)")
        out = []
        for row in table["data"]:
            code = plain(row[ix[0]])
            if not re.fullmatch(r"[1-9]\d{3}", code):
                continue
            try:
                o, h, l, c, v, value = (number(plain(row[i])) for i in ix[2:8])
            except ValueError:
                continue
            if v <= 0 or not good30(o, h, l, c):
                continue
            try:
                delta = number(plain(row[ix[8]]))
                mark = plain(row[sign]) if sign is not None else ""
                if mark == "-":
                    delta = -delta
                pct = None if mark.upper() == "X" else round(100 * delta / (c - delta), 2)
            except (ValueError, ZeroDivisionError):
                pct = None
            avg = value / v
            out.append(dict(code=code + "." + m, name=plain(row[ix[1]]), o=o, h=h, l=l, c=c, v=int(v), pct=pct,
                            avg=avg if l <= avg <= h else None))
        return out
    if m == "TW" and str(data.get("stat", "")).upper() == "OK":
        raise ValueError("報表格式改變")
    return []


def save_prices(day, rows):
    with store20() as db:
        allowed = {r[0] for r in db.execute("select code from industries23")}
        rows = [r for r in rows if not allowed or r["code"] in allowed]
        db.executemany("insert or replace into prices values(?,?,?,?,?,?,?,'TWSE/TPEx')",
                       [(r["code"], day, r["o"], r["h"], r["l"], r["c"], r["v"]) for r in rows])
        db.executemany("insert or replace into vwap29 values(?,?,?)", [(day, r["code"], r["avg"]) for r in rows if r["avg"]])
        last = db.execute("select max(day) from universe").fetchone()[0]
        if not last or day >= last:
            db.execute("delete from universe")
            db.executemany("insert into universe values(?,?,?,?,?,?)",
                           [(r["code"], r["name"], day, r["c"], r["v"], r["pct"]) for r in rows])


def problem(text, exc=None):
    status["errors"].append(text + (f"（{type(exc).__name__}）" if exc else ""))


def sync_prices():
    with store20() as db:
        last = db.execute("select max(day) from universe").fetchone()[0]
        closed = {r[0][7:] for r in db.execute("select k from metadata where k like 'closed:%'")}
    now = nowtw()
    end = now.date() - timedelta(days=int(now.hour < 15))
    day = Date20.fromisoformat(last) + timedelta(days=1) if last else end - timedelta(days=90)
    while day <= end:
        key = str(day)
        if day.weekday() < 5 and key not in closed:
            status["note"] = f"更新 {key} 全市場日線"
            try:
                rows = {m: fetch_prices(m, key) for m in ("TW", "TWO")}
            except Exception as exc:
                problem(key + " 日線", exc)
                return
            if not any(rows.values()):
                if day < now.date():
                    with store20() as db:
                        db.execute("insert or replace into metadata values(?,?)", ("closed:" + key, "1"))
            elif len(rows["TW"]) < 700 or len(rows["TWO"]) < 500:
                problem(key + " 日線尚未齊全")
                return
            else:
                save_prices(key, rows["TW"] + rows["TWO"])
                status["revision"] += 1
            time.sleep(1.5)
        day += timedelta(days=1)


def sync_industries():
    for m in ("TW", "TWO"):
        with store20() as db:
            last = db.execute("select max(updated) from industries23 where code like ?", ("%." + m,)).fetchone()[0]
        if last and last > str(nowtw().date() - timedelta(days=7)):
            continue
        status["note"] = "更新產業分類"
        try:
            rows = industry23(m)
            if len(rows) < 400:
                raise ValueError
            with store20() as db:
                db.executemany("insert or replace into industries23 values(?,?,?)", rows)
            status["revision"] += 1
        except Exception as exc:
            problem(m + " 產業分類", exc)


def sync_flows():
    with store20() as db:
        days = days23(db)[:5]
        have = dict(db.execute("select day||substr(code,5),count(*) from flows23 group by 1"))
    for day in days:
        for m in ("TW", "TWO"):
            if have.get(day + "." + m, 0) >= 100:
                continue
            status["note"] = f"更新 {day} 三大法人"
            try:
                rows = fetch23(m, day)
                if len(rows) < 100:
                    raise ValueError
                with store20() as db:
                    db.executemany("insert or replace into flows23 values(?,?,?,?,?,?,?,?)", rows)
                status["revision"] += 1
            except Exception as exc:
                problem(f"{day} {m} 法人", exc)
            time.sleep(1.5)


tries = collections.Counter()


def sync_fixed(n=20, limit=2):
    """補齊近 n 個交易日的盤後定價報表；同一市場日最多嘗試 limit 次。"""
    with store20() as db:
        days = calendar28(db, n)
    for day in days:
        for m in ("TW", "TWO"):
            with store20() as db:
                ref = reference26(db, day, m)
                old = db.execute("select payload from fixed24 where day=? and market=?", (day, m)).fetchone()
                names = dict(db.execute("select code,name from universe"))
            old = json.loads(old[0]) if old else []
            # 少數股票當日不在報表內，涵蓋 97% 以上視為完整。
            if not ref or count26(old, ref) >= len(ref) * .97 or tries[day, m] >= limit:
                continue
            tries[day, m] += 1
            status["note"] = f"更新 {day} 盤後定價"
            notes = []
            rows = fetch24(m, day, ref, notes)
            src = "官方報表"
            if count26(rows, ref) < len(ref) * .97:
                try:
                    alt = alt26(day, m)
                    if len(merge27(alt, rows)) > len(rows):
                        rows, src = merge27(alt, rows), "含 FinMind 備援"
                except Exception:
                    pass
            if not rows:
                problem(f"{day} {m} 盤後定價")
            else:
                rows = [x for x in merge27(old, rows) if KEEP.fullmatch(x["code"])]
                for x in rows:
                    x["name"] = x["name"] or names.get(x["code"] + "." + m, x["code"])
                with store20() as db:
                    save24(db, day, m, src, rows)
                status["revision"] += 1
            time.sleep(1.5)


index_state = {"key": "", "at": 0.0}


def sync_indices():
    key = end30("^SOX") + end30("^TWII")
    with store20() as db:
        lack = any(gaps30(db, k) for k in ALL30)
    if key == index_state["key"] and not ((lack or state30["fail"]) and time.time() - index_state["at"] > 3600):
        return
    status["note"] = "更新美股與加權指數"
    refresh30()
    index_state.update(key=key, at=time.time())
    status["revision"] += 1
    for k in state30["fail"]:
        problem("指數 " + k)


_run = threading.Lock()


def update_all(fixed_days=20):
    if not _run.acquire(False):
        return
    status.update(busy=True, errors=[])
    try:
        for job in (sync_indices, sync_prices, sync_industries, sync_flows, lambda: sync_fixed(fixed_days)):
            try:
                job()
            except Exception as exc:
                problem("更新作業", exc)
    finally:
        status.update(busy=False, note="部分資料未更新，先沿用舊資料" if status["errors"] else "資料已是最新",
                      checked=nowtw().strftime("%m/%d %H:%M"))
        _run.release()


COOLDOWN = 900
_manual = {"at": -COOLDOWN}
_manual_lock = threading.Lock()


def request_update(fixed_days=20):
    """手動更新。網站是公開的，所以全站共用 15 分鐘冷卻，避免對官方網站大量請求。"""
    with _manual_lock:
        if status["busy"] or time.monotonic() - _manual["at"] < COOLDOWN:
            return False
        _manual["at"] = time.monotonic()
        tries.clear()
    threading.Thread(target=update_all, args=(min(fixed_days, 122),), daemon=True).start()
    return True


def is_current():
    """雲端更新程式時會重新載入本模組；舊模組的背景執行緒據此自行結束。"""
    return getattr(sys.modules.get(__name__), "status", None) is status


_boot = threading.Lock()


def start(background=True):
    """展開資料包並啟動背景更新；每次載入模組只會執行一次，可重複呼叫。"""
    with _boot:
        if status["ready"]:
            return
        build_db()
        status.update(ready=True, note="資料包已載入")

        def loop():
            while is_current():
                update_all()
                time.sleep(900)

        if background:
            threading.Thread(target=loop, daemon=True).start()


# ───────────── 給畫面用的查詢 ─────────────
def names():
    with store20() as db:
        return dict(db.execute("select code,name from universe order by code"))


def latest_day():
    with store20() as db:
        return db.execute("select max(day) from universe").fetchone()[0]


def local20():
    """全市場日線快照，附近 30 日收盤與週 KD（規則同原版自訂條件選股）。"""
    with store20() as db:
        day = db.execute("select max(day) from universe").fetchone()[0]
        if not day:
            return dict(rows=[], sox=None)
        d = Date20.fromisoformat(day)
        fri = min(friday20(day) if d.weekday() == 4 else friday20(str(d - timedelta(days=7))), calendar20()[1])
        bars = collections.defaultdict(list)
        for code, *z in db.execute("select code,day,h,l,c from prices where day between ? and ? order by code,day",
                                   (str(d - timedelta(days=730)), day)):
            bars[code].append(z)
        rows = []
        for code, name, price, v, pct in db.execute("select code,name,c,v,pct from universe order by v desc"):
            b = bars.get(code, [])
            if not b or b[-1][0] != day:
                b = []
            rows.append(dict(code=code, name=name, last=price, date=day, vol=v, pct=pct, values=[z[3] for z in b[-30:]], kd=kd20(b, fri)))
        usend, usfri = calendar20(True)
        sox = list(db.execute("select day,h,l,c from prices where code='^SOX' and day between ? and ? order by day",
                              (str(Date20.fromisoformat(usend) - timedelta(days=730)), usend)))
        return dict(rows=rows, sox=kd20(sox, usfri))


def rsi_simple(values, n):
    r = values[-(n + 1):]
    if len(r) < n + 1:
        return None
    up = sum(max(b - a, 0) for a, b in zip(r, r[1:]))
    down = sum(max(a - b, 0) for a, b in zip(r, r[1:]))
    return 100 * up / (up + down) if up + down else None


def screen(data, p):
    """依序套用條件。回傳（符合清單, 每步統計）。缺資料的股票另計，不算符合。"""
    rows = [dict(r) for r in data["rows"] if p["market"] == "全部" or r["code"].endswith("." + p["market"])]
    steps = []

    def apply(title, test):
        nonlocal rows
        before, kept, missing = len(rows), [], 0
        for r in rows:
            ok = test(r)
            missing += ok is None
            if ok:
                kept.append(r)
        rows = kept
        steps.append({"條件": title, "篩選前": before, "不符": before - len(kept) - missing, "資料不足": missing, "通過": len(kept)})

    def between(x, lo, hi):
        if lo is None and hi is None:
            return True
        return None if x is None else (lo is None or x >= lo) and (hi is None or x <= hi)

    def base(r):
        got = [between(r["last"], p["min"], p["max"]), between(r["pct"], p["low"], p["high"]), between(r["vol"] / 1000, p["vol"], None)]
        return False if False in got else None if None in got else True

    def cross(k, mode):
        return None if k is None else k["k"] > k["d"] if mode == "K > D" else k["recent"] if mode == "近 3 週黃金交叉" else k["cross"]

    apply("價格、漲跌幅、成交量", base)
    slope = p["slope"]
    if slope != "不限":
        def above(r):
            v = r["values"]
            if len(v) < 20:
                return None
            r["ma20"] = sum(v[-20:]) / 20
            r["drop"] = v[-21] if len(v) > 20 else None
            r["before"] = v[-22] if len(v) > 21 else None
            return r["last"] > r["ma20"]
        apply("站上 20 日均線", above)
        if slope in ("均線上彎", "兩項都成立"):
            apply("均線上彎", lambda r: None if r["drop"] is None else r["last"] > r["drop"])
        if slope in ("扣抵價上升", "兩項都成立"):
            apply("扣抵價上升", lambda r: None if r["before"] is None else r["drop"] > r["before"])
    if p["ma"]:
        apply(f"站上 {p['ma']} 日均線", lambda r: None if len(r["values"]) < p["ma"] else r["last"] > sum(r["values"][-p["ma"]:]) / p["ma"])
    if p["floor"] is not None or p["ceil"] is not None:
        def rsi(r):
            r["rsi"] = x = rsi_simple(r["values"], p["rsi"])
            if x is None:
                return None
            low = p["floor"] is None or (x > p["floor"] if p["exclusive"] else x >= p["floor"])
            return low and (p["ceil"] is None or x <= p["ceil"])
        apply(f"RSI {p['rsi']}", rsi)
    if p["stock_kd"] != "不限":
        apply("個股週 KD · " + p["stock_kd"], lambda r: cross(r["kd"], p["stock_kd"]))
    if p["sox_kd"] != "不限":
        passed = cross(data["sox"], p["sox_kd"])
        apply("費半週 KD · " + p["sox_kd"], lambda r: passed)
    return rows, steps


def after23():
    with store20() as db:
        return analyse23(db)


def sectors(rows, t):
    """類股輪動：近 t 日成交比重對比前 t 日，報酬為等權平均。"""
    r = {1: 0, 5: 2, 20: 4}[t]
    a = "pct" if t == 1 else f"change{t}"
    valid = [x for x in rows if x["industry"] and x["money"][r] is not None and x["money"][r + 1] is not None]
    now, prev = sum(x["money"][r] for x in valid), sum(x["money"][r + 1] for x in valid)
    groups = collections.defaultdict(list)
    for x in rows:
        if x["industry"]:
            groups[x["industry"]].append(x)
    out = []
    for name, m in groups.items():
        h = [x for x in m if x["money"][r] is not None and x["money"][r + 1] is not None]
        y = 100 * sum(x["money"][r] for x in h) / now if h and now else None
        v = 100 * sum(x["money"][r + 1] for x in h) / prev if h and prev else None
        k = y - v if y is not None and v is not None else None
        s = sorted((x for x in m if x[a] is not None), key=lambda x: -x[a])
        b = sum(x[a] for x in s) / len(s) if s else None
        state = "資料不足" if k is None or b is None else "價漲增溫" if k > 0 and b > 0 else "價跌增溫" if k > 0 and b < 0 \
            else "價漲降溫" if k < 0 and b > 0 else "價跌降溫" if k < 0 and b < 0 else "持平"
        nets = [x["net"] for x in m if x["net"] is not None]
        out.append({"類股": name, "價量狀態": state, "等權漲跌%": b, "上漲／有報酬": f"{sum(x[a] > 0 for x in s)} / {len(s)}", "前期比重%": v,
                    "近期比重%": y, "變化（百分點）": k, "當日法人淨張": sum(nets) / 1000 if nets else None,
                    "領漲股": s[0]["name"] if s else "—"})
    return out


def fixed_days():
    with store20() as db:
        return [r[0] for r in db.execute("select distinct day from fixed24 order by day desc")]


def fixed_rows(day):
    out = []
    with store20() as db:
        for m, src, stamp, raw in db.execute("select market,source,stamp,payload from fixed24 where day=?", (day,)).fetchall():
            vols = {k.split(".")[0]: v for k, v in db.execute("select code,v from prices where day=? and code like ?", (day, "%." + m))}
            for x in json.loads(raw):
                u = x.get("units") or ["交易單位"] * 3

                def lots(v, unit):
                    return None if v is None else v / 1000 if unit == "股" else v
                buy, sell = lots(x["buy"], u[1]), lots(x["sell"], u[2])
                net = buy - sell if None not in (buy, sell) else None
                share = vols.get(x["code"])
                out.append({"市場": "上市" if m == "TW" else "上櫃", "代號": x["code"], "名稱": x["name"], "定價": x["price"],
                            "成交張": lots(x["vol"], u[0]), "未成交買張": buy, "未成交賣張": sell, "淨買餘張": net,
                            "淨買餘占比%": net * 100000 / share if net is not None and share else None})
    return out


def buy28(n, market, lots, ratio):
    with store20() as db:
        return calc28(db, calendar28(db, n), market, lots, ratio)


# VIX 燈號：分數 0–100，越高越恐慌。水準 60 分＋一年位階 20 分＋五日急升 20 分。
VIX_LEVELS = [(12, 0), (15, 15), (20, 30), (30, 50), (40, 60)]
VIX_LIGHTS = [(65, "🔴", "恐慌"), (45, "🟠", "警戒"), (25, "🟡", "留意"), (0, "🟢", "平靜")]


def vix_light(score):
    return next((icon, label) for floor, icon, label in VIX_LIGHTS if score >= floor)


def vix_scores(bars):
    """逐日評分，只用當日以前的資料；不足一年位階或五日變化時不評分。"""
    out = []
    closes = [b["c"] for b in bars]
    for i in range(251, len(bars)):
        c = closes[i]
        if c >= VIX_LEVELS[-1][0]:
            level = 60.0
        else:
            level = 0.0
            for (x0, y0), (x1, y1) in zip(VIX_LEVELS, VIX_LEVELS[1:]):
                if x0 <= c < x1:
                    level = y0 + (y1 - y0) * (c - x0) / (x1 - x0)
        year = closes[i - 251:i + 1]
        rank = 100 * sum(v <= c for v in year) / len(year)
        change = (c / closes[i - 5] - 1) * 100
        surge = 20 * min(max(change, 0), 50) / 50
        score = round(level + rank / 5 + surge)
        icon, label = vix_light(score)
        out.append(dict(d=bars[i]["d"], c=c, score=score, icon=icon, label=label, level=level, rank=rank, rank_pts=rank / 5,
                        change=change, surge=surge))
    return out


def vix_report():
    """目前燈號、歷史分數，以及各燈號之後的加權指數表現。"""
    with store20() as db:
        rows = vix_scores(bars30(db, "^VIX"))
        tw = bars30(db, "^TWII")
    byday = {r["d"]: r for r in rows}
    us = [dict(d=r["d"], pct=0, trend="") for r in rows]
    place = {b["d"]: i for i, b in enumerate(tw)}
    groups = {label: [] for _, _, label in VIX_LIGHTS}
    for x in align30(us, tw, "all", len(tw)):
        i = place[x["prior"]]
        after = 100 * (tw[i + 20]["c"] / tw[i]["c"] - 1) if i + 20 < len(tw) else None
        groups[byday[x["us"]]["label"]].append((x["ret"], after))
    stats = []
    for _, icon, label in VIX_LIGHTS:
        g = groups[label]
        far = [b for _, b in g if b is not None]
        stats.append({"燈號": icon + " " + label, "樣本日數": len(g),
                      "隔日上漲率%": 100 * sum(a > 0 for a, _ in g) / len(g) if g else None,
                      "隔日平均%": sum(a for a, _ in g) / len(g) if g else None,
                      "20日上漲率%": 100 * sum(b > 0 for b in far) / len(far) if far else None,
                      "20日平均%": sum(far) / len(far) if far else None,
                      "20日最差%": min(far) if far else None})
    return dict(rows=rows, stats=stats, since=rows[0]["d"] if rows else None)


def data30(period):
    with store20() as db:
        return {k: indicators30(bars30(db, k, period)[-800:])[-260:] for k in US30}


def stock_bars(code, period="D"):
    """個股 K 線與指標。資料庫沒有的代號（例如 ETF）改向 Yahoo 查詢。"""
    with store20() as db:
        bars = bars30(db, code, period)
        vols = dict(db.execute("select day,v from prices where code=?", (code,)))
    if not bars:
        import yfinance as yf
        df = yf.Ticker(code).history(period="2y", interval="1d", auto_adjust=False, timeout=15)
        raw = []
        for t, o, h, l, c, v in df[["Open", "High", "Low", "Close", "Volume"]].dropna().itertuples(name=None):
            if good30(o, h, l, c):
                raw.append((str(t.date()), o, h, l, c))
                vols[str(t.date())] = int(v)
        last = None
        for d, o, h, l, c in raw:
            group = d if period == "D" else Date20.fromisoformat(d).isocalendar()[:2] if period == "W" else d[:7]
            if bars and group == last:
                x = bars[-1]
                x.update(d=d, h=max(h, x["h"]), l=min(l, x["l"]), c=c)
            else:
                bars.append(dict(d=d, o=o, h=h, l=l, c=c))
            last = group
    if period == "D":
        for x in bars:
            x["v"] = vols.get(x["d"])
    return indicators30(bars)


def stock_flows(code):
    with store20() as db:
        return [{"日期": d, "外資": f / 1000, "投信": t / 1000, "自營商": z / 1000, "合計": s / 1000} for d, f, t, z, s in
                db.execute("select day,foreign_net,trust_net,dealer_net,total from flows23 where code=? order by day desc limit 20", (code,))]


def early(code):
    """最近交易日 09:00–09:30 的漲幅、成交量與均價（Yahoo 5 分 K）。"""
    import yfinance as yf
    try:
        df = yf.Ticker(code).history(period="5d", interval="5m", auto_adjust=False, timeout=9)
        if df.index.tz is not None:
            df.index = df.index.tz_convert("Asia/Taipei")
        df = df.sort_index()
        day = df.index[-1].date()
        df = df[df.index.date == day].between_time("09:00", "09:25")
        if day == nowtw().date() and nowtw().strftime("%H:%M") < "09:30":
            raise ValueError
        if list(df.index.strftime("%H:%M")) != ["09:%02d" % i for i in range(0, 30, 5)]:
            raise ValueError
        first, last, vol = float(df.Open.iloc[0]), float(df.Close.iloc[-1]), float(df.Volume.sum())
        vw = float((df.Close * df.Volume).sum() / vol)
        if not all(math.isfinite(i) and i > 0 for i in (first, last, vol, vw)):
            raise ValueError
        return dict(code=code, date=str(day), last=last, pct=round(100 * (last / first - 1), 3), vol=vol, vw=vw)
    except Exception:
        return dict(code=code, error="無完整開盤六根分線")


def early_all(codes):
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(early, codes))
