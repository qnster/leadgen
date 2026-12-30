"""Manual district research only. No outreach, no automatic paid schedule."""
import hashlib
import os
import re
import time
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
# Остаток месяца одним запуском: за одно и то же место внутри запуска Apify берёт деньги один раз. Важное первым.
REST = ["narenciye paketleme ihracat","fide seracılık","sebze meyve komisyoncu","tarım ürünleri","gübre zirai ilaç","sera kurulum",
        "inşaat","yapı market","beton hafriyat","nakliye lojistik","mobilya","oto galeri","oto servis","apart otel","pansiyon bungalov",
        "tekne turu","dalış merkezi","emlak ofisi","düğün salonu","kafe","diş kliniği","veteriner","güzellik merkezi","spor salonu",
        "gıda toptan","su tesisatı elektrik","alüminyum pvc","fabrika","sigorta acentesi","sürücü kursu","anaokulu","giyim mağazası"]
MORE = ["villa kiralama","transfer vip","soğuk hava deposu","ambalaj karton","tarım makineleri","tıp merkezi","mali müşavir","yat charter marina"]
# Филиалы сетей и банки решают в головном офисе, госучреждения не клиенты
NOT_LOCAL = re.compile(r"\b(migros|bim|a101|a 101|sok|carrefour\w*|hakmar|file market|ptt|atm|\w*bank|\w*bankasi|opet|shell|petrol ofisi|total|aytemiz|"
                       r"turkcell|vodafone|turk telekom|yurtici kargo|aras kargo|mng kargo|surat kargo|starbucks|burger king|mcdonalds|dominos|"
                       r"camii?|mezarligi|muhtarligi|ogretmenevi|uygulama oteli|halk egitim\w*|jandarma|polis|belediyesi|kaymakamligi|mudurlugu|devlet hastanesi|saglik ocagi|aile sagligi)\b")
GENERIC = {"otel","hotel","hotels","oteli","restaurant","restoran","cafe","kafe","market","apart","pansiyon","ltd","sti","as","a","s","ve","the","san","tic",
           "resort","spa","beach","club","kemer","antalya","kumluca","finike","demre"}
def core(name):
    words = re.findall(r"[a-z0-9]+",fold(name))
    return " ".join(sorted(set(words)-GENERIC)) or " ".join(words)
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

FIELDS=("title,placeId,address,city,state,countryCode,website,phone,phoneUnformatted,reviewsCount,totalScore,categoryName,permanentlyClosed,temporarilyClosed,"
        "reviewsDistribution,hotelStars,claimThisBusiness,bookingLinks,reserveTableUrl,price,imagesCount,categories,openingHours")

def extra(r):
    """Что ещё Google Карты отдают в той же цене: распределение оценок, звёзды отеля, онлайн-бронь."""
    d=r.get("reviewsDistribution") or {}
    out=dict(site=bool(domain_of(r.get("website"))),at=str(utcnow().date()))
    dist=[int(d.get(k) or 0) for k in ("oneStar","twoStar","threeStar","fourStar","fiveStar")]
    if sum(dist):out["dist"]=dist
    m=re.search(r"[1-5]",str(r.get("hotelStars") or ""))
    if m:out["stars"]=int(m[0])
    if r.get("claimThisBusiness") is True:out["unclaimed"]=True
    if r.get("bookingLinks") or r.get("reserveTableUrl"):out["booking"]=True
    if r.get("price"):out["price"]=str(r["price"])[:20]
    return out

