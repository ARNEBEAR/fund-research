"""Publish the latest dated discussion without rewriting frozen research reports."""
import hashlib
import json
from datetime import date
from html import escape as esc
from pathlib import Path
from bs4 import BeautifulSoup

TOPIC = "proposals/2026-11-21/asymmetry/"

def discussions(site):
    records = []
    for page in sorted((site / "reviews").glob("????-??-??/????-??-??.html"), reverse=True):
        stamp = page.parent.name
        if page.stem != stamp or date.fromisoformat(stamp).isoformat() != stamp:
            raise ValueError(f"Invalid archive path: {page}")
        tag = BeautifulSoup(page.read_text(encoding="utf-8"), "html.parser").select_one("script#discussion-record")
        if tag is None:  # The earlier market survey has its own structured release.
            continue
        rec = json.loads(tag.string)
        if rec["date"] != stamp or not rec["changes"] or not (page.parent/"evidence.zip").is_file():
            raise ValueError(f"Incomplete dated discussion: {page}")
        records.append(dict(rec, path=page.relative_to(site).as_posix()))
    return records

CSS = """<style>
.newslead{padding:clamp(20px,4vw,54px) 0 22px;scroll-margin-top:60px}.newslead h1{font-size:clamp(32px,5vw,62px);line-height:1.16;margin:14px 0 12px;letter-spacing:-.045em}.newslead .news-intro{max-width:850px;margin:0 0 17px;font-size:clamp(15px,2vw,20px);line-height:1.6}.newslabel{font:700 13px/1.5 system-ui;letter-spacing:.08em;color:#c79c70}.newsgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:16px 0}.newsgrid a{display:block;border:1px solid #514a3f;background:#252421;padding:15px 17px;color:#eee8dc;text-decoration:none;border-radius:8px}.newsgrid strong{display:block;color:#f6ebda;font-size:19px;margin:5px 0}.newsgrid p{line-height:1.55;font-size:14px;margin:0;color:#d7d0c4}.newsgrid small{color:#e4b783}.newslinks{display:flex;align-items:center;gap:10px 18px;flex-wrap:wrap}.newslinks a{color:#e2bd94;text-decoration:underline;text-underline-offset:4px}.newslinks .newscall{padding:9px 15px;border-radius:5px;background:#e6c299;color:#201d19;text-decoration:none;font-weight:700}.newsweights{padding:10px 0;margin:0;line-height:1.8;font-size:15px;color:inherit}.newsarchive{border-block:1px solid var(--line);padding:22px 0;margin:30px 0}.newsarchive a{display:block;padding:7px 0;color:var(--copper)}.scope-banner{margin:16px 0;padding:12px 16px;border-left:3px solid #bb936c;background:rgba(176,145,105,.12);font-size:15px}.newslead a:focus-visible,.newsarchive a:focus-visible{outline:2px solid #cf9e67;outline-offset:3px}
@media(max-width:700px){.newsgrid{grid-template-columns:1fr;gap:7px}.newslead{padding-top:14px}.newsgrid a{padding:10px 13px}.newsgrid strong{font-size:17px;margin:2px 0}.newsgrid p{font-size:14px}.newsweights{font-size:14px}.newslead .news-intro{font-size:16px}}
</style>"""

def lead(entry, daily):
    path = esc(entry["path"], quote=True)
    cards = "".join(f'<a href="{path}#{esc(c["anchor"],quote=True)}"><small>{esc(c["label"])} ↗</small><strong>{esc(c["title"])}</strong><p>{esc(c["detail"])}</p></a>' for c in entry["changes"][:3])
    return f'''<div class="wrap" id="top"><header class="masthead"><a class="brand" href="#top"><span class="brand-mark">∿</span>非对称 <span class="eyebrow">基金研究</span></a><div class="mast-meta"><span>独立讨论</span><time>{esc(entry["date"])}</time></div></header><section id="current" class="newslead" aria-label="最近研究变化"><span class="newslabel">最近一次独立复核 · {esc(entry["date"])}　|　组合共同净值 {esc(entry["latest_nav"])}</span><h1>{esc(entry["headline"])}</h1><p class="news-intro">{esc(entry["conclusion"])}</p><div class="newslinks"><a class="newscall" href="{path}">阅读完整讨论 →</a><a href="#workbench">组合实验</a><a id="daily-report-link" href="../../../?daily=1">最新自动日报 · {esc(daily["date"])}</a></div><div class="newsgrid">{cards}</div><p class="newsweights"><strong>长期基金预算</strong>　{esc(entry["weights_text"])}</p></section></div><script>if(location.protocol==='file:')document.getElementById('daily-report-link').href='https://arnebear.github.io/fund-research/?daily=1';</script>'''

def archive(records):
    return '<section class="newsarchive" id="discussion-archive"><h2>历次讨论与市场评测</h2><p>按研究日期倒序保存；每期保留当时的净值、判断和原始依据。</p>'+''.join(f'<a href="{esc(r["path"],quote=True)}">{esc(r["date"])}　{esc(r["title"])} ↗</a>' for r in records)+'</section>'

def install_root(public):
    """Keep historic hash and ?date= routes; ordinary visits open the discussion desk."""
    root = public/"index.html"
    s = root.read_text()
    if 'id="discussion-route"' in s: return
    stub = 'const h=location.hash;'
    if stub not in s: raise ValueError("Unrecognized fund-research homepage router")
    s=s.replace('<script>', '<script id="discussion-route">',1)
    route='else if(!h && !d && !new URLSearchParams(location.search).has("daily"))location.replace("'+TOPIC+'");\nelse location.replace('
    pos=s.rfind('else location.replace(')
    if pos<0: raise ValueError("No default homepage route")
    s=s[:pos]+s[pos:].replace('else location.replace(',route,1)
    s=s.replace('<p><a','<p><a style="color:#ebc99a" href="'+TOPIC+'">基金讨论与最近修正</a> · <a',1)
    root.write_text(s)
    digest=hashlib.sha256(root.read_bytes()).hexdigest()
    for name,key in [('site-manifest.json','home_sha256'),('build.json','sha256')]:
        p=public/name
        if p.exists():
            doc=json.loads(p.read_text());doc[key]=digest;p.write_text(json.dumps(doc,ensure_ascii=False,indent=2))

def active_overrides(data):
    """Update the live interpretation; the numeric snapshots retain their original dates."""
    lt=data['longtermDecision']; wb=data['workbench']
    for obj in (lt['funds'],wb['funds'],data['currentDecision']['funds']):
        obj['011066']['name']='大成高鑫股票C'
    for obj in (lt['funds'],wb['funds']):
        obj['011437'].update(manager='王路遥',role='新经理观察；原替代仅供历史比较')
    wb['funds']['011437'].update(tenure='2026.11.20加入共管；田瑀于11.27离任。',thesis='现任独管另起观察，旧曲线保存产品历史。',risk='高股票敞口与风格交接；前任成绩须与现任分开。')
    for plans in (lt['plans'],wb['prior_plans']):
        plans['K5'].update(scope='historical_comparison',title='开阳替高鑫：历史实验',reason='11月方案为历史比较。12月19日撤回首选替代判断；王路遥独管另起观察。',trigger='以现任后续定期披露、压力区间与扣费结果重建证据。')
