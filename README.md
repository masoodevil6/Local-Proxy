# Local Proxy

`local-proxy` یک پراکسی HTTP محلی و زنجیره‌ای (chained proxy) برای هدایت درخواست‌ها از طریق یک upstream proxy قابل تنظیم است. مقصد درخواست‌های HTTP می‌تواند بر اساس Profileهای فعال و Routeهای TOML بازنویسی شود. درخواست‌های `CONNECT` از Routing عبور نمی‌کنند و برای ایجاد Tunnel از همان upstream استفاده می‌شوند.

## نیازمندی‌ها

- Python 3.11 یا جدیدتر
- برای اجرای برنامه هیچ وابستگی Runtime خارجی لازم نیست؛ پیاده‌سازی Runtime از کتابخانه استاندارد Python استفاده می‌کند.
- ساخت و نصب package از طریق `pyproject.toml` به backend بسته‌بندی `setuptools>=61` نیاز دارد. این نیازمندی، وابستگی زمان اجرا نیست.

## نصب و اجرا

در Windows، از ریشه پروژه می‌توانید یک virtual environment بسازید و package را نصب کنید:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install .
```

فرمان نصب از backend تعریف‌شده در `pyproject.toml` استفاده می‌کند. در این پروژه، نصب package در محیط آفلاین مستقلاً تأیید نشده است؛ اگر build backend در محیط موجود نباشد، باید آن را از منبع مورد تأیید خودتان فراهم کنید.

پس از نصب، یک فایل پیکربندی قابل ویرایش در Current Working Directory بسازید. برنامه `config.example.toml` را خودکار بارگذاری نمی‌کند:

```powershell
Copy-Item config.example.toml config.toml
```

اجرای ماژول از checkout:

```powershell
$env:PYTHONPATH = "src"
python -m local_proxy --config config.toml
```

اگر ترمینال Windows یا خروجی redirectشده از UTF-8 استفاده نمی‌کند، برای نمایش متن فارسی CLI این متغیر را نیز پیش از اجرا تنظیم کنید:

```powershell
$env:PYTHONUTF8 = "1"
```

پس از نصب، Console Script نیز در دسترس است:

```powershell
local-proxy --config config.toml
```

گزینه `--config` مسیر فایل TOML را می‌گیرد. اگر حذف شود، برنامه `config.toml` را نسبت به Current Working Directory جست‌وجو می‌کند. نبود فایل یا Configuration نامعتبر باعث توقف پیش از ایجاد Listener می‌شود؛ هیچ fallback خودکاری به `config.example.toml` وجود ندارد.

برای خروج، `Ctrl+C` را بزنید. سرور ابتدا تا ۳۰ ثانیه فرصت پایان طبیعی به workerهای فعال می‌دهد و سپس cancellation را فعال می‌کند.

## Configuration، Profile و Route

نمونه کامل و قابل ویرایش در [`config.example.toml`](config.example.toml) قرار دارد. در آن، `server` آدرس محلی برنامه و `upstream` آدرس پراکسی بالادستی را تعیین می‌کند. هر دو endpoint قابل تنظیم‌اند. `application.active_profiles` فهرست Profileهایی است که Routing به همان ترتیب بررسی می‌کند؛ نام Profileها در موتور Routing hard-code نشده‌اند.

هر Profile می‌تواند چند Route داشته باشد. مقدار `priority` بزرگ‌تر زودتر بررسی می‌شود؛ در تساوی، ترتیب Profileهای فعال و سپس ترتیب تعریف Route در همان Profile ملاک است. تطبیق Host دقیق و بدون حساسیت به بزرگی حروف است و `path_prefix` حساس به بزرگی حروف باقی می‌ماند.

نمونه کوتاه:

```toml
[application]
active_profiles = ["android-sdk", "example-assets"]

[server]
host = "127.0.0.1"
port = 18081

[upstream]
host = "127.0.0.1"
port = 18080

[profiles.android-sdk]
enabled = true

[[profiles.android-sdk.routes]]
priority = 100
match = { host = "dl.google.com", path_prefix = "/android/repository/" }
rewrite = { scheme = "http", host = "redirector.gvt1.com", path_prefix = "/edgedl/android/repository/" }

[profiles.example-assets]
enabled = true

