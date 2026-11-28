"""Проверка домена для рассылки: MX, SPF, DKIM (Google Workspace), DMARC — то, без чего письма уходят в спам.

Требования Gmail / Yahoo / Outlook к отправителям: SPF и DKIM, DMARC хотя бы p=none, выравнивание с From,
отписка в один клик (её добавляет сам лидогенератор).
"""
import dns.resolver


def _txt(name: str) -> list[str]:
    try:
        r = dns.resolver.Resolver()
        r.nameservers = ["1.1.1.1", "8.8.8.8"]
        r.lifetime = 6
        return ["".join(p.decode() if isinstance(p, bytes) else p for p in rr.strings) for rr in r.resolve(name, "TXT")]
    except Exception:
        return []


def _mx(name: str) -> list[str]:
    try:
        r = dns.resolver.Resolver()
        r.nameservers = ["1.1.1.1", "8.8.8.8"]
        r.lifetime = 6
        return sorted(str(rr.exchange).rstrip(".").lower() for rr in r.resolve(name, "MX"))
    except Exception:
        return []


def check_domain(domain: str) -> dict:
    mx = _mx(domain)
    spf = next((t for t in _txt(domain) if t.lower().startswith("v=spf1")), None)
    dmarc = next((t for t in _txt(f"_dmarc.{domain}") if t.lower().startswith("v=dmarc1")), None)
    dkim = next((t for t in _txt(f"google._domainkey.{domain}") if "p=" in t), None)
    google = any("google" in m for m in mx)
    checks = [
        {"name": "MX (почта принимается)", "ok": bool(mx), "value": ", ".join(mx[:3]) or "нет записи",
         "fix": "Подключите домен к Google Workspace — он покажет MX-записи для DNS."},
        {"name": "SPF", "ok": bool(spf and ("_spf.google.com" in spf or not google)), "value": spf or "нет записи",
         "fix": "TXT-запись на корне домена: v=spf1 include:_spf.google.com ~all"},
        {"name": "DKIM (Google)", "ok": bool(dkim), "value": (dkim[:60] + "…") if dkim else "нет записи",
         "fix": "Google Admin → Приложения → Gmail → Аутентификация → «Создать запись» и добавить TXT google._domainkey."},
        {"name": "DMARC", "ok": bool(dmarc), "value": dmarc or "нет записи",
         "fix": "TXT-запись _dmarc: v=DMARC1; p=none; rua=mailto:dmarc@" + domain},
    ]
    return {"domain": domain, "checks": checks, "ok": all(c["ok"] for c in checks)}
