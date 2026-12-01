"""AI-слой на Claude: бриф по компании, письмо, проверка письма, разбор ответов.

Без ключа ANTHROPIC_API_KEY (или при AI_ENABLED=false) работают простые шаблоны,
чтобы прототип можно было прогнать бесплатно.
"""
import json
import re

from . import niches
from .config import BASE_DIR, settings

_client = None


class AIError(Exception):
    pass


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic()
    return _client


# Учёт расхода: цены $ за 1M токенов (вход, выход) — для оценки стоимости прогонов
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}
usage: dict[str, list[int]] = {}


def _track(model: str, resp) -> None:
    u = getattr(resp, "usage", None)
    if u is None:
        return
    rec = usage.setdefault(model, [0, 0, 0])
    rec[0] += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
    rec[1] += u.output_tokens or 0
    rec[2] += 1


def cost_report() -> tuple[float, list[str]]:
    total, lines = 0.0, []
    for model, (inp, out, calls) in usage.items():
        pin, pout = PRICES.get(model, (4.0, 20.0))
        c = inp / 1e6 * pin + out / 1e6 * pout
        total += c
        lines.append(f"{model}: {calls} вызовов, вход {inp:,} / выход {out:,} токенов ≈ ${c:.2f}")
    return total, lines


def _call(model: str, system: str, prompt: str, max_tokens: int = 8000, effort: str | None = None,
          images: list[dict] | None = None) -> str:
    content = [*images, {"type": "text", "text": prompt}] if images else prompt
    kwargs = dict(model=model, max_tokens=max_tokens, system=system,
                  messages=[{"role": "user", "content": content}])
    if effort:
        kwargs["output_config"] = {"effort": effort}
    client = _get_client()
    if model.startswith(("claude-opus", "claude-sonnet", "claude-fable")):
        # Серверный фолбэк на другую модель, если основная откажет по политике безопасности
        try:
            resp = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                               fallbacks="default", **kwargs)
        except TypeError:  # старая версия SDK без параметра fallbacks
            resp = client.messages.create(**kwargs)
    else:
        resp = client.messages.create(**kwargs)
    _track(model, resp)
    if resp.stop_reason == "refusal":
        raise AIError("Модель отказалась отвечать")
    text = "".join(b.text for b in resp.content if b.type == "text")
    if not text:
        raise AIError(f"Пустой ответ (stop_reason={resp.stop_reason})")
    return text


def _json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise AIError("В ответе нет JSON")
    return json.loads(m.group(0))


def load_profile() -> tuple[str, list[dict]]:
    icp = (BASE_DIR / "profile" / "icp.md").read_text(encoding="utf-8")
    cases = json.loads((BASE_DIR / "profile" / "cases.json").read_text(encoding="utf-8"))
    return icp, cases


def _signals_text(company) -> str:
    lines = []
    for s in company.signals:
        d = dict(s.detail or {})
        reviews = d.pop("low_reviews", None)
        jobs = d.pop("jobs", None)
        lines.append(f"- [{s.type}] {s.title} (source: {s.evidence_url})")
        if jobs:
            lines.append("  open roles: " + "; ".join(j["title"] for j in jobs[:10]))
        if reviews:
            for r in reviews[:8]:
                lines.append(f"  review {r['rating']}★: {r['title']} — {r['text'][:300]}")
    return "\n".join(lines) or "(no signals)"


def _tools_text(company) -> str:
    a = company.audit or {}
    lines = []
    if a.get("platform"):
        lines.append(f"- website platform: {a['platform']}")
    if a.get("booking_tools"):
        lines.append(f"- online booking / scheduling: {', '.join(a['booking_tools'])}")
    if a.get("ats"):
        lines.append(f"- careers page on {a['ats'].get('ats')}")
    for app in (a.get("app_links") or [])[:3]:
        lines.append(f"- links to their mobile app: {app}")
    loc = a.get("local") or {}
    if (loc.get("locations") or 1) > 1:
        lines.append(f"- {loc['locations']} locations found on the map")
    return "\n".join(lines) or "(nothing detected)"


# ---------------------------------------------------------------- analyze

ANALYZE_SYSTEM = (
    "You are a B2B research analyst for a software development agency (custom software, websites, mobile "
    "apps). Use ONLY the facts provided in the prompt; never invent facts, numbers or names. "
    "Answer with a single JSON object and nothing else."
)


