# AgriShield – كاميرا ← ذكاء اصطناعي ← درون

نظام كامل لحماية المزرعة:

```
أي كاميرا: RTSP / ONVIF / USB / CSI / GStreamer / ملف فيديو (Tapo للاختبار فقط)
   │  فيديو مباشر
   ▼
تحليل بالذكاء الاصطناعي (YOLOE) ── يعرف: خنزير بري، شخص، سيارة، دراجة، كلب، ...
   │  متابعة كل جسم + هل يقترب؟ + أين هو على الخريطة؟
   ▼
قرار ── تنبيه (لوحة التحكم + تيليجرام) و/أو إرسال الدرون
   │  MAVLink
   ▼
درون ArduPilot: يقلع ← يطير إلى مكان الجسم ← يحوم فوقه ويوجّه الكاميرا عليه ← يرجع ويهبط
```

## ماذا تحتاج

| الشيء | التفاصيل |
|---|---|
| جهاز يشغّل البرنامج | كمبيوتر (Windows / Linux / Mac) أو Raspberry Pi 5، على نفس شبكة الكاميرا |
| كاميرا | أي كاميرا مفتوحة المعايير: RTSP أو ONVIF أو USB/UVC أو CSI (Raspberry Pi / Jetson) أو GStreamer. تُختار من `.env` (`CAMERA_BACKEND` / `CAMERA_SOURCE`)، التفاصيل في [docs/CAMERAS_AND_LOGS.md](docs/CAMERAS_AND_LOGS.md). كاميرا Tapo للاختبار فقط (`CAMERA_BACKEND=tapo_test`) |
| درون | درون يعمل بـ **ArduPilot (ArduCopter)** مع GPS، متصل بالجهاز عبر راديو تيليمتري (USB) أو عبر Mission Planner / MAVProxy |

> ⚠️ درونات **DJI** لا تدعم MAVLink، فلا تعمل مع هذا النظام مباشرة.
> بدون درون يمكنك تشغيل النظام بوضع `sim` (درون محاكاة) أو `off` (تنبيهات فقط).

## 1) تجهيز الكاميرا

أي كاميرا: ضع نوعها ومصدرها في `.env` (`CAMERA_BACKEND=rtsp` و`CAMERA_SOURCE=rtsp://...`، أو `onvif` أو `usb` أو `csi`). للاختبار بكاميرا Tapo:

1. افتح تطبيق Tapo ← الكاميرا ← الإعدادات ⚙️ ← **الإعدادات المتقدمة** ← **حساب الكاميرا (Camera Account)**.
2. أنشئ اسم مستخدم وكلمة مرور. هذا الحساب (وليس حساب TP-Link) هو الذي يوضع في الإعدادات.
3. اعرف عنوان IP للكاميرا من التطبيق (معلومات الجهاز) أو من الراوتر. يفضَّل تثبيته في الراوتر (DHCP reservation).

## 2) التشغيل

**Windows:** نزّل Python 3.10 أو أحدث من python.org (فعّل "Add to PATH")، ثم اضغط مرتين على `start.bat`.

**Linux / Raspberry Pi / Mac:**

```bash
cd artifacts/vision-engine
./start.sh
```

أول تشغيل يثبّت كل شيء وينشئ ملف `config.yaml`. افتحه وعدّل:

```yaml
cameras:
  - name: "Gate camera"
    backend: "${CAMERA_BACKEND:-tapo_test}"   # rtsp | onvif | usb | csi | gstreamer | file | tapo_test
    source: "${CAMERA_SOURCE}"                # tapo_test: يأخذ TAPO_IP / TAPO_USER / TAPO_PASSWORD من .env
    lat: 31.950000              # موقع الكاميرا (اضغط مطولاً على المكان في Google Maps)
    lon: 35.930000
    heading_deg: 90             # الاتجاه الذي تنظر إليه الكاميرا: 0 شمال، 90 شرق، 180 جنوب، 270 غرب
    height_m: 3                 # ارتفاع الكاميرا عن الأرض
    tilt_deg: 15                # ميلان الكاميرا للأسفل
```

ثم شغّل `start.sh` (أو `start.bat`) مرة ثانية. افتح لوحة التحكم من أي جهاز على نفس الشبكة:

```
http://<IP الجهاز>:8090
```

أول تشغيل يحتاج إنترنت لتنزيل نموذج الذكاء الاصطناعي (حوالي 60MB). بعدها يُحفظ في `data/models` ويعمل النظام بدون إنترنت.

