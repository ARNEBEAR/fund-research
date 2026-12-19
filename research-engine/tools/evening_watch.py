"""Evening evidence desk. Run from the repository root. No vendor keys or model required."""
import argparse
import hashlib
import io
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from pypdf import PdfReader
from audit_asymmetry_daily import api_records, atomic_json, observed_dates, parse_index, parse_rate, strict_date

SITE = Path("proposals/2026-11-21/asymmetry")
STATE = Path("research-engine/research/evening-state.json")
RUNS = "https://github.com/ARNEBEAR/fund-research/actions/workflows/evening-watch.yml"
ANCHOR, START, LAUNCH = "2026-11-19", "2026-04-15", "2026-12-19"
CORE = {"021902":30,"011066":25,"022415":20,"021180":15,"027170":10}
WATCH = set(CORE) | set("011437 519702 006624 007466 161125 007343 022714 019032 010390 017787".split())
INDEXES = {
    "财政部":("https://gks.mof.gov.cn/tongjishuju/","财政收支情况"),
    "国家统计局":("https://www.stats.gov.cn/sj/zxfb/","经济运行|国民经济|工业企业利润"),
    "中国人民银行":("https://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html","金融统计数据报告|社会融资规模存量|下调.*准备金率|调整.*政策利率|下调.*利率|上调.*利率"),
    "美联储":("https://www.federalreserve.gov/feeds/press_all.xml","issues FOMC statement"),
}
FED = "https://www.federalreserve.gov/newsevents/pressreleases/"
SERIES = {
    "月度社零同比":(r"(?<![\d—至\-])(?<!至)(?<!前)(?:1[0-2]|[1-9])月份[，,]社会消费品零售总额[\d,.]+亿元[，,]同比",1.0,0.5,"2026-12-15","https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966084.html"),
    "高技术制造业增加值同比":(r"高技术制造业增加值(?:同比)?",3.0,18.3,"2026-12-15","https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966084.html"),
    "社融存量同比":(r"社会融资规模存量(?:为[\d,.]+万亿元[，,])?同比",1.0,7.0,"2026-12-14","https://www.pbc.gov.cn/goutongjiaoliu/113456/113469/2026121415432414320/index.html"),
    "地方一般公共预算支出累计同比":(r"地方一般公共预算支出[\d,.]+亿元[，,](?:同比|比上年同期|与上年同期)",2.0,0.0,"2026-12-18","https://gks.mof.gov.cn/tongjishuju/202612/t20261218_4006919.htm"),
}
API = "https://api.fund.eastmoney.com/f10/"
NAVBASE = "https://fundf10.eastmoney.com/jjjz_{}.html"
RUN_DATE = lambda: datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
def load(p): return json.loads(p.read_text(encoding="utf-8"))
def ident(*args): return hashlib.sha256("|".join(args).encode()).hexdigest()[:20]
def days(a,b): return (date.fromisoformat(a)-date.fromisoformat(b)).days
def event(kind,key,day,title,fact,why,urls):
    return dict(id=ident(kind,key),kind=kind,date=strict_date(day),title=title,fact=fact,why=why,sources=list(dict.fromkeys(urls)))
def get(url, limit=5_000_000):
    req=Request(url,headers={"User-Agent":"Mozilla/5.0 (FundResearch public evidence)","Referer":"https://fundf10.eastmoney.com/" if "eastmoney.com/" in url else url})
    with urlopen(req,timeout=13) as r:
        data=r.read(limit+1)
        if len(data)>limit or not data:raise ValueError("response size")
        return data