def analyze_company(company) -> dict:
    icp, cases = load_profile()
    if not settings.ai_enabled:
        return _fallback_analyze(company, cases)
    cases_txt = "\n".join(f"- id={c['id']}: {c['title']} | {c.get('industry')} | {c.get('stack')} | "
                          f"{c.get('result')}" for c in cases)
    prompt = f"""Our ideal customer profile:
{icp}

Our case studies:
{cases_txt}

Company: {company.name} ({company.domain}), country: {company.country or 'unknown'}
Detected signals:
{_signals_text(company)}

Detected on their website (tools they already use — do NOT claim something is missing if a tool covers it):
{_tools_text(company)}

Niches to choose from:
{niches.prompt_list()}

Website text (truncated):
{(company.page_text or '')[:8000]}

Return JSON with keys:
"fit": integer 0-100 (how well the company matches our ICP),
"fit_reason": one sentence in Russian,
"disqualify": true if it is a software/dev agency (competitor), a 1000+ employee enterprise, a government body, or clearly not a buyer,
"disqualify_reason": short Russian text or null,
"country": ISO-3166 alpha-2 code of the company's main market if clear from the facts, else null,
"industry": short English text,
"size_guess": one of "1-10","11-50","51-200","201-1000","1000+","unknown",
"summary": 1-2 sentences in Russian about what the company does,
"pains": up to 3 likely problems in Russian, grounded in the signals,
"hooks": up to 3 objects {{"fact": English sentence stating a concrete verifiable observation, "source": URL from the signals or website}},
"top_complaints": up to 3 short English phrases summarising the app reviews (empty list if none),
"best_case_id": id of the most relevant case study or null,
"owner_name": full name of the owner / founder / director / principal if the website states it, else null,
"brand_name": the short name customers know the business by (e.g. "Ascension Fitness", not "Ascension Studio LLC (MT)"),
"website_score": integer 0-100, how modern and effective their website looks from the text (booking, clarity, content freshness); null if no website text,
"website_problems": up to 3 concrete problems with their website in Russian (missing online booking, outdated content, no prices, etc.), grounded in the text,
"recommended_offer": short Russian text,
"niche": one niche id from the list above that best describes the company
"""
    try:
        return _json(_call(settings.model_fast, ANALYZE_SYSTEM, prompt, max_tokens=8000))
    except Exception as exc:
        data = _fallback_analyze(company, cases)
        data["ai_error"] = str(exc)[:300]
        return data


def _fallback_analyze(company, cases) -> dict:
    hooks = [{"fact": s.title, "source": s.evidence_url} for s in company.signals[:3]]
    complaints = []
    for s in company.signals:
        for r in (s.detail or {}).get("low_reviews", [])[:3]:
            complaints.append(r["title"])
    return {
        "fit": 60 if company.signals else 40,
        "fit_reason": "Оценка без AI: есть сигналы, нужна ручная проверка." if company.signals else "Нет сигналов.",
        "disqualify": False, "disqualify_reason": None, "country": None,
        "industry": None, "size_guess": "unknown",
        "summary": f"{company.name} ({company.domain}). Бриф без AI — включите ANTHROPIC_API_KEY.",
        "pains": [s.title for s in company.signals[:3]], "hooks": hooks,
        "top_complaints": complaints[:3],
        "best_case_id": cases[0]["id"] if cases else None,
        "recommended_offer": "Аудит и доработка продукта",
    }


# ---------------------------------------------------------------- write

WRITE_SYSTEM = (
    "You write the FIRST cold email from a founder of a small software studio to another founder or owner. It must "
    "read like a short, human note from a curious peer, not a sales email. Rules: plain text; body at most 200 "
    "characters after the greeting line; no links; "
    "NO pitch: do not describe our services, do not offer anything (no audit, review, call, proposal, case study, "
    "help); no flattery; never 'I hope this finds you well'; never 'congrats on raising'. Open with one concrete, "
    "verifiable observation taken ONLY from the provided hooks, then ask ONE genuine, easy-to-answer question about "
    "a specific part of their product (feature, flow, platform choice) - a hook they want to answer. Never "
    "introduce yourself or write your name. Casual, conversational tone, contractions "
    "are fine. End with that question. No signature. Answer with a single JSON object and nothing else."
)


def write_email(company, contact, brief: dict, case: dict | None, tier: str,
                feedback: list[str] | None = None, angle: str | None = None) -> dict:
    if not settings.ai_enabled:
        return _fallback_email(company, brief, case)
    model = settings.model_smart if tier == "A" else settings.model_write
    owner = (brief.get("owner_name") or "").split()
    greeting = "Hi,"  # к человеку по имени не обращаемся
    fix = ("A reviewer rejected the previous draft for these reasons, fix all of them: " + "; ".join(feedback)) \
        if feedback else ""
    prompt = f"""Company: {company.name} ({company.domain}), country {company.country}
Summary: {brief.get('summary')}
Hooks (facts you may use): {json.dumps(brief.get('hooks', []), ensure_ascii=False)}
App review complaints: {json.dumps(brief.get('top_complaints', []), ensure_ascii=False)}
Likely pains: {json.dumps(brief.get('pains', []), ensure_ascii=False)}
Never mention any company, agency or studio of the sender. Do not introduce yourself or write any name of the sender.
Start the email with: "{greeting}"
{_angle_text(angle)}
{_reengage_text(company)}
{fix}
Return JSON: {{"subject": "lowercase, 2-5 words, about their product or the question, no clickbait", "body": "email body"}}"""
    try:
        data = _json(_call(model, WRITE_SYSTEM + ' ' + HUMAN_STYLE, prompt, max_tokens=8000))
        data["model"] = model
        return data
    except Exception as exc:
        data = _fallback_email(company, brief, case)
        data["ai_error"] = str(exc)[:300]
        return data


def _angle_text(angle: str | None) -> str:
    from .experiments import ANGLES
    a = ANGLES.get(angle or "")
    return f"Angle for this email: {a['prompt']}" if a else ""


def _reengage_text(company) -> str:
    if not (company.audit or {}).get("reengage"):
        return ""
    return ("We emailed this company months ago and got no reply. Do not mention that email. Write a fresh, "
            "different note built on the newest signal only.")