### فحص قبل الاعتماد على النظام

```bash
.venv/bin/python -m agrishield --check        # Windows: .venv\Scripts\python -m agrishield --check
```

يفحص: هل الفيديو يصل من كل كاميرا، هل النموذج يعمل، هل الدرون متصل وعنده GPS.

## 3) ربط الدرون

ابدأ دائماً بـ `drone.type: sim`، وتأكد أن كل شيء يعمل على لوحة التحكم. بعد ذلك:

```yaml
drone:
  type: mavlink
  connection: /dev/ttyUSB0      # راديو تيليمتري على Linux/Pi   (Windows: COM5)
  baud: 57600
  # أو إذا كان Mission Planner / MAVProxy يمرّر التيليمتري:
  # connection: udpin:0.0.0.0:14550
  takeoff_alt_m: 25
  loiter_s: 60                  # مدة البقاء فوق الهدف
```

**ترتيب التجربة الآمن:**
1. `sim`: درون محاكاة داخل البرنامج.
2. ArduPilot SITL (محاكي ArduPilot الرسمي): `connection: tcp:127.0.0.1:5760`.
3. الدرون الحقيقي **بدون مراوح**، للتأكد من الاتصال والأوضاع (`--check`).
4. الدرون الحقيقي في مكان مفتوح، والطيار ماسك الريموت.

### الحماية المدمجة

- لا يقلع إذا كانت البطارية أقل من `min_battery_pct`، أو إذا لم يكن هناك GPS كامل، أو إذا كان الهدف أبعد من `max_distance_m` عن نقطة الإقلاع.
- يرجع تلقائياً (RTL) عند: وصول البطارية إلى ما يكفي للعودة من مكانه الحالي (المسافة + الرياح `wind_margin` + احتياطي `return_reserve_pct`) أو `rtl_battery_pct` أيهما أعلى، أو تجاوز السياج (`max_distance_m` + `fence_margin_m`، `max_alt_m`، حدود المزرعة `boundary`)، أو انتهاء `max_mission_s`، أو ضغط زر "إرجاع الدرون"، أو إيقاف البرنامج.
- يهبط في مكانه (LAND) إذا وصلت البطارية إلى `land_battery_pct`.
- لا يقبل مهمة إذا كانت البطارية لا تكفي للذهاب والمراقبة والعودة، أو إذا كان الهدف خارج حدود المزرعة.
- مراقب الأمان (`failsafe.py`) يعمل دائماً، حتى بدون مهمة، ويسجل كل حدث في السجل وتيليجرام. إذا عاد الاتصال والدرون ما زال في GUIDED يعيده إلى نقطة الإقلاع.
- إذا انتقل الطيار الآلي بنفسه إلى RTL أو LAND (نظام الأمان أو مفتاح الطيار) لا يعاكسه البرنامج.
- **الطيار دائماً له الأولوية:** إذا غيّرت وضع الطيران من الريموت (مثلاً إلى LOITER)، يتوقف البرنامج فوراً عن إعطاء أوامر.
- إذا كان الطيار يطير يدوياً، لا يرسل البرنامج الدرون.
- `cooldown_s`: أقل مدة بين إرسالين تلقائيين.
- إذا انقطع الاتصال، يتولى نظام الأمان (failsafe) في ArduPilot نفسه. **فعّل في ArduPilot:** `FS_GCS_ENABLE`، `FS_THR_ENABLE`، `BATT_FS_LOW_ACT`، والسياج الجغرافي `FENCE_ENABLE`.

## 4) تنبيهات تيليجرام (اختياري)

1. في تيليجرام كلّم `@BotFather` ← `/newbot` ← انسخ الـ token.
2. أرسل أي رسالة للبوت، ثم افتح `https://api.telegram.org/bot<TOKEN>/getUpdates` وانسخ `chat.id`.
3. في `config.yaml`:

```yaml
notify:
  telegram:
    bot_token: "123456:ABC..."
    chat_id: "123456789"
```

يصلك: صورة لكل رصد (مجمّعة، مرة كل دقيقة كحد أقصى لكل كاميرا ونوع)، وتنبيه "يقترب"، وإرسال الدرون، ونهاية المهمة.

## ما الذي يُرصد؟

القائمة في `watch` داخل `config.yaml`. نموذج YOLOE يفهم أي كلمة إنجليزية، بدون تدريب:

```yaml
watch:
  - { label: "wild boar", name: "خنزير بري", dispatch: true, aliases: ["boar", "feral pig", "hog"] }
  - { label: "person",    name: "شخص",      dispatch: true }
  - { label: "car",       name: "سيارة",     dispatch: false }
```

