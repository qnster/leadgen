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
Новых лидов нет | No new leads | Yeni aday yok
Когда вам назначат новых, они появятся здесь. | Leads assigned to you will appear here. | Size atanan adaylar burada görünür.
Пишем первым | Contact first | Önce bunlara yazın
Вторая очередь | Second priority | İkinci öncelik
Сначала уточнить размер | Check company size first | Önce şirket büyüklüğünü kontrol edin
Слабый сигнал | Weak signal | Zayıf sinyal
Показать | Show | Göster
сбросить | reset | sıfırla
Статусы: | Statuses: | Durumlar:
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
Клиент ответил | Client replied | Müşteri yanıtladı
Текст сообщения | Message text | Mesaj metni
Записать | Save | Kaydet
Клиент | Client | Müşteri
Мы | We | Biz
· записал(а) | · logged by | · kaydeden:
Теги | Tags | Etiketler
Сохранить | Save | Kaydet
Следующий шаг | Next step | Sonraki adım
Удалить | Delete | Sil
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
Реклама | Ads | Reklam
Инвестиции | Investment | Yatırım
Сигнал | Signal | Sinyal
Второй сигнал | Second signal | İkinci sinyal
Ищут CRM, ERP, RevOps или IT-менеджера | Hiring a CRM, ERP, RevOps or IT manager | CRM, ERP, RevOps veya BT yöneticisi arıyorlar
Платят за рекламу, а заявки принимают вручную | Paying for ads but handling requests by hand | Reklam veriyorlar ama talepleri elle alıyorlar
Объявили закупку или ищут поставщика | Announced a tender or looking for a supplier | İhale açtılar veya tedarikçi arıyorlar
Знакомый ЛПР перешёл в эту компанию | A known decision maker joined this company | Tanıdık karar verici bu şirkete geçti
Быстро растёт отдел | A department is growing fast | Bir departman hızla büyüyor
Нанимают в новом городе или стране | Hiring in a new city or country | Yeni bir şehirde veya ülkede işe alıyorlar
ЛПР реагирует на посты конкурентов | Decision maker engages with competitors | Karar verici rakiplerin paylaşımlarına tepki veriyor
ЛПР обсуждает нашу тему | Decision maker discusses our topic | Karar verici konumuz hakkında yazıyor
Новый руководитель: CEO, COO, CTO, CIO или CMO | New executive: CEO, COO, CTO, CIO or CMO | Yeni yönetici: CEO, COO, CTO, CIO veya CMO
Ручной труд не справляется: ищут нескольких людей или вакансия висит дольше 30 дней | Manual work is not keeping up: several people wanted or the job is open for over 30 days | Elle yapılan iş yetişmiyor: birkaç kişi aranıyor veya ilan 30 günden uzun süredir açık
Увидели сигнал в LinkedIn или отзывах? | Saw a signal on LinkedIn or in reviews? | LinkedIn'de veya yorumlarda sinyal gördünüz mü?
В свежих отзывах жалуются на хаос в работе | Recent reviews complain about messy operations | Yeni yorumlarda işleyiş karmaşasından şikayet var
Отзывы в сообщении не упоминайте: спросите мягко, как у них устроен приём заявок | Do not mention the reviews: ask gently how they handle requests | Mesajda yorumlardan bahsetmeyin: talepleri nasıl aldıklarını nazikçe sorun
Жалобы отмечайте, если за 3 месяца их две и больше: не отвечают, потеряли заказ или бронь, путаница между менеджерами | Mark complaints if there are two or more in 3 months: no reply, lost order or booking, managers mixing things up | 3 ayda iki veya daha fazla şikayet varsa işaretleyin: yanıt yok, kayıp sipariş veya rezervasyon, yöneticiler arasında karışıklık
Отметить | Mark | İşaretle
обычный найм баллов не даёт | ordinary hiring gives no points | sıradan işe alım puan vermez
Заявки принимают вручную | Requests handled by hand | Talepler elle alınıyor
Проверить | Check | Kontrol et
Убрать | Remove | Kaldır
Соцсети | Social media | Sosyal medya
вакансий: {n} | open jobs: {n} | açık ilan: {n}
последняя {d} | last seen {d} | son görülme {d}
последний {d} | last post {d} | son paylaşım {d}
отметили вы | marked by you | siz işaretlediniz
на сайте нет соцсетей | no social media on the website | sitede sosyal medya yok
нужно посмотреть | needs a look | bakılması gerekiyor
Инвестиции в новостях | Investment in the news | Haberlerde yatırım
Санкции ЕС | EU sanctions | AB yaptırımları
Банкротство в новостях | Bankruptcy in the news | Haberlerde iflas
В телефоне закончилось место. Удалите лишнее и попробуйте снова. | Your phone is out of space. Delete something and try again. | Telefonda yer kalmadı. Yer açıp tekrar deneyin.
Не получилось начать запись. Попробуйте ещё раз. | Could not start recording. Please try again. | Kayıt başlatılamadı. Tekrar deneyin.
Закончилось место в телефоне. Записанное сохранено: {t}. Освободите место, чтобы записывать дальше. | Your phone ran out of space. Saved so far: {t}. Free up space to keep recording. | Telefonda yer kalmadı. Kaydedilen süre: {t}. Devam etmek için yer açın.
Запись прервалась из-за ошибки. Всё, что успело записаться, сохранено. | Recording stopped because of an error. Everything recorded so far is saved. | Kayıt bir hata nedeniyle durdu. O ana kadar kaydedilenler saklandı.
Достигнут предел в 3 часа. Запись сохранена. | The 3-hour limit is reached. The recording is saved. | 3 saatlik sınıra ulaşıldı. Kayıt saklandı.
Микрофон занят или приложение свёрнуто: звук сейчас не пишется | The microphone is busy or the app is in the background: sound is not being recorded | Mikrofon meşgul veya uygulama arka planda: şu anda ses kaydedilmiyor
Сначала нажмите «Готово» | Press Done first | Önce Tamam'a basın
Удалить эту запись? | Delete this recording? | Bu kayıt silinsin mi?
прервана: закончилось место | cut off: no space left | kesildi: yer kalmadı
прервана из-за ошибки | cut off by an error | hata nedeniyle kesildi
на сервере нет места, запись в телефоне | server is full, kept on this device | sunucuda yer yok, kayıt cihazda
Надиктовать | Record voice | Sesli kaydet
Надиктовать или записать звонок | Record voice or a call | Ses veya arama kaydet
Звонок | Call | Arama
Предупредите собеседника, что разговор записывается. | Tell the other person that the call is being recorded. | Karşı tarafa görüşmenin kaydedildiğini söyleyin.
Начать запись | Start recording | Kaydı başlat
Выбрать файл записи | Choose a recording | Kayıt dosyası seç
В текст | To text | Metne çevir
Распознаю… {p}% | Transcribing… {p}% | Metne çevriliyor… %{p}
Перевожу… | Translating… | Çevriliyor…
оригинал | original | orijinal
Речь не распознана | No speech found | Konuşma bulunamadı
Продолжить | Continue | Devam et
Расшифровка ещё не подключена | Transcription is not set up yet | Metne çevirme henüz kurulmadı
Лимит расшифровки исчерпан. Готовое сохранено, продолжить можно через {m} мин. | Transcription limit reached. Progress is saved, continue in {m} min. | Metne çevirme sınırına ulaşıldı. İlerleme kaydedildi, {m} dk sonra devam edin.
Не получилось. Попробуйте ещё раз. | That did not work. Please try again. | Olmadı. Tekrar deneyin.
Эту запись не удалось распознать | This recording could not be transcribed | Bu kayıt metne çevrilemedi
Для расшифровки нужен интернет | Transcription needs an internet connection | Metne çevirmek için internet gerekli
Запись ещё не дошла до сервера | The recording has not reached the server yet | Kayıt henüz sunucuya ulaşmadı
Откройте звонок на этом компьютере, нажмите «Начать запись», выберите экран или вкладку со звонком и включите передачу звука. Запишутся оба голоса. | Open the call on this computer, press Start recording, choose the screen or tab with the call and turn on audio sharing. Both voices are recorded. | Aramayı bu bilgisayarda açın, Kaydı başlat'a basın, aramanın olduğu ekranı veya sekmeyi seçip ses paylaşımını açın. İki ses de kaydedilir.
Телефон не даёт приложениям записывать звонок. Запишите его функцией записи самого телефона, потом выберите файл здесь. | Phones do not let apps record calls. Record it with the phone's own call recorder, then choose the file here. | Telefonlar uygulamaların arama kaydetmesine izin vermez. Telefonun kendi arama kaydıyla kaydedin, sonra dosyayı burada seçin.
Звук не включён. Начните ещё раз и включите передачу звука. | Audio is off. Start again and turn on audio sharing. | Ses kapalı. Yeniden başlatıp ses paylaşımını açın.
Этот файл не подходит: нужна аудиозапись до 60 МБ | This file does not fit: choose an audio recording up to 60 MB | Bu dosya uygun değil: en fazla 60 MB ses kaydı seçin
Сохраняю файл… | Saving the file… | Dosya kaydediliyor…
Готово | Done | Tamam
Отмена | Cancel | İptal
не отправлена: лид уже не ваш | not sent: this lead is no longer yours | gönderilmedi: bu aday artık sizde değil
удалена у сотрудника | deleted by the employee | çalışan sildi
Удалить у себя | Delete for me | Benden sil
Удалено у вас | Deleted for you | Sizden silindi
Без сети эту запись не послушать | This recording needs an internet connection | Bu kaydı dinlemek için internet gerekli
Запись голоса здесь не работает | Voice recording does not work here | Ses kaydı burada çalışmıyor
Разрешите доступ к микрофону | Allow access to the microphone | Mikrofon erişimine izin verin
Нет сети. Заметки сохранятся на телефоне и отправятся сами. | You are offline. Notes are kept on this device and sent automatically. | İnternet yok. Notlar cihazda saklanır ve kendiliğinden gönderilir.
Заметка | Note | Not
Напишите заметку | Write a note | Not yazın
Заметка сохранена | Note saved | Not kaydedildi
Перевод | Translation | Çeviri
Что отправляли | Sent messages | Gönderilen mesajlar
Сигналы | Signals | Sinyaller
Другой вариант текста | Another message | Başka bir mesaj
Открыть страницу лида | Open lead page | Müşteri sayfasını aç
Жалобы в отзывах Google | Complaints in Google reviews | Google yorumlarında şikayet
ЛПР реагирует на нашу тему в LinkedIn | Decision maker engages with our topic on LinkedIn | Karar verici LinkedIn'de konumuzla ilgileniyor
комментариев: {c}, лайков: {l} | comments: {c}, likes: {l} | yorum: {c}, beğeni: {l}
Жалобы на Şikayetvar | Complaints on Şikayetvar | Şikayetvar'da şikayet
не нашли страницу компании | company page not found | şirket sayfası bulunamadı
всего: {n}, похожих свежих жалоб: {h} | total: {n}, similar recent complaints: {h} | toplam: {n}, benzer yeni şikayet: {h}
Жалобы и отзывы клиентов | Customer complaints and reviews | Müşteri şikayetleri ve yorumları
жалоба | complaint | şikayet
Оригинал | Original | Orijinal
Открыть отзыв | Open review | Yorumu aç
Перевод ещё не подключён | Translation is not connected yet | Çeviri henüz bağlı değil
В сообщении клиенту отзывы не упоминайте. | Do not mention reviews in your message. | Mesajınızda yorumlardan bahsetmeyin.
не отвечают | no reply | cevap vermiyorlar
потеряли заказ или бронь | lost order or booking | kaybolan sipariş veya rezervasyon
путаница между сотрудниками | staff confusion | çalışanlar arasında karışıklık
задержки | delays | gecikmeler
цена и доплаты | price and extra charges | fiyat ve ek ücretler
грубость или безразличие | rudeness or indifference | kabalık veya ilgisizlik
качество, чистота или порча | quality, cleanliness or damage | kalite, temizlik veya hasar
Закрыть | Close | Kapat
Скопировать текст | Copy text | Metni kopyala
Набрать ещё раз | Call again | Tekrar ara
Открыть ещё раз | Open again | Tekrar aç
Другой текст и контакт | Other text and contact | Başka metin ve kişi
Если приняли и молчат | If they accepted but stay silent | Kabul edip yanıt vermezse
: скопировать | : copy | : kopyala
Контакт скопирован | Contact copied | İletişim bilgisi kopyalandı
Скопировать контакт | Copy contact | İletişim bilgisini kopyala
откуда ↗ | source ↗ | kaynak ↗
Контакт ЛПРа | Decision maker's contact | Karar vericinin iletişim bilgisi
Имя | Name | Ad
Добавить | Add | Ekle
Сила сигналов, максимум 100 | Signal strength, maximum 100 | Sinyal gücü, en fazla 100
сила | strength | güç
{n} чел. | {n} employees | {n} çalışan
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
дата не указана | no date given | tarih belirtilmemiş
Источник ↗ | Source ↗ | Kaynak ↗
Повода написать пока нет. | No reason to write yet. | Henüz yazmak için bir neden yok.
Контакт | Contact | İletişim
Есть офис в России: программы для управления бизнесом туда поставлять нельзя. | Has an office in Russia: business management software must not be supplied there. | Rusya'da ofisi var: oraya işletme yönetim yazılımı sağlanamaz.
есть | yes | var
нет | no | yok
Действия | Actions | İşlemler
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
нет ЛПР | no decision maker | karar verici yok
нет контакта | no contact | iletişim yok
отказ | declined | ret
меньше 50 | fewer than 50 | 50'den az
меньше 30 | fewer than 30 | 30'dan az
меньше 20 | fewer than 20 | 20'den az
Турция, производители оборудования | Turkey, equipment manufacturers | Türkiye, ekipman üreticileri
Делает или экспортирует оборудование, запчасти, электротехнику | Makes or exports equipment, spare parts or electrical goods | Ekipman, yedek parça veya elektrik ürünleri üretir ya da ihraç eder
Турция, импортёры и дистрибьюторы | Turkey, importers and distributors | Türkiye, ithalatçılar ve distribütörler
Турция, отели и туризм | Turkey, hotels and tourism | Türkiye, oteller ve turizm
Турция, недвижимость | Turkey, real estate | Türkiye, gayrimenkul
Свой отдел логистики, склада или внешней торговли | Own logistics, warehouse or foreign trade department | Kendi lojistik, depo veya dış ticaret departmanı
больше 400 | more than 400 | 400'den fazla
Ищут разработчика или IT-специалиста | Hiring a developer or IT specialist | Yazılımcı veya BT uzmanı arıyorlar
Нанимают в штат | Hiring staff | Personel alıyorlar
Ищут разработчика или оптимизатора | Hiring a developer or process improver | Yazılımcı veya süreç uzmanı arıyorlar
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
Новый пароль | New password | Yeni şifre
Этот раздел или лид вам недоступен | You do not have access to this section or lead | Bu bölüme veya adaya erişiminiz yok
Компания не найдена | Company not found | Şirket bulunamadı
Лид не найден | Lead not found | Aday bulunamadı
Контакт не найден | Contact not found | İletişim bulunamadı
Не понял контакт: нужна ссылка linkedin.com/in/…, X или Telegram, номер WhatsApp или почта | Contact not recognised: use a linkedin.com/in/… link, X or Telegram, a WhatsApp number or an email | İletişim anlaşılamadı: linkedin.com/in/… bağlantısı, X veya Telegram, WhatsApp numarası ya da e-posta girin
Не записано: проверьте текст и канал | Not saved: check the text and channel | Kaydedilmedi: metni ve kanalı kontrol edin
Записано в переписку | Saved to the conversation | Yazışmaya kaydedildi
Следующий шаг сохранён | Next step saved | Sonraki adım kaydedildi
Теги сохранены | Tags saved | Etiketler kaydedildi
размер подходит, лид в очереди | size fits, the lead is in the queue | büyüklük uygun, aday sırada
отсеяли по размеру | rejected by size | büyüklük nedeniyle elendi
В работе | In progress | Devam eden
Статистика | Statistics | İstatistik
Отправлено сообщений | Messages sent | Gönderilen mesajlar
Сегодня | Today | Bugün
В этом месяце | This month | Bu ay
Всего | Total | Toplam
Все в работе | All in progress | Devam edenlerin tümü
Все лиды | All leads | Tüm adaylar
Все статусы | All statuses | Tüm durumlar
Новый | New | Yeni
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
Готового текста нет. | No ready text. | Hazır metin yok.
Написал ещё раз | Wrote again | Tekrar yazdım
Текст скопирован | Text copied | Metin kopyalandı
Статус сохранён | Status saved | Durum kaydedildi
Не сохранилось. Обновите страницу и попробуйте ещё раз | Not saved. Refresh the page and try again | Kaydedilmedi. Sayfayı yenileyip tekrar deneyin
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
    (re.compile(r"^Размер вне 20–400: (.+) чел\.$"), "Size outside 20–400: {} employees", "Büyüklük 20–400 dışında: {} çalışan"),
    (re.compile(r"^Размер вне 30–300: (.+) чел\.$"), "Size outside 30–300: {} employees", "Büyüklük 30–300 dışında: {} çalışan"),
    (re.compile(r"^Размер вне 50–300: (.+) чел\.$"), "Size outside 50–300: {} employees", "Büyüklük 50–300 dışında: {} çalışan"),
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
