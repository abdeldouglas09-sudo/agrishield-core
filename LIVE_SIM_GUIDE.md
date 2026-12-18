# Live simulated mission: ArduPilot SITL + engine + AI Command (Windows laptop)

> **Operator login (2026-12-17, safety review item 1).** The dashboard now needs a login and the engine fails
> closed without `SESSION_SECRET`. Create an account first (`pnpm --filter @workspace/api-server run operator add
> abdel --role admin --emergency`) and run `pnpm --filter @workspace/db run push`, or set
> `AGRISHIELD_ENV=development` on both processes for a local simulator. Details: [`SECURITY_OPERATORS.md`](SECURITY_OPERATORS.md).

One guide, top to bottom. At the end you watch a virtual feral hog sounder get confirmed, intercepted and pushed
off a simulated West Texas farm by an ArduPilot SITL copter, with the AI reasoning streaming live on the
**AI Command** page.

Tested on 2026-12-17 in a Linux container with ArduPilot **Copter-4.6.3** SITL, both with SITL direct
(`tcp:127.0.0.1:5760`) and through MAVProxy (`sim_vehicle.py`, `udpin:0.0.0.0:14550`), Node 22, Postgres 16,
Python 3.13. The Windows / WSL steps themselves were not run on your laptop: tell me where one fails.

```
 ArduPilot SITL (copter physics + real ArduPilot code)
      │ MAVLink (UDP 14550 through MAVProxy)
      ▼
 tools/demo_texas_hog_mission.py   virtual hogs + cattle → perception → autonomy/brain.py → MissionRunner
      │ serves the engine API on :8090 (same routes as python -m agrishield)
      ▼
 api-server :8080  (polls the engine at 2 Hz, pushes telemetry + AI reasoning on /api/ws)
      ▼
 hog-tracker dashboard :23028  →  http://localhost:23028/ai  (AI Command)
```

Everything here is **one drone, standalone** (v1 / Phase 1). The multi-drone fleet is off by default
(`fleet: enabled: false, fleet_size: 1` in the example configs) and the dashboard hides the fleet panel when it
is off.

## Why WSL

ArduPilot SITL does not run natively on Windows, and the api-server's `dev` script uses `export`, which
PowerShell and cmd do not understand. Run **everything in WSL2 Ubuntu**. Windows' own browser opens
`http://localhost:...` ports served from WSL2 without any setup.

## 0. One time: WSL2 Ubuntu (PowerShell as Administrator)

```powershell
wsl --install -d Ubuntu-24.04
```

Reboot, open **Ubuntu** from the Start menu, pick a user name and password. Every command below runs in an
Ubuntu terminal (Windows Terminal: new tab → Ubuntu).

## 1. One time: tools inside Ubuntu

```bash
sudo apt update
sudo apt install -y git rsync python3-venv python3-pip postgresql build-essential curl

# Node 24 (the version Replit uses) + pnpm
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
source ~/.bashrc
nvm install 24
corepack enable
```

## 2. One time: the code inside WSL

Keep the working copy in the Linux home, not on `C:` (`/mnt/c` is slow and Windows `node_modules` do not work in
Linux). Pull on Windows as usual (you are signed in to GitHub there), then copy:

```bash
rsync -a --delete --exclude node_modules --exclude .venv --exclude data \
  /mnt/c/Users/abdel/agrishield-core/ ~/agrishield-core/
```

Run that same `rsync` line again whenever you pull new code on Windows.

```bash
cd ~/agrishield-core
pnpm install

cd artifacts/vision-engine
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # big: torch + ultralytics, 5-10 min the first time
cp .env.example .env                             # SIMULATION_MODE=true already
```

## 3. One time: database and the shared secret