- `dispatch: true` يعني أن الدرون يُرسل عند رصد هذا النوع. غير ذلك: تنبيه فقط.
- `threat.require_approach: true` يعني أن الدرون لا يُرسل إلا إذا كان الجسم **يقترب** من الكاميرا.
- `response`: ماذا يحدث بعد التأكد: `herd` تهجير بالدرونات، `intruder` تنبيه دخيل للمالك مع رقم الشرطة، `alert` تنبيه فقط.
- `verify: true`: النظام غير متأكد من النوع، فإذا عبر الجدار الافتراضي أو اقترب يطير الدرون ليتحقق.

## النموذج الأول: درون F450 واحد + كاميرا ضوئية وحرارية على اللابتوب

الإعداد الجاهز: `config.f450.example.yaml` و`.env.example`. انسخهما إلى `config.yaml` و`.env`.

- **كل المنافذ والأرقام في مكان واحد:** منفذ الراديو (`DRONE_PORT=COM5`)، رقم كاميرا الاستقبال 5.8GHz (`OPTICAL_CAMERA=1`)، رقم الكاميرا الحرارية (`THERMAL_CAMERA=2`)، والـ baud (57600) والعتبات في `config.yaml`.
- **مفتاح واحد للمحاكاة:** `SIMULATION_MODE=true` في `.env`: الكاميرتان تقرآن `SIM_OPTICAL` و`SIM_THERMAL` (فيديو، صورة، أو `0` لكاميرا اللابتوب) والدرون محاكاة. `SIMULATION_MODE=false`: العتاد الحقيقي، بدون أي تعديل بالكود.
- **طيار آلي وهمي يتكلم MAVLink** (لأن ArduPilot SITL لا يعمل مباشرة على Windows):
  ```
  .venv\Scripts\python -m agrishield.mock_autopilot
  ```
  ثم في `.env`: `SIM_DRONE=udpin:0.0.0.0:14550`. هكذا يُختبر نفس كود MAVLink الذي سيطير بالدرون الحقيقي. مع SITL: `SIM_DRONE=tcp:127.0.0.1:5760`.
- **التأكيد بالحرارية:** إذا رأت الكاميرا الضوئية شيئاً بثقة أقل من `safety.min_dispatch_conf` (تمويه، أعشاب، وهج، غروب، ليل)، يسأل النظام الكاميرا الحرارية (`confirm_with`) لمدة `threat.thermal_confirm_s` ثانية: جسم دافئ في نفس المكان = تأكيد وتنبيه وإرسال الدرون. لا شيء دافئ، أو جسم بحجم بقرة = لا تنبيه ولا طيران (وتُحفظ الصورة للتدريب). الحرارية معطلة = يطير الدرون ليتحقق. الكاميرا الحرارية (`confirm_only: true`) لا تعمل إلا عند السؤال.
- **مهم:** التأكيد يفترض أن الكاميرتين تنظران إلى نفس المشهد. إذا كانت الصورتان مزاحتين، عدّل `confirm_offset_x`.
- **راديو LoRa (LR900-F):** على الاتصال التسلسلي يطلب النظام فقط الرسائل التي يحتاجها (موقع 2Hz، حالة 1Hz) حتى لا يُغرق الراديو وتتأخر أوامر RTL.
- **في ArduPilot فعّل:** `FS_GCS_ENABLE=1`، `FS_THR_ENABLE=1` (ELRS)، `BATT_FS_LOW_ACT=2` (RTL)، `BATT_FS_CRT_ACT=1` (LAND)، `FENCE_ENABLE=1`. ومفتاح وضع الطيران على الريموت (RadioMaster) يأخذ التحكم فوراً: النظام يتوقف عن إعطاء الأوامر.

### الأسطول (لاحقاً)

كود 4 درونات موجود (`fleet.enabled: true`، انظر `fleet.example.yaml`) مع لوحة الأسطول على `http://<IP>:8090` و`/api/fleet`. مطفأ في إعداد F450 حتى يجهز الدرون الأول.

## نصائح للدقة

