# BONU klinika Telegram boti + Mini App

Telegram bot, qabulga yozilish va Telegram Mini App bitta Render Web Service ichida ishlaydi. Mini App sahifasi `app.py` ichiga joylangan — alohida frontend papkasi kerak emas.

## Ichidagi funksiyalar

- `/start`, `/help`, `/book`, `/my`, `/doctors`, `/nurses`, `/services`, `/contacts`, `/admin` buyruqlari.
- Shifokor → sana → bo'sh vaqt → ism → telefon → izoh → tasdiqlash ketma-ketligida navbat olish.
- Bir shifokorning bir vaqtiga ikki bemor yozilmasligi uchun SQLite cheklovi.
- Navbatni ko'rish va bekor qilish; admin tomonidan tasdiqlash, yakunlash yoki bekor qilish.
- Yangi navbat kelganda administratorga Telegram xabari.
- CSV hisobot.
- Mini App: navbat olish, bo'sh vaqtlar, xodimlar, xizmatlar, foydalanuvchining navbatlari va admin paneli.
- Mini App foydalanuvchisini Telegram `initData` HMAC imzosi bilan serverda tekshirish.
- Standart ish jadvali: Dushanba–Shanba, 09:00–18:00; 13:00–14:00 tanaffus; yakshanba dam olish.

**Muhim:** klinikaning haqiqiy shifokor/hamshira ro'yxati, narxlari, manzili va telefon raqami siz tomondan berilmagan. Shu sababli xodimlar “namuna” deb belgilangan, xizmat narxlari esa aniqlashtiriladigan qilib qo'yilgan. Admin Mini App orqali namunaviy xodimlarni o'chirib, haqiqiy xodimlarni qo'shishi mumkin. Manzil/telefon/ish vaqtini Render Environment'dagi `CLINIC_ADDRESS`, `CLINIC_PHONE`, `CLINIC_HOURS` orqali kiritish mumkin.

## Render'ga joylash

1. ZIP faylni oching va ichidagi to'rtta faylni bitta GitHub repository'ning root qismiga yuklang: `app.py`, `requirements.txt`, `render.yaml`, `README.md`.
2. Render'da **New → Blueprint** orqali shu repository'ni ulang. Yoki **New → Web Service** tanlab quyidagilarni kiriting:
   - Runtime: `Python 3`
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
3. Render servisining **Environment** bo'limida quyidagi ikkita majburiy qiymatni kiriting:
   - `BOT_TOKEN` = BotFather bergan bot tokeni.
   - `ADMIN_ID` = administratorning Telegram raqamli ID raqami. `@username` emas. Bir nechta admin kerak bo'lsa `ADMIN_IDS=123456,789012` dan foydalaning.
4. Saqlab deploy qiling. Render avtomatik `RENDER_EXTERNAL_URL` beradi; dastur shu URL'ni Mini App manzili sifatida ishlatadi.
5. Deploy muvaffaqiyatli bo'lgach, administrator ham botga `/start` yuborsin (Telegram bot avval foydalanuvchi bilan chat boshlamagan bo'lsa unga birinchi bo'lib xabar yubora olmaydi). Mini App menyu tugmasi bot tomonidan avtomatik sozlanadi. Oddiy menyudagi `📱 Mini App` tugmasini bosganda ham ochish uchun maxsus inline tugma chiqadi.

### Render Start Command

```bash
uvicorn app:app --host 0.0.0.0 --port $PORT
```

### Administrator Telegram ID raqamini topish

Telegram'da o'zingizga ID ko'rsatuvchi ishonchli botdan raqamli ID'ingizni aniqlang. Uni Render → servis → Environment → `ADMIN_ID` qiymatiga kiriting. Bot tokenini hech kimga yubormang va GitHub'ga joylamang.

## Saqlash va Render Free rejasi haqida juda muhim eslatma

`render.yaml` hozir `plan: free` bilan berilgan, tezkor sinov va demo uchun mos. Render Free servis 15 daqiqa kiruvchi trafik bo'lmasa uxlaydi; uyg'onishi taxminan bir daqiqa olishi mumkin. Free servisning fayl tizimi vaqtinchalik: SQLite navbatlar bazasi restart, spin-down yoki redeploy paytida yo'qolishi mumkin. Render'ning o'zi Free servislarni production ilovalari uchun tavsiya qilmaydi.

**Haqiqiy klinikada bemor navbatlarini yuritishdan oldin** doimiy ishlaydigan pullik Web Service va doimiy ma'lumotlar ombori (masalan, Render Postgres) yoki pullik servisga biriktirilgan Persistent Disk sozlang. SQLite + Persistent Disk ishlatmoqchi bo'lsangiz, diskni `/var/data` ga mount qilib, Environment'da `DB_PATH=/var/data/bonu.sqlite3` kiriting. Bu kodni o'zgartirishni talab qilmaydi, faqat Render sozlamasidir.

## Muhim eslatmalar

- Mini App faqat Telegram ilovasi ichidan ochilganda to'liq ishlaydi; brauzerda to'g'ridan-to'g'ri ochilganda Telegram imzosi bo'lmagani uchun API kirishni rad etadi.
- Standart qabul jadvali demo uchun qo'yilgan. Klinikangizning haqiqiy ish vaqti farq qilsa, `app.py` ichidagi jadval funksiyasini moslashtirish kerak bo'ladi.
- Bot navbat so'rovini `Kutilmoqda` holatida yaratadi. Admin tasdiqlamaguncha bemorga tasdiqlangan deb ko'rsatilmaydi.
- Bu bot navbat boshqaruvi uchun; tashxis qo'yish, tibbiy maslahat berish yoki shoshilinch yordam o'rnini bosmaydi.
- Klinikada ishga tushirishdan oldin maxfiylik siyosati, bemor ma'lumotlarini saqlash muddati va mas'ul xodimlar bilan ishlash tartibini tekshiring.
