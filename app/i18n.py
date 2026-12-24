"""Языки приложения менеджера: русский, английский, турецкий. Админка остаётся на русском.

Ключ перевода — сама русская строка, поэтому непереведённое показывается по-русски, а не пропадает.
Переводы интерфейса лежат здесь, переводы данных о лидах — в базе (KV «i18n»): репозиторий открытый.
"""
import re

from jinja2 import pass_context

LANGS = {"ru": "Русский", "en": "English", "tr": "Türkçe"}
COOKIE = "lang"

# русский | английский | турецкий
_TABLE = """
Лидогенератор | Lead Generator | Lead Generator
Меню | Menu | Menü
Язык | Language | Dil
идёт запуск | running | çalışıyor
Новые | New | Yeni
Требуют внимания | Need attention | İlgi bekleyenler
Приложение на телефон | Phone app | Telefon uygulaması
Тёмная тема | Dark theme | Koyu tema
Выйти | Log out | Çıkış
Владелец | Owner | Yönetici
Вы смотрите как {name}. Ваши действия записываются на вас. | You are viewing as {name}. Your actions are recorded under your own name. | {name} olarak görüntülüyorsunuz. İşlemleriniz kendi adınıza kaydedilir.
Вернуться к себе | Back to my account | Kendi hesabıma dön
скопировано ✓ | copied ✓ | kopyalandı ✓
Новые лиды | New leads | Yeni müşteri adayları
Требуют внимания: | Need attention: | İlgi bekleyenler:
Требуют внимания · | Need attention · | İlgi bekleyenler ·
ответили или пора повторить | replied or time to follow up | yanıt verdi veya tekrar yazma zamanı
Другие лиды | Other leads | Diğer adaylar
не оценён | not rated | puanlanmadı
Новых лидов нет | No new leads | Yeni aday yok
Когда вам назначат новых, они появятся здесь. | Leads assigned to you will appear here. | Size atanan adaylar burada görünür.
Пишем первым | Contact first | Önce bunlara yazın
Вторая очередь | Second priority | İkinci öncelik
Сначала уточнить размер | Check company size first | Önce şirket büyüklüğünü kontrol edin
Слабый сигнал | Weak signal | Zayıf sinyal
Любое качество | Any quality | Tüm kaliteler
Показать | Show | Göster
сбросить | reset | sıfırla
Статусы: | Statuses: | Durumlar:
Качество | Quality | Kalite
Компания | Company | Şirket
Страна | Country | Ülke
Главный сигнал | Main signal | Ana sinyal
Сила | Strength | Güç
Канал | Channel | Kanal
Статус | Status | Durum
Добавлена | Added | Eklendi
Без кампании | No campaign | Kampanyasız
сигналов: | signals: | sinyal:
Перейти к новым | Go to new leads | Yeni adaylara git
Показаны первые | Showing the first | Gösterilen:
из | of | /
— уточните фильтр. | — narrow the filter. | — filtreyi daraltın.
Сменить статус | Change status | Durumu değiştir
Кампания: | Campaign: | Kampanya:
Переписка | Conversation | Yazışma
Кто написал | Who wrote | Kim yazdı
Клиент ответил | Client replied | Müşteri yanıtladı
Мы написали | We wrote | Biz yazdık
Вставьте сообщение или итог звонка | Paste the message or call summary | Mesajı veya görüşme özetini yapıştırın
Текст сообщения | Message text | Mesaj metni
Записать | Save | Kaydet
Клиент | Client | Müşteri
Мы | We | Biz
· записал(а) | · logged by | · kaydeden:
Пока пусто. Когда вы отмечаете «Отправлено», текст попадает сюда сам. | Nothing yet. When you mark a message as sent, its text appears here automatically. | Henüz boş. «Gönderildi» olarak işaretlediğinizde metin buraya otomatik eklenir.
Теги | Tags | Etiketler
интересно, созвон, follow-up | interested, call, follow-up | ilgili, görüşme, takip
Сохранить | Save | Kaydet
Следующий шаг | Next step | Sonraki adım
Например: написать в LinkedIn, созвон, отправить КП | For example: write on LinkedIn, call, send a proposal | Örneğin: LinkedIn'den yaz, ara, teklif gönder
Заметки | Notes | Notlar
Что ответил, о чём договорились, что сделать дальше | What they said, what you agreed, what to do next | Ne yanıt verdi, ne kararlaştırıldı, sırada ne var
Добавить заметку | Add note | Not ekle
Удалить | Delete | Sil
Удалить заметку | Delete note | Notu sil
Кампания | Campaign | Kampanya
Все кампании · | All campaigns · | Tüm kampanyalar ·
Общий контакт | General contact | Genel iletişim
✓ Отправлено | ✓ Sent | ✓ Gönderildi
отменить | undo | geri al
Позвонить | Call | Ara
Скопировать и найти в LinkedIn | Copy and find on LinkedIn | Kopyala ve LinkedIn'de bul
Найти в LinkedIn | Find on LinkedIn | LinkedIn'de bul
Скопировать и написать письмо | Copy and write an email | Kopyala ve e-posta yaz
Написать письмо | Write an email | E-posta yaz
Скопировать и открыть {name} | Copy and open {name} | Kopyala ve aç: {name}
Открыть {name} | Open {name} | Aç: {name}
Позвонил | Called | Arandı
Отправлено | Sent | Gönderildi
Скопировать текст | Copy text | Metni kopyala
Набрать ещё раз | Call again | Tekrar ara
Открыть ещё раз | Open again | Tekrar aç
Другой текст и контакт | Other text and contact | Başka metin ve kişi
Если приняли и молчат | If they accepted but stay silent | Kabul edip yanıt vermezse
: скопировать | : copy | : kopyala
Контакт скопирован | Contact copied | İletişim bilgisi kopyalandı
Скопировать контакт | Copy contact | İletişim bilgisini kopyala
откуда ↗ | source ↗ | kaynak ↗
Нашли ЛПРа? Ссылка, номер или почта | Found the decision maker? Link, number or email | Karar vericiyi buldunuz mu? Bağlantı, numara veya e-posta
Контакт ЛПРа | Decision maker's contact | Karar vericinin iletişim bilgisi
Имя | Name | Ad
Добавить | Add | Ekle
Сила сигналов, максимум 100 | Signal strength, maximum 100 | Sinyal gücü, en fazla 100
сила | strength | güç
{n} чел. | {n} employees | {n} çalışan
размер неизвестен | size unknown | büyüklük bilinmiyor
пора повторить · писали | time to follow up · last message | tekrar yazma zamanı · son mesaj
ответили | replied | yanıt verdi
Отсеяли: | Rejected: | Elendi:
Возможна защита от кредиторов: | Possible creditor protection: | Konkordato olabilir:
проверить ↗ | check ↗ | kontrol et ↗
Сколько сотрудников? ↗ | How many employees? ↗ | Kaç çalışan var? ↗
меньше | fewer | daha az
больше | more | daha fazla
О компании | About the company | Şirket hakkında
Чем занимается: | What it does: | Faaliyeti:
не указано | not specified | belirtilmemiş
Рынки: | Markets: | Pazarlar:
Сотрудников: | Employees: | Çalışan sayısı:
неизвестно | unknown | bilinmiyor
Главный: | Head: | Yönetici:
не найден | not found | bulunamadı
Территория: | Locations: | Bölge:
Сайт: | Website: | Web sitesi:
Сигнал и проверки | Signal and checks | Sinyal ve kontroller
дата не указана | no date given | tarih belirtilmemiş
Источник ↗ | Source ↗ | Kaynak ↗
Повода написать пока нет. | No reason to write yet. | Henüz yazmak için bir neden yok.
Повод | Reason | Neden
Рост | Growth | Büyüme
Контакт | Contact | İletişim
Есть офис в России: программы для управления бизнесом туда поставлять нельзя. | Has an office in Russia: business management software must not be supplied there. | Rusya'da ofisi var: oraya işletme yönetim yazılımı sağlanamaz.
есть | yes | var
нет | no | yok
Перед письмом: | Before writing: | Yazmadan önce:
банкротства ↗ | bankruptcies ↗ | iflas kayıtları ↗
санкции ЕС ↗ | EU sanctions ↗ | AB yaptırımları ↗
Действия | Actions | İşlemler
Переписка и заметки | Conversation and notes | Yazışma ve notlar
Ответили | Replied | Yanıt verdi
Контакты | Contacts | İletişim
, ЛПР | , decision maker | , karar verici
, компания | , company | , şirket
, отправлено | , sent | , gönderildi
ЛПР | decision maker | karar verici
компания | company | şirket
 · отправлено | · sent | · gönderildi
 — контакт не найден | — contact not found | — iletişim bulunamadı
 — есть | — available | — var
 — нет | — none | — yok
Телефон | Phone | Telefon
Email | Email | E-posta
Форма на сайте | Website form | Sitedeki form
По сигналу | Based on the signal | Sinyale göre
Смежная услуга | Related service | İlgili hizmet
География | Geography | Coğrafya
Сервис | Service | Hizmet
Кто отвечает | Who is responsible | Kim sorumlu
Реклама в Google | Google ads | Google reklamları
Реклама в Facebook или Instagram | Facebook or Instagram ads | Facebook veya Instagram reklamları
Посты в соцсетях за 30 дней | Social media posts in the last 30 days | Son 30 günde sosyal medya paylaşımı
Горячий | Hot | Sıcak
Тёплый | Warm | Ilık
Холодный | Cold | Soğuk
Новая | New | Yeni
Нужен домен | Domain needed | Alan adı gerekli
Обогащена | Enriched | Bilgiler tamamlandı
Сайт недоступен | Website unavailable | Siteye ulaşılamıyor
Не подходит | Not a fit | Uygun değil
Ручная проверка | Manual review | Elle kontrol
Письмо готовится | Email in preparation | E-posta hazırlanıyor
В контакте | In contact | İletişimde
Не сейчас | Not now | Şimdi değil
КП отправлено | Proposal sent | Teklif gönderildi
Сделка | Won | Kazanıldı
Отписался | Unsubscribed | Listeden çıktı
Пора повторить | Time to follow up | Tekrar yazma zamanı
Ответил, ваш ход | Replied, your turn | Yanıt verdi, sıra sizde
Ищут человека улучшать процессы | Hiring someone to improve processes | Süreç iyileştirme için eleman arıyor
Вакансия на ручную работу, которую мы автоматизируем | Hiring for manual work we can automate | Otomatikleştirebileceğimiz bir iş için eleman arıyor
Купили другую компанию | Acquired another company | Başka bir şirket satın aldı
Новый директор или глава операций | New CEO or head of operations | Yeni genel müdür veya operasyon müdürü
Свои машины ходят в ЕС через Болгарию (ENS) | Own trucks go to the EU via Bulgaria (ENS) | Kendi araçları Bulgaristan üzerinden AB'ye gidiyor (ENS)
Новый склад или офис | New warehouse or office | Yeni depo veya ofis
Купили много машин | Bought many vehicles | Çok sayıda araç aldı
Вакансия без описания процесса | Job ad without a process description | Süreç tarifi olmayan iş ilanı
На сайте видна ручная работа | Manual work visible on the website | Sitede elle yapılan işler görülüyor
Нанимают людей | Hiring | Eleman alıyor
Получили инвестиции | Raised investment | Yatırım aldı
генеральный директор | CEO | genel müdür
интересно | interested | ilgili
ждём ответа | awaiting reply | yanıt bekleniyor
созвон | call | görüşme
нужно КП | needs proposal | teklif istiyor
follow-up | follow-up | takip
не сейчас | not now | şimdi değil
партнёр | partner | iş ortağı
горячий | hot | sıcak
холодный | cold | soğuk
нет ЛПР | no decision maker | karar verici yok
нет контакта | no contact | iletişim yok
отказ | declined | ret
меньше 50 | fewer than 50 | 50'den az
больше 300 | more than 300 | 300'den fazla
Название есть в санкционном списке ЕС | The name is on the EU sanctions list | İsim AB yaptırım listesinde
Турция, логистические компании | Turkey, logistics companies | Türkiye, lojistik şirketleri
Экспедиторы, перевозчики с рейсами в ЕС и таможенные брокеры. Предлагаем наладить один процесс за фиксированную цену. | Freight forwarders, carriers with EU routes and customs brokers. We offer to fix one process for a fixed price. | Forwarder'lar, AB'ye sefer yapan nakliyeciler ve gümrük müşavirleri. Tek bir süreci sabit fiyatla iyileştirmeyi teklif ediyoruz.
Приложение уже установлено. | The app is already installed. | Uygulama zaten yüklü.
Вы открыли его с экрана телефона. | You opened it from your home screen. | Ana ekrandan açtınız.
Откройте этот сайт в Safari. | Open this site in Safari. | Bu siteyi Safari'de açın.
Нажмите «Поделиться», затем «На экран „Домой“». | Tap Share, then Add to Home Screen. | Paylaş'a, ardından Ana Ekrana Ekle'ye dokunun.
Нажмите «Добавить» и откройте значок «Leads». | Tap Add and open the Leads icon. | Ekle'ye dokunun ve Leads simgesini açın.
Войдите ещё раз с логином и паролем: у приложения свой вход. | Log in again: the app has its own login. | Tekrar giriş yapın: uygulamanın girişi ayrıdır.
Установить приложение | Install the app | Uygulamayı yükle
Откройте этот сайт в Chrome. | Open this site in Chrome. | Bu siteyi Chrome'da açın.
Откройте меню ⋮ и нажмите «Установить приложение» или «Добавить на главный экран». | Open the ⋮ menu and tap Install app or Add to Home screen. | ⋮ menüsünü açın, Uygulamayı yükle veya Ana ekrana ekle'ye dokunun.
Откройте значок «Leads». | Open the Leads icon. | Leads simgesini açın.
Перейти к лидам | Go to leads | Adaylara git
Вход | Log in | Giriş
Логин или email | Login or email | Kullanıcı adı veya e-posta
Пароль | Password | Şifre
Войти | Log in | Giriş yap
Владелец входит без логина, только с паролем. | The owner logs in with a password only. | Yönetici yalnızca şifreyle giriş yapar.
Неверный логин или пароль | Wrong login or password | Kullanıcı adı veya şifre yanlış
Слишком много попыток. Подождите 15 минут | Too many attempts. Wait 15 minutes | Çok fazla deneme. 15 dakika bekleyin
Приглашение | Invitation | Davet
{name}, задайте пароль | {name}, set your password | {name}, şifrenizi belirleyin
Ваш логин: | Your login: | Kullanıcı adınız:
Новый пароль, от {n} символов | New password, at least {n} characters | Yeni şifre, en az {n} karakter
Новый пароль | New password | Yeni şifre
Повторите пароль | Repeat the password | Şifreyi tekrarlayın
Сохранить и войти | Save and log in | Kaydet ve giriş yap
Ссылка не работает | This link does not work | Bağlantı çalışmıyor
Она уже использована или устарела. Попросите новую у того, кто вас пригласил. | It has been used or has expired. Ask the person who invited you for a new one. | Kullanılmış veya süresi dolmuş. Sizi davet eden kişiden yenisini isteyin.
Войти с паролем | Log in with a password | Şifreyle giriş yap
Пароли не совпадают | The passwords do not match | Şifreler aynı değil
Слишком длинный пароль | The password is too long | Şifre çok uzun
Пароль сохранён, вы вошли | Password saved, you are logged in | Şifre kaydedildi, giriş yaptınız
Этот раздел или лид вам недоступен | You do not have access to this section or lead | Bu bölüme veya adaya erişiminiz yok
Компания не найдена | Company not found | Şirket bulunamadı
Лид не найден | Lead not found | Aday bulunamadı
Контакт не найден | Contact not found | İletişim bulunamadı
Не понял контакт: нужна ссылка linkedin.com/in/…, X или Telegram, номер WhatsApp или почта | Contact not recognised: use a linkedin.com/in/… link, X or Telegram, a WhatsApp number or an email | İletişim anlaşılamadı: linkedin.com/in/… bağlantısı, X veya Telegram, WhatsApp numarası ya da e-posta girin
Не записано: проверьте текст и канал | Not saved: check the text and channel | Kaydedilmedi: metni ve kanalı kontrol edin
Записано в переписку | Saved to the conversation | Yazışmaya kaydedildi
Следующий шаг сохранён | Next step saved | Sonraki adım kaydedildi
Теги сохранены | Tags saved | Etiketler kaydedildi
Заметка добавлена | Note added | Not eklendi
Заметка удалена | Note deleted | Not silindi
размер подходит, лид в очереди | size fits, the lead is in the queue | büyüklük uygun, aday sırada
отсеяли по размеру | rejected by size | büyüklük nedeniyle elendi
В работе | In progress | Devam eden
Все в работе | All in progress | Devam edenlerin tümü
Все лиды | All leads | Tüm adaylar
Все статусы | All statuses | Tüm durumlar
Новый | New | Yeni
Первое сообщение отправлено | First message sent | İlk mesaj gönderildi
Ведётся коммуникация | In conversation | Görüşme sürüyor
Ожидается встреча | Meeting planned | Toplantı bekleniyor
Получен отказ | Declined | Reddedildi
Игнор или ошибка | No reply or error | Yanıt yok veya hata
Архив | Archive | Arşiv
Фильтры и сортировка | Filters and sorting | Filtreler ve sıralama
Сортировка | Sorting | Sıralama
Поиск по названию или сайту | Search by name or website | İsim veya site ile ara
Сначала сильные | Strongest first | Önce en güçlüler
Сначала добавленные недавно | Recently added first | Önce son eklenenler
Сначала последние изменения | Recently changed first | Önce son değişenler
По названию | By name | İsme göre
По статусу | By status | Duruma göre
Подробнее | More | Daha fazla
Найти ЛПРа в LinkedIn | Find the decision maker on LinkedIn | Karar vericiyi LinkedIn'de bul
Другой вариант | Other version | Başka seçenek
Готового текста нет. | No ready text. | Hazır metin yok.
Написал ещё раз | Wrote again | Tekrar yazdım
Текст скопирован | Text copied | Metin kopyalandı
Статус сохранён | Status saved | Durum kaydedildi
Не сохранилось. Обновите страницу и попробуйте ещё раз | Not saved. Refresh the page and try again | Kaydedilmedi. Sayfayı yenileyip tekrar deneyin
Нажмите на контакт: текст скопируется, чат откроется. Отправили — поставьте галочку и смените статус. | Click a contact: the text is copied and the chat opens. Once sent, tick the box and change the status. | Kişiye tıklayın: metin kopyalanır, sohbet açılır. Gönderince kutuyu işaretleyin ve durumu değiştirin.
Здесь появятся лиды, у которых вы сменили статус. | Leads whose status you changed will appear here. | Durumunu değiştirdiğiniz adaylar burada görünür.
номер проверен | number checked | numara kontrol edildi
на сайте этого номера больше нет | this number is no longer on the website | bu numara artık sitede yok
на сайте есть метка рекламы | ad tag found on the website | sitede reklam etiketi var
сотрудничество и продажи | partnerships and sales | iş birliği ve satış
CEO, генеральный директор | CEO | genel müdür
COO, операционный директор | COO | operasyon direktörü
отмечено | marked | işaretlendi
отметка снята | mark removed | işaret kaldırıldı
"""