def _fallback_email(company, brief: dict, case: dict | None) -> dict:
    hook = (brief.get("hooks") or [{"fact": "we looked at your product"}])[0]["fact"]
    case_line = ""
    if case:
        case_line = f"\n\nWe recently built something similar: {case['title']}" + (
            f" — {case['result']}." if case.get("result") else ".")
    body = ("Hi,\n\n"
            f"Noticed this while researching {company.domain}: {hook}.{case_line}\n\n"
            "We put together a short breakdown of what we'd fix first. Want me to send it over?")
    return {"subject": f"quick note on {company.domain}", "body": body, "model": "template"}


# ---------------------------------------------------------------- judge

JUDGE_SYSTEM = (
    "You are a strict reviewer of cold emails. Check the email against the facts. Flag and lower the score for: "
    "any claim not supported by the facts; generic compliments or flattery; 'congrats on raising/funding'; "
    "surveillance-level personal detail; spammy words; any link or attachment; body over 80 words; a paragraph "
    "that pitches our services instead of talking about them; pushy meeting "
    "asks; a greeting that uses a legal entity name (LLC, Inc, Ltd) instead of a person or brand. For a FIRST email "
    "(no follow-up context given) any description of the sender's services or any offer (audit, review, call, "
    "proposal, case study, help) is a serious issue: it must be only an observation and a curious question. "
    "Mentioning the sender's company name or services in a first email or follow-up is also a serious issue. "
    "Answer with a single JSON object and nothing else."
)


def judge(email: dict, brief: dict, case: dict | None = None, followup_of: str | None = None,
          step: int | None = None) -> dict:
    words = len(email.get("body", "").split())
    if not settings.ai_enabled:
        issues = []
        if words > 120:
            issues.append(f"Слишком длинно: {words} слов")
        if "http" in email.get("body", ""):
            issues.append("Ссылка в первом письме")
        score = 80 - 15 * len(issues)
        return {"score": score, "pass": score >= settings.judge_threshold,
                "issues": issues or ["Проверено простыми правилами (без AI)"]}
    icp, _ = load_profile()
    facts = {"brand": brief.get("brand_name"), "hooks": brief.get("hooks"), "summary": brief.get("summary"),
             "complaints": brief.get("top_complaints"), "pains": brief.get("pains")}
    prompt = f"""Facts about the prospect: {json.dumps(facts, ensure_ascii=False)}
Facts about us, the sender (claims about our services and this case study are allowed):
{icp[:2500]}
Case study we may mention: {json.dumps(case, ensure_ascii=False) if case else 'none'}
{_followup_context(followup_of, step)}
Email subject: {email.get('subject')}
Email body:
{email.get('body')}

Return JSON: {{"score": integer 0-100, "pass": boolean, "issues": [short issues in Russian]}}"""
    try:
        return _json(_call(settings.model_fast, JUDGE_SYSTEM, prompt, max_tokens=4000))
    except Exception as exc:
        return {"score": 0, "pass": False, "issues": [f"Проверка не выполнена: {exc}"[:300]]}


def _followup_context(first_body: str | None, step: int | None) -> str:
    if not first_body:
        return ""
    return (f"Context: this is follow-up #{step or 2}, sent as a reply in the same thread after our first email "
            "below got no answer. A 'Re:' subject, no greeting, no introduction of the sender and no pitch are "
            "EXPECTED here and must not be flagged. Judge only: facts match the prospect facts, it adds something "
            "new compared with the first email, no flattery, no guilt-tripping, no pushy ask, at most 60 words, "
            "no invented time, effort or cost estimates.\nOur first email:\n" + first_body[:1200])


HUMAN_STYLE = (
    "Always write in English, even when the facts are in another language. "
    "Write like a real person typing a quick message on their phone, not like AI or marketing: plain simple words, "
    "contractions, short sentences, one thought. Never use em dashes or en dashes, semicolons, bullet points, "
    "emojis, hashtags, exclamation marks, quotes around phrases, or words like 'noticed', 'came across', "
    "'curious', 'quick question', 'I hope', 'reaching out', 'leverage', 'streamline', 'game-changer', 'seamless'. "
    "No sales: never describe our services, never name our company, never offer anything or ask for a call. "
    "Never introduce yourself and never write the sender's name: no 'Roman here', 'I'm Roman', 'this is Roman', 'my name is', no signature, no sign-off. "
    "Never address the recipient by name: start with just 'Hi,' (no 'Hi Marc,', no 'Hi <brand> team,'). "
    "Never add opt-out or softener phrases: no 'no worries if not', 'no worries', 'no pressure', 'if this isn't "
    "relevant', 'feel free to ignore', 'totally fine if not'. End with the question. "
    "Frame every message as ONE of two honest questions, preferring (a): (a) a PRODUCT question, like a fellow founder or product "
    "person asking about a specific feature, design decision, roadmap or how something in their app or site works "
    "and why; or (b) a PARTNER question, like someone exploring a possible partnership: do they build it in-house "
    "or with partners, who looks after their app, site or tech, are they open to outside help on something "
    "specific from the facts. Never pretend to be a customer, patient, client or buyer, never say you want to buy, "
    "book, sign up or try their service, and never invent a personal need (no 'my dog', 'I'm looking for a "
    "dentist'). One concrete fact from the given facts plus that one easy question. The question must be about "
    "THEIR product specifically (a named feature, flow, screen, integration, pricing model, platform choice or "
    "trade-off visible in the facts), so it could not be sent to any other company unchanged. Never generic "
    "questions like 'how do you handle development' or 'how is business going'."
)


