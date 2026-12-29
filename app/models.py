import secrets

from sqlalchemy import (JSON, BigInteger, Boolean, Column, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text,
                        UniqueConstraint)
from sqlalchemy import event
from sqlalchemy.orm import relationship

from .db import Base
from .utils import utcnow

# Статусы компании в воронке
STATUS_LABELS = {
    "new": "Новая",
    "needs_domain": "Нужен домен",
    "enriched": "Обогащена",
    "unreachable": "Сайт недоступен",
    "disqualified": "Не подходит",
    "manual_review": "Ручная проверка",
    "linkedin_task": "Новый",
    "queued": "Письмо готовится",
    "contacted": "В контакте",
    "awaiting": "Отправлено",
    "replied": "Ведётся коммуникация",
    "nurture": "Не сейчас",
    "meeting": "Ожидается встреча",
    "proposal": "КП отправлено",
    "won": "Сделка",
    "lost": "Получен отказ",
    "unsubscribed": "Отписался",
    "ignored": "Игнор или ошибка",
    "archived": "Архив",
}

SIGNAL_LABELS = {
    "hiring_devs": "Нанимают разработчиков",
    "app_low_rating": "Низкий рейтинг приложения",
    "app_stale": "Приложение не обновляется",
    "slow_site": "Медленный сайт",
    "accessibility": "Проблемы доступности",
    "nocode_platform": "No-code / vibe-code",
    "outdated_site": "Устаревший сайт",
    "funding_round": "Привлекли инвестиции",
    "no_mobile": "Сайт не адаптирован под телефон",
    "no_https": "Сайт без HTTPS",
    "weak_website": "Слабый сайт (оценка AI)",
    "freelancer_request": "Ищут подрядчика",
    "yc_startup": "Стартап YC, нанимает",
    "multi_location": "Несколько филиалов",
    "engaged": "Смотрел наш аудит / прототип",
    "agency_partner": "Агентство без своих разработчиков",
    "outdated_tech": "Устаревшая платформа сайта",
    "ssl_expiring": "SSL-сертификат истекает",
    # кампания «Турция, логистические компании», см. campaigns.py
    "dev_hire": "Ищут разработчика или IT-специалиста",
    "process_hire": "Ищут человека улучшать процессы",
    "manual_hire": "Вакансия на ручную работу, которую мы автоматизируем",
    "acquisition": "Купили другую компанию",
    "system_hire": "Ищут CRM, ERP, RevOps или IT-менеджера",
    "paid_manual": "Платят за рекламу, а заявки принимают вручную",
    "ops_complaints": "В свежих отзывах жалуются на хаос в работе",
    "rfp": "Объявили закупку или ищут поставщика",
    "job_change": "Знакомый ЛПР перешёл в эту компанию",
    "dept_growth": "Быстро растёт отдел",
    "geo_expansion": "Нанимают в новом городе или стране",
    "competitor_engaged": "ЛПР реагирует на посты конкурентов",
    "topic_engaged": "ЛПР обсуждает нашу тему",
    "new_ops_head": "Новый руководитель: CEO, COO, CTO, CIO или CMO",
    "ens_route": "Свои машины ходят в ЕС через Болгарию (ENS)",
    "new_site": "Новый склад или офис",
    "fleet_growth": "Купили много машин",
    "ops_hire": "Вакансия без описания процесса",
    "manual_site": "На сайте видна ручная работа",
    "any_hire": "Нанимают в штат",
    "hiring_any": "Нанимают людей",
    "investment": "Получили инвестиции",
}

TENDER_STATUS = {"new": "Новый", "review": "Смотрим", "bid": "Подаём заявку", "skip": "Пропуск",
                 "won": "Выиграли", "lost": "Проиграли"}

REPLY_LABELS = {
    "interested": "Интерес",
    "question": "Вопрос",
    "referral": "Переадресовал",
    "not_now": "Не сейчас",
    "ooo": "Автоответ",
    "unsubscribe": "Отписка",
    "negative": "Отказ",
    "bounce": "Недоставка",
}
POSITIVE_REPLIES = {"interested", "question", "referral"}