```bash
sudo service postgresql start
sudo -u postgres psql -c "CREATE USER agri WITH PASSWORD 'agri' SUPERUSER;"
sudo -u postgres createdb -O agri agrishield

cat > ~/agrishield.env <<'EOF'
export DATABASE_URL=postgresql://agri:agri@127.0.0.1:5432/agrishield
export SESSION_SECRET=change-me-to-a-long-random-string
EOF
echo "SESSION_SECRET=change-me-to-a-long-random-string" >> ~/agrishield-core/artifacts/vision-engine/.env

source ~/agrishield.env
cd ~/agrishield-core && pnpm --filter @workspace/db run push
```

`SESSION_SECRET` must be the same for the api-server and the engine: the api-server signs every request to the
engine with it (header `x-vision-token`). Use the same string in both places.

## 4. One time: build ArduPilot SITL (about 15-25 min)

```bash
cd ~
git clone --recurse-submodules --depth 1 -b Copter-4.6.3 https://github.com/ArduPilot/ardupilot.git
cd ardupilot
Tools/environment_install/install-prereqs-ubuntu.sh -y
. ~/.profile                                     # activates the ArduPilot Python venv it created
./waf configure --board sitl
./waf copter
```

If the build stops with `No module named 'pkg_resources'`: `pip install "setuptools<80"`, then `./waf copter`
again (this happened in the test container).

## 5. Every time: four Ubuntu terminals

**Terminal 1: ArduPilot SITL** (farm location: change `-l lat,lon,alt_m,heading` to your farm)

```bash
cd ~/ardupilot
Tools/autotest/sim_vehicle.py -v ArduCopter -l 31.46,-100.44,580,0 --out=udp:127.0.0.1:14550 -w --console --map
```

Wait for `EKF3 IMU0 is using GPS`. `-w` resets the parameters (and the simulated battery) every start.
`--console --map` open MAVProxy windows through WSLg; leave them out if they do not appear.

**Terminal 2: api-server**

```bash
source ~/agrishield.env
cd ~/agrishield-core
PORT=8080 pnpm --filter @workspace/api-server run dev
```

It logs `Server listening` and `flightEngine: "http://127.0.0.1:8090"`. No OpenAI key is needed for the drone,
telemetry and AI Command; only the image hog-check features use one (`OPENAI_API_KEY`).

**Terminal 3: dashboard**

```bash
cd ~/agrishield-core
PORT=23028 BASE_PATH=/ pnpm --filter @workspace/hog-tracker run dev
```

Off Replit, the dashboard's dev server forwards `/api` and the `/api/ws` WebSocket to the api-server on
`127.0.0.1:8080` itself (`API_URL` overrides that). On Replit the workspace router does it.

**Terminal 4: the Texas hog mission**

```bash
cd ~/agrishield-core/artifacts/vision-engine
source .venv/bin/activate
python tools/demo_texas_hog_mission.py --drone udpin:0.0.0.0:14550
```

**On Windows:** open **http://localhost:23028/ai** in your browser (AI Command). Drone Control
(`/drone`) shows the same SITL telemetry.

## 6. What you should see (about 4-5 minutes in real time)

1. Terminal 4: `vehicle: connected=True ... ready_to_arm=False` while SITL's EKF settles, then `home: ...`.
2. **Night perception:** the optical camera reports the sounder at 0.35 (below the 0.5 launch gate), the thermal
   camera sees warm hog-sized bodies, so the hog is **confirmed by thermal** and the drone launches on its own.
   ArduPilot may refuse the first arm with `PreArm: Need Position Estimate`; the engine now retries for up to
   45 s (logged as "arming refused ... retrying").
3. AI Command, **Live AI reasoning**: classification of both groups (8 hogs incl. 3 piglets; a second group
   of 3), cattle protection buffers (40 m), target choice and threat ranking, predicted escape path (to the
   mesquite thicket or the dry creek, outside the farm), push direction with its reason, intercept lead.
4. **Deterrence escalation:** the sounder is habituated and ignores the drone for 35 s of pressure, so the brain
   logs `no reaction to approach_behind for 15 s ... escalating to flank_weave`, then switches again. The
   F450 has no strobe / speaker, so only flight tactics are used.
