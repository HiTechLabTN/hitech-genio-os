# نشر Genio OS على سيرفر TN — go.hitech.tn

المسار المعتاد: الكود و البيانات في **`/data/genio-os`**، uvicorn على
`127.0.0.1:8099`، و `go.hitech.tn` قدّامو Cloudflare Access.

```
المتصفّح → Cloudflare (TLS + Access) → cloudflared ولا nginx → uvicorn 127.0.0.1:8099
```

## 1) التثبيت / التحديث

```bash
sudo mkdir -p /data/genio-os && sudo chown genio:genio /data/genio-os
sudo -u genio git clone https://github.com/HiTechLabTN/hitech-genio-os.git /data/genio-os
cd /data/genio-os
sudo -u genio make install          # venv + requirements.lock (نسخ مثبّتة + hashes)
sudo -u genio make hooks            # حماية رسائل الكوميت
sudo -u genio make test             # لازم يعدّي كامل
```

`GENIO_DATA_DIR=/data/genio-os` هو نفس المجلّد: قاعدة `genio.db`، `workspace/`،
`memory/`، `rag_docs/` يولّيو فيه.

**الاعتماديات مقفولة:** `requirements.txt` فيه النيّة (`>=`)، و
`requirements.lock` فيه النسخ الفعلية (`==`) مع hashes. `make install`،
`install_genio_os.sh`، و CI كلّهم يعملو
`pip install --require-hashes -r requirements.lock` (CI زادة
`requirements-dev.lock`)، يعني نفس النسخ بالضبط في الـ CI و في venv متاع TN.

بعد أي تعديل على `requirements*.txt`:

```bash
make lock        # pip-compile --generate-hashes → requirements.lock + requirements-dev.lock
# راجع الفرق، جرّب make test، و كوميتي الزوز lock-ين مع التعديل
```

## 2) الخدمة (systemd)

```bash
sudo cp deployment/genio-os.service /etc/systemd/system/genio-os.service
sudo systemctl daemon-reload && sudo systemctl enable --now genio-os
systemctl status genio-os --no-pager
curl -s http://127.0.0.1:8099/api/diag

# بعد كل تحديث: التحقّق من تبعية Cf-Access JWT قبل الـ restart
sudo -u genio /data/genio-os/venv/bin/python -c "import jwt, cryptography; print('jwt', jwt.__version__)"
#   ✅ jwt 2.15.1
#   ❌ ModuleNotFoundError: عاود make install (ولا venv/bin/pip install -r requirements.txt)
#      بلاها المنصّة تخدم أما trust عبر الشبكات يرفض بـ verifier_unavailable
```

## 3) الواجهة على go.hitech.tn

**أ) cloudflared tunnel (الأبسط، بلا nginx):**

```bash
cloudflared tunnel route dns genio go.hitech.tn
# ~/.cloudflared/config.yml
#   tunnel: <id>
#   ingress:
#     - hostname: go.hitech.tn
#       service: http://127.0.0.1:8099
#     - service: http_status:404
sudo systemctl restart cloudflared
```

**ب) nginx (إذا تحبّ buffering/timeouts مضبوطين):**

```bash
sudo cp deployment/nginx-go.hitech.tn.conf /etc/nginx/sites-available/go.hitech.tn
sudo ln -sf /etc/nginx/sites-available/go.hitech.tn /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
# و cloudflared يوجّه لـ http://127.0.0.1:8090
```

## 3.1) نسخة احتياطية يومية + استرجاع

```bash
sudo cp deployment/genio-backup.service deployment/genio-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now genio-backup.timer
systemctl list-timers genio-backup.timer --no-pager

sudo -u genio make backup     # تجربة يدوية توّا
sudo -u genio make backups    # لائحة النسخ
```