def humanize(text: str, limit: int = 200) -> str:
    """Убирает типичные «следы AI» и держит длину до limit символов."""
    import re as _re
    t = (text or "").strip().strip('"').strip()
    t = t.replace("\u2014", ", ").replace("\u2013", "-").replace(" , ", ", ").replace(",,", ",")
    t = t.replace("\u201c", "").replace("\u201d", "").replace("\u2019", "'").replace("\u2018", "'")
    t = _re.sub(r"[ \t]+", " ", t).replace(" ,", ",").strip()
    t = _re.sub(r"^([Hh]i|[Hh]ey|[Hh]ello)\s+[A-Z][\w'.-]*(\s+[A-Z][\w'.-]*)?(\s+team)?\s*([,!])", lambda m: m.group(1) + m.group(4), t)
    t = _re.sub(r"[,.]?\s*(and\s+)?(it'?s\s+)?(totally\s+fine|no\s+worries|no\s+pressure)(\s+(at\s+all|if\s+not|either\s+way))?[.!]*\s*$",
                "", t, flags=_re.I).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    for mark in ("? ", "?", ". "):
        i = cut.rfind(mark)
        if i > limit * 0.5:
            return cut[:i + 1].strip()
    return cut.rsplit(" ", 1)[0].rstrip(",") + "?"


CHANNEL_SYSTEM = (
    "You write first-touch messages from a founder to another founder or small-business owner, one per channel. "
    "Ask a different product question in each channel; at most one channel may use the partner frame. "
    "The email must ask a relevant product question. "
    "Each message is ONE short hooky question, like a text a real person sends from their phone: ideally 60-110 "
    "characters, never over 140 including 'Hi,'. At most a few words of context before the question. No setup "
    "sentence, no explaining why you ask, no compliments. Good: 'Hi, is the map on your home screen live, or does "
    "it refresh when you open it?' Bad: long two-sentence messages that describe their site back to them. "
    "Make them different per channel: WhatsApp and Telegram are the most casual; LinkedIn and X peer to peer; "
    "email can be the same length. Start with just 'Hi,' and never address the person by name. Do not introduce "
    "yourself. End with the question itself, nothing after it. "
    "For email also write 3 different subject lines: lowercase, 2-5 words, about their product or the question "
    "(e.g. 'offline mode in <app>', '<feature> question'), no clickbait, no 'quick question', no company of ours. "
)


def channel_followups(company, brief: dict, kinds: list[str], previous: dict) -> dict:
    """Второе касание в тех же каналах: другой вопрос, короче, без повтора первого сообщения."""
    me = settings.sender_name.split()[0]
    facts = {"company": brief.get("brand_name") or company.name, "owner": brief.get("owner_name"),
             "hooks": brief.get("hooks"), "website_problems": brief.get("website_problems"),
             "signals": [s.title for s in company.signals][:4]}
    prompt = f"""Facts (use only these): {json.dumps(facts, ensure_ascii=False)[:2000]}
Our first messages (no reply in a week, do not repeat them): {json.dumps(previous, ensure_ascii=False)[:1500]}
Channels: {', '.join(kinds)}
Write a short second touch per channel: a light nudge plus a DIFFERENT easy question (product or partner frame).
Max 160 characters each. Return JSON with one key per channel."""
    if not settings.ai_enabled:
        return {k: humanize("Hi again. Did my last note make sense, or is someone else better to ask?") for k in kinds}
    try:
        data = _json(_call(settings.model_write, CHANNEL_SYSTEM + HUMAN_STYLE, prompt, max_tokens=3000))
    except Exception as exc:
        return {"ai_error": str(exc)[:200]}
    return {k: humanize(str(data.get(k) or ""), 160) for k in kinds if data.get(k)}


SHOT_HINT = ("A screenshot of their product is attached ({label}). If something specific and interesting is "
             "visible on it (a screen, feature, button, flow, label, layout choice), ask about THAT in the most "
             "natural way, as someone who just opened their app or site. Do not say 'in your screenshot'. "
             "If nothing useful is visible, ignore the image.")


def channel_messages(company, brief: dict, kinds: list[str], image: dict | None = None,
                     shot_label: str | None = None) -> dict:
    """Короткие крючки под каждый доступный канал: {канал: текст, 'email_subject': тема}.
    image — скриншот приложения или сайта (блок картинки для Claude): вопрос по тому, что на нём видно."""
    name = brief.get("brand_name") or company.name
    owner = (brief.get("owner_name") or "").split()
    me = settings.sender_name.split()[0]
    if not settings.ai_enabled:
        hi = "Hi,"
        base = f"{hi} saw {name} online. How do new clients usually book with you, online or by phone?"
        subs = [f"{name.lower()} bookings", f"question about {name.lower()}", "online booking"]
        return {k: humanize(base) for k in kinds} | {"email_subject": subs[0], "email_subjects": subs}
    facts = {"company": name, "owner": brief.get("owner_name"), "summary": brief.get("summary"),
             "hooks": brief.get("hooks"), "website_problems": brief.get("website_problems"),
             "signals": [s.title for s in company.signals][:4]}
    prompt = f"""Facts (use only these): {json.dumps(facts, ensure_ascii=False)[:2500]}
Channels: {', '.join(kinds)}
{SHOT_HINT.format(label=shot_label or 'app or website') if image else ''}
Return JSON with one key per channel (exact channel names) holding the message text, plus "email_subjects" (list of 3 strings) if email is listed{', plus "shot_used": true or false (did any question use what is visible on the screenshot)' if image else ''}."""
    try:
        data = _json(_call(settings.model_write, CHANNEL_SYSTEM + HUMAN_STYLE, prompt, max_tokens=4000,
                           images=[image] if image else None))
    except Exception as exc:
        return {"ai_error": str(exc)[:200]}
    out = {k: humanize(str(data.get(k) or ""), 150) for k in kinds if data.get(k)}
    if image:
        out["shot_used"] = bool(data.get("shot_used"))
    subs = data.get("email_subjects") or ([data["email_subject"]] if data.get("email_subject") else [])
    subs = [humanize(str(s), 60).rstrip("?").lower() for s in subs if str(s).strip()][:3]
    if subs:
        out["email_subjects"], out["email_subject"] = subs, subs[0]
    return out