def ingest(db, rows):
    stats=Counter(received=len(rows))
    banned=set(db.scalars(select(Suppression.value)))
    known=dict(db.execute(select(Company.domain,Company.id).execution_options(include_archived=True)).all())
    existing=db.scalars(select(Company).where(Company.campaign.like("tr_%"))
                        .execution_options(include_archived=True)).all()
    byphone={};byplace={};bynames={};bycore={}
    for obj in existing:
        data=campaigns.data(obj)
        old=((data.get("facts") or {}).get("reviews") or {}).get("place")
        if old:byplace[old]=obj
        bynames[obj.campaign,fold(obj.name or "")]=obj
        bycore[obj.campaign,core(obj.name or "")]=obj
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
        if domain.endswith((".gov.tr",".k12.tr",".edu.tr",".pol.tr")) or any(v in banned or "@"+v in banned for v in (domain,tel) if v):
            stats["suppressed"]+=1;continue
        label=fold(name)
        if NOT_LOCAL.search(label):
            stats["chain"]+=1;continue
        if re.search(r"\bbelediyesi\b|devlet hastanesi|kaymakamligi|ilce mudurlugu",label):
            stats["excluded"]+=1;continue
        target=domain or ("maps"+(tel or hashlib.sha256(key.encode()).hexdigest()[:22])+".unresolved")
        current=db.get(Company,known[target],execution_options={"include_archived":True}) if target in known else None
        match=byplace.get(key) or byphone.get(tel) or bynames.get((camp,label))
        if current and match and current.id!=match.id:
            stats["conflict"]+=1;continue
        obj=current or match
        new=obj is None
        if new and (camp,core(name)) in bycore:            # то же название в том же районе: филиал или повтор
            stats["same_name"]+=1;continue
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
        osm=r.get("osm")
        if osm and not new:                                # открытая карта только добавляет новые компании
            stats["known"]+=1;continue
        url=osm or "https://www.google.com/maps/search/?api=1&query="+quote_plus(name)+"&query_place_id="+quote_plus(key)
        old.update(place=key,url=url,count_source="Apify Google Maps",count_date=str(utcnow().date()))
        old.setdefault("v",None)
        amount=r.get("reviewsCount")
        if type(amount) is int and amount>=0:old["review_count"]=amount
        if isinstance(r.get("totalScore"),(float,int)):old["google_rating"]=r["totalScore"]
        if not osm:facts["reviews"]=old
        if not osm:data["maps"]=extra(r)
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
        bycore[camp,core(name)]=obj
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
        rest=kind in ("maps_rest","maps_more")
        maximum,limit,terms=(9,30,REST) if kind=="maps_rest" else (9,6,MORE) if rest else PACKS[kind]
        usd=min(maximum,round(budget["left"]-(.02 if rest else .10),2))
        log(f"Apify 2: доступно ${budget['left']:.2f}, потолок запуска ${max(0,usd):.2f}")
        if usd<.10:return {"budget_stop":True}
        terms=[f"{place} Antalya {term}" for term in terms for place in CITIES]
        rows=paid.actor(paid.PLACES,dict(searchStringsArray=terms,maxCrawledPlacesPerSearch=limit,
              countryCode="tr",language="tr",maxReviews=0),usd,minutes=25 if rest else 10,partial=True,
              fields=FIELDS)
        stats=ingest(db,rows)
        log("Google Maps: "+str(stats))
        log(f"Apify 2: использовано за месяц ${paid.budget()['spent']:.2f}")
        return stats
    finally:
        paid.district_token.reset(context)


SKIP_OSM = {"place_of_worship","atm","parking","drinking_water","toilets","police","townhall","school","bank","post_office","fire_station","library",
            "bus_station","taxi","courthouse","community_centre","grave_yard","shelter","fountain","public_building","social_facility","bench",
            "attraction","information","viewpoint","artwork","picnic_site","museum","park","playground","pitch","nature_reserve","monitoring_station",
            "government","political_party","ngo","diplomatic","kindergarten_public","charging_station","waste_basket","recycling"}

def osm(db,log):
    """Бесплатно: места с телефоном или сайтом на открытой карте. © OpenStreetMap contributors, ODbL."""
    import httpx
    from .collectors import tr_maps
    total=Counter()
    for city in CITIES:
        q=('[out:json][timeout:40];area["admin_level"="6"]["name"="'+city+'"]->.a;nwr(area.a)["name"]'
           '[~"^(phone|contact:phone|contact:mobile|mobile|website|contact:website)$"~"."];out tags;')
        for turn,api in enumerate(tr_maps.OVERPASS*3):     # карта часто занята: ждём и пробуем снова
            time.sleep(min(turn*6,20))
            try:
                r=httpx.post(api,data={"data":q},headers={"User-Agent":"OptimusResearch"},timeout=50)
                r.raise_for_status()
                rows=[]
                for e in r.json()["elements"]:
                    t=e["tags"]
                    kinds=[t[k] for k in ("tourism","shop","office","craft","industrial","healthcare","leisure","amenity","company") if t.get(k)]
                    if not kinds or set(kinds)&SKIP_OSM:continue
                    tel=next((t[k] for k in ("phone","contact:phone","mobile","contact:mobile") if t.get(k)),"").split(";")[0]
                    ref=f"{e['type']}/{e['id']}"
                    if not phone(tel) and not domain_of(t.get("website") or t.get("contact:website")):continue
                    rows.append(dict(placeId="osm:"+ref,osm="https://www.openstreetmap.org/"+ref,title=t["name"],city=city,address=city+" Antalya",
                                     phone=tel,website=t.get("website") or t.get("contact:website"),categoryName=kinds[0].replace("_"," ")))
                stats=ingest(db,rows)
                log(f"OSM {city}: {stats}")
                total.update({k:v for k,v in stats.items()})
                break
            except httpx.HTTPError as x:
                log(f"OSM {city}: {type(x).__name__}")
    return dict(total)


