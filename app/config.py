import json
import os
from pathlib import Path
from urllib.parse import quote, unquote

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _encode_db_password(url: str) -> str:
    """Пароль с @ : / # ? ломает строку подключения — кодируем его автоматически."""
    if "://" not in url or url.startswith("sqlite"):
        return url
    scheme, rest = url.split("://", 1)
    if "@" not in rest:
        return url
    creds, hostpart = rest.rsplit("@", 1)          # хост — после последней @
    if ":" not in creds:
        return url
    user, password = creds.split(":", 1)
    password = password.strip("[]") if password.startswith("[") and password.endswith("]") else password
    return f"{scheme}://{user}:{quote(unquote(password), safe='')}@{hostpart}"


class Settings:
    def __init__(self) -> None:
        (BASE_DIR / "data").mkdir(exist_ok=True)
        default_db = f"sqlite:///{(BASE_DIR / 'data' / 'leadgen.db').as_posix()}"
        self.database_url = os.getenv("DATABASE_URL") or default_db
        # Supabase/Render дают postgresql://… — SQLAlchemy нужен драйвер psycopg
        for prefix in ("postgres://", "postgresql://"):
            if self.database_url.startswith(prefix):
                self.database_url = "postgresql+psycopg://" + self.database_url[len(prefix):]
        self.database_url = _encode_db_password(self.database_url.strip())

        self.admin_password = os.getenv("ADMIN_PASSWORD", "admin")
        self.secret_key = os.getenv("SECRET_KEY", "dev-secret-change-me")
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")

        # AI: по умолчанию включён, только если есть ключ
        self.ai_enabled = _bool("AI_ENABLED", bool(os.getenv("ANTHROPIC_API_KEY")))
        self.model_fast = os.getenv("MODEL_FAST", "claude-haiku-5-5")
        self.model_smart = os.getenv("MODEL_SMART", "claude-opus-5-5")
        # Письма уровня B: Sonnet заметно лучше Haiku по тексту и в разы дешевле Opus
        self.model_write = os.getenv("MODEL_WRITE", "claude-sonnet-5-5")

        self.pagespeed_enabled = _bool("PAGESPEED_ENABLED", True)
        self.pagespeed_key = os.getenv("PAGESPEED_API_KEY", "")

        # Безопасные значения по умолчанию: ничего реально не отправляется
        self.dry_run = _bool("DRY_RUN", True)
        self.auto_approve = _bool("AUTO_APPROVE", False)
        self.judge_threshold = int(os.getenv("JUDGE_THRESHOLD", "75"))
        # Автоодобрение строже ручного порога: только лучшие письма и только лиды категорий A/B
        self.auto_approve_min = int(os.getenv("AUTO_APPROVE_MIN", "85"))
        self.auto_approve_tiers = [t.strip().upper() for t in os.getenv("AUTO_APPROVE_TIERS", "A,B").split(",") if t.strip()]
        # Прогрев нового ящика: лимит растёт по неделям 5 → 10 → 20 → дневной лимит ящика
        self.warmup = _bool("WARMUP", True)
        self.warmup_steps = [int(x) for x in os.getenv("WARMUP_STEPS", "5,10,20").split(",") if x.strip()]
        self.max_companies_per_run = int(os.getenv("MAX_COMPANIES_PER_RUN", "40"))
        # 4 письма за 2 недели: на follow-up приходится 42–59% всех ответов (Instantly, Belkins 2025)
        self.followup_days = [int(x) for x in os.getenv("FOLLOWUP_DAYS", "3,7,14").split(",") if x.strip()]
        self.enable_scheduler = _bool("ENABLE_SCHEDULER", False)
        self.desktop = bool(os.getenv("DESKTOP_DIR"))          # программа на компьютере владельца, см. desktop.py

        try:
            self.mailboxes = json.loads(os.getenv("MAILBOXES_JSON") or "[]")
        except json.JSONDecodeError:
            self.mailboxes = []
        for box in self.mailboxes:  # пароль приложения Google копируется с пробелами — убираем
            if isinstance(box.get("password"), str):
                box["password"] = box["password"].replace(" ", "")

        # Источники сигналов
        self.sam_api_key = os.getenv("SAM_API_KEY", "")
        # SEC требует User-Agent с названием компании и контактным email
        self.sec_user_agent = os.getenv("SEC_USER_AGENT", "LeadgenPrototype contact@example.com")
        self.tender_lookback_days = int(os.getenv("TENDER_LOOKBACK_DAYS", "14"))
        self.funding_lookback_days = int(os.getenv("FUNDING_LOOKBACK_DAYS", "7"))

        # Мессенджеры. Telegram: api_id/api_hash с my.telegram.org + сессия scripts/telegram_login.py
        self.tg_api_id = int(os.getenv("TG_API_ID", "0") or 0)
        self.tg_api_hash = os.getenv("TG_API_HASH", "")
        self.tg_session = os.getenv("TG_SESSION", "")  # строка сессии (для хостингов без постоянного диска)
        # Секрет для внешнего расписания (cron-job.org): /cron/<задача>?token=...
        self.cron_token = os.getenv("CRON_TOKEN", "")
        self.tg_daily_limit = int(os.getenv("TG_DAILY_LIMIT", "10"))
        self.wa_daily_limit = int(os.getenv("WA_DAILY_LIMIT", "10"))
        self.ig_daily_limit = int(os.getenv("IG_DAILY_LIMIT", "10"))
        self.fb_daily_limit = int(os.getenv("FB_DAILY_LIMIT", "10"))
        self.groq_key = os.getenv("GROQ_API_KEY", "")          # голос в текст и перевод записей
        self.speech_model = os.getenv("SPEECH_MODEL", "whisper-large-v3-turbo")
        self.translate_model = os.getenv("TRANSLATE_MODEL", "openai/gpt-oss-120b")
        self.apify_token = os.getenv("APIFY_TOKEN", "").strip()   # отзывы Google, Şikayetvar, реклама Meta
        self.apify_month_usd = float(os.getenv("APIFY_MONTH_USD") or 5)   # больше этой суммы в месяц не тратим
        self.google_places_key = os.getenv("GOOGLE_PLACES_API_KEY", "")
        # Даты постов в Instagram через официальный API: id своего бизнес-аккаунта и ключ
        self.ig_user_id = os.getenv("IG_USER_ID", "")
        self.ig_token = os.getenv("IG_TOKEN", "")
        self.db_limit_mb = int(os.getenv("DB_LIMIT_MB", "430"))

        # Уведомления о горячих лидах: бот от @BotFather (бесплатно); chat id подхватывается в «Настройках»
        self.tg_notify_bot_token = os.getenv("TG_NOTIFY_BOT_TOKEN", "")
        self.tg_notify_chat_id = os.getenv("TG_NOTIFY_CHAT_ID", "")
        # Конверсия: ссылка на запись созвона (Calendly / Cal.com / Google Calendar) — в ответах и на странице аудита
        self.booking_url = os.getenv("BOOKING_URL", "")
        # Адрес публичных страниц для лидов (аудит, прототип). Лучше свой поддомен, например
        # https://review.white-digital.com: ссылки на *.onrender.com в письмах хуже доходят до входящих.
        self.prospect_base_url = (os.getenv("PROSPECT_BASE_URL") or "").rstrip("/")
        self.ai_followups = _bool("AI_FOLLOWUPS", True)      # follow-up с новой ценностью вместо «просто напоминаю»
        self.reengage_days = int(os.getenv("REENGAGE_DAYS", "60"))   # повторный заход при новом сигнале
        # LinkedIn параллельно письмам: email + LinkedIn ≈ в 1,9 раза больше позитивных ответов (Saleshandy 2025)
        self.escalate_days = int(os.getenv("ESCALATE_DAYS", "2"))

        self.sender_name = os.getenv("SENDER_NAME", "Alex Smith")
        self.sender_title = os.getenv("SENDER_TITLE", "Partner")
        self.company_name = os.getenv("COMPANY_NAME", "Your Agency")
        self.company_site = os.getenv("COMPANY_SITE", "youragency.com")
        self.company_address = os.getenv("COMPANY_ADDRESS", "Street 1, City, Country")
        self.privacy_url = os.getenv("PRIVACY_URL", "")
        # Краткое уведомление о данных прямо в подписи письма (GDPR ст. 14) — пока нет страницы на сайте
        self.inline_privacy = _bool("INLINE_PRIVACY_NOTICE", True)
        self.company_legal_name = os.getenv("COMPANY_LEGAL_NAME", "Whitedigital Agency OÜ")
        self.company_registry_code = os.getenv("COMPANY_REGISTRY_CODE", "")
        self.privacy_email = os.getenv("PRIVACY_EMAIL", "hello@white-digital.com")

    @property
    def insecure_password(self) -> bool:
        return self.admin_password in ("", "admin", "changeme")


settings = Settings()