- `yoloe-11m-seg.pt` (الافتراضي) أدق. `yoloe-11s-seg.pt` أسرع بمرتين تقريباً (للـ Raspberry Pi). مع كرت NVIDIA ضع `device: cuda`.
- `stream1` جودة كاملة، و`stream2` (640×360) أخف على الجهاز.
- تقدير موقع الجسم يعتمد على `heading_deg` و`height_m` و`tilt_deg` و`hfov_deg`. جرّب: ضع شخصاً على مسافة معروفة، وعدّل القيم حتى تطابق المسافة على اللوحة.
- كاميرا Tapo بمحرك دوران: إذا دوّرتها، يتغير اتجاهها ويصبح `heading_deg` غير صحيح. ثبّتها على اتجاه واحد، أو عطّل التتبع التلقائي (Auto-tracking / Patrol) في التطبيق.
- لدقة عالية جداً في مزرعتك: درّب نموذجاً خاصاً على صور من كاميراتك، وضع ملف `.pt` في `detector.model`.

## الليل والضباب والعواصف، الجدار الافتراضي، والتحقق بالدرون

### الكشف على مرحلتين (لماذا كان يرى خنزيراً واحداً من 15)

قسنا النموذج على فيديو `samples/sounder-field.mp4` (قطيع ~15 خنزيراً في النهار): بكلمات الخنزير فقط وجد **1** خنزير في 17 صورة. عند إضافة كلمة "cow" وجد ~97% من الحيوانات لكنه سمّاها "بقرة". المشكلة إذن في **تسمية** الحيوان، لا في رؤيته. الحل الآن:

1. المرحلة الأولى تبحث عن أي حيوان (`detector.recall_words`).
2. المرحلة الثانية تقص كل حيوان وتنظر إليه عن قرب: خنزير أم ماشية؟ ثم تصويت على عدة صور لنفس الحيوان.

النتيجة على نفس الفيديو (`tools/bench_detection.py`، نموذج yoloe-11s، صورة كل ثانية):

| الحالة | القديم: صور فيها خنزير | الجديد |
|---|---|---|
| نهار | 1 من 17 | 15 من 17 |
| غروب (مُعتّم صناعياً) | 4 من 17 | 15 من 17 |
| ليل IR (رمادي صناعي) | 1 من 17 | 17 من 17 |
| ضباب (صناعي) | 2 من 17 | 16 من 17 |
| فيديو كاميرا صيد ليلية حقيقي، ضباب صناعي | 4 من 10 | 9 من 10 |

وما زال ضعيفاً: فيديو `park-dusk.mp4` (خنازير متلاصقة في الغروب): لا القديم ولا الجديد يجدها بثقة. هذا بالضبط ما يحله التحقق بالدرون والتدريب على صور مزرعتك. لم نختبر بعد على صور أبقار حقيقية، فدقة التمييز بين الخنزير والبقرة لم تُقَس.

### تحسين الصورة (`conditions.py`)

كل صورة تُصنَّف: نهار، إضاءة ضعيفة، ليل IR (كاميرا Tapo تتحول للرمادي)، ضباب، ظلام تام. صور الليل والضباب تُحسَّن قبل الكشف (CLAHE، إزالة الضباب). في الليل والضباب يحتاج النظام ثقة أعلى (0.6) ليتصرف وحده، وما دون ذلك يذهب للتحقق بالدرون.

**حدود صريحة:** كاميرا Tapo C500 ليست حرارية. رؤيتها الليلية IR تصل ~30 م فقط. في ضباب كثيف أو مطر غزير على العدسة لا ترى الكاميرا شيئاً، والنظام يقول ذلك ("ظلام تام" / رؤية ضعيفة) بدل أن يخمّن.

### الحراري (`thermal.py`)

كاميرا حرارية حقيقية على الدرون (مثل Siyi ZT6 أو FLIR Boson) ترى حرارة الجسم في الظلام وخلال الضباب الخفيف وفجوات الأشجار. ضعها في `cameras` مع `kind: thermal` و`mount: drone`. بدون تدريب: يجد النظام البقع الدافئة ويقيسها بالمتر من ارتفاع الدرون: خنزير ~0.7-1.9 م طولاً، بقرة أو حصان أكبر. الغزال أو العجل قد يكون بحجم الخنزير، لذلك الحجم وحده يعطي "على الأغلب خنزير" (ثقة 0.45 = تحقق) ومجموعة 3+ تعطي 0.6.

### الجدار الافتراضي (`wall.py`)