النسخة تحوي `config.json` + `memory/genio.db` (snapshot متّسق عبر sqlite backup API)
+ `memory/` + `workspace/` + `rag_docs/`, مع `manifest.json` (عدد الملفات و الحسابات
و commit) و `.sha256` جنبها. الاحتفاظ: `GENIO_BACKUP_KEEP=14` نسخة و
`GENIO_BACKUP_DAYS=30` (يتحذفو الأقدم تلقائيًا).

**استرجاع مجرّب** (ما يدهسش داتا بلا `--force`):

```bash
sudo -u genio bash scripts/restore.sh --from latest --into /tmp/genio-restore --dry-run
sudo -u genio bash scripts/restore.sh --from latest --into /tmp/genio-restore
#   ✅ عدد الملفات مطابق (N)   ✅ عدد الحسابات مطابق (M)
# للاسترجاع الحقيقي:
sudo systemctl stop genio-os
sudo -u genio bash scripts/restore.sh --from latest --into /data/genio-os --force
sudo systemctl start genio-os && make verify-prod
```

## 3.1) يوزر الخدمة: `User=genio` مو مفروض

الوحدات في `deployment/` مكتوبة بـ `User=genio` / `Group=genio`، و هذا **حساب خدمة
افتراضي ماشي شرط**. كان الـ checkout في `/data/genio-os` ملك حساب آخر (مثلاً
`hitech`)، ما تنصّبش الوحدة كيف ما هي: بدّلها بالـ helper:

```bash
sh deployment/render_unit.sh deployment/genio-os.service hitech      > /tmp/genio-os.service
sh deployment/render_unit.sh deployment/genio-backup.service hitech  > /tmp/genio-backup.service
sudo install -m 644 /tmp/genio-os.service /tmp/genio-backup.service /etc/systemd/system/
```

و إلا اعمل حساب الخدمة مرة وحدة و خلّي الوحدات كيف ما هي:

```bash
sudo useradd --system --home /data/genio-os --shell /usr/sbin/nologin genio
sudo chown -R genio: /data/genio-os     # يبدّل ملكية الداتا — قرار متاعك
```

## 3.2) الوصول عبر الدومين بلا ما تعرف CIDR متاع البروكسي

ما تحتاجش تحسب CIDR: القاعدة في `core/security.py` —

```
الطلب مقبول كان:
  1) الـ peer = loopback (127.0.0.1/8، ::1) — cloudflared/nginx على نفس الجهاز
  2) ولا الـ peer في security.trusted_networks و الطلب جاي بهويّة Cloudflare
     مثبتة. الافتراضي: 127.0.0.1/8، ::1، 10.0.0.0/8، 172.16.0.0/12
     (10.x و 172.16.x هوما اللي الـ tunnel/Docker يكلّمو منnem عادةً)
  3) ولا الـ peer في security.trusted_proxies (CIDR صريح كان تحب تقفل أكثر)

شبكة خارج القائمة = 403 حتى لو الطلب فيه Cf-Access-Authenticated-User-Email
ولا Cf-Access-Jwt-Assertion ولا Cf-Connecting-IP: الهويّة ما تتصدّقش إلا
كي عنوان الـ TCP peer نفسو في القائمة. زيد شبكاتك من
security.trusted_networks في config.json ولا من GENIO_TRUSTED_NETWORKS.

**توقيع Cf-Access-Jwt-Assertion (مستحسن، مفعّل بكلمة):** في
`config.json` تحت `security`:

```json
"cloudflare_access": {
  "team_domain": "hitechtn.cloudflareaccess.com",
  "audience": [],
  "jwks_url": ""
}
```

- `team_domain` (ولا `GENIO_CF_ACCESS_TEAM_DOMAIN`): كي يتعمّر، وجود الهيدر
  ما يعدّش كافي — لازم JWT موقّع من `https://<team>/cdn-cgi/access/certs`
  (RS256 عبر JWKS، cache ساعة)، `iss` يطابق الـ team، و `exp` صالح (تسامح 30ث).
  توكن مزيّف، منتهي، ولا `alg: none` ⇒ **403**.