class Company(Base):
    __tablename__ = "companies"
    id = Column(Integer, primary_key=True)
    domain = Column(String(255), unique=True, index=True, nullable=False)
    name = Column(String(255))
    country = Column(String(2), index=True)
    source = Column(String(50))
    status = Column(String(30), default="new", index=True)
    fit = Column(Integer)
    fit_reason = Column(Text)
    score = Column(Float, default=0)
    tier = Column(String(1))
    primary_signal = Column(String(50), index=True)
    brief = Column(JSON)
    channel = Column(String(20))
    compliance_note = Column(Text)
    audit = Column(JSON)
    staff = Column(String(80))                     # сколько сотрудников: копия audit["camp"]["size"], чтобы очереди считала база
    audit_token = Column(String(32), unique=True, default=lambda: secrets.token_urlsafe(12))
    page_text = Column(Text)
    error = Column(Text)
    is_demo = Column(Boolean, default=False)
    niche = Column(String(40), index=True)         # см. profile/niches.json
    engaged_at = Column(DateTime)                  # последний просмотр аудита / прототипа / клик
    tags = Column(String(500))                     # метки менеджера через запятую
    next_step = Column(String(300))                # следующий шаг по лиду
    next_at = Column(DateTime)                     # когда его сделать
    owner_id = Column(Integer, index=True)         # ответственный сотрудник (team_users.id); пусто — не назначен
    assigned_at = Column(DateTime)
    campaign = Column(String(40), index=True)      # см. profile/campaigns.json; пусто — лид вне кампаний
    archived_at = Column(DateTime, index=True)     # в архиве: не показываем и не обрабатываем, данные целы
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    signals = relationship("Signal", back_populates="company", cascade="all, delete-orphan")
    contacts = relationship("Contact", back_populates="company", cascade="all, delete-orphan")
    messages = relationship("Message", back_populates="company", cascade="all, delete-orphan",
                            order_by="Message.step")
    replies = relationship("Reply", back_populates="company", cascade="all, delete-orphan")
    notes = relationship("LeadNote", back_populates="company", cascade="all, delete-orphan",
                         order_by="LeadNote.created_at.desc()")

    @property
    def tag_list(self) -> list[str]:
        return [t.strip() for t in (self.tags or "").split(",") if t.strip()]


@event.listens_for(Company.audit, "set")
def _copy_staff(company, value, old, initiator) -> None:
    """audit всегда записывают целиком, поэтому копия размера не расходится с ним."""
    company.staff = str(((value or {}).get("camp") or {}).get("size") or "")[:80] or None


class Signal(Base):
    __tablename__ = "signals"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    type = Column(String(50), index=True)
    title = Column(String(500))
    detail = Column(JSON)
    evidence_url = Column(String(1000))
    strength = Column(Float, default=0.5)
    detected_at = Column(DateTime, default=utcnow)
    created_at = Column(DateTime, default=utcnow)
    company = relationship("Company", back_populates="signals")


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("company_id", "email"),)
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    email = Column(String(320), index=True)
    name = Column(String(255))
    role = Column(String(255))
    source_url = Column(String(1000))  # где нашли адрес — доказательство для CASL / Spam Act
    mx_ok = Column(Boolean)
    is_generic = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow)
    company = relationship("Company", back_populates="contacts")


class Message(Base):
    __tablename__ = "messages"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    contact_id = Column(Integer, ForeignKey("contacts.id"))
    step = Column(Integer, default=1)
    kind = Column(String(20))                      # first / followup / reply (ответ на письмо лида)
    variant = Column(String(30))                   # угол письма для A/B-теста, см. experiments.py
    subject = Column(String(300))
    body = Column(Text)
    model = Column(String(60))
    judge_score = Column(Integer)
    judge_notes = Column(Text)
    # draft -> approved -> sent | bounced ; rejected ; cancelled
    status = Column(String(20), default="draft", index=True)
    mailbox = Column(String(320))
    signal_type = Column(String(50))
    smtp_message_id = Column(String(300))
    due_at = Column(DateTime)
    sent_at = Column(DateTime, index=True)
    is_demo = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow)
    company = relationship("Company", back_populates="messages")
    contact = relationship("Contact")


class Reply(Base):
    __tablename__ = "replies"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    message_id = Column(Integer, ForeignKey("messages.id"))
    from_email = Column(String(320))
    subject = Column(String(300))
    header_id = Column(String(300))                # Message-ID входящего письма — чтобы ответить в той же ветке
    body = Column(Text)
    category = Column(String(20), index=True)
    summary = Column(Text)
    received_at = Column(DateTime, default=utcnow, index=True)
    is_demo = Column(Boolean, default=False)
    company = relationship("Company", back_populates="replies")


class Suppression(Base):
    """Единый стоп-лист: email или @domain."""
    __tablename__ = "suppression"
    id = Column(Integer, primary_key=True)
    value = Column(String(320), unique=True, index=True)
    reason = Column(String(255))
    created_at = Column(DateTime, default=utcnow)