يُرسم خط حول حدود المزرعة (`safety.boundary`). كل كاميرا تحوّل ما تراه إلى إحداثيات GPS. إذا عبر شيء الخط إلى الداخل: تنبيه "عبر الجدار" مع صورة، ثم:
- **خنزير مؤكد** → إرسال الدرون (والتهجير مع أسطول الدرونات).
- **شخص** → تنبيه دخيل للمالك مع الصورة كدليل ورقم الشرطة (`notify.police_phone`). **النظام لا يتصل بالشرطة تلقائياً**: إنذار كاذب من برنامج قد يجلب غرامات أو استجابة مسلحة، فالقرار للإنسان.
- **حيوان غير محدد أو رؤية غير مؤكدة** → الدرون يطير ليتحقق.

### من الكاميرا إلى الدرون: التحقق

إذا رأت الكاميرا خنزيراً بثقة أقل من `safety.min_dispatch_conf`، أو في الليل/الضباب بأقل من 0.6، أو حيواناً غير محدد يقترب أو يعبر الجدار: يطير الدرون إلى المكان. إذا كانت كاميرا الدرون مربوطة (`mount: drone`) ورأت الهدف ضمن 40 م: "تأكد" ويبدأ الإجراء. إذا لم تره: "إنذار كاذب على الأغلب" وتُحفظ الصورة للتدريب.

### الطقس (`weather.py`)

لا يوجد برنامج يرى الخنازير في إعصار، ولا يجوز لدرون صغير أن يطير فيه. الرياح تأتي من الدرون نفسه (تقدير ArduPilot)، أو من Open-Meteo (`weather.online: true`)، أو من محطة طقس. فوق 10 م/ث (هبّات 14): لا إقلاع. فوق 13 م/ث (هبّات 17) أو عاصفة رعدية: كل درون في الجو يعود فوراً. بعدها يحتاج 10 دقائق هدوء قبل الإقلاع من جديد. الكاميرات تستمر بالمراقبة والتنبيه طوال العاصفة. القيم تقديرية: عدّلها حسب حدود درونك المجرَّبة.

### دوريات الجدار بأربع درونات (`fleet/perimeter.py`)

`fleet.patrol.mode: perimeter`: كل 30 دقيقة (أو أقل) تنطلق دورية، يُقسم سور المزرعة إلى 4 أقواس، كل درون يمسح قوسه ثم يعود لمحطة الشحن. البرنامج يحسب إن كانت دروناتك تكفي:

```
python -m agrishield.fleet.demo fleet.example.yaml --hours 3
```

مثال (تقديري: 30 دقيقة طيران، شحن 2%/دقيقة): مزرعة 200 فدان: 4 درونات تكفي لدورية كل 30 دقيقة. مزرعة 5000 فدان (سور 18 كم): الدورية تأخذ ~19 دقيقة و62% بطارية، والشحن 31 دقيقة، فتحتاج **8** درونات، أو 4 درونات مع تبديل بطاريات سريع.

### تدريب النموذج على مزرعتك (`dataset.py`)

النظام يحفظ تلقائياً صور الرصد، وما أكده الدرون، والإنذارات الكاذبة في `data/dataset`. بعد مراجعة التسميات:

```
python -m agrishield.dataset export   data/dataset
python -m agrishield.dataset train    data/dataset --model yolo11s.pt
python -m agrishield.dataset evaluate data/dataset --model runs/detect/train/weights/best.pt
```

`evaluate` يعطي الدقة لكل حالة (نهار / ليل / ضباب) لترى إن تحسن الليل فعلاً قبل اعتماد النموذج الجديد.

## الملفات