- `audience` (ولا `GENIO_CF_ACCESS_AUD`): AUD متاع التطبيق — **لازم** كي
  `team_domain` معمّر. تلقاها في Zero Trust → Access → Applications →
  التطبيق → Application Audience (AUD) Tag. فارغة و `team_domain` معمّر =
  إعداد ناقص: الطلبات من الشبكات الموثوقة تترد **403** (`config_invalid` في
  `/api/diag` و في `/api/*`)، حتى كان التوقيع صالح — خاطر بلاه أي تطبيق Access
  على نفس الـ team يعدّي. القيمة تتكتب في `genio.env` (600)، ماشي في
  `config.json`، خاطرها خاصة بكل نشر.
- القيمتين تتحقّقو وقت القراءة: `team_domain` لازم يكون host صحيح
  (`<team>.cloudflareaccess.com`)، `audience` بلا فراغات و بلا placeholders
  (`CHANGE_ME`، `<your-aud>`…)، و `jwks_url` لازم `https://`.
- `jwks_url` فارغة = `https://<team>/cdn-cgi/access/certs`.
- كان `team_domain` فارغ، الوضع القديم يبقى (وجود أي هيدر CF دليل) — للتوافق
  مع نشرات قديمة، ماشي للإنترنت المفتوح.

من بعد أي تعديل: `sudo systemctl restart genio-os`، و `GET /api/diag`
لازم يعطي `"cf_jwt": "valid"` و `"cf_access_configured": true` على طلب
حقيقي عبر الدومين، و `"bad_signature"`/`"expired"` كان التحقّق يرفض.

### 3.2.1) من AUD في Zero Trust إلى `trust_mode: "jwt"`

الترتيب هذا يخلّي `/api/diag` يعطي `"trust_mode": "jwt"` و
`"config_errors": []`. الناقص يبان صريح: `team_domain` بلا `audience` ⇒
`config_invalid`، و `team_domain` فارغ ⇒ `header_only` (ولا `inert`).

**1) هات الـ AUD** — Zero Trust → **Access** → **Applications** → التطبيق
متاع `go.hitech.tn` → **Overview** → **Application Audience (AUD) Tag**
(سلسلة hex). ولا من الـ API (token عندو `Access: Apps: Read`):

```bash
curl -s "https://api.cloudflare.com/client/v4/accounts/$CF_ACCOUNT_ID/access/apps/$APP_ID" \
  -H "Authorization: Bearer $CF_API_TOKEN" | jq -r '.result.aud'
```

**2) اكتبو في `/etc/genio-os/genio.env`** (600، root:root — ما يمشيش في
الريبو ولا في `config.json`):

```bash
sudo install -d -m 750 /etc/genio-os
# غير كان الملف ما موجودش — الموجود ما نمسّوهش
sudo install -m 600 -o root -g root \
  /data/genio-os/deployment/genio.env.template /etc/genio-os/genio.env
sudoedit /etc/genio-os/genio.env
```

وخلّي فيها الزوز سطور (سطر = `KEY=value`، بلا `export` و بلا quotes):

```
GENIO_CF_ACCESS_TEAM_DOMAIN=hitechtn.cloudflareaccess.com
GENIO_CF_ACCESS_AUD=<AUD من Cloudflare>
```

الزوز لازمين: `AUD` وحدو ما يتستعملش كان `team_domain` معمّر.

**3) عاود شغّل الوحدة** — `daemon-reload` وحدها ما تعاودش تقرا
`EnvironmentFile`، لازم restart:

```bash
systemctl cat genio-os | grep '^EnvironmentFile='   # لازم: EnvironmentFile=-/etc/genio-os/genio.env
sudo systemctl restart genio-os
# الوصول للعملية: يطبع 1، ماشي القيمة
sudo tr '\0' '\n' < "/proc/$(systemctl show -p MainPID --value genio-os)/environ" \
  | grep -c '^GENIO_CF_ACCESS_AUD='
```