def nav(code,day,saved):
    # Keep core observations across years, re-read overlap for corrections. New fund
    # holidays are handled by intersecting dates, never by carrying a NAV forward.
    start=max(ANCHOR,(date.fromisoformat(max(saved))-timedelta(days=45)).isoformat()) if saved else ANCHOR
    args={"fundCode":code,"endDate":day,"pageSize":20}
    if code in CORE:args["startDate"]=start
    allrows={}
    for page in range(1,61):
        url=API+"lsjz?"+urlencode(dict(args,pageIndex=page))
        body,rows=api_records(get(url),"nav")
        if not rows: raise ValueError("empty NAV")
        for r in rows:
            d=strict_date(r["FSRQ"])
            if d>day or d in allrows:raise ValueError("invalid NAV dates")
            unit=float(r["DWJZ"]); cash=float(r.get("FHFCZ") or 0)
            ret=None if r.get("JZZZL") in ("",None,"--") else float(r["JZZZL"])
            if not math.isfinite(unit+cash) or unit<=0 or cash<0 or (ret is not None and not math.isfinite(ret)):raise ValueError("invalid NAV value")
            allrows[d]=[unit,cash,ret,r.get("SGZT") or "",r.get("SHZT") or ""]
        if len(allrows)>=int(body["TotalCount"]) or (code not in CORE and (code not in WATCH or len(allrows)>=40)):break
    else:raise ValueError("NAV pagination limit")
    if days(day,max(allrows))>10:raise ValueError("NAV older than ten days")
    if saved and code in CORE and not (set(saved)&set(allrows)):raise ValueError("missing NAV overlap")
    # Drop any withdrawn observation inside the overlap.
    merged={d:v for d,v in saved.items() if d<min(allrows)};merged.update(allrows)
    return merged
def curve(rows):
    out={};w=1.;prev=None
    for d,(unit,cash,ret,*_) in sorted(rows.items()):
        if prev is not None:
            gross=(unit+cash)/prev
            if ret is None or abs((gross-1)*100-ret)>.025:raise ValueError("distribution, split or daily change requires verification")
            w*=gross
        out[d]=w;prev=unit
    return out
def portfolio(hist,base):
    curves={}
    for c in CORE:
        old=dict(base[c]["curve"]); new=curve(hist[c])
        if min(new)!=ANCHOR:raise ValueError("portfolio link date missing")
        curves[c]={d:v for d,v in old.items() if START<=d<=ANCHOR}
        curves[c].update({d:old[ANCHOR]*v/new[ANCHOR] for d,v in new.items()})
    ds=sorted(set.intersection(*(set(v) for v in curves.values())))
    if not ds or ds[0]!=START:raise ValueError("portfolio start date")
    return [(d,sum(CORE[c]/100*curves[c][d]/curves[c][START] for c in CORE)) for d in ds]
