# Docker Compose deployment (Linux / Proxmox LXC)

The local image packages Python 3.12, FFmpeg (including libx265), FFprobe,
MKVToolNix (`mkvmerge`), SQLite tools, timezone data and the Intel VA-API
userspace driver on x86. No registry is required. All services run the same
image with different entrypoints. Docker Engine and Compose v2 are installed
in the LXC, not in the application image. The Proxmox host must expose any
required media mounts and GPU render node to that LXC first.

## Services and scope

| Service | Responsibility |
| --- | --- |
| `web` | FastAPI, discovery, eligibility, settings and History analysis |
| `worker-cpu` | Existing CPU/libx265 jobs |
| `worker-gpu` | Existing Intel VA-API jobs (optional GPU profile) |
| `worker-remux` | Independent FFmpeg/MKVToolNix lane for guarded subtitle cleanup |

The remux service checks its tools and workspace, owns its own kernel lock and
reports liveness in Settings and `/api/settings/runtime`. It claims only subtitle
cleanup jobs, never CPU/GPU encoding jobs. It uses the same durable Queue,
source guards and replacement journal; see [subtitle cleanup](SUBTITLE_CLEANUP.md).
Audio-only track management is deferred. SQLite SQL schema is unchanged, with
new JSON fields for job type and remux settings; older versions cannot read new remux jobs.

Each service has its own init process and healthcheck. The web healthcheck uses
`/healthz`; worker healthchecks check the kernel-held lane lock (liveness,
not proof of progress or hardware performance). An unhealthy status alone does
not auto-restart a container; `restart: unless-stopped` restarts exited services.
There is no Docker socket mount and no privileged container. Use the same
numeric UID/GID and shared local data directory for all services. SQLite WAL and
lane locks must be on the same local filesystem; never place the database on
SMB/NFS or share it between hosts.

The WebUI currently checks real write eligibility and performs a VA-API smoke
test; therefore the web media mount remains read-write, and the optional GPU
overlay exposes the render node to web as well as the GPU worker. Only the GPU
worker runs queued GPU encodes. CPU/remux do not receive the device. The remux
worker now needs read-write media mounts for validated source replacement.

## Fresh installation

Install Docker Engine and Compose v2 using the official instructions for the
LXC distribution. On Proxmox an unprivileged LXC with nesting/keyctl and correct
device/mount mappings may work; a VM is the supported alternative if nesting
is blocked. Do not solve permission issues by disabling security profiles,
making all containers privileged, or chmod 777.

From the repository checkout:

```sh
cp .env.docker.example .env.docker
# Edit .env.docker: UID/GID, media roots/mount, workspace and bind address.
mkdir -p data
# Use the actual workspace path from .env.docker:
mkdir -p /mnt/kompressor/jobs
# Ensure the selected account can write data/ and workspace/jobs and traverse media.
docker compose --env-file .env.docker config --quiet
docker compose --env-file .env.docker build web
docker compose --env-file .env.docker up -d --wait --no-build
docker compose --env-file .env.docker ps
```

All bind sources must already exist (`create_host_path: false`); confirm the
real storage is mounted before starting, not an empty underlying directory.
The default HTTP bind is loopback (`127.0.0.1:8000`). Set
`KOMPRESSOR_BIND_ADDRESS` to the LXC private LAN IP or use a trusted reverse
proxy to reach it remotely. Kompressor has no authentication; never expose it
directly to the public Internet. Open Settings, check paths/runtime and rescan.

The database directory is mounted at `/data`; media and workspace are mounted
at the **same absolute paths inside and outside** the containers so existing
inventory identities, pending source references and retained output paths stay
valid. If media roots live under different mount parents, add explicit
same-path bind mounts in a local Compose override for each affected service.
Do not mount the LXC root filesystem. Saved library paths still override
environment defaults, including empty paths.

## Intel GPU

Check the device in the LXC first, then uncomment both GPU Compose settings
in `.env.docker` (or use the explicit `-f compose.yaml -f compose.gpu.yaml
--profile gpu` flags on every command):