كان `EnvironmentFile` ما بانش، الوحدة القديمة مازالت مسجّلة: عاود
`sudo bash /data/genio-os/install_genio_os.sh` (يعيد نسخ الوحدة من الريبو).

**4) تحقّق** — من نفس الجهاز (loopback بلا هيدرات Cloudflare يبقى موثوق):

```bash
curl -s http://127.0.0.1:8099/api/diag \
  | jq '{trust_mode, config_errors, cf_access_configured}'
# { "trust_mode": "jwt", "config_errors": [], "cf_access_configured": true }

curl -s https://go.hitech.tn/api/diag | jq '.cf_jwt'   # "valid" من طلب حقيقي عبر Access
```

كان بقى `header_only`: `GENIO_CF_ACCESS_TEAM_DOMAIN` ما وصلش للخدمة. كان رجع
`config_invalid`: اقرا `config_errors` (غالبًا `audience` فارغة ولا فيها
placeholder). ما تنساش `sudo systemctl restart genio-os` بعد كل تعديل في
`genio.env`.

**كان `cf_jwt` ما هوش `valid`:**

| القيمة | المعنى | العلاج |
|---|---|---|
| `verifier_unavailable` | PyJWT/cryptography ناقصين ولا مكسورين | `sudo -u genio /data/genio-os/venv/bin/pip install -r /data/genio-os/requirements.txt` ثم restart |
| `jwks_unavailable` | السيرفر ما وصلش لـ `https://<team>/cdn-cgi/access/certs` | شوف DNS/خروج الشبكة؛ مؤقتًا رجّع `team_domain` فارغ باش ترجع للوضع القديم |
| `missing` | الطلب ما فيهش `Cf-Access-Jwt-Assertion` | الطلب ما عدّاش من Access (تطبيق غالط ولا مسار بلا سياسة) |
| `bad_signature` / `expired` / `bad_audience` / `bad_issuer` | توكن مزيّف ولا منتهي ولا متاع تطبيق/team آخر | راجع إعداد Access؛ هاذي هجمات محتملة |
| `malformed` / `bad_alg` / `unknown_kid` / `bad_jwk` | توكن ما تحلّاش، ولا alg ماشي RS256، ولا `kid` ما هوش منشور في JWKS | راجع الطلب و الـ JWKS؛ عادةً توكن مزيّف |
| `config_invalid` | إعداد التحقّق ناقص/غالط: `audience` فارغة و `team_domain` معمّر، ولا placeholder، ولا `jwks_url` ماشي https | صلّح الإعداد كيما فوق (`config_errors` في `/api/diag` فيه السبب بالضبط) + restart |
| `header_only` | `team_domain` فارغ (الوضع القديم) | فعّل التحقّق بالبلوك فوق |

الرفض يتسجّل زادة في الـ journal:

```bash
sudo journalctl -u genio-os --since -1h | grep "blocked /api request"
# blocked /api request from untrusted peer 172.17.0.2 (cf=verifier_unavailable, ...)
```