def portfolio_signals(points,s):
    out=[]; high=0; episode=0; last=s.get("portfolio_day","2026-12-17")
    for d,v in points:
        high=max(high,v);dd=100*(1-v/high);band=int((dd+1e-8)//5)
        if d>last and (band>episode or (dd<1e-8 and episode>=1)):
            title=(f"五基金组合回撤跨过 {band*5}%" if band else "五基金组合收复前高")
            out.append(event("组合风险",d+"|"+str(band),d,title,f"五只基金共同净值日 {d}，组合距前高 {dd:.2f}%。","按 2026-04-15 初始比例自然漂移、现金分红再投资；复核压力与修复，长期权重沿用独立复核。",[NAVBASE.format(c) for c in CORE]))
        episode=0 if dd<1e-8 else max(episode,band)
    s["portfolio_day"]=points[-1][0]
    return out
def window_signal(key,series,threshold,s,day,kind,title,reason,urls,intervals=5,other=None,unit="%"):
    ds=sorted(set(series)&set(other if other is not None else series))
    if len(ds)<=intervals or days(day,ds[-1])>10:raise ValueError("insufficient recent common dates")
    prev=s.setdefault("bands",{}).get(key)
    # Replay missed observations since the last scan. First contact seeds only.
    out=[]
    for i in range(intervals,len(ds)):
        d=ds[i]
        if prev and d<=prev[0]:continue
        a=ds[i-intervals];delta=(series[d]/series[a]-1)*100
        if other is not None:delta-=(other[d]/other[a]-1)*100
        sign=1 if delta>=threshold else -1 if delta<=-threshold else 0
        lastsign=prev[1] if prev else 0
        if sign and sign!=lastsign and prev and d>LAUNCH:
            out.append(event(kind,key+"|"+d,d,title,f"{a} 至 {d}，{intervals} 个共同净值间隔：{delta:+.2f}{unit}。",reason,urls))
        prev=[d,sign or (lastsign if delta*lastsign>threshold*.75 else 0)]
    if prev:s["bands"][key]=prev
    return out
def level_of(t):
    if re.search("休市|休假|节假日|非港股通交易日|非交易日",t) and re.search("安排|暂停|恢复",t):return "例行休市"
    if re.search("基金经理.*变更|变更.*基金经理|增聘.*基金经理|解聘.*基金经理",t):return "经理变动"
    if re.search("终止.*基金合同|清算报告|基金合并|转型.*公告",t):return "产品存续"
    if re.search("调[整低降].*(?:管理费率|托管费率|销售服务费率)|降低.*费率",t) and "优惠" not in t:return "费率变动"
    if re.search("暂停|恢复|调整.*大额",t) and re.search("申购|赎回",t):return "申赎变动"
    if re.search("季度报告|年度报告|中期报告",t) and "提示性" not in t:return "定期披露"
    return ""
def notices(c,day,cut):
    out=[]; seen=set()
    for page in range(1,21):
        url=API+"JJGG?"+urlencode(dict(fundcode=c,pageIndex=page,pageSize=50,type=0))
        body,rows=api_records(get(url),"announcements")
        if not rows:raise ValueError("empty disclosure index")
        dates=[]
        for r in rows:
            d=strict_date(r["PUBLISHDATE"][:10]);aid=r["ID"];title=r["TITLE"]
            if r["FUNDCODE"]!=c or not re.fullmatch(r"AN\d+",aid) or aid in seen:raise ValueError("disclosure identity or pagination")
            seen.add(aid);dates.append(d)
            if cut<=d<=day and level_of(title):out.append([d,aid,title])
        if dates!=sorted(dates,reverse=True):raise ValueError("unordered disclosure page")
        if min(dates)<cut or len(seen)>=int(body["TotalCount"]):return out
    raise ValueError("disclosure pagination limit")
def doc_event(c,name,item):
    d,aid,title=item;kind=level_of(title)
    url=f"https://pdf.dfcfw.com/pdf/H2_{aid}_1.pdf";raw=get(url,18_000_000)
    if not raw.startswith(b"%PDF"):raise ValueError("missing disclosure PDF")
    doc=PdfReader(io.BytesIO(raw));body=" ".join(p.extract_text() or "" for p in doc.pages[:6])
    clean=re.sub(r"\s+","",body)
    # A/C often share one legal product and the PDF prints only its primary code.
    root=re.split("混合|股票|债券|灵活配置|指数|联接|量化|[（(]",name)[0].rstrip("ABC")
    if c not in clean and (len(root)<4 or root not in clean):raise ValueError("share class or product identity pending")
    checks={"经理变动":r"(?:新任|离任|增聘|解聘)基金经理(?:的)?(?:姓名)?[：:]?[\u4e00-\u9fff·]{2,12}","产品存续":r"基金合同终止|基金财产清算|基金合并|转型","费率变动":r"管理费率|托管费率|销售服务费率","申赎变动":r"暂停.{0,22}(?:申购|赎回)|恢复.{0,22}(?:申购|赎回)|调整.{0,22}申购","定期披露":r"投资组合报告|基金经理|主要财务指标"}
    hit=re.search(checks[kind],clean)
    if not hit:raise ValueError("disclosure body evidence pending")
    start=max(0,hit.start()-12);quote=clean[start:hit.end()+35]
    why={"经理变动":"按新任期重新审视经理历史表现与席位依据。","产品存续":"核查基金席位能否继续持有及其后续安排。","费率变动":"重算长期持有的费用与替代方案差距。","申赎变动":"核查新增资金与退出条件，具体渠道、限额和生效日见原件。","定期披露":"核心席位有新一期正式定期报告，可据此复核持仓和风险暴露；仅确认披露，持仓差异尚待复核。"}[kind]
    return event(kind,c+aid,d,name+" · "+kind,title+"。正文摘录："+quote,why,[url,f"https://fund.eastmoney.com/gonggao/{c},{aid}.html"])
def macro_index(pair,day):
    url,pattern=pair;rss=url.endswith(".xml")
    data=parse_index(get(url),url,day,"rss" if rss else "html")["date_candidates"]
    if not data:raise ValueError("no dated items on official index")
    return [x for x in data if re.search(pattern,x["title"],re.I) and urlsplit(x["url"]).hostname==urlsplit(url).hostname]
def macro_body(name,item):
    u=item["url"];day=item["publication_date"];soup=BeautifulSoup(get(u),"html.parser")
    dates=[d for tag in soup.select('meta[name], .article__time') if tag.get('name','').lower() in ('pubdate','publishdate','date') or 'article__time' in tag.get('class',[]) for d in observed_dates(tag.get('content') or tag.get_text(strip=True))]
    if day not in dates:raise ValueError("body publication date disagrees with index")
    elem=soup.select_one("#article, #zoom, .TRS_UEDITOR, .TRS_Editor, .my_doccontent")
    if not elem:raise ValueError("official body unavailable")
    txt=" ".join(elem.stripped_strings);compact=re.sub(r"\s+","",txt)
    if len(txt)<100:raise ValueError("short official body")
    return txt,compact
def macro_rules(name,item,body,s):
    day=item["publication_date"];url=item["url"];txt,compact=body;out=[];found=False
    for lab,(prefix,threshold,seed,seedday,seedurl) in SERIES.items():
        hit=re.search(prefix+r"(?:(增长|下降|减少|增加)([\d.]+)[%％]|(持平|零增长))",compact)
        if not hit:continue
        found=True;val=0. if hit[3] else float(hit[2])*(-1 if hit[1] in ("下降","减少") else 1)
        before=s.setdefault("macro",{}).get(lab,[seedday,seed,seedurl])
        if day<=before[0]:continue
        delta=val-before[1]
        if abs(delta)>=threshold:
            out.append(event("宏观数据",lab+day,day,lab+"明显变化",f"前次公布 {before[1]:g}%，本次 {val:g}%，相差 {delta:+.1f} 个百分点。原文：{hit[0]}。","复核内需、信用与财政假设；单项数据仅构成复核信号。",[url,before[2]]))
        s["macro"][lab]=[day,val,url]
    pat=(r"(?:decided|voted) to (?:raise|lower|reduce|increase) the target range for the federal funds rate[^.]{0,240}\." if name=="美联储" else r"(?:决定|将于)[^。]{0,90}(?:下调|上调|调降)[^。]{0,70}(?:政策利率|存款准备金率|逆回购操作利率)[^。]{0,70}(?:百分点|基点)[^。]{0,30}。")
    hit=re.search(pat,txt if name=="美联储" else compact,re.I)
    if hit:
        found=True;out.append(event("政策决定",url,day,name+"发布利率或准备金调整决定",hit[0],"更新权益估值与流动性情景用的政策假设，保留原文和决定日期。",[url]))
    return out,found

MARK1="<!--evening:start-->"
MARK2="<!--evening:end-->"
def attach(html,site):
    # Both the morning rebuild and the evening publisher use this same renderer.
    lead='<section id="current" class="newslead" aria-label="最近研究变化">'
    if html.count(lead)!=1:raise ValueError("front-page anchor changed")
    if MARK1 in html:
        if html.count(MARK1)!=1 or html.count(MARK2)!=1:raise ValueError("duplicate front-page slot")
        a=html.index(MARK1);b=html.index(MARK2,a)+len(MARK2);html=html[:a]+html[b:]
    feed=site/"evening/events.json";events=load(feed) if feed.exists() else []
    dates=re.findall(r'最近一次独立复核 · (\d{4}-\d\d-\d\d)',html)
    if len(dates)!=1:raise ValueError("independent review date missing")
    latest=max((e["published"] for e in events),default="")
    visible=[e for e in events if e["published"]==latest and e["published"]>=dates[0]]
    esc=escape
    if visible:
        rows="".join(f'<li><a style="color:inherit" href="evening/{e["published"]}.html#{e["id"]}">{esc(e["title"])}</a> <small>· 事实日期 {e["date"]}</small></li>' for e in visible[:3])
        box=f'<aside aria-label="最近关键变化" style="border-left:4px solid #e5b879;background:#302a23;color:#fff1df;padding:12px 18px;margin-bottom:18px"><b>关键变化 · {latest}</b><ul>{rows}</ul><a style="color:#f4cd9e" href="evening/{latest}.html">查看本期 {len(visible)} 项变化与来源 →</a></aside>'
    else:box=""
    html=html.replace(lead,lead+MARK1+box+MARK2,1)
    needle='<a href="#workbench">组合实验</a>'
    if 'href="evening/"' not in html:
        if html.count(needle)!=1:raise ValueError("archive link anchor changed")
        html=html.replace(needle,needle+'<a href="evening/">晚间监测与提醒记录</a>',1)
    return html
def render(site,events):
    folder=site/"evening";folder.mkdir(exist_ok=True)
    common='<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>基金研究 · 晚间监测</title><style>body{max-width:780px;margin:5vh auto;padding:0 18px 60px;font:17px/1.75 system-ui;color:#25251f;background:#f7f4ed}a{color:#77441d;overflow-wrap:anywhere}h1{line-height:1.25}article{border-top:1px solid #c8bcab;margin:24px 0}small{color:#635d53}</style><a href="../">← 基金研究首页</a>'
    all_dates=sorted({e["published"] for e in events},reverse=True)
    for d in all_dates:
        items=''
        for e in (x for x in events if x["published"]==d):
            links=" · ".join(f'<a href="{escape(u,quote=True)}">证据 {i+1}</a>' for i,u in enumerate(e["sources"]))
            items+=f'<article id="{e["id"]}"><small>{escape(e["kind"])} · 事实日期 {e["date"]}</small><h2>{escape(e["title"])}</h2><p>{escape(e["fact"])}</p><p>{escape(e["why"])}</p>{links}</article>'
        (folder/(d+".html")).write_text(common+f'<h1>{d} 关键变化</h1>'+items+'<a href="./">全部提醒</a></html>')
    links="".join(f'<li><a href="{d}.html">{d} · {sum(e["published"]==d for e in events)} 项变化</a></li>' for d in all_dates)
    (folder/"index.html").write_text(common+'<h1>晚间监测与提醒记录</h1><p>每天北京时间 21:00 由 GitHub Actions 发起检查，排队时可能稍晚。仅在核到关键事实后，才把提醒写入首屏。</p><p>扫描网站研究池的净值与公告，重点跟踪五基金及直接候选的经理、费率与申赎；核对基准、组合共同净值、财政部、统计局、央行与美联储。组合每跨 5 个百分点的回撤档位、沪深300ETF 五个净值间隔累计涨跌达 5%、核心与重点候选五期涨跌达 8% 等可触发提醒。具体阈值是编辑规则。</p><p>普通波动、重复公告与缺乏正文支持的标题留在检查记录。缺失来源单列；行情延用真实披露日期。自动提醒与独立讨论各自署名、各自保留日期。</p><p><a href="'+RUNS+'">查看每轮执行、覆盖缺口与检查摘要 ↗</a></p><h2>已发布提醒</h2>'+('<ul>'+links+'</ul>' if links else '<p>目前尚无达到发布条件的新提醒。</p>')+'</html>')
    atomic_json(folder/"events.json",events)
    page=site/"index.html";page.write_text(attach(page.read_text(),site))
    m=site/"manifest.json";obj=load(m);raw=page.read_bytes()
    obj["files"]["index.html"]={"bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()};atomic_json(m,obj)

def yields(day):
    urls=[("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml?data=daily_treasury_real_yield_curve&field_tdr_date_value="+day[:4],"xml_rates"),("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFII10","csv")]
    for url,kind in urls:
        try:return parse_rate(get(url),day,kind)["observation"],url
        except Exception:continue
    raise ValueError("no current ten-year real yield from Treasury or FRED")
def series_state():return {"schema":1,"nav":{},"scan":{},"pending":{},"read":[],"macro_read":[]}
def before(d,n):return (date.fromisoformat(d)-timedelta(days=n)).isoformat()
def run(root,day,receipt):
    site=root/SITE;statep=root/STATE;s=load(statep) if statep.exists() else series_state()
    if s["schema"]!=1 or s.get("last_attempt","")>day:raise ValueError("state version or time order")
    data=load(site/"research-data.json");base=load(site/"reviews/2026-11-22/review-data.json")["funds"]
    names={c:x["name"] for c,x in data["workbench"]["funds"].items() if c.isdigit()}
    names.update({c:x["name"] for c,x in base.items()});names.update(data["names"]);names["011066"]="大成高鑫股票C"
    for c in data["benchmark_codes"]:names.setdefault(c,"ETF "+c)
    for item in data.get("extra_watch_codes",[]):names.setdefault(item["code"],item["name"])
    if not WATCH<=names.keys() or len(names)<60:raise ValueError("unexpected fund pool")
    if data["longtermDecision"]["plans"]["L5"]["weights_pct"]!=CORE:raise ValueError("portfolio mandate changed: update policy before computing alerts")
    feed=site/"evening/events.json";old=load(feed) if feed.exists() else [];oldids={e["id"] for e in old}
    installed=(site/"evening/index.html").is_file() and MARK1 in (site/"index.html").read_text()
    read=set(s["read"]);mread=set(s["macro_read"]);fresh=[];problems={};ok={};candidates=[];evidence={};snapshot={};markets={};discs={};macro={}
    def error(k,e):problems[k]=str(e)[:160] or type(e).__name__
    def dispatch(jobs):
        with ThreadPoolExecutor(max_workers=5) as pool:
            fs={pool.submit(fn,*args):label for label,fn,args in jobs}
            for f in as_completed(fs):
                lab=fs[f]
                try:
                    result=f.result();ok[lab]=True;yield lab,result
                except Exception as exc:error(lab,exc)
    jobs=[]
    for c in sorted(names):
        jobs.extend([("nav:"+c,nav,(c,day,s["nav"].get(c,{}))),("notice:"+c,notices,(c,day,max(LAUNCH,before(s["scan"].get(c,LAUNCH),7))))])
    jobs+= [("index:"+k,macro_index,(v,day)) for k,v in INDEXES.items()]
    jobs.append(("real_yield",yields,(day,)))
    for key,res in dispatch(jobs):
        typ,_,c=key.partition(":")
        if typ=="nav":
            snapshot[c]=max(res)
            if c in WATCH or c in {"510300","515880"}:
                try:markets[c]=curve(res)
                except ValueError as e:error("curve:"+c,e);continue
            if c in CORE:s["nav"][c]=res
            if c in WATCH:
                obs=sorted(res);d=obs[-1];trade=s.setdefault("dealing",{});prior=trade.get(c)
                pair=res[d][3:];evidence["dealing:"+c]=[d,pair]
                if all(pair) and len(obs)>1:
                    if prior and d>prior[0] and pair!=prior[1] and res[obs[-2]][3:]==pair:
                        fresh.append(event("交易状态",c+d+str(pair),d,names[c]+" · 申赎状态变化",f"最新两期净值记录均列为：{' / '.join(pair)}；上次确认：{' / '.join(prior[1])}。","按份额检查执行条件；各渠道实际限额以管理人公告为准。",[NAVBASE.format(c)]))
                    if not prior or res[obs[-2]][3:]==pair:trade[c]=[d,pair]
        elif typ=="notice":
            s["scan"][c]=day;discs[c]=len(res)
            for row in res:
                d,aid,title=row;kind=level_of(title);key=c+":"+aid
                if key in read:continue
                if kind=="例行休市" or c not in WATCH or (kind=="定期披露" and c not in CORE):
                    candidates.append([c,d,title]);continue
                s["pending"][key]=row
        elif typ=="index":macro[c]=res
        else:
            point,url=res;d=point["date"];v=point["value_pct"];prev=s.get("yield_anchor")
            evidence["real_yield"]=[d,v,url]
            if not prev or (d>prev[0] and abs(v-prev[1])>=.5):
                if prev:fresh.append(event("实际利率",d,d,"美国十年实际利率移动至少 50 基点",f"由 {prev[0]} 的 {prev[1]:.2f}% 至 {d} 的 {v:.2f}%。","复核成长资产的折现率假设。",[url,prev[2]]))
                s["yield_anchor"]=[d,v,url]
    bodies=[("pdf:"+k,doc_event,(k.split(":")[0],names[k.split(":")[0]],item)) for k,item in s["pending"].items()]
    for k,row in dispatch(bodies):
        key=k[4:];s["pending"].pop(key);read.add(key);fresh.append(row)
    # Retry discovered official articles even when they leave the first index page.
    mp=s.setdefault("macro_pending",{})
    for k,items in macro.items():
        last=s.setdefault("macro_scanned",{}).get(k,LAUNCH)
        if days(day,last)>14:problems["index_gap:"+k]="official index has a bounded history; verify missed dates"
        s["macro_scanned"][k]=day
        for item in items:
            if item["publication_date"]>LAUNCH and item["url"] not in mread:mp[item["url"]]=[k,item]
    loaded=[]
    for key,body in dispatch([("body:"+u,macro_body,(k,item)) for u,(k,item) in mp.items()]):
        u=key[5:];k,item=mp[u];loaded.append((item["publication_date"],k,item,body))
    for _,k,item,body in sorted(loaded,key=lambda a:(a[0],a[2]["url"])):
        additions,matched=macro_rules(k,item,body,s);fresh+=additions
        if not matched:candidates.append([k,item["publication_date"],item["title"],item["url"]])
        mread.add(item["url"]);mp.pop(item["url"])
    if all(c in markets for c in CORE):
        try:
            points=portfolio(s["nav"],base);d=points[-1][0]
            if days(day,d)>10:raise ValueError("common NAV date stale")
            fresh+=portfolio_signals(points,s);peak=max(v for _,v in points)
            evidence["portfolio"]={"common_date":d,"peak_date":next(x for x,v in points if v==peak),"distance_pct":round(100*(points[-1][1]/peak-1),4),"weights":CORE}
        except ValueError as exc:error("portfolio",exc)
    else:error("portfolio",ValueError("at least one current core source missing"))
    for c in sorted((WATCH|{"510300"})&markets.keys()):
        try:fresh+=window_signal(c,markets[c],5 if c=="510300" else 8,s,day,"市场与基金",names[c]+" · 五期涨跌越线","复核短期市场压力与波动来源；单项变动只触发观察。",[NAVBASE.format(c)])
        except ValueError as exc:error("window:"+c,exc)
    for a,b,limit,n,desc in [("515880","510300",8,5,"通信ETF 相对沪深300"),("519702","021180",8,20,"交银趋势相对产业机遇"),("006624","022415",8,20,"中泰玉衡相对国企精选"),("007466","022415",8,20,"红利低波相对国企精选")]:
        if a in markets and b in markets:
            try:fresh+=window_signal(a+":"+b,markets[a],limit,s,day,"相对表现",desc+" · 收益差越线","两只产品的同窗收益差；纳入复算队列，基金曲线差距与整组换入增益分别评价。",[NAVBASE.format(a),NAVBASE.format(b)],n,markets[b]," 个百分点")
            except ValueError as exc:error("relative:"+a,exc)
    ordered=sorted(fresh,key=lambda x:(x["date"],x["kind"]!="经理变动",x["title"]),reverse=False)
    new=[]
    for e in ordered:
        if e["id"] not in oldids:
            e["published"]=day;new.append(e);oldids.add(e["id"])
    s.update(last_attempt=day,read=sorted(read),macro_read=sorted(mread))
    status=("critical" if not snapshot or (not discs and not macro) else "partial" if problems else "complete")
    log={"date":day,"coverage":status,"funds":len(names),"nav_ok":len(snapshot),"disclosure_ok":len(discs),"official_indexes_ok":list(macro),"source_dates":snapshot,"problems":problems,"observations":evidence,"candidates":candidates,"new_events":new,"install":not installed}
    if not installed or new:
        render(site,new[::-1]+old)
        s["pending_publish"]=True
    publish=bool(s.get("pending_publish"))
    atomic_json(statep,s);atomic_json(receipt,log)
    print(json.dumps({k:log[k] for k in ("date","coverage","funds","nav_ok","disclosure_ok","official_indexes_ok","install")},ensure_ascii=False), "verified alerts:",len(new),"gaps:",len(problems),flush=True)
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"],"a") as f:print(f"publish={str(publish).lower()}\ncoverage={status}",file=f)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:
            print(f"### 北京时间 {day} 晚间检查\n\n覆盖：{status}；净值 {len(snapshot)}/{len(names)}、公告 {len(discs)}/{len(names)}、官方入口 {len(macro)}/{len(INDEXES)}。五基金共同日：{evidence.get('portfolio',{}).get('common_date','待核')}。\n\n新增提醒 {len(new)}；来源或计算缺口 {len(problems)}。\n",file=f)
            if problems:print("缺口："+", ".join(sorted(problems))+"。该轮仅能描述已核范围。",file=f)
            for e in new:print("- "+e["title"]+" · "+e["date"],file=f)
    return log
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--root",type=Path,default=Path("."));p.add_argument("--day",default=RUN_DATE());p.add_argument("--receipt",type=Path,default=Path("/tmp/evening-receipt.json"));a=p.parse_args()
    run(a.root,strict_date(a.day),a.receipt)
