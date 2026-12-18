# AgriShield upgrade notes: tactical AI brain, hog dataset pipeline, resilience, AI dashboard

> **Operator login (2026-12-17, safety review item 1).** The dashboard now needs a login and the engine fails
> closed without `SESSION_SECRET`. Create an account first (`pnpm --filter @workspace/api-server run operator add
> abdel --role admin --emergency`) and run `pnpm --filter @workspace/db run push`, or set
> `AGRISHIELD_ENV=development` on both processes for a local simulator. Details: [`SECURITY_OPERATORS.md`](SECURITY_OPERATORS.md).

Date: 2026-12-15. Builds on PR 8 (autonomous pursuit, knowledge base, flight guard, JSON logs).
Architecture unchanged: **Python (`artifacts/vision-engine`) owns flight, MAVLink, sim, failsafes and vision;
TypeScript only shows state and forwards operator commands.** Single F450 first; the fleet code stays modular.

> **Corrections (2026-12-17, after the first live SITL run).** For a live simulated mission follow
> [`LIVE_SIM_GUIDE.md`](LIVE_SIM_GUIDE.md); it replaces sections A and B below. What was wrong here:
> - Test count: `requirements.txt` installs `ultralytics`, so one dataset test is skipped on a normal install:
>   it was **201 passed + 1 skipped** (202 collected), not 202 passed. Now 209 passed + 1 skipped.
> - "By hand" launch did not work outside Replit: the api-server needs `PORT=8080`; it crashed at start without
>   an OpenAI key (fixed: the key is only needed by the image hog-check features); and the dashboard's dev
>   server did not forward `/api` + `/api/ws` to the api-server (fixed: vite proxy when not on Replit).
> - **v1 is one standalone drone** (Abdel, 2026-12-17): the fleet stays off by default; `fleet.fleet_size`
>   (= `max_drones`) now defaults to 1 and both example configs say `enabled: false, fleet_size: 1`.
> - "Not verified: SITL" is no longer true: the engine flew ArduPilot Copter-4.6.3 SITL end to end
>   (`tools/demo_texas_hog_mission.py`). That run found and fixed: arming refused while the EKF settles
>   (now retried up to 45 s), a false 99 % packet-loss alarm through MAVProxy, and the herd shrinking to one
>   animal in the brain (adults / piglets / cohesion wrong on AI Command).

## ملخص بالعربي

- **عقل تكتيكي جديد** للمطاردة: يتتبع القطيع (السرعة، الاتجاه، تماسك المجموعة، الحيوان الأمامي)، يتنبأ وين رح يهرب
  (نحو الغطاء: الأحراش والجداول)، يختار اتجاه الدفع بحيث يطلع القطيع من المزرعة بعيد عن المحاصيل والماء والأسوار،
  يرتب الأهداف لو في أكثر من قطيع، ويحافظ على مسافة أمان من البقر والخيل والكلاب والناس.
- **ضد التعوّد:** يقيس ردة فعل القطيع، ولو ما استجاب يغيّر التكتيك تلقائياً، ويحفظ سجل كل تكتيك بين الليالي.
  الضوء والصوت يحتاجوا قطعة (payload) غير مركّبة على F450 حالياً، فالمتاح الآن تكتيكات طيران فقط.
- **كل قرار مع سببه** ينبث مباشرة على صفحة **AI Command** الجديدة في لوحة Replit.
- **حماية إضافية:** اتصال متقطع، رياح وهبات، حرارة البطارية، توقّع تجاوز السياج قبل حدوثه، وكاميرا حرارية بتسقط إطارات.
- **أدوات بيانات وتدريب:** تجهيز بيانات من LILA (فيها 139,439 صورة خنزير بري في NACTI)، تدريب YOLOv8 مع تعزيز ليلي/حراري،
  وقياس الدقة والإنذارات الكاذبة يظهر على اللوحة. **التدريب ما انعمل هون** (بحتاج GPU على اللابتوب).
- الاختبارات: **202 اختبار Python ناجح** (159 قديم + 43 جديد) و**6 اختبارات TypeScript**، والبناء نظيف بدون أخطاء.

## What I inspected first (Replit / web app)

