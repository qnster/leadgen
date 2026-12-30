"""Manual district research only. No outreach, no automatic paid schedule."""
import hashlib
import os
import re
from collections import Counter
from urllib.parse import quote_plus, urlsplit
from sqlalchemy import select
from . import campaigns, paid

from .collectors.tr_logistics import fold
from .models import Company, Suppression
from .utils import utcnow

CITIES = ("Finike","Kumluca","Demre","Kemer")
PACKS = {
    "maps_hotels": (0.55, 10, ["resort hotel","otel","spa hamam"]),
    "maps_service": (1.10, 10, ["restoran","turizm seyahat acentesi","oto kiralama","özel klinik","market","özel okul"]),
    "maps_trade": (1.10, 10, ["tarım ürünleri","inşaat","nakliye","mobilya","oto servis","yapı market"]),
    "maps_coast": (0.85, 10, ["apart otel","tekne turu","kafe","emlak ofisi","düğün salonu"]),
}
AREA = {"Kemer":"kemer|tekirova|camyuva|goynuk|beldibi|kiris|cirali",
        "Demre":"demre|ucagiz|beymelek|kaleucagiz","Kumluca":"kumluca|adrasan|mavikent|beykonak",
        "Finike":"finike|turuncova|hasyurt|sahilkent"}
def phone(value):
    digits = re.sub(r"\D","",str(value or ""))
    if len(digits)==12 and digits.startswith("90"):digits=digits[2:]
    if len(digits)==11 and digits.startswith("0"):digits=digits[1:]
    return "0"+digits if re.fullmatch("[2458][0-9]{9}",digits) else ""

def domain_of(value):
    try:
        u=urlsplit(value or "")
        host=(u.hostname or "").lower().removeprefix("www.")
    except ValueError:return ""
    if u.scheme not in ("http","https") or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,14}",host):return ""
    if re.search(r"(^|\.)(facebook|instagram|linktr|wa|whatsapp|google|goo|tiktok|youtube|booking|tripadvisor|airbnb|yandex|hotels|trendyol|business|maps|wixsite)\.",host):return ""
    return host

def locate(row):
    address=fold(" ".join(str(row.get(k) or "") for k in ("city","address","state")))
    if row.get("countryCode") and row["countryCode"].lower()!="tr":return
    if "antalya" not in address:return
    exact=[s for s in CITIES if re.search(r"\b"+s.lower()+r"\b",fold(row.get("city") or ""))]
    if len(exact)==1:return exact[0]
    found=[s for s in CITIES if re.search(r"\b(?:"+AREA[s]+r")\b",address)]
    if len(found)==1:return found[0]