| الملف | الوظيفة |
|---|---|
| `agrishield/camera.py` | قراءة الفيديو مع إعادة الاتصال التلقائي وكشف الصورة المتجمدة |
| `agrishield/camera_sources.py` | فتح أي كاميرا حسب `backend` (RTSP, ONVIF, USB, CSI, GStreamer, ملف, tapo_test) |
| `agrishield/detector.py` | الذكاء الاصطناعي + تتبّع الأجسام |
| `agrishield/threat.py` | تأكيد الرصد، هل يقترب، متى يُرسل الدرون، ومتى يُطلب التحقق |
| `agrishield/conditions.py` | تصنيف الصورة (ليل/ضباب/غروب) وتحسينها |
| `agrishield/thermal.py` | كشف حراري بالحرارة والحجم |
| `agrishield/wall.py` | الجدار الافتراضي حول المزرعة |
| `agrishield/weather.py` | منع الطيران في الرياح والعواصف |
| `agrishield/dataset.py` | جمع الصور، التدريب، والقياس |
| `agrishield/fleet/perimeter.py` | دوريات الجدار بعدة درونات |
| `tools/bench_detection.py` | قياس الكشف على الفيديوهات |
| `agrishield/geo.py` | تحويل مكان الجسم في الصورة إلى إحداثيات GPS |
| `agrishield/mission.py` | مهمة الدرون وفحوص الأمان |
| `agrishield/failsafe.py` | قواعد الأمان: البطارية، السياج، انقطاع الاتصال، أولوية الطيار |
| `agrishield/vehicle_mavlink.py` | التحكم بدرون ArduPilot عبر MAVLink |
| `agrishield/vehicle_sim.py` | درون محاكاة |
| `agrishield/vehicle_guard.py` | غلاف الطيران: حدود لا يمكن تجاوزها (سياج، ارتفاع، سرعة، أولوية الريموت) وسجل أوامر MAVLink |
| `agrishield/autonomy/` | المطاردة الذاتية: دورية ← اعتراض ← تحقق ← دفع القطيع ← عودة (`python -m agrishield.autonomy.demo`) |
| `agrishield/knowledge/` | قاعدة معرفة الخنازير البرية (RAG محلي) بمصادر موثقة (`python -m agrishield.knowledge`) |
| `agrishield/jsonlog.py` | سجلات JSON: الرؤية، القرارات، MAVLink، الأخطاء في `data/logs/` |
| `docs/AUTONOMY_AND_KNOWLEDGE.md` | الخطة والشرح الكامل للمطاردة الذاتية والمعرفة والسجلات |
| `agrishield/web.py`, `static/index.html` | لوحة التحكم |
| `agrishield/events.py` | سجل الأحداث والصور وتيليجرام |
| `config.example.yaml` | كل الإعدادات مع شرح |
| `agrishield.service` | تشغيل تلقائي عند إقلاع Raspberry Pi / Linux |
| `tests/` | اختبارات (منها طيار آلي وهمي يتكلم MAVLink) |

تشغيل الاختبارات:

```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest tests -q
```

## تنبيه قانوني وأمان

الطيران الآلي بدون طيار يراقب بالعين ممنوع أو مقيّد في كثير من الدول. التزم بقوانين الطيران المدني في بلدك، وأبقِ الطيار وجهاز التحكم جاهزين دائماً. النظام للتحري والمراقبة فقط.

## Drone link and the web dashboard (English)

The Python engine owns the drone: MAVLink link, simulator, missions and
failsafes. The TypeScript dashboard (`artifacts/api-server` + `artifacts/hog-tracker`)
only shows state and forwards operator commands.

**MAVLink link (`agrishield/vehicle_mavlink.py`).** Connection strings: `/dev/ttyUSB0`
or `COM5` (telemetry radio), `udpin:0.0.0.0:14550` (SITL / MAVProxy / Mission Planner
forwarding), `udpout:192.168.4.1:14550` (WiFi bridges), `tcp:127.0.0.1:5760` (SITL).
It speaks MAVLink 2, sends a 1 Hz ground-station heartbeat (so ArduPilot's
`FS_GCS_ENABLE` can bring the drone home if this computer dies), locks onto one
drone (`drone.target_sysid`, else the first one heard), reopens a silent serial/TCP
link after 10 s, supports MAVLink 2 signing (`drone.signing_key`), and reports who
changed the flight mode, so an RC mode switch is seen as a pilot takeover
(`mode_source`, `rc_override`). Commands: GUIDED/AUTO/RTL/LAND/BRAKE modes, arm,
disarm (force), takeoff, goto, ROI, speed, mission upload and start, abort
(hold, then RTL).

Two drones on one `udpin` port: replies go to whichever sent last, so give each
drone its own port, or put mavlink-router in front and set `target_sysid`.

**Dashboard link (`agrishield/drone_api.py`).** `GET /api/drone`,
`POST /api/drone/command` (`rtl`, `land`, `hold`, `abort`, `recall`, `disarm`,
`force_disarm`, `set_mode`) and `POST /api/drone/dispatch`. The api-server polls it
at 2 Hz (`VISION_ENGINE_URL`, default `http://127.0.0.1:8090`) and authenticates
with an HMAC of `SESSION_SECRET`: set the same `SESSION_SECRET` for both processes.
Every command also needs a signed operator envelope, and production (the default
`AGRISHIELD_ENV`) refuses to start without `SESSION_SECRET`; see
[`SECURITY_OPERATORS.md`](../../SECURITY_OPERATORS.md). Only `AGRISHIELD_ENV=development`
with no secret and no `web.password` leaves the API open, on 127.0.0.1 only.

Tests without hardware: `python -m pytest tests -q` (includes a fake MAVLink
autopilot over real UDP).