| Item | Found | Used how |
|---|---|---|
| `.replit` | yes (`nodejs-24`, `python-base-3.13`, ports 8080/23028) | unchanged |
| `replit.nix` | **no** (the `[nix]` block lives inside `.replit`) | nothing invented |
| `package.json`, pnpm workspace | yes | `pnpm run build` / `typecheck` |
| `lib/api-spec/openapi.yaml` → `lib/api-zod`, `lib/api-client-react` (Orval) | yes | 3 new endpoints added to the spec, code regenerated with `pnpm --filter @workspace/api-spec run codegen` |
| `droneLink` | no file of that name: it is the existing route **`GET /api/drone/link`** (`artifacts/api-server/src/routes/drone.ts`) | extended next to it |
| Live telemetry | `FlightEngineClient` polls the engine at 2 Hz and pushes over `/api/ws` | now also streams AI reasoning (`ai` message) |
| Mission controls / alerts / camera + thermal views | `pages/drone.tsx`, `pages/cameras.tsx`, `pages/vision.tsx`, toasts in `lib/live-events.tsx` | new **AI Command** page + AI card on Drone Control |

No parallel app was created: everything is wired into the existing api-server and hog-tracker dashboard.

## 1. Tactical AI brain (`agrishield/autonomy/`)

The ask named `behavior_texas.py` + `autonomy.py`. `autonomy` is already a package (`agrishield/autonomy/`), so a
sibling `autonomy.py` cannot exist; the brain is `autonomy/brain.py`, with:

- `autonomy/behavior_texas.py` (pure logic, no I/O)
  - **Sounder tracking:** clusters located hog sightings into groups, least-squares velocity / heading (needs 3+ fixes
    over 3 s so noise cannot invent a heading), cohesion, adults vs piglets by relative size, and the **front-most
    adult as a proxy for the lead sow** (a drone cannot identify a sow; documented as a proxy).
  - **Escape prediction:** undisturbed = constant velocity; disturbed = away from the drone, bent toward the nearest
    escape cover (brush / creek bed), flags paths that cross crops.
  - **Interception:** closed-form intercept time for a moving herd; the drone aims at where the herd will be.
  - **Push choice:** starts from the existing geometric push (`fleet/herding.push_bearing`) and scores ±60°:
    penalties for crops, water inside the farm, hog-proof fences, protected animals near the path; bonus for cover
    just outside the boundary. With no terrain mapped the result is exactly the old behaviour.
  - **Threat ranking:** big groups close to valuable crops and moving toward them first; target switches need 1.5×
    the score (hysteresis).
  - **Classification explanation:** why a group is a hog sounder vs livestock / dog / person, from the evidence the
    engine actually has (label, confidence, thermal confirmation, group size, ground size).
- `autonomy/tactics.py`: **anti-habituation**. Tactics: approach from behind, random strobe, weaving flank, low / high
  tone sweeps, low flank at the altitude floor, strobe + sound. Measures the reaction (displacement along the push or
  a speed-up); no reaction for `no_response_s` → escalate to a different tactic, never repeat the one that just failed,
  random choice weighted by this farm's record (persisted, decays with a 14-day half-life), rotate even a working
  tactic after 75 s. Low and loud tactics are disabled near livestock / people.
- `autonomy/brain.py`: `TacticalBrain` ties it together and writes every decision to an **`ExplainLog`** (also
  `data/logs/decision.jsonl`, event `explain`).
- `payload.py` + `Vehicle.set_relay / set_servo` (MAV_CMD_DO_SET_RELAY / DO_SET_SERVO): strobe / sound board on
  autopilot outputs. **None is fitted on the F450**, so `autonomy.payload` is empty and only flight tactics run.
- **Livestock / people safety:** sightings of cattle, horses, dogs, people create buffers (40 / 40 / 60 m, GUESS);
  the driver slot is moved out of them or the drone holds; with protected animals near the herd it stays at track
  altitude and drops the low / loud tactics.
- **Battery relay:** the brain reports the seconds of pushing left before the return threshold. A single drone returns
  on its own (failsafe); with `fleet.enabled` the existing fleet coordinator hands the sector over. The brain does not
  yet coordinate fleet handovers itself.
- Safety is untouched: geofence, battery, link loss, pilot override and the `GuardedVehicle` limits still run before
  and after every brain decision.

Sources (all in `agrishield/knowledge/kb` or cited in code): Texas A&M AgriLife B-6149 and Feral Hog Ecology (sounder
size, cover, riparian habitat), Mayer, *Feral Hog Behavior*, eXtension (sows lead litters; escape cover; 20-30 mph),
USDA APHIS *Managing Feral Pigs* (frightening devices ineffective long-term), Gilsdorf, Hygnstrom & VerCauteren 2002,
*Use of frightening devices in wildlife damage management*, Integrated Pest Management Reviews 7:29-45 (habituation;
random and sight + sound stimuli delay it), Mulero-Pazmany et al. 2017, PLoS ONE (vertical vs horizontal approaches).
Flee speed, buffers and response thresholds are GUESSES in `TexasConfig`, to tune from field telemetry.