```sh
ls -l /dev/dri/renderD128
stat -c '%g' /dev/dri/renderD128
# Set KOMPRESSOR_RENDER_GID to the numeric group above.
# COMPOSE_FILE=compose.yaml:compose.gpu.yaml
# COMPOSE_PROFILES=gpu
docker compose --env-file .env.docker config --quiet
docker compose --env-file .env.docker up -d --wait --no-build
docker compose --env-file .env.docker exec worker-gpu vainfo --display drm --device /dev/dri/renderD128
docker compose --env-file .env.docker exec web python -c 'import json,urllib.request; print(json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/settings/runtime")))'
```

Check the actual runtime smoke test before queuing GPU jobs. The driver in the
image does not replace the kernel driver or fix LXC device permissions.
Changing the render device or groups requires recreating affected containers
(`up -d`), not just restarting them. GPU availability is hardware-specific.
The image includes a dedicated FFmpeg 7.1.5 analysis binary linked with
libvmaf 3.0.0 at `/opt/kompressor-vmaf/bin/ffmpeg`. Both standard and 4K
v0.6.1 models are compiled into libvmaf; the JSON originals are also included.
The multi-stage build pins upstream Git commits and copies only runtime
artifacts. First-frame alignment, Compare screenshots, CPU/GPU encoding and
remux still use the distribution FFmpeg. Benchmark runs in web at low CPU
priority, not on the iGPU. No host FFmpeg or model mounts are needed.
Native deployments can set `KOMPRESSOR_VMAF_FFMPEG_BINARY` separately; when
unset Benchmark uses `KOMPRESSOR_FFMPEG_BINARY` as before.

Check Settings or `/api/settings/runtime` for the VMAF binary and filter
availability. Test both models through the real benchmark service (no
library files or database are used):

```sh
docker compose --env-file .env.docker exec web python -m app.tools.vmaf_smoke
```

The first uncached build compiles two upstream projects and requires more
time and disk space than previous images. Build tools stay in intermediate
layers; inspect build cache usage with `docker system df` and prune unused
build cache when no builds are running. Upstream source revisions are
recorded in Dockerfile; keep runtime binaries and models updated together.

## Migrate the current systemd installation

Do not uninstall the existing deployment until Docker has passed smoke tests.
Use an SSH session on the LXC; no command here runs on Proxmox automatically.

1. Pause all lanes in the WebUI. Let active jobs finish if possible;
   otherwise the existing shutdown/recovery path can requeue interrupted work.
   Check History for any unresolved source replacement. Record the current
   database filename, library roots, workspace, service account, port and
   render group. Inspect `systemctl cat kompressor-web kompressor-worker-cpu
   kompressor-worker-gpu` and the EnvironmentFile. The persisted paths in
   Settings are authoritative.
2. Install Docker/Compose and prepare the checkout and image without launching
   workers. Keep the old checkout/venv/config available for rollback. Configure
   `.env.docker` with the actual old database directory and filename, old
   absolute workspace path, old media mount and correct UID/GID. Build and
   validate Compose (see Fresh installation). If the old services run as root,
   choose an appropriate non-root UID/GID and grant access to data/workspace
   and media using targeted ownership/group/ACL changes. Do not recursively
   change ownership of the library blindly.