UI: dict[str, tuple[str, str]] = {}
for _line in _TABLE.strip("\n").split("\n"):
    _ru, _en, _tr = _line.split(" | ")
    UI[_ru] = (_en, _tr)
for _k in (" · отправлено", " — контакт не найден", " — есть", " — нет"):      # приклеиваются к слову слева
    UI[_k] = tuple(" " + v.strip() for v in UI[_k])

# строки, которые собирает код: {…} внутри переводится отдельно
_PATTERNS = [
    (re.compile(r"^Размер вне 50–300: (.+) чел\.$"), "Size outside 50–300: {} employees", "Büyüklük 50–300 dışında: {} çalışan"),
    (re.compile(r"^Нужно не меньше (\d+) символов$"), "At least {} characters required", "En az {} karakter gerekli"),
    (re.compile(r"^около (.+)$"), "about {}", "yaklaşık {}"),
    (re.compile(r"^сохранено, сила (\d+)$"), "saved, strength {}", "kaydedildi, güç {}"),
    (re.compile(r"^контакт сохранён, сила (\d+)$"), "contact saved, strength {}", "iletişim kaydedildi, güç {}"),
    (re.compile(r"^статус «(.+)»$"), "status: {}", "durum: {}"),
]


def tr(s: str | None, lang: str, data: dict | None = None) -> str | None:
    if not s or lang == "ru":
        return s
    i = 0 if lang == "en" else 1
    if s in UI:
        return UI[s][i]
    if data and s in data:
        return data[s].get(lang) or s
    for rx, *out in _PATTERNS:
        m = rx.match(s)
        if m:
            return out[i].format(tr(m[1], lang, data))
    return s


