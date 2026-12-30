"""District prospecting, read-only public sources, no messaging or paid API."""
import ipaddress
import json
from pathlib import Path

_source = Path(__file__).resolve().parents[1]/"profile/districts.json"
SEEDS = json.loads(_source.read_text(encoding="utf8")) if _source.is_file() else {}
import re
import socket
import time
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select

from . import campaigns
from .collectors import tr_logistics as tr, tr_maps
from .collectors.common import add_signal, upsert_company, is_suppressed
from .models import Company
from .utils import utcnow

# Public company profiles, headcount for the company, not a local branch.
PROFILES = {
    "Finike": [
        ("onurkonsantre.com", "Onur Konsantre", 51, 200, "onurkonsantre"),
        ("alb-enerji.com", "Alb Energy", 51, 200, "alb-enerji"),
    ],
    "Kumluca": [
        ("kumlucadogafide.com", "Kumluca Doğa Fide", 51, 200, "kumluca-do%C4%9Fa-fide"),
        ("makifide.com", "Maki Fide", 51, 200, "maki-fide"),
        ("mhgyapi.com", "MHG Yapı", 51, 200, "mhg-yap%C4%B1"),
        ("sahinnparadise.com", "Şah inn Paradise", 201, 500, "sah-inn-paradise"),
        ("medikumhastanesi.com.tr", "Özel Medikum Hastanesi", 201, 500, "medikumhastanesi"),
    ],
}
DIRECTORY = {
    "Finike": {"meysangroup.com":"Meysan", "portakalbahcem.com":"PortakalBahçem",
               "ekertarimplastik.com":"Eker Tarım Plastik", "yasafide.com":"Yaşa Fide",
               "seramtarim.com":"Seram Tarım", "goldfreshturkey.com":"Gold Fresh",
               "albayrakhazirbeton.com":"Albayrak Hazır Beton"},
    "Kumluca": {"sahafidecilik.com":"Saha Fide", "karaaslantarim.com":"Karaaslan Tarım",
                "zeyfafresh.com":"Zeyfa Fresh", "serragreen.com":"Serra Green",
                "semirsgida.com":"Semirs Gıda", "kumlucabeton.com":"Kumluca Beton"},
}
BLOCK = {"isbul.net", "yenibiris.com", "kodilan.com", "ik-danismanlik.com", "freehire.me", "kariyer.net"}
AGENT = "OptimusResearch"
LINKS = re.compile("siparis[- ]?ver|kapasite|tesisler|iletisim|contact|hakkimiz|about|kariyer|career|insan.kaynak|ilan|duyuru|haber|basin|yatirim|finans|rapor|is.basvuru")
TASKS = [
    ("system_hire", r"(?:erp|sap|crm) (?:proje yoneticisi|uzmani|danismani|sorumlusu)"),
    ("dev_hire", r"(?:yazilim gelistirici|yazilim muhendisi|yazilim gelistirme uzmani|entegrasyon uzmani)"),
    ("process_hire", r"(?:surec iyilestirme|dijital donusum|is surecleri) (?:uzmani|yoneticisi|sorumlusu)"),
    ("manual_hire", r"(?:veri girisi yap|fatura(?:larin)? (?:girisi|duzenlenmesi|kesilmesi)|siparislerin (?:sisteme|excel)|cari hesap mutabakat|excel.de rapor hazirla)"),
]
def candidates(city, log):
    pool = {d: (n, lo, hi, "https://www.linkedin.com/company/"+slug) for d,n,lo,hi,slug in PROFILES.get(city,[])}
    pool.update({d:(n,None,None,None) for d,n in DIRECTORY.get(city,{}).items()})
    for domain, (name, _, _) in SEEDS.get(city, {}).items():
        pool.setdefault(domain,(name,None,None,None))
    query = ('[out:json][timeout:20];area["admin_level"="6"]["name"="'+city+'"]->.a;'
             'nwr(area.a)["name"][~"^(website|contact:website)$"~"."][~"^(shop|office|craft|amenity|tourism|industrial|company|healthcare|leisure|man_made)$"~"."];out tags;')
    for api in tr_maps.OVERPASS:
        try:
            r = httpx.post(api, data={"data":query}, headers={"User-Agent":AGENT}, timeout=26)
            r.raise_for_status()
            for item in r.json()["elements"]:
                t = item["tags"]
                d = urlsplit(t.get("website") or t.get("contact:website") or "").hostname or ""
                d = d.removeprefix("www.")
                if (re.fullmatch(r"[a-z0-9-]+(?:\.com|\.net|\.org|\.biz|\.com\.tr|\.net\.tr|\.tr|\.hotel)",d)
                    and not tr_maps.NOT_SITE.search(d) and d not in BLOCK):
                    pool.setdefault(d,(t["name"][:140],None,None,None))
            break
        except Exception as e:
            log(f"OSM: {type(e).__name__} {getattr(getattr(e,'response',None),'status_code','')}")
    log(f"{city}: {len(pool)} доменов, включая {len(PROFILES.get(city,[]))} профилей. © OpenStreetMap contributors, ODbL.")
    return pool

