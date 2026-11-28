"""Сигнал «нанимают разработчиков» с досок удалённой работы (бесплатно): RemoteOK API, Remotive API,
We Work Remotely RSS. Удалённые вакансии по React Native / React / Node — частый признак, что команде
не хватает рук и она открыта к внешним разработчикам. Ссылка на отклик часто ведёт на job-борд компании
(Greenhouse, Lever…) — так находим и сам борд."""
import re
import xml.etree.ElementTree as ET

from sqlalchemy.orm import Session

from ..utils import domain_from_url
from .common import add_signal, http_client, upsert_company
from .jobs import DEV_RE, EXCLUDE_RE, STACK_RE

# Стартап — подходит; корпорация или кадровое агентство / маркетплейс разработчиков — нет
STARTUP_RE = re.compile(r"\b(seed|series a|series b|pre-seed|early[- ]stage|startup|start-up|founding engineer|"
                        r"small team|backed by|y combinator|yc [sw]\d\d)\b", re.I)
BIG_RE = re.compile(r"\b(fortune 500|publicly traded|nyse|nasdaq|\d{2},\d{3}\+? employees|thousands of employees|"
                    r"global leader|enterprise customers worldwide)\b", re.I)
STAFFING_RE = re.compile(r"(staffing|recruit|talent|toptal|turing|andela|crossover|lemon|arc\.dev|upwork|"
                         r"jobs|hiring|outsourc|consult)", re.I)

JOB_SITES = ("remoteok.com", "remotive.com", "weworkremotely.com", "greenhouse.io", "lever.co", "ashbyhq.com",
             "workable.com", "smartrecruiters.com", "recruitee.com", "bamboohr.com", "linkedin.com", "indeed.com",
             "wellfound.com", "angel.co", "breezy.hr", "jobs.", "careers.")


def _remoteok(client) -> list[dict]:
    out = []
    for tag in ("react-native", "react", "node", "full-stack", "mobile"):
        try:
            data = client.get(f"https://remoteok.com/api?tag={tag}").json()
        except Exception:
            continue
        for j in data[1:] if isinstance(data, list) else []:
            out.append({"company": j.get("company"), "title": j.get("position"), "apply": j.get("apply_url"),
                        "url": j.get("url"), "posted": j.get("date"), "board": "RemoteOK",
                        "text": (j.get("description") or "")[:4000]})
    return out


def _remotive(client) -> list[dict]:
    try:
        data = client.get("https://remotive.com/api/remote-jobs", params={"category": "software-dev",
                                                                          "limit": 200}).json()
    except Exception:
        return []
    return [{"company": j.get("company_name"), "title": j.get("title"), "apply": None, "url": j.get("url"),
             "posted": j.get("publication_date"), "board": "Remotive", "text": (j.get("description") or "")[:4000]}
            for j in data.get("jobs", [])]


def _wwr(client) -> list[dict]:
    out = []
    for cat in ("remote-full-stack-programming-jobs", "remote-front-end-programming-jobs",
                "remote-back-end-programming-jobs"):
        try:
            root = ET.fromstring(client.get(f"https://weworkremotely.com/categories/{cat}.rss").content)
        except Exception:
            continue
        for it in root.iter("item"):
            title = it.findtext("title") or ""
            company, _, position = title.partition(":")
            out.append({"company": company.strip(), "title": position.strip(), "apply": None,
                        "url": it.findtext("link"), "posted": it.findtext("pubDate"), "board": "We Work Remotely",
                        "text": (it.findtext("description") or "")[:4000]})
    return out


def collect(db: Session, log, limit_companies: int = 25) -> dict:
    from ..enrich import ATS_RE
    from .funding import find_domain
    stats = {"jobs": 0, "companies": 0, "signals": 0, "no_domain": 0}
    with http_client(timeout=25) as client:
        jobs = _remoteok(client) + _remotive(client) + _wwr(client)
    by_company: dict[str, list[dict]] = {}
    for j in jobs:
        name = (j.get("company") or "").strip()
        if not name or not j.get("title") or not DEV_RE.search(j["title"]) or EXCLUDE_RE.search(j["title"]):
            continue
        by_company.setdefault(name, []).append(j)
    stats["jobs"] = sum(len(v) for v in by_company.values())
    # Сначала компании, которые ищут наш стек, и те, у кого несколько вакансий
    ranked = sorted(by_company.items(), key=lambda kv: (-sum(bool(STACK_RE.search(j["title"])) for j in kv[1]),
                                                        -len(kv[1])))
    taken = 0
    for name, items in ranked:
        if taken >= limit_companies:
            break
        text = " ".join(j.get("text") or "" for j in items)
        if STAFFING_RE.search(name) or BIG_RE.search(text) or not STARTUP_RE.search(text):
            continue
        taken += 1
        apply = next((j["apply"] for j in items if j.get("apply")), None)
        ats = None
        domain = None
        if apply:
            for kind, rx in ATS_RE.items():
                m = rx.search(apply)
                if m:
                    ats = {"ats": kind, "token": m.group(1).strip("/").split("/")[0], "source": "job board"}
                    break
            d = domain_from_url(apply)
            if d and not any(x in d for x in JOB_SITES):
                domain = d
        if not domain:
            domain, _ = find_domain(name)
        if not domain:
            stats["no_domain"] += 1
            continue
        company = upsert_company(db, domain, name, None, "remote_jobs")
        if company is None:
            continue
        if ats and not (company.audit or {}).get("ats"):
            company.audit = {**(company.audit or {}), "ats": ats}
        stack = sum(1 for j in items if STACK_RE.search(j["title"]))
        title = f"{len(items)} удалённых вакансий разработчиков" + (f", {stack} по нашему стеку" if stack else "") + \
            f" ({', '.join(sorted({j['board'] for j in items}))})"
        sig = add_signal(db, company, "hiring_devs", title,
                         {"jobs": [{"title": j["title"], "url": j["url"], "board": j["board"]} for j in items[:10]],
                          "total_dev_jobs": len(items), "stack_match": stack, "remote": True},
                         items[0]["url"], min(1.0, 0.4 + 0.05 * len(items) + (0.15 if stack else 0)))
        stats["companies"] += 1
        stats["signals"] += 1 if sig else 0
        db.commit()
    log(f"Удалённые вакансии: {stats['jobs']} вакансий, компаний {stats['companies']}, новых сигналов "
        f"{stats['signals']}, сайт не нашли {stats['no_domain']}")
    return stats