def sites(db,log):
    """Бесплатно: сайты найденных компаний. Почта, телефоны, число сотрудников, приём заявок вручную, свежие вакансии."""
    from concurrent.futures import ThreadPoolExecutor
    from . import regional
    from .collectors.common import add_signal
    todo=[]
    for c in db.scalars(select(Company).where(Company.campaign.in_(["tr_"+t.lower() for t in CITIES]),Company.status.in_(campaigns.NOT_STARTED))):
        d=campaigns.data(c)
        if c.archived_at or c.domain.endswith(".unresolved") or d.get("site_checked") or any(c.domain in (x.get("source") or "") for x in d.get("contacts") or []):
            continue
        todo.append((c.id,c.domain,c.name,c.campaign[3:].title()))
    log(f"Сайтов к проверке: {len(todo)}")
    db.commit()
    def look(job):
        try:return regional.inspect_site(job[3],job[1],(job[2],None,None,None))
        except Exception as x:return "error "+type(x).__name__
    stats=Counter()
    with ThreadPoolExecutor(4) as pool:
        for n,(job,res) in enumerate(zip(todo,pool.map(look,todo)),1):
            c=db.get(Company,job[0])
            if not c or c.status not in campaigns.NOT_STARTED:continue
            data=dict(campaigns.data(c));data["site_checked"]=str(utcnow().date())
            if isinstance(res,str):
                stats[res]+=1
                if res=="risk":log(f"{job[1]}: на сайте слова о банкротстве или ставках, посмотрите")
            else:
                camp,signals=res
                have={(x.get("kind"),phone(x.get("value")) or x.get("value")) for x in data.get("contacts") or []}
                extra=[x for k,x in {(x["kind"],phone(x["value"]) or x["value"]):x for x in reversed(camp["contacts"])}.items() if k not in have][::-1]
                data["contacts"]=(data.get("contacts") or [])+extra
                if extra:
                    stats["contacts"]+=1
                    ck=dict(data.get("checks") or {})
                    if ck.get("contact") in (None,"none"):ck["contact"]="generic"
                    data["checks"]=ck
                if (camp.get("scale_level") or 0)>(data.get("scale_level") or 0):
                    data.update(scale_level=camp["scale_level"],scale_source=camp["scale_source"]);stats["scale"]+=1
                for k in ("size","size_mid","size_url","size_estimate","size_method"):
                    if camp.get(k) and not data.get(k):data[k]=camp[k]
                if camp.get("size_mid") or camp.get("size_estimate"):stats["size"]+=1
                for kind,url,quote,when in signals:
                    if add_signal(db,c,kind,campaigns.SIGNAL_LABELS[kind],dict(verified=True,source_kind="origin",quote=quote),url,.5,when):stats["signals"]+=1
                stats["read"]+=1
            c.audit={**(c.audit or {}),"camp":data}
            db.flush();db.refresh(c,["signals"])
            campaigns.apply(c)
            db.commit()
            if n%40==0:log(f"{n} из {len(todo)}: {dict(stats)}")
    log(f"Сайты: {dict(stats)}")
    return dict(stats)


def _second(fn):
    """Выполнить на втором ключе Apify."""
    key=os.environ.get("APIFY_TOKEN_2","").strip()
    if not key:raise paid.ApifyError("APIFY_TOKEN_2 отсутствует")
    context=paid.district_token.set(key)
    try:return fn()
    finally:paid.district_token.reset(context)

def reread(db,log):
    """Бесплатно: перечитать места, за которые уже заплатили. Apify хранит их неделю."""
    def read():
        out={}
        for run in paid._call("GET",f"/acts/{paid.PLACES}/runs",params={"desc":1,"limit":50})["data"]["items"]:
            for r in paid._call("GET",f"/datasets/{run['defaultDatasetId']}/items",params={"clean":"true","limit":5000,"fields":FIELDS}):
                if r.get("placeId"):out.setdefault(r["placeId"],r)
        return out
    rows=_second(read)
    fill=Counter(k for r in rows.values() for k,v in r.items() if v not in (None,"",[],{},False))
    log(f"Мест в архиве Apify: {len(rows)}. Заполнено: {dict(fill)}")
    n=0
    for c in db.scalars(select(Company).where(Company.campaign.in_(["tr_"+t.lower() for t in CITIES]))):
        data=dict(campaigns.data(c))
        r=rows.get(((data.get("facts") or {}).get("reviews") or {}).get("place"))
        if not r:continue
        data["maps"]=extra(r)
        data.setdefault("google_category",r.get("categoryName"))
        c.audit={**(c.audit or {}),"camp":data}
        campaigns.apply(c);n+=1
        if n%200==0:db.commit()
    db.commit()
    log(f"Дополнено лидов: {n}")
    return {"places":len(rows),"leads":n,"topics":retopic(db,log)}