# ---------------------------------------------------------------- tenders

TENDER_SYSTEM = (
    "You assess public tenders for a small software development agency. Be realistic about eligibility: "
    "many tenders require local registration, security clearance, specific certifications, large turnover or "
    "on-site staff. Use ONLY the provided text. Answer with a single JSON object and nothing else."
)


def analyze_tender(tender) -> dict:
    icp, cases = load_profile()
    if not settings.ai_enabled:
        return _fallback_tender(tender)
    prompt = f"""About us:
{icp}
Case titles: {', '.join(c['title'] for c in cases)}

Tender ({tender.source}, country {tender.country}):
Title: {tender.title}
Buyer: {tender.buyer}
Value: {tender.value} {tender.currency or ''}
Deadline: {tender.deadline}
Codes: {tender.codes}
Description: {(tender.description or '')[:6000]}

Return JSON:
"fit": integer 0-100 (how well it matches what we build),
"go": true if worth preparing a bid for a 12-person agency from Estonia (EU). Government buyers are expected here and are NOT a reason to reject; reject for: buying licences/hardware/off-the-shelf products, mandatory local registration or security clearance we cannot meet, call-ups only for pre-qualified suppliers, or work unrelated to building software/websites/apps,
"summary": 1-2 Russian sentences: what they want to buy,
"reason": one Russian sentence explaining go / no-go,
"requirements": up to 4 key requirements in Russian (registration, certifications, clearance, experience),
"risks": up to 3 risks in Russian,
"next_step": one Russian sentence"""
    try:
        return _json(_call(settings.model_fast, TENDER_SYSTEM, prompt, max_tokens=6000))
    except Exception as exc:
        data = _fallback_tender(tender)
        data["ai_error"] = str(exc)[:300]
        return data


def _fallback_tender(tender) -> dict:
    t = f"{tender.title} {tender.description or ''}".lower()
    good = ["software", "web", "mobile", "app", "platform", "portal", "digital", "ux", "developer"]
    bad = ["security clearance", "on-site", "level 2", "level 3", "licen", "hardware", "maintenance of"]
    fit = min(95, 40 + 10 * sum(k in t for k in good) - 15 * sum(k in t for k in bad))
    return {"fit": max(5, fit), "go": fit >= 60,
            "summary": (tender.title or "")[:200], "reason": "Оценка по ключевым словам (без AI)",
            "requirements": [], "risks": ["Проверьте требования к регистрации и допуску в документации"],
            "next_step": "Открыть документацию на портале"}


# ---------------------------------------------------------------- messengers

GREETING_SYSTEM = (
    "You write the very first message to a small-business owner in a messenger (Telegram, WhatsApp, Instagram or "
    "Facebook). It starts a conversation, it does not sell: do not introduce yourself or write any name or company, ask ONE "
    "specific, easy question about something visible on their website or listing (use only the facts given), "
    "and end with that question, nothing after it. "
    "No links, no emojis, no pitch, max 200 characters. Answer with a single JSON object."
)


def write_greeting(company, owner_name: str | None) -> str:
    me = settings.sender_name.split()[0]
    if not settings.ai_enabled:
        hi = "Hi!"
        return (f"{hi} Are you the right person to ask about the {company.name} website?")
    b = company.brief or {}
    facts = {"summary": b.get("summary"), "website_problems": b.get("website_problems"),
             "hooks": b.get("hooks"), "signals": [s.title for s in company.signals][:4]}
    prompt = f"""Business: {b.get('brand_name') or company.name} ({company.domain}), country {company.country}
Facts you may use: {json.dumps(facts, ensure_ascii=False)[:2000]}
Return JSON: {{"text": "message in English"}}"""
    try:
        return humanize(_json(_call(settings.model_fast, GREETING_SYSTEM + ' ' + HUMAN_STYLE, prompt, max_tokens=3000,
                                    effort="low"))["text"])
    except Exception:
        hi = "Hi!"
        return (f"{hi} Are you the right person to ask about the {company.name} website?")