def pages(domain):
    # Pin each connection to a public IPv4 address, preserve TLS/SNI, no offsite redirects.
    end = time.monotonic()+22
    rules, visited = {}, set()
    with httpx.Client(timeout=4, trust_env=False, headers={"User-Agent":AGENT, "Accept-Encoding":"identity"}) as client:
        def read(host, path):
            ip = socket.gethostbyname(host)
            addr = ipaddress.ip_address(ip)
            if not addr.is_global or addr.is_multicast:
                raise ValueError()
            with client.stream("GET","https://"+ip+path,headers={"Host":host},extensions={"sni_hostname":host}) as r:
                if r.is_redirect:
                    return r.status_code, r.headers.get("location","")
                if r.status_code != 200:
                    return r.status_code, ""
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf)>1600000 or time.monotonic()>end:
                        raise ValueError()
                return 200, buf.decode("utf8","replace")
        queue = ["https://"+domain+"/","https://www."+domain+"/"]
        while queue and len(visited)<10 and time.monotonic()<end:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            try:
                u = urlsplit(url)
                if u.scheme!="https" or u.netloc not in (domain,"www."+domain) or len(url)>500:
                    continue
                if u.netloc not in rules:
                    status, raw = read(u.netloc,"/robots.txt")
                    if status not in (200,404,410):
                        continue
                    robot = RobotFileParser()
                    robot.parse(raw.splitlines())
                    rules[u.netloc] = robot
                robot = rules[u.netloc]
                if not robot.can_fetch(AGENT,url) or robot.request_rate(AGENT):
                    continue
                delay = robot.crawl_delay(AGENT) or 1
                if time.monotonic()+delay>end:
                    continue
                time.sleep(delay)
                code, raw = read(u.netloc,(u.path or "/")+("?"+u.query if u.query else ""))
                if 300<=code<400 and raw:
                    queue.insert(0,urljoin(url,raw))
                if code!=200 or not raw:
                    continue
                soup = BeautifulSoup(raw,"html.parser")
                yield url, tr.text_of(raw), raw
                for a in soup.select("a[href]"):
                    link = urljoin(url,a["href"]).split("#")[0]
                    if (LINKS.search(tr.fold(a.get_text()+" "+link)) or re.search(r"/tr/?$|garanti-ve-iade-kosullari",link)) and urlsplit(link).netloc==u.netloc:
                        queue.append(link)
            except (httpx.HTTPError,ValueError,OSError):
                continue

def evidence(raw, text, now):
    date = tr.article_date(raw) or (re.search(r'"datePosted"\s*:\s*"(\d{4}-\d\d-\d\d)',raw) or [None,None])[1]
    try:
        when = datetime.fromisoformat(date)
    except (TypeError,ValueError):
        return
    if not 0 <= (now.date()-when.date()).days <= 90:
        return
    s = tr.fold(text)
    if re.search("basvurular sona er|ilan kapan|suresi dol|pozisyon kapat",s):
        return
    for kind,pattern in TASKS:
        for m in re.finditer(pattern,s):
            quote = text[max(0,m.start()-125):m.end()+125]
            if re.search("ariyoruz|aranmaktadir|istihdam edilecek|gorevlendirilmek uzere|basvurun",tr.fold(quote)) and re.search(pattern,tr.fold(quote)) and tr._quoted(quote,text):
                return kind,quote,when
    m = re.search(r"yeni (?:fabrikamizi|subemizi|depomuzu|tesisimizi) (?:actik|hizmete actik)",s)
    if m and re.search(m.re.pattern,tr.fold(text[m.start():m.end()])):
        return "new_site",text[m.start():m.end()],when

def estimate(text):
    # TÜİK annual industry & service statistics 2024, rounded broad-sector proxy only.
    s = tr.fold(text)
    m = re.search(r"2024 (?:yili |yilinda )?(?:net satislarimiz|ciromuz|yillik ciromuz)[: ]+(\d{1,5}(?:,\d{1,2})?) milyon (?:tl|try)\b",s)
    if not m:
        return
    if re.search(r"\b(otelimiz|hastanemiz|konaklama hizmetleri)\b",s):
        ratio = 91653e9*.169/(19.8e6*.392)
    elif re.search(r"\b(uretim tesisimiz|fabrikamiz|imalat sanayi)\b",s):
        ratio = 91653e9*.302/(19.8e6*.272)
    else:
        return
    return round(float(m[1].replace(",","."))*1e6/ratio)