## 2. Dataset pipeline, training and benchmark

- `tools/prepare_hog_dataset.py`: classes `feral_hog, piglet_sounder, cattle_livestock, dog_predator, deer_wildlife,
  human`. Reads COCO Camera Traps (LILA) local or from LILA's public bucket, MegaDetector batch output, YOLO folders
  (Roboflow / farm frames) and iNaturalist CSV exports. Splits by camera site, writes `data.yaml` and `MANIFEST.json`.
- `tools/train_hog_detector.py`: YOLOv8n / YOLOv8s with offline low-light, IR-grey, thermal-like, motion-blur and
  brush-occlusion augmentation, then ONNX + NCNN export for the Pi 5; writes `TRAINING_STATUS.json`.
- `tools/bench_detection.py --labelled`: precision / recall, **false-alarm rate on hog-free images** and **livestock
  called hog**, per condition (original / dusk / IR night / fog) → `data/ai/bench/latest.json`.
- `agrishield/model_status.py` → engine `GET /api/drone/model` → api-server `GET /api/drone/model` → dashboard.

**What actually ran in this container (no GPU, no ultralytics installed):**

- Real download: ENA24 public metadata + **18 images** (deer, dogs/predators, horses) via the tool; boxes checked by eye.
- Real read of NACTI metadata (3,382,215 images, 1.1 GB JSON): image-level labels for **139,439 feral hog**,
  2,021,807 cattle/livestock, 74,330 dog/predator, 397,407 deer images. NACTI has **no species boxes for hogs**:
  run MegaDetector first and pass `--md-results`.
- ENA24's public release has no people (human images are withheld) and no hogs.
- **Not run here:** MegaDetector, YOLOv8 training, ONNX/NCNN export, labelled benchmark. These need the laptop with
  `pip install ultralytics megadetector` and ideally a GPU. The dashboard shows them as "not run yet" until the
  status files exist. No public dataset labels piglets: `piglet_sounder` needs hand labels (or the opt-in size
  heuristic, which the manifest marks as such).

## 3. Failsafe and edge-case resilience (`agrishield/resilience.py`)

Shared by the failsafe monitor and the missions (one object, one rule set):

- **Intermittent link:** 3 dropouts in 60 s = `flapping` → no autonomous launch, airborne drone sent home while the link
  still works; 40 % packet loss over 20 s = `degraded` → no launch. Brief dropouts are tolerated as before. Works for any
  MAVLink transport (LR900-F today; a 4G/LTE modem or LoRa bridge carries MAVLink the same way: none is fitted).
- **Wind / gusts:** mean + 30 s gust; launch refused above 10 m/s, RTL above 12 m/s mean or 15 m/s gust (GUESS); the
  return-home battery margin uses the measured **headwind component on the way home**.
- **Battery heat / cold:** RTL at 60 °C (common LiPo datasheet limit; check yours); +5 % reserve below 10 °C.
- **Geofence look-ahead:** predicts 3 s along the current course and turns for home before crossing.
- **Thermal frame drops:** a stale thermal feed at night raises the optical-only launch gate to 0.75 and explains why.
- Surfaced at `GET /api/drone/health` and in the AI Command page (link, wind, battery temp, return need, cameras,
  failsafe events, launch blockers). F450 example values are in `config.f450.example.yaml`.

## 4. Dashboard / API wiring

- Engine: `GET /api/drone` now includes `ai` (latest explanations) and `health`; new `GET /api/drone/ai?since=`,
  `/api/drone/health`, `/api/drone/model`.
- api-server: `GET /api/drone/ai`, `/api/drone/health`, `/api/drone/model` (in the OpenAPI spec, Zod + React Query
  regenerated); new explanations are pushed on the WebSocket as `ai`.
- hog-tracker: **AI Command** page (`/ai`): phase, engagement (target, cohesion, lead, push and why, intercept lead,
  battery budget), anti-habituation tactics with per-tactic effectiveness, live reasoning feed, threat ranking,
  protection buffers and escape prediction, link / wind / failsafe / camera health, model & dataset status.
  Drone Control has an AI card linking to it.

## Verification (this container)

```
cd artifacts/vision-engine && python -m pytest tests -q        # 202 passed (159 existing + 43 new)
cd artifacts/api-server && pnpm test                            # 6 passed (4 existing + 2 new)
pnpm run typecheck                                              # clean
PORT=23028 BASE_PATH=/ pnpm run build                           # clean (one pre-existing sourcemap warning in ui/tooltip.tsx)
```

