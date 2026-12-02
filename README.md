# Local Proxy

`local-proxy` یک HTTP proxy محلی، قابل پیکربندی و مبتنی بر Profile است. درخواست‌های HTTP عادی از مسیر `upstream` عبور می‌کنند و درخواست‌های `CONNECT` از مسیر جداگانه‌ای برای برقراری TCP tunnel استفاده می‌کنند. Proxy به Origin اتصال مستقیم برقرار نمی‌کند.

Runtime با Python Standard Library پیاده‌سازی شده و به dependency خارجی در زمان اجرا نیاز ندارد. حداقل نسخهٔ Python برابر `3.11` است.

> نسخهٔ جاری پروژه و metadata بسته در `pyproject.toml` برابر `0.0.2` است.

## نصب و اجرای پایه

برای اجرای پروژه از Source checkout در Windows:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install .
```

پس از نصب موفق Package، Console Script با نام `local-proxy` در محیط نصب‌شده تعریف می‌شود. تعریف آن در `pyproject.toml` وجود دارد؛ در محیط فعلی این پروژه نصب آزمایشی Console Script انجام نشده است.

برای اجرای مستقیم از Source checkout:

```powershell
$env:PYTHONPATH = "src"
python -m local_proxy --config .\config.toml
```

در حالت نصب‌شده، مسیر قدیمی نیز قابل استفاده است:

```powershell
local-proxy --config .\config.toml
```

گزینهٔ `--config` مسیر فایل TOML را مشخص می‌کند. اگر این گزینه حذف شود، برنامه فایل `config.toml` را نسبت به Current Working Directory بارگذاری می‌کند. `config.example.toml` به‌صورت خودکار استفاده نمی‌شود و در صورت خطای Config، Listener ساخته نمی‌شود.

## Named Proxy Instanceها

هر Named Proxy Instance یک فایل مستقل با پسوند `.toml` در پوشهٔ `configs/` است. نام فایل بدون پسوند، نام Instance است؛ برای نمونه:

```text
configs/android-sdk.toml  ->  android-sdk
```

در Source checkout، مسیر پیش‌فرض `configs/` نسبت به ریشهٔ پروژه تعیین می‌شود و به Current Working Directory وابسته نیست. برای اجرای نصب‌شده، یا باید مسیر Config از ساختار قابل‌شناسایی Package در دسترس باشد یا Environment Variable زیر تنظیم شود:

```powershell
$env:LOCAL_PROXY_CONFIG_DIR = "C:\path\to\local-proxy-configs"
```

مقدار `LOCAL_PROXY_CONFIG_DIR` باید یک مسیر absolute باشد. مسیرهای نسبی یا مقدار خالی با خطای قابل‌فهم رد می‌شوند. فایل‌های Symlink و Config directoryای که Symlink باشد در Discovery استفاده نمی‌شوند.

نام Instance باید با یک حرف یا رقم ASCII شروع شود و فقط شامل حروف و ارقام ASCII، `-` یا `_` باشد. Resolution نسبت به حروف بزرگ و کوچک insensitive است. برای مثال `Android-SDK` و `android-sdk` به یک نام منطقی اشاره می‌کنند. اگر چند فایل پس از lowercase یک نام منطقی داشته باشند، هیچ‌کدام به‌صورت خودکار انتخاب نمی‌شوند و Conflict گزارش می‌شود.

## فرمان‌های CLI

### نمایش Instanceها

```powershell
python -m local_proxy list
```

یا پس از نصب:

```powershell
local-proxy list
```

`list` فایل‌های قابل‌کشف را پیدا می‌کند، Configهای بدون Conflict را اعتبارسنجی می‌کند و وضعیت `Valid` یا `Invalid` را نمایش می‌دهد. Conflictها با نام تمام فایل‌های درگیر گزارش می‌شوند و به `load_config()` ارسال نمی‌شوند.

### اعتبارسنجی یک Instance

```powershell
python -m local_proxy validate android-sdk
```

این فرمان نام و مسیر Instance را Resolve و محتوای TOML را اعتبارسنجی می‌کند، اما `ProxyServer` یا Socket ایجاد نمی‌کند.

### اجرای یک Instance

```powershell
python -m local_proxy run android-sdk
```

`run` مسیر Instance را Resolve می‌کند، Config را می‌خواند، Logging را تنظیم می‌کند و یک `ProxyServer` را در همان Process اجرا می‌کند. برای اجرای هم‌زمان چند Instance، آن‌ها را در Processهای مستقل و با `server.host` و `server.port` متفاوت اجرا کنید:

```powershell
python -m local_proxy run android-sdk
python -m local_proxy run another-instance
```

### سازگاری با حالت قدیمی

```powershell
python -m local_proxy --config .\config.toml
local-proxy --config .\config.toml
```

این حالت مستقیماً همان فایل Config را بارگذاری می‌کند و به Named Instance Registry وابسته نیست. اجرای بدون آرگومان نیز همین مسیر legacy را با `config.toml` در Current Working Directory حفظ می‌کند.

Exit Codeهای اصلی:

| وضعیت | Exit Code |
| --- | ---: |
| `list` بدون خطای Registry یا Conflict | `0`؛ حتی اگر یک یا چند Config نامعتبر به‌عنوان `Invalid` نمایش داده شوند |
| `list` دارای Conflict | `1` |
| اجرای موفق `validate` یا `run` تا پیش از شروع Runtime | `0` |
| خطای Config، Registry، نام نامعتبر یا Instance ناموجود در `validate`، `run` یا حالت legacy | `2` |
| خطای Runtime در اجرای Server | `1` |

خطاهای مورد انتظار بدون Traceback به کاربر گزارش می‌شوند.

## ساختار Configuration

فایل [`config.example.toml`](config.example.toml) نمونهٔ کامل Schema را نشان می‌دهد و [`configs/android-sdk.toml`](configs/android-sdk.toml) نمونهٔ Named Instance عملیاتی Android SDK است.

ساختار اصلی شامل بخش‌های زیر است:

- `application`: فهرست `active_profiles` و `max_connections`
- `server`: `host` و `port` مربوط به Listener محلی
- `upstream`: `host` و `port` مربوط به Upstream Proxy
- `timeouts`: مهلت خواندن Client، اتصال و I/O Upstream و Idle Tunnel
- `limits`: محدودیت Headerها و اندازهٔ Buffer
- `connect`: پورت‌های مجاز برای CONNECT
- `logging`: `level`، `format = "json"` و `redact_headers`
- `profiles`: Profileهای پویا و Routeهای هر Profile

نمونهٔ حداقلی Profile و Route:

```toml
[application]
active_profiles = ["android-sdk"]