def retopic(db,log):
    """Бесплатно: темы жалоб по отзывам, которые уже лежат в заметках. Нужно, когда меняются правила."""
    from .models import LeadNote
    texts={}
    for cid,text,ru in db.execute(select(LeadNote.company_id,LeadNote.text,LeadNote.ru).join(Company,Company.id==LeadNote.company_id)
                                  .where(Company.campaign.in_(["tr_"+t.lower() for t in CITIES]),LeadNote.source.like("Google%"),LeadNote.hidden_at.is_(None))):
        texts.setdefault(cid,[]).append(f"{text} . {ru or ''}")
    st=Counter(texts=sum(map(len,texts.values())),leads=len(texts))
    for cid,rows in texts.items():
        c=db.get(Company,cid);data=dict(campaigns.data(c));facts=dict(data.get("facts") or {});old=dict(facts.get("reviews") or {})
        about=Counter(k for t in rows for k in {*paid.topics(t),*paid.also(t)})
        old["about"]=dict(about);facts["reviews"]=old;data["facts"]=facts
        c.audit={**(c.audit or {}),"camp":data}
        campaigns.apply(c)
        for k in about:st[k]+=1
    db.commit()
    log(f"Темы жалоб: {dict(st)}")
    return dict(st)

def complaints(db,log,limit=60,each=8):
    """Платно, копейки: самые низкие отзывы только у тех, где недовольных заметно и бизнес крупный."""
    def work(keep=.03,name="Apify 2"):
        left=paid.budget()["left"]
        usd=round(min(left-keep,.35),2)
        size=min(limit,int(usd/(.0006*each)))
        log(f"{name}: осталось ${left:.2f}, хватит на {max(0,size)} компаний")
        if size<3:return {"budget_stop":True}
        pool=[]
        for c in db.scalars(select(Company).where(Company.campaign.in_(["tr_"+t.lower() for t in CITIES]),Company.status.in_(campaigns.NOT_STARTED))):
            d=campaigns.data(c);r=(d.get("facts") or {}).get("reviews") or {};dist=(d.get("maps") or {}).get("dist") or []
            if r.get("place") and not r.get("paid_at") and sum(dist[:2])>=8:pool.append((c.score or 0,sum(dist[:2]),c.id,r,dist))
        pool.sort(key=lambda x:(-x[0],-x[1]))
        pick={x[3]["place"]:x for x in pool[:size]}
        log(f"Подходит {len(pool)}, берём {len(pick)}")
        if not pick:return {"asked":0}
        db.commit()
        got={}
        rows=paid.actor(paid.REVIEWS,{"placeIds":list(pick),"maxReviews":each,"reviewsSort":"lowestRanking","language":"ru","reviewsStartDate":"12 months",
             "reviewsOrigin":"google","personalData":True},usd,minutes=8,fields="placeId,publishedAtDate,stars,text,textTranslated,reviewUrl",partial=True)
        year=str(utcnow().date().replace(year=utcnow().year-1))
        for r in rows:
            if r.get("placeId") in pick and (r.get("publishedAtDate") or "")[:10]>=year:got.setdefault(r["placeId"],[]).append(r)
        st=Counter(asked=len(pick),reviews=len(rows),fresh=sum(map(len,got.values())))
        for place,(_,_,cid,old,dist) in pick.items():
            found=paid.summary([{"at":r["publishedAtDate"][:10],"text":r.get("text") or "","ru":r.get("textTranslated"),"stars":r.get("stars") or 5,
                                 "url":r.get("reviewUrl")} for r in got.get(place,[])],old.get("url"))
            n=sum(dist)                                       # брали только худшие: общую картину считаем по всем оценкам
            found.update(n=n,pos=dist[3]+dist[4],neg=dist[0]+dist[1],avg=round(sum((i+1)*x for i,x in enumerate(dist))/n,1))
            paid.save(db,cid,{"reviews":{**{k:old[k] for k in ("place","url","review_count","google_rating","count_source","count_date") if k in old},**found}})
            st["with_ops"]+=any((found.get("about") or {}).get(k) for k in paid.TOPICS)
            st["signal"]+=bool(found["v"])
        log(f"Отзывы: {dict(st)}")
        log(f"{name}: использовано за месяц ${paid.budget()['spent']:.2f}")
        return dict(st)
    got=_second(work)
    return work(paid.KEEP,"Apify 1") if got.get("budget_stop") and paid.ready() else got      # второй пуст: остаток первого, запас не трогаем