New test files: `tests/test_brain.py` (behaviour maths, brain, tactics, payload, two full simulated missions: herd pushed
out with the reasoning streamed, and an unresponsive sounder forcing tactic switches), `tests/test_resilience.py`
(link flapping, packet loss, wind/gusts, headwind component, battery heat/cold, fence look-ahead, stale thermal, mission
RTL on battery heat, launch refused in wind, the three API endpoints), `tests/test_dataset_tools.py` (parsers,
MegaDetector merge, site split, dry run, YOLO remap, piglet heuristic, augmentations, training status, benchmark).
The AI Command page was rendered in Chromium against data from a real simulated engagement.

**Not verified:** real hardware. (ArduPilot SITL: verified 2026-12-17, see the corrections at the top.)

## Tomorrow morning: launch commands

### A. Replit dashboard + Python engine (simulated drone)

Secrets in Replit: `DATABASE_URL` (Replit Postgres), `SESSION_SECRET` (any long random string; the engine reads the
same one from the shell environment).

```bash
# 1) Replit "Run" starts the API server (8080) and the dashboard (web). Or by hand:
pnpm install
pnpm --filter @workspace/db run push                  # first time only (needs DATABASE_URL)
PORT=8080 pnpm --filter @workspace/api-server run dev  # terminal 1
PORT=23028 BASE_PATH=/ pnpm --filter @workspace/hog-tracker run dev   # terminal 2

# 2) Python engine, terminal 3 (Replit Shell)
cd artifacts/vision-engine
pip install -r requirements.txt
cp config.f450.example.yaml config.yaml
cp .env.example .env                                   # SIMULATION_MODE=true, SIM_DRONE= (built-in sim drone)
# enable the autonomous loop: in config.yaml set autonomy.enabled: true (already true in the F450 example)
python -m agrishield --config config.yaml              # engine + its own page on :8090; api-server finds it at 127.0.0.1:8090
```

Open the dashboard → **AI Command**. When the detector confirms a hog in the sample video the simulated drone
launches on its own and the reasoning feed fills (the first start downloads the YOLOE weights). Quick check without cameras: `python -m agrishield.autonomy.demo` (night thermal-confirmed
engagement in the terminal), or `python tools/demo_texas_hog_mission.py` (same, streamed to AI Command; do not
run it next to `python -m agrishield`, both use port 8090).

Same MAVLink code path without SITL: `python -m agrishield.mock_autopilot` in another shell and
`SIM_DRONE=udpin:0.0.0.0:14550` in `.env`.

### B. ArduPilot SITL (on the laptop: Linux or WSL2; SITL does not run natively on Windows)

Full, tested steps: [`LIVE_SIM_GUIDE.md`](LIVE_SIM_GUIDE.md). Short version:

```bash
# once: git clone --recurse-submodules https://github.com/ArduPilot/ardupilot && cd ardupilot && Tools/environment_install/install-prereqs-ubuntu.sh -y
cd ardupilot/ArduCopter
sim_vehicle.py -v ArduCopter -l 30.267,-97.743,150,0 --out=udp:127.0.0.1:14550 --console --map
# engine (.env):  SIMULATION_MODE=true   SIM_DRONE=udpin:0.0.0.0:14550
# (direct, without MAVProxy: SIM_DRONE=tcp:127.0.0.1:5760)
# exercise the resilience rules from the MAVProxy console:
#   param set SIM_WIND_SPD 13      -> wind RTL / launch refusal
#   param set SIM_WIND_DIR 270
```

Run the engine and the dashboard on the same laptop (Replit cannot reach a SITL running on your laptop without a
tunnel). Before the real F450: props off, `python -m agrishield --config config.yaml --check`, then SITL, then an open
field with the pilot holding the RadioMaster.

### C. Dataset / training (GPU laptop)

```bash
cd artifacts/vision-engine
pip install ultralytics megadetector
python tools/prepare_hog_dataset.py --preset ena24 --out data/datasets/hogs --max-per-class 300
# hogs: run MegaDetector on the NACTI hog images, then
python tools/prepare_hog_dataset.py --preset nacti --md-results nacti_md.json --out data/datasets/hogs --max-per-class 1500
python tools/train_hog_detector.py --data data/datasets/hogs/data.yaml --model yolov8n.pt --epochs 100 --device 0
python tools/bench_detection.py --labelled data/datasets/hogs --model data/training/<run>/train/weights/best.pt
```

The dashboard's **Model & dataset** panel picks up `MANIFEST.json`, `TRAINING_STATUS.json` and the benchmark report.