[profiles.android-sdk]
enabled = true

[[profiles.android-sdk.routes]]
priority = 100
match = { host = "dl.google.com", path_prefix = "/android/repository/" }
rewrite = { scheme = "http", host = "redirector.gvt1.com", path_prefix = "/edgedl/android/repository/" }
```

Profileها نام اختصاصی در Engine ندارند. Route با `priority` بالاتر مقدم است؛ در تساوی، ترتیب `active_profiles` و سپس ترتیب تعریف Route تعیین‌کننده است. `rewrite.scheme` در نسخهٔ فعلی فقط `http` است.

مقادیر پیش‌فرض در لایهٔ Config اعمال می‌شوند؛ از جمله Listener محلی `127.0.0.1:18081`، Upstream برابر `127.0.0.1:18080`، `allowed_ports = [443]` و تنظیمات JSON Logging. برای استفادهٔ عملی، مقدار Upstream را مطابق شبکهٔ خود تنظیم کنید.

## رفتار HTTP و CONNECT

- HTTP عادی فقط با HTTP/1.1 و absolute-form با scheme برابر `http` پذیرفته می‌شود.
- Routing بر اساس hostname و در صورت نیاز `path_prefix` انجام می‌شود؛ Query حفظ می‌شود.
- Rewrite پس از انتخاب Route فقط یک‌بار انجام می‌شود.
- Redirect توسط Proxy دنبال نمی‌شود و پاسخ به Client برگردانده می‌شود.
- `CONNECT` وارد Routing نمی‌شود و فقط برای پورت‌های `connect.allowed_ports` مجاز است.
- اتصال Upstream برای CONNECT از `upstream` تنظیم‌شده انجام می‌شود و اتصال مستقیم به Origin وجود ندارد.
- پس از برقراری موفق Tunnel، دادهٔ TCP به‌صورت دوطرفه و bounded منتقل می‌شود و TLS داخل Tunnel تفسیر یا terminate نمی‌شود.

## Android Studio و Every Proxy

برای Android Studio می‌توانید Listener مربوط به Instance Android SDK را به‌عنوان HTTP Proxy تنظیم کنید. نمونهٔ موجود از `127.0.0.1:18081` استفاده می‌کند و Upstream آن `127.0.0.1:18080` است؛ این پورت‌ها باید با محیط واقعی شما هماهنگ باشند.

اگر Every Proxy یا ابزار مشابه یک HTTP Proxy در اختیار شبکه قرار می‌دهد، می‌توانید Host و Port آن را در بخش `upstream` قرار دهید و Client را به Listener محلی متصل کنید. سازگاری همهٔ نسخه‌ها و تنظیمات Every Proxy در این پروژه به‌صورت مستقل تضمین نشده است.

## Logging و ملاحظات امنیتی

Logging به‌صورت JSON و با Timestamp در UTC تولید می‌شود. Query، URL کامل، Body و Payload مربوط به Tunnel در Log ثبت نمی‌شوند. Headerهای حساس مانند `Authorization`، `Proxy-Authorization`، `Cookie` و `Set-Cookie` به‌صورت پیش‌فرض redacted هستند.

Listener را فقط روی شبکه‌ای قرار دهید که به آن اعتماد دارید؛ برای استفادهٔ محلی، `server.host = "127.0.0.1"` انتخاب مناسب‌تری است. نسخهٔ فعلی Authentication برای Client یا Upstream و hardening کامل یک Proxy عمومی را فراهم نمی‌کند.

## عیب‌یابی و محدودیت‌های فعلی

- اگر Instance پیدا نمی‌شود، نام فایل، پسوند `.toml` و مقدار absolute `LOCAL_PROXY_CONFIG_DIR` را بررسی کنید.
- اگر Conflict گزارش شد، فقط یکی از فایل‌هایی را که نام منطقی یکسان دارند نگه دارید یا نام آن‌ها را تغییر دهید.
- اگر `validate` خطا می‌دهد، ابتدا ساختار TOML، `application.active_profiles` و Schema بخش‌های Config را بررسی کنید.
- اگر پورت Listener یا Upstream اشغال باشد، مقدار `server.port` یا `upstream.port` را بررسی کنید.
- Runtime فعلی HTTP/1.1 را پشتیبانی می‌کند؛ HTTP/2 پیاده‌سازی نشده است.
- `101 Switching Protocols` و Trailerهای HTTP در محدودهٔ نسخهٔ فعلی پشتیبانی نمی‌شوند.
- `rewrite.scheme = "https"` در نسخهٔ فعلی معتبر نیست؛ HTTPS باید از مسیر CONNECT عبور کند.
- Authentication، دنبال‌کردن Redirect و TLS interception در نسخهٔ فعلی ارائه نمی‌شوند.
- `getaddrinfo()` ممکن است در شرایطی بیشتر از مهلت اتصال مسدود بماند؛ این محدودیت شناخته‌شدهٔ نسخهٔ فعلی است.
- نبودن Config directory در Discovery به‌صورت Registry خالی گزارش می‌شود؛ برای اجرای نصب‌شده، تنظیم صریح `LOCAL_PROXY_CONFIG_DIR` روش قابل‌اتکاتری است.