CONVO_SYSTEM = (
    "You continue a manual conversation that started with our short product question to a founder or business "
    "owner. They replied. Write OUR next message so the conversation moves one step closer to a paid project, "
    "without being pushy. Stages by how many replies they have sent: "
    "1st reply: react to what they actually said (one specific, thoughtful remark that shows product sense), then "
    "say in one short sentence who we are (a small product studio that builds web and mobile apps; name it only as "
    "'White Digital' if it fits), and ask one question that reveals a need, like what is next on their roadmap, "
    "what is hard to ship right now, or whether they ever bring in outside help. "
    "2nd reply: if there is any need or interest, offer ONE concrete, low-effort next step tied to what they said: "
    "a 15-minute call, a short written teardown of that part of their product, or a quick clickable prototype. "
    "3rd reply and later: move to scheduling or scope (what they want, timeline, who decides), still short. "
    "If they are negative or say they have no need, thank them, leave the door open for later in one line and stop "
    "selling. If they ask to stop, only close politely. "
    "Write in the language they used (English by default). Never address them by name. No em dashes, no emojis, "
    "no exclamation marks, no buzzwords, no flattery, no invented facts, case results or prices. "
    "Messengers and LinkedIn: max 300 characters. Email: max 600 characters, no subject, no signature. "
    "Answer with a single JSON object and nothing else."
)


def next_message(company, channel: str, history: list[dict]) -> dict:
    """Следующее сообщение в ручной переписке: ближе к продаже, по стадии разговора."""
    replies = sum(1 for m in history if m["direction"] == "in")
    last_in = next((m["text"] for m in reversed(history) if m["direction"] == "in"), "")
    if not settings.ai_enabled:
        stop = any(k in last_in.lower() for k in ("stop", "not interested", "no thanks", "unsubscribe"))
        msg = ("Understood, thanks for the reply. All the best with the product." if stop else
               "Thanks, that's helpful. We're a small product studio building web and mobile apps. "
               "What's the hardest thing to ship on your side right now?")
        return {"intent": "stop" if stop else "neutral", "message": msg, "stage": "шаблон",
                "note_ru": "AI выключен, ответ по шаблону."}
    brief = company.brief or {}
    _, cases = load_profile()
    case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
    convo = "\n".join(f"{'US' if m['direction'] == 'out' else 'THEM'}: {m['text']}" for m in history)
    prompt = f"""Company: {brief.get('brand_name') or company.name} ({company.domain}), country {company.country}
Summary: {brief.get('summary')}
Likely pains: {json.dumps(brief.get('pains', []), ensure_ascii=False)[:800]}
Facts: {json.dumps(brief.get('hooks', []), ensure_ascii=False)[:1200]}
Our relevant case (mention only if they ask what we have done, never invent numbers): {json.dumps(case, ensure_ascii=False)[:800] if case else 'none'}
Channel: {channel}
Their replies so far: {replies}
Conversation:
{convo}

Return JSON:
"intent": one of "positive", "neutral", "negative", "stop",
"stage": short Russian label of where the deal is now (e.g. "интерес", "есть потребность", "готов к созвону", "отказ"),
"note_ru": 1-2 Russian sentences for our manager: what they said and what we are aiming for with this message,
"message": our next message"""
    try:
        data = _json(_call(settings.model_write, CONVO_SYSTEM, prompt, max_tokens=4000))
        limit = 600 if channel == "email" else 300
        data["message"] = humanize(str(data.get("message") or ""), limit)
        return data
    except Exception as exc:
        return {"intent": "neutral", "message": "", "stage": "", "note_ru": f"Ошибка AI: {str(exc)[:200]}"}


PITCH_SYSTEM = (
    "You help a small software agency continue a messenger conversation with a small-business owner who has just "
    "replied. Analyse the business's problems using ONLY the facts provided (website audit, signals, website text, "
    "the conversation). Then write the next message: reply naturally to what they said first, then mention 1-2 "
    "concrete things you noticed, propose a specific improvement, and offer to show a quick clickable prototype of "
    "how it could look. Max 110 words, plain text, no links, friendly, not pushy; end with a simple yes/no question. "
    "If the reply is negative or asks to stop, the message must only politely close the conversation. "
    "Answer with a single JSON object and nothing else."
)


def analyze_and_pitch(company, history: list[dict]) -> dict:
    audit = company.audit or {}
    signals = "\n".join(f"- {s.title}" for s in company.signals) or "(none)"
    if not settings.ai_enabled:
        return _fallback_pitch(company, history)
    convo = "\n".join(f"{'US' if m['direction'] == 'out' else 'THEM'}: {m['text']}" for m in history)
    prompt = f"""Business: {company.name} ({company.domain}), country {company.country}
Brief: {json.dumps(company.brief or {}, ensure_ascii=False)[:3000]}
Signals:
{signals}
Website audit: {json.dumps({k: audit.get(k) for k in ('pagespeed', 'platform', 'copyright_year', 'local')}, ensure_ascii=False)[:2000]}
Website text (truncated): {(company.page_text or '')[:5000]}

Conversation so far:
{convo}

Return JSON:
"intent": one of "positive", "neutral", "negative", "stop",
"pains": up to 4 concrete problems in Russian (for our manager),
"solution": 2-3 Russian sentences: what exactly we propose (pages, features, stack, rough scope),
"prototype_idea": one Russian sentence: what the prototype should show,
"message": the next message to send, in the same language they used (English by default)"""
    try:
        return _json(_call(settings.model_smart, PITCH_SYSTEM, prompt, max_tokens=8000))
    except Exception as exc:
        data = _fallback_pitch(company, history)
        data["ai_error"] = str(exc)[:300]
        return data