5. The hogs break and run, the herd leaves the boundary (`herd OUTSIDE by ~75 m`), the mission ends
   `pushed_out`, the copter returns (RTL) and lands. The page keeps showing the result for 2 more minutes
   (`--linger`).

Run it again with `--loop` (one engagement after another) or change the scene:

| Flag | Effect |
|---|---|
| `--day` | daylight: optical is confident, no thermal switch |
| `--stubborn-s 0` | hogs run as soon as the drone presses them (no escalation) |
| `--drone sim` (default) | built-in simulated drone, no SITL needed (`--speed 4` default) |
| `--drone mock` | the pymavlink mock ArduCopter (same MAVLink code path, no SITL) |
| `--drone tcp:127.0.0.1:5760` | SITL without MAVProxy (`build/sitl/bin/arducopter ...` started by hand) |
| `--no-serve` | terminal only, no dashboard |

Logs: `artifacts/vision-engine/data/demo/logs/{vision,decision,mavlink,errors}.jsonl`.

Wind test in the MAVProxy console (Terminal 1): `param set SIM_WIND_SPD 13` → the engine refuses the next launch
(10 m/s limit) / sends the drone home (12 m/s). `param set SIM_WIND_SPD 0` to clear.

## 7. The real engine instead of the scripted hogs

Same SITL, but with the real camera pipeline (sample videos) deciding: stop Terminal 4 and run

```bash
cd ~/agrishield-core/artifacts/vision-engine && source .venv/bin/activate
cp config.f450.example.yaml config.yaml          # first time only
# in .env: SIMULATION_MODE=true and SIM_DRONE=udpin:0.0.0.0:14550
python -m agrishield --config config.yaml
```

This path (real detector on sample videos + SITL) was not run in the test container: it was only tested
with the scripted hogs above. Do not run the demo and `python -m agrishield` at the same time: both serve port 8090 and both would fly the
SITL copter.

## 8. A real camera (the Tapo) with the simulated drone

The camera layer is brand-agnostic (`CAMERA_BACKEND` in `.env`, see
`artifacts/vision-engine/docs/CAMERAS_AND_LOGS.md`). The Tapo is only the bench camera: `tapo_test`.

Tested on 2026-12-17 in the container against a **mock** Tapo (MediaMTX RTSP server with a camera account,
ffmpeg playing `samples/sounder-field.mp4`): detections with confidence, alerts with snapshots and the autonomous
launch showed on AI Command; unplugging the stream reconnected; a frozen picture went STALE and reconnected. Your
real Tapo and your Wi-Fi were not tested from here.

**8a. Once, in the Tapo app:** camera → Settings → Advanced settings → *Camera account*: create a username and
password (this is NOT your TP-Link login). Note the IP (Settings → Device info). Turn **off** Smart Tracking /
Auto-Tracking and Patrol, so the picture never moves.

**8b. Once, let WSL reach the camera on your Wi-Fi.** WSL2's default NAT usually reaches LAN devices, but a VPN or
firewall can block it. First test:

```bash
sudo apt install -y ffmpeg
ping -c 3 192.168.1.50                           # your Tapo's IP
ffprobe -v error -rtsp_transport tcp -show_entries stream=width,height \
  "rtsp://CAMUSER:CAMPASS@192.168.1.50:554/stream2"
```

If ping or ffprobe fails, switch WSL to mirrored networking (Windows 11 22H2 or newer). In **PowerShell**:

```powershell
notepad $env:USERPROFILE\.wslconfig
```

put these two lines in it, save, then run `wsl --shutdown` and open Ubuntu again:

```
[wsl2]
networkingMode=mirrored
```