هيدرات Cloudflare: Cf-Access-Jwt-Assertion / Cf-Access-Authenticated-User-Email /
CF-Connecting-IP / CF-Ray / CF-Visitor / True-Client-IP. أما X-Forwarded-For
وحدو ما يعدّش دليل.
```

العنوان IPv4 مابّي على IPv6 (`::ffff:172.17.0.2`، اللي يعطيه uvicorn كي يسمع
على `::` dual-stack) يتحسب كي `172.17.0.2`: التوحيد في `core/security.py`
(`_address`) قبل مطابقة الـ CIDR.

هالهيدرات دليل على المرور بـ Cloudflare (`cloudflare_evidence`) و مصدر IP
الحقيقي برك (`client_ip`)؛ الـ JWT المصادق عليه يثبت المرور بـ Access، أما
ما يعطيش جلسة متاع المنصّة: الدخول يبقى بالإيميل/كلمة السر متاع جدول `users`،
و الـ JWT ما يتخزّنش في سجل الـ audit.

`client_ip()` يقرا `CF-Connecting-IP` / `True-Client-IP` / `X-Forwarded-For`
كان الـ peer **موثوق**: loopback، ولا peer داخل `security.trusted_networks`
(مع أثر Cloudflare في الطلب)، ولا peer داخل `security.trusted_proxies`. يعني
ماشي loopback برك: tunnel يكلّم من `172.17.0.2` ولا `10.0.0.5` زادة يقرا
الهيدرات و يسجّل IP الحقيقي. نفس الشي في `is_https()` (`X-Forwarded-Proto` /
`CF-Visitor` / وجود `CF-Connecting-IP`).

يعني tunnel يكلّم من `172.17.0.2` ولا `10.0.0.5` مع `CF-Connecting-IP` → يخدم
وحدو. أما طلب من `203.0.113.5` حتى لو زيّد `CF-Connecting-IP: 127.0.0.1` → **403**
(الحماية ما تتبناش على هيدر وحدو).

علاش peer معيّن تبلوكّا؟ `GET /api/diag` يرجّع `peer`، القاعدة اللي حلّت الثقة
(`loopback` / `trusted_proxies` / `trusted_networks+cloudflare` / `blocked`)،
`client_ip`، `is_https`، و واش فمّا هيدر Cloudflare — بلا ما تقرا الـ logs.
الـ endpoint يتجاوب حتى للـ peer المبلوكّي (ما يعرضش قائمة الشبكات إلا ل peer
موثوق)، فـ `curl -s https://go.hitech.tn/api/diag` يوضّح السبب من production.

**مهم:** `ExecStart` متاع uvicorn فيه `--no-proxy-headers`. الافتراضي متاع
uvicorn (`proxy_headers=True`، `forwarded_allow_ips=127.0.0.1`) يخلّي طلب
cloudflared — اللي peer متاعو loopback — يتعوّض `request.client` فيه بعنوان
المتصفّح من `X-Forwarded-For`، فالطلب يبان جاي من الإنترنت و `/api` يرد 403
حتى كان الـ JWT صالح. `core/proxy.py` يتصرّف في الهيدرات بوحدو، و كان الـ peer
موثوق برك، فـ uvicorn ما يلزمش يعوّض قبل الفحص.

```bash
# كان الـ tunnel على شبكة غريبة (Tailscale/WireGuard 100.64/10 مثلاً):
GENIO_TRUSTED_NETWORKS=127.0.0.1/8,::1,10.0.0.0/8,172.16.0.0/12,100.64.0.0/10
# ولا قفلها على بروكسي واحد:
GENIO_TRUSTED_PROXIES=172.20.0.2/32
```

## 4) علاش المنصّة كانت تنقص برشا حوايج وراء البروكسي

| المشكل | قبل | توّا |
|---|---|---|
| IP الزائر | `127.0.0.1` للكل (سجل المحاولات و audit غالط) | `core/proxy.py` يقرا `CF-Connecting-IP` / `X-Forwarded-For` — **غير** كي الـ peer موثوق: loopback، ولا في `trusted_networks` مع هيدر Cloudflare، ولا في `trusted_proxies`. طلب من الإنترنت يرجّع IP الـ peer بروحو |
| كوكي الجلسة | `Secure` ما تتحطّش (uvicorn يشوف http) | تتحطّ كي `X-Forwarded-Proto: https` ولا `CF-Visitor` ولا `CF-Connecting-IP` موجود |
| SSE `/api/task/stream` | بلا headers، ممكن يتخزّن ولا يتـbuffer | `Cache-Control: no-cache, no-transform` + `X-Accel-Buffering: no` |
| `/api/*` | `127.0.0.1` برك إلا كان `GENIO_API_TOKEN` | يتقبل الطلب كان جاء من **loopback**، ولا من peer في **`trusted_networks`** + أثر Cloudflare، ولا من CIDR صريح (`trusted_proxies`). طلب من الإنترنت يبقى 403 حتى بـ هيدرات CF مزيّفة |
| شاشة الدخول | كانت تعرض أسماء مفاتيح (`auth.title.login`) كي الكاتالوغ ما يتجابش | صارت تعرض نص عادي، و سبب الرفض متاع السيرفر (مع IP الـ peer) يبان تحت |