def workflow(text):
    # Explicit order instructions or a documented claims procedure; never just a chat widget.
    pattern = (r"seri numarali siparis formunu.{0,85}doldurt|siparislerinizi artik whatsapp uzerinden.{0,30}verebilirsiniz|whatsapp (?:uzerinden|ile|hattimizdan) (?:hemen )?siparis ver(?:in)?\b|"
               r"(?:urun|paketin bir) fotografini .{0,70}(?:bizimle paylasmak|bize iletmenizi)")
    m = re.search(pattern,tr.fold(text))
    if m:
        quote = text[max(0,m.start()-60):m.end()+50]
        if re.search(pattern,tr.fold(quote)) and tr._quoted(quote,text):
            return quote

def inspect_site(city, domain, profile):
    name,lo,hi,source = profile
    docs, signals, approx, procedure = {}, {}, None, None
    for url,text,raw in pages(domain):
        docs[url] = text
        signal = evidence(raw,text,utcnow())
        if not procedure and (quote := workflow(text)):
            procedure = ("manual_site",url,quote,utcnow())
        if signal:
            kind,quote,when = signal
            signals.setdefault(tr.fold(quote), (kind,url,quote,when))
        if not lo:
            match = re.search(r"\b(\d{1,5}) (?:calisanimiz|personelimiz|kisilik ekibimiz)\b",tr.fold(text))
            if match and not re.search("sezon|gecici|grup genelinde",tr.fold(text)):
                lo = hi = int(match[1])
                source = url
            elif estimate(text):
                approx = (estimate(text),url)
    if procedure:
        signals.setdefault("procedure",procedure)
    if not docs:
        return "unavailable"
    joined = tr.fold(" ".join(docs.values()))
    seed_verified = domain in SEEDS.get(city,{})
    if city.lower() not in joined or (not seed_verified and not any(w in joined for w in tr.fold(name).split() if len(w)>=3 and w!=city.lower())):
        return "identity"
    if re.search("konkordato|iflas karari|bahis sitesi|online casino",joined):
        return "risk"
    seed = SEEDS.get(city,{}).get(domain)
    confidence = 3 if lo and lo >= 20 else 2 if approx and approx[0]>=20 else seed[1] if seed else 0
    if not confidence and re.search(r"\b(?:[2-9]\d|[1-9]\d{2,}) (?:odali|odamiz|yatakli|dekar|araclik)\b|\b[1-9]\d{0,2}[.]000 (?:m2|m²|ton)\b|paketleme tesisimiz|ihracat departmanimiz",joined):
        confidence = 1
    contacts = tr_maps.phones(docs)
    for url,text in docs.items():
        for addr in set(re.findall(r"\b(?:info|iletisim|satis|sales|rezervasyon|contact)@"+re.escape(domain)+r"\b",text.lower())):
            contacts.append(dict(kind="email",value=addr,source=url,level="company"))

    camp = dict(city=city,contacts=contacts,scale_level=confidence,scale_source=source if confidence==3 else approx[1] if approx and approx[0]>=20 else seed[2] if seed else next(iter(docs)),checks={"contact":"generic" if contacts else "none"})
    if lo:
        camp.update(size=str(lo) if lo==hi else f"{lo}–{hi}",size_mid=(lo+hi)//2,size_url=source)
    elif approx:
        camp.update(size_estimate=approx[0],size_url=approx[1],size_method="Оценка по выручке 2024, TÜİK, проверить")
    return camp,list(signals.values())

def collect(db, city, log):
    stats = {}
    for domain,profile in candidates(city,log).items():
        if is_suppressed(db,domain) or db.scalar(select(Company.id).where(Company.domain==domain).execution_options(include_archived=True)) is not None:
            stats["known"] = stats.get("known",0)+1
            continue
        try:
            result = inspect_site(city,domain,profile)
            if isinstance(result,str):
                stats[result] = stats.get(result,0)+1
                continue
            camp,signals = result
            probe = Company(name=profile[0],domain=domain,status="linkedin_task")
            if not tr.check_sanctions(db,[probe],log) or probe.status=="disqualified":
                stats["held"] = stats.get("held",0)+1
                continue
            if db.scalar(select(Company.id).where(Company.domain==domain).execution_options(include_archived=True)) is not None:
                continue
            c = upsert_company(db,domain,profile[0],"TR","district")
            if not c or c.campaign or c.status!="new":
                db.rollback()
                continue
            c.campaign = "tr_"+city.lower()
            c.status = "linkedin_task" if camp["contacts"] else "manual_review"
            c.audit = {"camp":camp}
            for kind,url,quote,when in signals:
                add_signal(db,c,kind,campaigns.SIGNAL_LABELS[kind],
                           dict(verified=True,source_kind="origin",quote=quote),url,.5,when)
            db.flush()
            db.refresh(c,["signals"])
            campaigns.apply(c)
            db.commit()
            key = "with_contact" if camp["contacts"] else "review"
            stats[key] = stats.get(key,0)+1
            log(f"{domain}: {key}")
        except Exception as e:
            db.rollback()
            stats["errors"] = stats.get("errors",0)+1
            log(f"{domain}: {type(e).__name__}")
    log(f"{city}: {stats}")
    return stats