If `ffprobe` still fails from Windows too (try the same URL in VLC: Media → Open Network Stream), the problem is
the camera account, the IP, or the camera's RTSP, not WSL. A password with `@` or `/` must be URL-encoded in the
ffprobe line (`@` = `%40`); the engine encodes it for you.

**8c. `.env`** (in `artifacts/vision-engine`):

```
SIMULATION_MODE=true
CAMERA_BACKEND=tapo_test
TAPO_IP=192.168.1.50
TAPO_USER=CAMUSER
TAPO_PASSWORD=CAMPASS
TAPO_STREAM=stream2
SESSION_SECRET=change-me-to-a-long-random-string
```

(`stream2` = 640x360, light on the laptop CPU; `stream1` = full resolution.)

**8d. Check, then run** (stop Terminal 4 first: only one program may serve port 8090):

```bash
cd ~/agrishield-core/artifacts/vision-engine && source .venv/bin/activate
cp config.camera-bench.example.yaml config.bench.yaml     # first time only
python -m agrishield --config config.bench.yaml --check  # expect: [OK] Bench camera: receiving video 640x360 (tapo_test)
python -m agrishield --config config.bench.yaml
```

Terminals 2 and 3 (api-server, dashboard) stay as in step 5. Open **http://localhost:23028/ai**: the *Live
detections* panel shows the camera (backend, fps, AI rate, reconnects) with each detection and its confidence;
*Alerts* shows sightings with the snapshot. Walk in front of the camera: `person` appears; a confirmed hog
(a hog video on a phone held in front of the lens should do it; not tried) launches the simulated drone toward the spot the camera
points at. Set `BENCH_CAM_LAT`, `BENCH_CAM_LON`, `BENCH_CAM_HEADING` in `.env` to where the camera really stands
and looks.

With SITL instead of the built-in drone: keep Terminal 1 running and add `SIM_DRONE=udpin:0.0.0.0:14550` to `.env`.

**8e. Field tests to do with it:** pull the camera's power for 30 s (AI Command: OFFLINE, then back with
reconnects +1); block the lens (detections stop, nothing launches); turn Smart Tracking on (the GPS spot moves:
that is why it must stay off).

Logs: `data/logs/{vision,decision,mavlink,errors}.jsonl` (camera drops are `camera_link` lines in
`vision.jsonl`), alerts in `data/events.jsonl`, snapshots in `data/snapshots/<YYYYMMDD>/`.

## Only Replit, no laptop

Replit cannot reach SITL on your laptop. In the Replit Shell you can still run the whole pipeline with the
built-in simulated drone: press **Run** (api-server + dashboard), then

```bash
cd artifacts/vision-engine && pip install -r requirements.txt && python tools/demo_texas_hog_mission.py
```

and open the AI Command page of your Replit preview. `SESSION_SECRET` comes from the Replit Secrets.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `vehicle never became ready` | SITL not running, or wrong address: with `sim_vehicle.py` use `--drone udpin:0.0.0.0:14550` and the `--out=udp:127.0.0.1:14550` above |
| AI Command says engine offline | Terminal 4 not running, or another program holds port 8090 |
| Dashboard 401 / engine errors in Terminal 2 | `SESSION_SECRET` differs between `~/agrishield.env` and `vision-engine/.env` |
| `low_battery` failsafe on the 2nd or 3rd run | SITL's simulated battery does not recharge: restart Terminal 1 (`-w`) |
| mission stops with pilot takeover | you changed the flight mode in MAVProxy: that is the pilot-override path working (the engine stands down) |
| Bench camera `cannot open stream` | wrong TAPO_IP / camera account, or WSL cannot reach the LAN: step 8b |
| Bench camera `FROZEN`, then reconnects | the camera kept sending the same picture; if it repeats, reboot the camera |
| `PORT environment variable is required` | start api-server with `PORT=8080`, dashboard with `PORT=23028 BASE_PATH=/` |

**Never point the demo at the real F450**: it invents hogs. The script refuses serial ports and non-local
addresses for that reason.
