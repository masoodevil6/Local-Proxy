# Changelog

تغییرات مهم پروژه در این فایل ثبت می‌شوند.

## [0.0.2] - 2026-12-03

### Added

- مدیریت Named Proxy Instanceها با فایل‌های TOML مستقل در `configs/`.
- Discovery، اعتبارسنجی نام و Resolution مستقل از محتوای Config.
- Resolution نسبت به حروف بزرگ و کوچک به‌صورت insensitive.
- تشخیص Conflict برای نام‌های منطقی تکراری و گزارش همهٔ فایل‌های درگیر.
- پشتیبانی از `LOCAL_PROXY_CONFIG_DIR` برای تعیین مسیر absolute Configها.
- فرمان‌های CLI برای `list`، `validate <name>` و `run <name>`.
- آزمون‌های CLI، Registry، Process-level Exit Code و سناریوهای Conflict.

### Changed

- `list` از API conflict-aware یعنی `discover_instance_registry()` استفاده می‌کند.
- Instanceهای دارای Conflict به `load_config()` ارسال نمی‌شوند و وضعیت آن‌ها صریحاً به‌عنوان Conflict نمایش داده می‌شود.
- خطاهای Registry در CLI با پیام کوتاه و قابل اقدام گزارش می‌شوند.

### Fixed

- Exit Code بازگشتی `main()` اکنون هنگام اجرای `python -m local_proxy` به Exit Code واقعی Process تبدیل می‌شود.
- خطاهای مسیر Config، نام Instance، Instance ناموجود و Config نامعتبر بدون Traceback غیرضروری به کاربر گزارش می‌شوند.

### Compatibility

- حالت legacy با `config.toml` و `--config <path>` حفظ شده است.
- رفتار Profileها، Routeها، HTTP Forwarding، CONNECT Tunnel و چرخهٔ عمر `ProxyServer` در این تغییرات بازطراحی نشده است.
- نسخهٔ metadata در `pyproject.toml` برای این release برابر `0.0.2` است.