class Event(Base):
    """Журнал событий для метрик: audit_view, meeting, won, lost, status..."""
    __tablename__ = "events"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True, nullable=True)
    kind = Column(String(40), index=True)
    user_id = Column(Integer)                # кто сделал: team_users.id, 0 — владелец, пусто — система
    meta = Column(JSON)
    is_demo = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow, index=True)


class Tender(Base):
    """Госзакупки: это не холодный аутрич, а заявка через портал закупок."""
    __tablename__ = "tenders"
    id = Column(Integer, primary_key=True)
    source = Column(String(30), index=True)       # ted / fts / sam / canadabuys
    external_id = Column(String(200), unique=True, index=True)
    title = Column(String(1000))
    description = Column(Text)
    buyer = Column(String(500))
    country = Column(String(2), index=True)
    value = Column(Float)
    currency = Column(String(8))
    deadline = Column(DateTime, index=True)
    published_at = Column(DateTime)
    url = Column(String(1000))
    codes = Column(JSON)                            # CPV / NAICS / GSIN
    fit = Column(Integer)
    ai = Column(JSON)                               # go/no-go, требования, риски
    status = Column(String(20), default="new", index=True)
    created_at = Column(DateTime, default=utcnow, index=True)


class Social(Base):
    """Соцсети и мессенджеры компании, найденные на сайте или в OpenStreetMap."""
    __tablename__ = "socials"
    __table_args__ = (UniqueConstraint("company_id", "kind", "handle"),)
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    kind = Column(String(20))       # telegram / whatsapp / instagram / facebook / linkedin
    handle = Column(String(300))    # @username, номер телефона или URL профиля
    url = Column(String(1000))
    source_url = Column(String(1000))
    created_at = Column(DateTime, default=utcnow)
    company = relationship("Company", backref="socials")


CONV_STATUS = {
    "greeting_draft": "Приветствие на проверке",
    "greeting_approved": "Приветствие в очереди",
    "greeting_sent": "Ждём ответа",
    "replied": "Ответил — готовим предложение",
    "pitch_draft": "Предложение на проверке",
    "pitch_approved": "Предложение в очереди",
    "pitch_sent": "Предложение отправлено",
    "talking": "Идёт диалог",
    "meeting": "Встреча",
    "won": "Сделка",
    "lost": "Отказ",
    "closed": "Закрыт",
}


class Conversation(Base):
    __tablename__ = "conversations"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    channel = Column(String(20))            # telegram / whatsapp
    handle = Column(String(300))
    peer_id = Column(String(64))            # id пользователя Telegram после первой отправки
    owner_name = Column(String(255))
    status = Column(String(30), default="greeting_draft", index=True)
    analysis = Column(JSON)                 # боли и решение после ответа лида
    prototype_html = Column(Text)
    prototype_token = Column(String(32), unique=True, default=lambda: secrets.token_urlsafe(12))
    last_inbound_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    company = relationship("Company")
    messages = relationship("ChatMessage", back_populates="conversation", cascade="all, delete-orphan",
                            order_by="ChatMessage.created_at")


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), index=True)
    direction = Column(String(3))           # out / in
    kind = Column(String(20))               # greeting / pitch / followup / reply / manual
    text = Column(Text)
    status = Column(String(20), default="draft", index=True)  # draft / approved / sent / received / cancelled
    external_id = Column(String(64))
    sent_at = Column(DateTime, index=True)
    created_at = Column(DateTime, default=utcnow)
    conversation = relationship("Conversation", back_populates="messages")


class RunLog(Base):
    __tablename__ = "runs"
    id = Column(Integer, primary_key=True)
    kind = Column(String(40))
    status = Column(String(20), default="running")
    stats = Column(JSON)
    log = Column(Text, default="")
    started_at = Column(DateTime, default=utcnow)
    finished_at = Column(DateTime)


class KV(Base):
    """Небольшие служебные значения: выученные коэффициенты конверсии, статистика A/B и т. п."""
    __tablename__ = "kv"
    key = Column(String(100), primary_key=True)
    value = Column(JSON)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class SyncRow(Base):
    """Какая строка когда менялась: по этим отметкам компьютер забирает только новое. Пишут триггеры, см. sync.py"""
    __tablename__ = "sync_rows"
    tbl = Column(String(40), primary_key=True)
    pk = Column(String(120), primary_key=True)
    xid = Column(BigInteger, nullable=False, index=True)


class SyncOp(Base):
    """Действие, которое прислал компьютер. Повторная отправка после обрыва связи не выполнит его дважды."""
    __tablename__ = "sync_ops"
    id = Column(String(36), primary_key=True)
    at = Column(DateTime, nullable=False)
    done = Column(Boolean, default=False, nullable=False)