3. Stop **all** old services (including any legacy qsv unit), then take an
   offline backup. Example names; inspect installed units first:

   ```sh
   systemctl stop kompressor-web.service kompressor-worker-cpu.service kompressor-worker-gpu.service
   # Only if this legacy unit exists:
   systemctl stop kompressor-worker-qsv.service
   systemctl is-active kompressor-web.service kompressor-worker-cpu.service kompressor-worker-gpu.service
   ```

   Use the existing database path, not a guessed one. Create a coherent SQLite
   snapshot with the old Python environment (substitute real paths):

   ```sh
   OLD_DB=/root/kompressor/data/kompressor.sqlite3
   BACKUP=/root/kompressor-backup
   mkdir -p "$BACKUP"
   python3 - "$OLD_DB" "$BACKUP/kompressor.sqlite3" <<'PY'
   import sqlite3, sys
   from pathlib import Path
   src, dst = map(Path, sys.argv[1:])
   if not src.is_file() or dst.exists():
       raise SystemExit("Missing source or backup already exists; choose a fresh destination.")
   with sqlite3.connect(src.as_uri() + "?mode=ro", uri=True) as old, sqlite3.connect(dst) as new:
       old.backup(new)
       assert new.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
   PY
   ```

   Back up the old environment file, unit files and any retained workspace
   artifacts needed for History/rollback. Do not delete `-wal`/`-shm` files
   manually or copy only a live SQLite main file. If you reuse the existing
   database directory as `KOMPRESSOR_DATA_DIR`, no database move is necessary.
   If moving it, restore the verified snapshot to the new data directory while
   no services are running. Keep the original untouched and make sure the
   target directory and file are writable by the selected container UID/GID.
4. Disable the old units so a reboot cannot start duplicate writers. Then
   start Compose:

   ```sh
   systemctl disable kompressor-web.service kompressor-worker-cpu.service kompressor-worker-gpu.service
   # If present, disable the legacy qsv unit too.
   docker compose --env-file .env.docker up -d --wait --no-build
   docker compose --env-file .env.docker ps
   docker compose --env-file .env.docker logs --tail=100
   ```

   Check that existing presets, tags, paths, queued jobs, history and retained
   output are present. Verify CPU/GPU runtime, a rescan, and a small expendable
   keep-original encode before enabling production jobs. Resume the paused
   lanes only after these checks. Confirm media and workspace permissions with
   the actual service account. Never run old and new workers simultaneously.
5. After verification, the old systemd units can be removed or archived and
   the old venv deleted. Keep a rollback backup. Host-installed FFmpeg/Python
   packages may be used by other applications: do not automatically purge them.
   The Dockerized Kompressor does not need those host media-tool packages.

### Rollback

Stop the Compose project first (`down`, not `down -v`). Re-enable the old units
and point them at the verified current database/workspace if compatible.
This release preserves the SQL schema but older application versions cannot
read new remux job JSON. Use the pre-upgrade snapshot for an incompatible
rollback, and remember that a snapshot does not undo media modifications
already completed; rescan the library after rollback. Do not restore an
old database over a live writer. Keep the original paths and service config.

## Daily operations

All commands use the same env file (including the GPU profile when enabled):

```sh
docker compose --env-file .env.docker ps
docker compose --env-file .env.docker logs -f --tail=100 worker-gpu
docker compose --env-file .env.docker restart --no-deps worker-cpu
docker compose --env-file .env.docker restart --no-deps worker-gpu
docker compose --env-file .env.docker restart --no-deps worker-remux
docker compose --env-file .env.docker restart --no-deps web
docker compose --env-file .env.docker stop worker-cpu
docker compose --env-file .env.docker start worker-cpu
docker compose --env-file .env.docker exec worker-remux mkvmerge --version
docker compose --env-file .env.docker exec worker-cpu ffmpeg -version
docker compose --env-file .env.docker down
```

Restarting web does not restart workers. Restarting one worker stops only that
worker's processes; interrupted encodes are recovered by its own lane on startup.
A lane's lock prevents duplicate recovery/claims while another owner holds it.
The app's Pause/Quiet Hours controls include the remux lane in filesystem mode;
container restarts are operator actions, not UI buttons. A healthcheck is
liveness only; consult logs, Queue and runtime for a stuck encode.

For an update, pause/drain workers, back up SQLite, pull the new repository
revision and rebuild the single image, then recreate the project consistently:

```sh
git pull --ff-only
docker compose --env-file .env.docker build --pull web
docker compose --env-file .env.docker up -d --wait --no-build
```

Do not mix different application versions on the same database. Local images
are built from the checkout; no GHCR publication or registry automation exists.
Keep known-good image tags and backups for rollback. The CPU-only Compose
smoke test in GitHub Actions checks MKVToolNix, startup, shared state and
independent restarts; a real Intel GPU and the LXC mount topology require
on-host acceptance testing.