def ingest(db, rows):
    stats=Counter(received=len(rows))
    banned=set(db.scalars(select(Suppression.value)))
    known=dict(db.execute(select(Company.domain,Company.id).execution_options(include_archived=True)).all())
    existing=db.scalars(select(Company).where(Company.campaign.in_(["tr_"+t.lower() for t in CITIES]))
                        .execution_options(include_archived=True)).all()
    byphone={};byplace={};bynames={}
    for obj in existing:
        data=campaigns.data(obj)
        old=((data.get("facts") or {}).get("reviews") or {}).get("place")
        if old:byplace[old]=obj
        bynames[obj.campaign,fold(obj.name or "")]=obj
        for ct in data.get("contacts") or []:
            p=phone(ct.get("value")) if ct.get("kind")=="phone" else ""
            if p:byphone[p]=obj
    for r in rows:
        city=locate(r)
        key=r.get("placeId")
        name=(r.get("title") or "").strip()[:250]
        if not city or not name or not key or r.get("permanentlyClosed") or r.get("temporarilyClosed"):
            stats["excluded"]+=1;continue
        camp="tr_"+city.lower()
        domain=domain_of(r.get("website"))
        tel=phone(r.get("phoneUnformatted") or r.get("phone"))
        if domain.endswith(".gov.tr") or any(v in banned or "@"+v in banned for v in (domain,tel) if v):
            stats["suppressed"]+=1;continue
        label=fold(name)
        if re.search(r"\bbelediyesi\b|devlet hastanesi|kaymakamligi|ilce mudurlugu",label):
            stats["excluded"]+=1;continue
        target=domain or ("maps"+(tel or hashlib.sha256(key.encode()).hexdigest()[:22])+".unresolved")
        current=db.get(Company,known[target],execution_options={"include_archived":True}) if target in known else None
        match=byplace.get(key) or byphone.get(tel) or bynames.get((camp,label))
        if current and match and current.id!=match.id:
            stats["conflict"]+=1;continue
        obj=current or match
        new=obj is None
        if new:
            obj=Company(domain=target,name=name,campaign=camp,status="manual_review" if domain else "needs_domain",country="TR",source="district")
            db.add(obj)
        elif obj.archived_at or obj.campaign!=camp or obj.status not in campaigns.NOT_STARTED:
            stats["known"]+=1;continue
        data=dict(campaigns.data(obj));facts=dict(data.get("facts") or {})
        old=dict(facts.get("reviews") or {})
        if old.get("place") and old["place"]!=key:
            stats["branch"]+=1;continue
        if not new and not match and not (set(label.split()) & set(fold(obj.name).split())):
            stats["conflict"]+=1;continue
        if not new and domain and obj.domain.endswith(".unresolved") and tel and byphone.get(tel) is obj:
            obj.domain=domain
            if obj.status=="needs_domain":obj.status="manual_review"
        url="https://www.google.com/maps/search/?api=1&query="+quote_plus(name)+"&query_place_id="+quote_plus(key)
        old.update(place=key,url=url,count_source="Apify Google Maps",count_date=str(utcnow().date()))
        old.setdefault("v",None)
        amount=r.get("reviewsCount")
        if type(amount) is int and amount>=0:old["review_count"]=amount
        if isinstance(r.get("totalScore"),(float,int)):old["google_rating"]=r["totalScore"]
        facts["reviews"]=old
        contacts=list(data.get("contacts") or [])
        if tel and not any(phone(ct.get("value"))==tel for ct in contacts if ct.get("kind")=="phone"):
            contacts.append(dict(kind="phone",value=tel,source=url,level="company"))
        checks=dict(data.get("checks") or {})
        if tel and checks.get("contact") in (None,"none"):checks["contact"]="generic"
        data.update(city=city,facts=facts,contacts=contacts,checks=checks,google_address=r.get("address"),google_category=r.get("categoryName"))
        if re.search(r"\bresort\b|\b5 yildizli\b|\bhastanesi\b|\bavm\b",label) and not data.get("scale_level"):
            data.update(scale_level=1,scale_source=url,scale_context="Формат предприятия, оценка")
        obj.audit={**(obj.audit or {}),"camp":data}
        campaigns.apply(obj)
        db.flush()
        known[obj.domain]=obj.id
        byplace[key]=obj
        if tel:byphone[tel]=obj
        bynames[camp,label]=obj
        stats["created" if new else "updated"]+=1
        if new:stats[city]+=1
        if (old.get("review_count") or 0)>=50:stats["reviews50"]+=1
    db.commit()
    return dict(stats)

def collect(db,kind,log):
    key=os.environ.get("APIFY_TOKEN_2","").strip()
    if not key:raise paid.ApifyError("APIFY_TOKEN_2 отсутствует")
    context=paid.district_token.set(key)
    try:
        budget=paid.budget()
        maximum,limit,terms=PACKS[kind]
        usd=min(maximum,round(budget["left"]-.10,2))
        log(f"Apify 2: доступно ${budget['left']:.2f}, потолок запуска ${max(0,usd):.2f}")
        if usd<.10:return {"budget_stop":True}
        terms=[f"{place} Antalya {term}" for term in terms for place in CITIES]
        rows=paid.actor(paid.PLACES,dict(searchStringsArray=terms,maxCrawledPlacesPerSearch=limit,
              countryCode="tr",language="tr",skipClosedPlaces=True,maxReviews=0),usd,minutes=8,
              fields="title,placeId,address,city,state,countryCode,website,phone,phoneUnformatted,reviewsCount,totalScore,categoryName,permanentlyClosed,temporarilyClosed")
        stats=ingest(db,rows)
        log("Google Maps: "+str(stats))
        log(f"Apify 2: использовано за месяц ${paid.budget()['spent']:.2f}")
        return stats
    finally:
        paid.district_token.reset(context)