> الهيدرات المزيّفة من الإنترنت ما تتصدّقش: كان الـ peer موش موثوق (ماشي loopback،
> ماشي في `trusted_networks` مع أثر Cloudflare، ماشي في `trusted_proxies`)،
> `client_ip()` يرجّع IP الـ peer بروحو و يتجاهل `CF-Connecting-IP` و `X-Forwarded-For`.
> أما كان الـ peer موثوق — loopback ولا داخل `trusted_networks`/`trusted_proxies` —
> فيقرا الهيدرات عادي (ماشي loopback برك). نفس القاعدة في `is_https()`:
> `X-Forwarded-Proto` يتحسب غير من peer موثوق.

## 5) تحقّق آلي: `make verify-prod`

```bash
cd /data/genio-os
GENIO_VERIFY_EMAIL='azmi@hitech.tn' GENIO_VERIFY_PASSWORD='…' make verify-prod
```

يفحص و يطبع PASS/FAIL لكل واحد، و exit code 0 غير كي الكل يعدّي:

| # | الفحص | كيفاش |
|---|---|---|
| 1 | الكود = `origin/main` | `git rev-list --left-right --count HEAD...origin/main` = `0 0` + شجرة نظيفة + الملفات الحرجة |
| 2 | `/api/status` | version، node، workspace داخل مجلد التثبيت |
| 3 | الواجهة | `GET /` = 200 + `data-i18n="v8.tab.office"` + locale switcher |
| 4 | `/api/i18n` | ar-TN/ar → rtl، fr/en → ltr، مفاتيح `v8.*` |
| 5 | SSE | `text/event-stream` + `X-Accel-Buffering: no` + `no-cache` |
| 6 | الكوكي | `Secure` + `HttpOnly` عبر `X-Forwarded-Proto: https` |
| 7 | IP الحقيقي | محاولة فاشلة بإيميل `verify-probe@…` + `CF-Connecting-IP: 203.0.113.77` → لازم تتسجّل في `login_attempts` |
| 8 | الدومين | `go.hitech.tn` = 200 ولا 302 لـ Cloudflare Access |

زائد: `sh scripts/verify_production.sh --code-only` (git و ملفات برك، بلا شبكة)،
و `--no-public` كان تحبّ تتجنّب الدومين.

متغيّرات: `GENIO_INSTALL_DIR` (افتراضي `/data/genio-os`)، `GENIO_VERIFY_URL`
(افتراضي `http://127.0.0.1:8099`)، `GENIO_PUBLIC_URL` (افتراضي `https://go.hitech.tn`).

## 6) تحقّق يدوي بعد النشر

```bash
# 1) الخدمة محليًا
curl -s http://127.0.0.1:8099/api/health

# 2) عبر الدومين (لازم 200 بعد ما تدخل Cloudflare Access، ولا 302 قبل الدخول)
curl -sI https://go.hitech.tn/ | head -3

# 3) الـ i18n و الـ API يخدمو من الدومين
curl -s https://go.hitech.tn/api/i18n/fr | head -c 120

# 4) SSE ما يتـbufferش (لازم event-stream + no-cache + no buffering)
curl -sI -X POST https://go.hitech.tn/api/task/stream \
  -H 'Content-Type: application/json' -d '{"prompt":"ping"}' | grep -iE 'content-type|cache-control|x-accel'

# 5) اللوغ ما فيهش 127.0.0.1 لكل حد
sudo journalctl -u genio-os -n 50 | grep -o 'ip=[0-9.]*' | sort | uniq -c
```