def pick(request) -> str:
    """Язык страницы. В админке всегда русский; у менеджера — выбранный, иначе язык телефона или браузера."""
    user = getattr(request.state, "user", None)
    if user and user.role == "superadmin":
        return "ru"
    lang = request.cookies.get(COOKIE)
    if lang in LANGS:
        return lang
    for part in request.headers.get("accept-language", "").lower().split(","):
        if part.strip()[:2] in LANGS:
            return part.strip()[:2]
    return "en" if request.headers.get("accept-language") else "ru"


def data_of(request) -> dict:
    """Переводы данных о лидах из базы, один раз на запрос."""
    if not hasattr(request.state, "i18n"):
        from .models import KV
        db = getattr(request.state, "db", None)
        row = db.get(KV, "i18n") if db else None
        request.state.i18n = (row.value if row else None) or {}
    return request.state.i18n


def say(request, s: str | None) -> str | None:
    lang = pick(request)
    return s if lang == "ru" else tr(s, lang, data_of(request))


def flash(request, s: str) -> str:
    """Сообщение после действия: либо целиком из словаря, либо «Название компании: что сделано»."""
    done = say(request, s)
    if done == s and ": " in s:
        name, rest = s.split(": ", 1)
        return f"{name}: {say(request, rest)}"
    return done