def _fallback_pitch(company, history) -> dict:
    last = next((m["text"] for m in reversed(history) if m["direction"] == "in"), "")
    stop = any(k in last.lower() for k in ("stop", "no thanks", "not interested", "unsubscribe", "don't"))
    en = {"no_mobile": "the site isn't adapted for phones", "outdated_site": "the site looks like it hasn't been updated in a while",
          "slow_site": "the site loads slowly on mobile", "no_https": "the site opens without HTTPS",
          "accessibility": "a few accessibility issues", "app_low_rating": "your app reviews mention bugs"}
    issues = [en[s.type] for s in company.signals if s.type in en][:2]
    if stop:
        msg = "Understood, thanks for letting me know — I won't bother you again. All the best!"
    else:
        msg = (f"Thanks for getting back to me! I had a quick look at {company.domain}"
               + (f" and noticed: {'; '.join(issues)}." if issues else ".")
               + " We could refresh the site so it loads fast on phones and makes booking easier. "
                 "Would you like me to show a quick prototype of how it could look?")
    return {"intent": "stop" if stop else "neutral", "pains": issues, "solution": "Обновить сайт (шаблон без AI).",
            "prototype_idea": "Новая главная страница", "message": msg}


PROTOTYPE_SYSTEM = (
    "You are a senior web designer and front-end developer. Build a single-file HTML prototype of a redesigned "
    "homepage for a small business, using ONLY the real business facts provided (name, services, contacts, "
    "location). Use Tailwind CSS from https://cdn.tailwindcss.com, modern clean design, mobile-first, clear call to "
    "action (booking/contact form that does nothing), realistic sections based on the facts. No external images "
    "except simple CSS shapes or gradients; no tracking; no other scripts. Add a small top banner: 'Concept by "
    "{agency} — not the live site'. Output ONLY the HTML document, starting with <!doctype html>."
)