[[profiles.example-assets.routes]]
priority = 50
match = { host = "assets.example.com", path_prefix = "/public/" }
rewrite = { host = "mirror.example.net", path_prefix = "/assets/" }
```

`android-sdk` و `example-assets` نام‌های نمونه‌اند و برای Proxy معنای ویژه ندارند. نمونه Android SDK صرفاً یک Route داده‌محور است؛ استفاده موفق آن به دسترسی upstream به مقصد بازنویسی‌شده بستگی دارد.

## استفاده با Android Studio و Every Proxy

برای استفاده از Android Studio، Listener محلی این برنامه را اجرا کنید و در تنظیمات HTTP Proxy آن، Host و Port بخش `server` را وارد کنید؛ با مقادیر نمونه، این آدرس `127.0.0.1:18081` است. نام و محل دقیق تنظیم در رابط Android Studio ممکن است با نسخه آن تفاوت داشته باشد. این راهنما به معنی تأیید سازگاری همه نسخه‌ها یا همه انواع درخواست‌های IDE نیست.

اگر Every Proxy در دستگاه شما یک HTTP proxy endpoint ارائه می‌دهد و رایانه به آن endpoint دسترسی شبکه دارد، می‌توانید Host و Port قابل دسترس آن دستگاه را در بخش `upstream` قرار دهید. در این حالت برنامه‌های رایانه به Listener محلی متصل می‌شوند و `local-proxy` درخواست‌ها را به Every Proxy می‌فرستد. از `127.0.0.1` برای upstream استفاده نکنید مگر اینکه سرویس واقعاً روی همان رایانه گوش دهد. این الگوی اتصال مستند شده است، اما سازگاری نسخه‌ای Every Proxy یا شبکه دستگاه در این پروژه آزمایش و تضمین نشده است.

## رفتار HTTP و CONNECT

- درخواست HTTP عادی باید HTTP/1.1 و دارای absolute-form با scheme برابر `http` باشد. Route منطبق می‌تواند Host، Path Prefix و scheme مجاز `http` را بازنویسی کند. Query حفظ می‌شود و Redirectها توسط پراکسی دنبال نمی‌شوند؛ پاسخ upstream به Client برگردانده می‌شود.
- درخواست عادی به Origin مستقیم وصل نمی‌شود؛ اتصال خروجی آن به endpoint بخش `upstream` انجام می‌شود.
- `CONNECT` از Routing جداست. فقط Portهای فهرست‌شده در `connect.allowed_ports` پذیرفته می‌شوند و درخواست CONNECT فقط به upstream پیکربندی‌شده ارسال می‌شود. پس از پاسخ موفق، بایت‌ها به شکل Tunnel عبور می‌کنند.
- برای HTTPS از `CONNECT` استفاده می‌شود. TLS payload تفسیر، رمزگشایی یا بازنویسی نمی‌شود و TLS interception/termination انجام نمی‌گیرد. در نتیجه Routeهای HTTP قادر به بازنویسی محتوای داخل Tunnel نیستند.
- هر اتصال Client برای یک درخواست استفاده می‌شود و سپس بسته می‌شود؛ پشتیبانی از چند درخواست متوالی روی یک اتصال Client ارائه نمی‌شود.

## Logging و امنیت

Logging به شکل JSON و با Timestamp مبتنی بر UTC است. URL، Query و Body در لاگ ثبت نمی‌شوند. رویدادهای برنامه فقط فیلدهای مجاز و مشخص را می‌نویسند. Headerهای حساس مانند `Authorization`, `Proxy-Authorization`, `Cookie` و `Set-Cookie` در فهرست redaction پیش‌فرض هستند.

Listener نمونه فقط روی loopback (`127.0.0.1`) گوش می‌دهد. اگر `server.host` را به یک رابط شبکه‌ای تغییر دهید، نسخه فعلی احراز هویت Proxy ارائه نمی‌کند؛ Listener را فقط در شبکه مورد اعتماد و با سیاست‌های دسترسی مناسب در دسترس بگذارید. اطلاعات محرمانه را در Routeها، آدرس‌ها یا logهای سفارشی قرار ندهید.

## محدودیت‌های نسخه فعلی

- پروتکل HTTP ورودی و پاسخ upstream در این نسخه HTTP/1.1 است؛ HTTP/2 پیاده‌سازی نشده است.
- متدهای HTTP پشتیبانی‌شده محدودند و `101 Switching Protocols` پشتیبانی نمی‌شود. Trailerهای chunked در نسخه فعلی پذیرفته نمی‌شوند.
- احراز هویت upstream یا Client در محدوده نسخه اول نیست.
- Rewrite فقط برای درخواست HTTP عادی انجام می‌شود؛ `rewrite.scheme` در نسخه فعلی فقط می‌تواند `http` باشد.
- `CONNECT` فقط Tunnel خام TCP است و فقط به Portهای مجاز پیکربندی‌شده اجازه داده می‌شود.
- حل نام با `getaddrinfo` ممکن است از مهلت اتصال پیکربندی‌شده فراتر برود؛ مهلت فعلی نمی‌تواند resolver سیستم را هنگام اجرای مسدودکننده متوقف کند.
- محدودیت تعداد اتصال، اندازه Header، buffer و timeout قابل تنظیم است؛ با این حال، این نسخه جایگزین یک Proxy احراز هویت‌شده یا سرویس عمومیِ در معرض اینترنت نیست.
