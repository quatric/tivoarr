# tivoarr

Automated TiVo recording downloader using **TiVoToGo**. Polls your TiVo's Now Playing list over a Tailscale-routed SSH tunnel, filters recordings by show title, decodes them with `tivodecode`, and uploads the results to any rclone-compatible remote.

```
TiVo (LAN) ──HTTPS/HTTP──► relay host (Tailscale) ──SSH tunnel──► tivoarr ──► rclone remote
```

---

## How it works

1. Connects to a **relay host** (a machine on the same LAN as your TiVo) via SSH through Tailscale, forwarding two local ports to the TiVo's HTTPS (443) and HTTP (80) ports.
2. Queries the TiVo's **TiVoToGo** XML API (`/TiVoConnect?Command=QueryContainer`) to list all recordings.
3. Filters the list against a configurable **show allowlist** and skips anything already uploaded to the remote.
4. Downloads each `.TiVo` file over HTTP using `curl` with digest auth.
5. Decodes the recording with `tivodecode` using your Media Access Key (MAK).
6. Uploads the decoded file to your configured rclone remote and cleans up.

---

## Requirements

| Tool | Notes |
|---|---|
| `tivodecode` | [tivodecode-ng](https://github.com/wmcbrine/tivodecode-ng) — builds from source |
| `tailscale` | Must be authenticated on the machine running tivoarr |
| `ssh` | Standard OpenSSH client |
| `rclone` | Any remote supported by rclone works |
| `curl` | Needed for HTTP/1.0 digest-auth download |
| Python 3.10+ | `requests`, `urllib3` |

Install Python deps:
```bash
pip install requests urllib3
```

---

## Relay host setup

The relay host is any machine on the same local network as your TiVo that also runs Tailscale. It only needs:
- `sshd` running and accepting connections from the tivoarr host
- SSH key-based auth (or password auth — see note below)
- Network-level access to the TiVo's LAN IP on ports 80 and 443

The relay can be a Raspberry Pi, NAS, or any always-on device on the LAN.

---

## Configuration

All settings can be provided as **environment variables** or edited directly at the top of `tivoarr.py`.

| Variable | Description | Required |
|---|---|---|
| `TIVO_MAK` | TiVo Media Access Key (10-digit number, found in TiVo settings) | ✅ |
| `TIVO_LAN_IP` | LAN IP address of the TiVo unit | ✅ |
| `RELAY_TAILSCALE_IP` | Tailscale IP of the relay host | ✅ |
| `RELAY_SSH_USER` | SSH username on the relay host | default: `dvr` |
| `SSH_KEY_PATH` | Path to SSH private key for relay auth | default: `~/.ssh/id_ed25519` |
| `LOCAL_HTTP_PORT` | Local port to forward TiVo HTTPS (443) through | default: `9003` |
| `LOCAL_DOWNLOAD_PORT` | Local port to forward TiVo HTTP (80) through | default: `9004` |
| `OUTPUT_EXTENSION` | Extension for decoded output files | default: `mpg` |
| `TIVO_ACCEPTED_SHOWS` | Comma-separated list of show titles to download (empty = all) | optional |
| `RCLONE_CONFIG_PATH` | Path to rclone config file | default: `/opt/rclone/rclone.conf` |
| `RCLONE_REMOTE_PATH` | rclone remote + path prefix for uploads | ✅ |

### Show filtering

Set `TIVO_ACCEPTED_SHOWS` to a comma-separated list of show titles. Matching is case-insensitive and punctuation-agnostic (e.g. `"Scooby-Doo"` matches `"Scooby Doo"`, `"SCOOBY DOO!"`, etc.).

```bash
export TIVO_ACCEPTED_SHOWS="Scooby-Doo,Inspector Gadget,Pac-Man,Yogi Bear"
```

Leave it unset to download every recording.

---

## Running

```bash
# Set required env vars
export TIVO_MAK="1234567890"
export TIVO_LAN_IP="192.168.1.50"
export RELAY_TAILSCALE_IP="100.x.x.x"
export RCLONE_REMOTE_PATH="myremote:/TiVo Recordings"
export TIVO_ACCEPTED_SHOWS="Scooby-Doo,Pac-Man"

python3 tivoarr.py
```

---

## Cron / automation

Add to crontab to run automatically. The script is safe to run on a schedule — it skips recordings already uploaded to the remote.

```
# Run tivoarr every 6 hours
0 */6 * * * /usr/bin/env bash -c 'export TIVO_MAK="..." TIVO_LAN_IP="..." RELAY_TAILSCALE_IP="..." RCLONE_REMOTE_PATH="..."; python3 /path/to/tivoarr.py >> /var/log/tivoarr.log 2>&1'
```

Or use a wrapper script that sources a `.env` file:
```bash
#!/usr/bin/env bash
set -a
source /etc/tivoarr.env
set +a
exec python3 /opt/tivoarr/tivoarr.py
```

---

## File naming

Downloaded files are named:
```
[YYYY-MM-DD][HHMM] Show Title - Episode Title.mpg
[YYYY-MM-DD][HHMM] Show Title - 1x05 - Episode Title.mpg  # when episode number is available
```

Uploaded to: `RCLONE_REMOTE_PATH/<date>/`

---

## Notes

- TiVo's HTTPS endpoint uses legacy TLS 1.0 and old cipher suites — tivoarr handles this transparently with a custom SSL adapter.
- Recordings still in progress (`InProgress=Yes`) are skipped and will be picked up on the next run.
- The `.TiVo` format is a lightly encrypted MPEG-PS or MPEG-TS container. `tivodecode` removes the encryption layer using your MAK.
- If your relay host requires password authentication rather than key-based auth, install `sshpass` and adjust the `establish_ssh_tunnel()` function accordingly.

---

## License

MIT


---

## Contact

- Email: quatricsoftware@gmail.com
- Discord: https://discord.gg/GDsUqK498S