class MailTo(Base):
    """Адрес для email рассылки. sent_at ставится до отправки, чтобы никто не получил письмо дважды."""
    __tablename__ = "mail_to"
    id = Column(Integer, primary_key=True)
    email = Column(String(254), unique=True, nullable=False)
    status = Column(String(10), default="wait", nullable=False, index=True)   # wait / sending / sent / error / stop
    error = Column(String(300))
    sent_at = Column(DateTime, index=True)
    created_at = Column(DateTime, default=utcnow)


class User(Base):
    """Сотрудник. Владельца здесь нет: он входит паролем ADMIN_PASSWORD."""
    __tablename__ = "team_users"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), nullable=False)
    login = Column(String(120), unique=True, nullable=False)
    role = Column(String(20), default="manager", nullable=False)   # manager / superadmin
    password_hash = Column(String(200))
    session_ver = Column(Integer, default=0)                       # растёт — все прежние входы недействительны
    active = Column(Boolean, default=True, nullable=False)
    seen_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow)


class LeadNote(Base):
    """Заметки менеджера по лиду: о чём договорились, что ответил, что сделать дальше."""
    __tablename__ = "lead_notes"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    text = Column(Text)
    user_id = Column(Integer)
    uid = Column(String(40))                 # номер с телефона: повторная отправка не создаёт вторую заметку
    hidden_at = Column(DateTime)             # автор удалил у себя; на сервере заметка остаётся
    audio_secs = Column(Integer)             # есть голосовая запись, сама она в note_audio_part (старые — в note_audio)
    audio_mime = Column(String(40))
    audio_kind = Column(String(10))          # call — запись звонка, пусто — надиктовано
    audio_state = Column(String(10))         # запись прервалась: full — нет места, error и cut — сбой
    source = Column(String(80))              # добавила программа: откуда жалоба или комментарий (user_id пустой)
    link = Column(Text)                      # ссылка на отзыв
    ru = Column(Text)                        # готовый перевод на русский, если его дал Google
    created_at = Column(DateTime, default=utcnow, index=True)
    company = relationship("Company", back_populates="notes")


class NoteAudioPart(Base):
    """Кусок голосовой записи. Длинная запись приходит частями, часто ещё до того, как закончилась."""
    __tablename__ = "note_audio_part"
    __table_args__ = (UniqueConstraint("note_uid", "start"),)
    id = Column(Integer, primary_key=True)
    note_uid = Column(String(40), index=True, nullable=False)
    start = Column(Integer, nullable=False)          # номер первого 5-секундного кусочка
    count = Column(Integer, nullable=False)
    data = Column(LargeBinary, nullable=False)


class NoteAudio(Base):
    """Голосовая запись заметки. Отдельно от заметок, чтобы списки лидов не тянули звук."""
    __tablename__ = "note_audio"
    note_id = Column(Integer, primary_key=True, autoincrement=False)
    mime = Column(String(40), nullable=False)
    data = Column(LargeBinary, nullable=False)


class NoteText(Base):
    """Расшифровка голосовой записи и её переводы. Делается по нажатию, кусками."""
    __tablename__ = "note_text"
    note_id = Column(Integer, primary_key=True, autoincrement=False)
    pos = Column(Integer, default=0)                 # сколько секунд записи уже распознано
    text = Column(Text, default="")
    lang = Column(String(5))
    done = Column(Boolean, default=False)
    tr = Column(JSON, default=dict)                  # {"en": {"pos", "text", "done"}}


class Shot(Base):
    """Скриншот продукта лида: ссылка на экран в App Store или JPEG мобильной версии сайта (base64)."""
    __tablename__ = "shots"
    company_id = Column(Integer, ForeignKey("companies.id"), primary_key=True)
    kind = Column(String(10))                # app / site
    url = Column(String(1000))
    data = Column(Text)
    label = Column(String(300))
    error = Column(String(300))
    checked_at = Column(DateTime)


class ThreadMessage(Base):
    """Ручная переписка с лидом по каналу: наш крючок, ответ клиента, наш следующий ответ (черновик → отправлено)."""
    __tablename__ = "lead_thread"
    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), index=True)
    channel = Column(String(20))
    direction = Column(String(3))            # out / in
    text = Column(Text)
    status = Column(String(12), default="sent", index=True)  # draft / sent / received
    user_id = Column(Integer)
    meta = Column(JSON)                      # intent, stage, совет менеджеру
    created_at = Column(DateTime, default=utcnow, index=True)
    sent_at = Column(DateTime)


TAG_SUGGESTIONS = ["интересно", "ждём ответа", "созвон", "нужно КП", "follow-up", "не сейчас", "партнёр",
                   "нет ЛПР", "нет контакта", "отказ"]