def untag(request, t: str) -> str:
    """Тег, введённый на языке интерфейса, хранится по-русски, чтобы у всей команды он был один."""
    from .models import TAG_SUGGESTIONS
    return next((k for k in TAG_SUGGESTIONS if (say(request, k) or "").lower() == t.lower()), t)


@pass_context
def _(ctx, s, **kw):
    out = say(ctx["request"], s)
    return out.format(**kw) if kw and out else out


@pass_context
def hint(ctx, ru):
    """Перевод турецкого сообщения под полем. Турку он не нужен; без английского перевода лучше пусто, чем по-русски."""
    lang = pick(ctx["request"])
    if lang == "ru":
        return ru
    return "" if lang == "tr" else (data_of(ctx["request"]).get(ru or "") or {}).get("en") or ""


@pass_context
def lang_of(ctx):
    return pick(ctx["request"])


def merge(db, new: dict) -> int:
    """Переводы из загруженного файла: {русская строка: {"en": …, "tr": …}}."""
    from .models import KV
    good = {str(k)[:1000]: {x: str(v[x])[:1000] for x in ("en", "tr") if v.get(x)} for k, v in new.items() if isinstance(v, dict)}
    row = db.get(KV, "i18n")
    if row is None:
        db.add(KV(key="i18n", value=good))
    else:
        row.value = {**(row.value or {}), **good}
    return len(good)