def build_prototype(company, analysis: dict | None) -> str:
    if not settings.ai_enabled:
        raise AIError("Нужен ANTHROPIC_API_KEY: прототип собирает AI")
    prompt = f"""Business: {company.name}, website {company.domain}, country {company.country}
What we want to improve: {json.dumps((analysis or {}).get('pains'), ensure_ascii=False)}
Prototype idea: {(analysis or {}).get('prototype_idea')}
Facts from their current website (truncated):
{(company.page_text or '')[:9000]}"""
    with _get_client().messages.stream(
        model=settings.model_smart, max_tokens=32000,
        system=PROTOTYPE_SYSTEM.replace("{agency}", settings.company_name),
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        msg = stream.get_final_message()
    _track(settings.model_smart, msg)
    if msg.stop_reason == "refusal":
        raise AIError("Модель отказалась собирать прототип")
    html = "".join(b.text for b in msg.content if b.type == "text")
    start = html.lower().find("<!doctype")
    if start < 0:
        raise AIError("В ответе нет HTML")
    return html[start:html.lower().rfind("</html>") + 7]


# ---------------------------------------------------------------- replies

CATEGORIES = ["interested", "question", "referral", "not_now", "ooo", "unsubscribe", "negative"]
CLASSIFY_SYSTEM = (
    "You classify replies to B2B cold emails. Answer with a single JSON object and nothing else."
)


def classify_reply(text: str) -> dict:
    if not settings.ai_enabled:
        return _fallback_classify(text)
    prompt = f"""Reply:
{text[:4000]}

Return JSON: {{"category": one of {CATEGORIES}, "summary": one Russian sentence,
"return_date": "YYYY-MM-DD" if they say when to come back or when they return from leave, else null,
"referral_email": email address they point us to, else null}}"""
    try:
        data = _json(_call(settings.model_fast, CLASSIFY_SYSTEM, prompt, max_tokens=4000, effort="low"))
        if data.get("category") not in CATEGORIES:
            data["category"] = "question"
        return data
    except Exception as exc:
        data = _fallback_classify(text)
        data["ai_error"] = str(exc)[:300]
        return data


def _fallback_classify(text: str) -> dict:
    t = text.lower()
    rules = [
        ("unsubscribe", ["unsubscribe", "remove me", "stop emailing", "do not contact", "don't contact", "stop"]),
        ("ooo", ["out of office", "on leave", "on vacation", "away until", "automatic reply"]),
        ("negative", ["not interested", "no thanks", "no thank you"]),
        ("not_now", ["not now", "next quarter", "maybe later", "reach out in", "later this year"]),
        ("referral", ["reach out to", "contact my colleague", "better person", "cc'ing", "looping in"]),
        ("interested", ["interested", "sounds good", "send it", "sure", "yes", "let's talk", "book a call"]),
    ]
    for cat, keys in rules:
        if any(k in t for k in keys):
            ref = re.search(r"[\w.+-]+@[\w.-]+\.\w+", text) if cat == "referral" else None
            return {"category": cat, "summary": "Классифицировано по ключевым словам (без AI)",
                    "return_date": None, "referral_email": ref.group(0) if ref else None}
    return {"category": "question", "summary": "Не распознано — посмотрите вручную", "return_date": None,
            "referral_email": None}


# ---------------------------------------------------------------- follow-ups, replies, LinkedIn

FOLLOWUP_SYSTEM = (
    "You write a follow-up to a cold email from a founder that got no reply. It is sent as a reply in the same "
    "thread. It must NOT sell: no services, no company name, no offer, no case study, no call request, no links. "
    "Kinds: 'idea' = one new concrete observation from the facts plus a curious question about it; 'proof' = a "
    "different angle: a short question about the problem behind the facts or how they handle it today; 'close' = "
    "a short, friendly last note that makes it easy to say 'not now' or point to the right person. Plain text, max "
    "60 words, no flattery, no guilt-tripping, no meeting push, no time, effort or price estimates, no signature. "
    "Answer with a single JSON object."
)


def followup_kind(step: int, last: bool) -> str:
    return "close" if last else ("idea" if step == 2 else "proof")


def write_followup(company, brief: dict, case: dict | None, step: int, first_body: str,
                   review_url: str | None = None, last: bool = False) -> dict:
    kind = followup_kind(step, last)
    if not settings.ai_enabled:
        return {"body": template_followup(step, last), "model": "template"}
    link = (f"Review page you may link once: {review_url}" if review_url and kind == "idea"
            else "Do not include links.")
    prompt = f"""Company: {brief.get('brand_name') or company.name} ({company.domain}), country {company.country}
Hooks (facts you may use): {json.dumps(brief.get('hooks', []), ensure_ascii=False)}
Website problems: {json.dumps(brief.get('website_problems', []), ensure_ascii=False)}
Pains: {json.dumps(brief.get('pains', []), ensure_ascii=False)}
Case study: {json.dumps(case, ensure_ascii=False) if case else 'none'}
Our first email (do not repeat it):
{first_body[:1200]}
This is follow-up step {step}, kind '{kind}'.
{link}
Return JSON: {{"body": "follow-up text"}}"""
    try:
        data = _json(_call(settings.model_write, FOLLOWUP_SYSTEM, prompt, max_tokens=3000))
        data["model"] = settings.model_write
        return data
    except Exception as exc:
        return {"body": template_followup(step, last), "model": "template", "ai_error": str(exc)[:300]}


def template_followup(step: int, last: bool = False) -> str:
    if last:
        return "Last note from me. Is this something for later in the year, or should I ask someone else?"
    if step == 2:
        return "Bumping this in case it got buried. Is there someone else I should ask?"
    return "One more thought on this. Is it something you're working on now, or later in the year?"


REPLY_SYSTEM = (
    "You draft a reply on behalf of a founder of a small software agency to a prospect who answered our cold email. "
    "Answer exactly what they asked, using only the facts given (no invented prices, timelines or clients). "
    "If they show interest, propose a 15-minute call and include the booking link if given, plus one line of "
    "relevant proof from the case study. If they ask for the review or details, give 2-4 concrete points from the "
    "facts. If they refer us to someone, thank them briefly. Plain text, max 120 words, friendly and direct, "
    "no signature. Answer with a single JSON object and nothing else."
)


def draft_reply(company, brief: dict, case: dict | None, their_text: str, our_last: str | None,
                category: str) -> dict:
    fallback = "Thanks for getting back to me! " + (
        f"Here is a link to grab 15 minutes that suit you: {settings.booking_url}" if settings.booking_url
        else "Would a 15-minute call this week work for you?")
    if not settings.ai_enabled:
        return {"body": fallback, "model": "template"}
    facts = {k: brief.get(k) for k in ("summary", "hooks", "pains", "website_problems", "recommended_offer")}
    prompt = f"""Prospect: {brief.get('brand_name') or company.name} ({company.domain}), country {company.country}
Reply category: {category}
Facts: {json.dumps(facts, ensure_ascii=False)[:2500]}
Case study: {json.dumps(case, ensure_ascii=False) if case else 'none'}
Booking link: {settings.booking_url or 'none (ask for a convenient time instead)'}
Our last email:
{(our_last or '')[:1500]}
Their reply:
{their_text[:3000]}
Return JSON: {{"body": "reply text"}}"""
    try:
        data = _json(_call(settings.model_write, REPLY_SYSTEM, prompt, max_tokens=4000))
        data["model"] = settings.model_write
        return data
    except Exception as exc:
        return {"body": fallback, "model": "template", "ai_error": str(exc)[:300]}


LINKEDIN_SYSTEM = (
    "You write a LinkedIn connection request note from a founder to another founder or owner. Max 200 characters. "
    "Sound like a curious peer in a casual chat, not a salesperson: one concrete observation about their product or "
    "business from the facts, then one genuine, easy question about a specific part of their product or the problem behind it (a hook). Do NOT "
    "mention our services or company, offer anything, mention case studies or ask for a call. No links, no flattery, "
    "no 'congrats'. Start with just 'Hi,' and never address the person by name. Answer with JSON only."
)


def linkedin_note(company, brief: dict) -> str:
    name = brief.get("brand_name") or company.name
    fallback = f"Hi, saw {name}. What's the one feature users ask you for most right now?"
    if not settings.ai_enabled:
        return fallback
    facts = {"company": name, "summary": brief.get("summary"), "hooks": brief.get("hooks"),
             "signals": [s.title for s in company.signals][:4], "owner": brief.get("owner_name")}
    prompt = (f"Facts: {json.dumps(facts, ensure_ascii=False)[:2500]}\n"
              "Never mention any company, never introduce yourself or write the sender's name\n"
              'Return JSON: {"note": "..."}')
    try:
        return humanize(_json(_call(settings.model_write, LINKEDIN_SYSTEM + ' ' + HUMAN_STYLE, prompt, max_tokens=3000))["note"])
    except Exception:
        return fallback
