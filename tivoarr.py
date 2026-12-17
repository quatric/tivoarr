from urllib3.util.retry import Retry
from urllib3.poolmanager import PoolManager
from requests.adapters import HTTPAdapter
import os, subprocess, sys, time, requests, urllib3, re, ssl
import xml.etree.ElementTree as ET
import warnings
from requests.auth import HTTPDigestAuth
from datetime import datetime
from urllib.parse import urlparse

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

# ---------------------------------------------------------------------------
# Configuration — edit these values or set the corresponding env variables
# ---------------------------------------------------------------------------
MEDIA_ACCESS_KEY = os.environ.get("TIVO_MAK", "")
TIVO_LAN_IP = os.environ.get("TIVO_LAN_IP", "")  # LAN IP of the TiVo unit
RELAY_TAILSCALE_IP = os.environ.get("RELAY_TAILSCALE_IP", "")  # Tailscale IP of the relay host
RELAY_SSH_USER = os.environ.get("RELAY_SSH_USER", "dvr")
SSH_KEY_PATH = os.path.expanduser(os.environ.get("SSH_KEY_PATH", "~/.ssh/id_ed25519"))
LOCAL_HTTP_PORT = int(os.environ.get("LOCAL_HTTP_PORT", "9003"))  # tunnelled TiVo HTTPS (443)
LOCAL_DOWNLOAD_PORT = int(os.environ.get("LOCAL_DOWNLOAD_PORT", "9004"))  # tunnelled TiVo HTTP (80)
OUTPUT_EXTENSION = os.environ.get("OUTPUT_EXTENSION", "mpg")

# Space-separated list of show titles to download, or set TIVO_ACCEPTED_SHOWS env var.
# Each entry is matched case-insensitively against the recording title after stripping
# punctuation (e.g. "Scooby-Doo" matches "Scooby Doo", "scooby-doo!", etc.).
_env_shows = os.environ.get("TIVO_ACCEPTED_SHOWS", "")
ACCEPTED_SHOWS: list[str] = (
    [s.strip() for s in _env_shows.split(",") if s.strip()] if _env_shows else []
    # Example: ["Scooby-Doo", "Inspector Gadget", "Pac-Man"]
)

# rclone/gclone remote to upload completed files to.
# Format: "<remote>:<path prefix>" — a per-date subfolder is appended automatically.
RCLONE_CONFIG_PATH = os.environ.get("RCLONE_CONFIG_PATH", "/opt/rclone/rclone.conf")
RCLONE_REMOTE_PATH = os.environ.get("RCLONE_REMOTE_PATH", "myremote:/TiVo Recordings")

# ---------------------------------------------------------------------------


def normalize(text: str) -> str:
    text = text.replace("&amp;", " and ").replace("&", " and ")
    return re.sub(r"[^a-zA-Z0-9]", "", text).lower()


def check_system_dependencies():
    for tool in ["tivodecode", "ssh", "tailscale", "rclone", "curl"]:
        if subprocess.call(["which", tool], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
            sys.exit(f"Required tool not found in PATH: {tool}")


def ensure_tailscale():
    try:
        subprocess.run(["tailscale", "status"], check=True, stdout=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        subprocess.run(["tailscale", "up"], check=True)


def establish_ssh_tunnel() -> subprocess.Popen:
    cmd = [
        "ssh",
        "-i",
        SSH_KEY_PATH,
        "-L",
        f"{LOCAL_HTTP_PORT}:{TIVO_LAN_IP}:443",
        "-L",
        f"{LOCAL_DOWNLOAD_PORT}:{TIVO_LAN_IP}:80",
        "-N",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "ExitOnForwardFailure=yes",
        f"{RELAY_SSH_USER}@{RELAY_TAILSCALE_IP}",
    ]
    proc = subprocess.Popen(cmd)
    time.sleep(2)  # give the tunnel a moment to establish
    return proc


def check_remote_existence(fn: str, ds: str) -> bool:
    remote = f"{RCLONE_REMOTE_PATH}/{ds}/{fn}.{OUTPUT_EXTENSION}"
    res = subprocess.run(
        ["rclone", "lsf", remote, "--config", RCLONE_CONFIG_PATH],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0 and bool(res.stdout.strip())


# ---------------------------------------------------------------------------
# TLS adapter — TiVo units use old TLS/cipher suites
# ---------------------------------------------------------------------------
class LegacyTLSAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False):
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.options |= 0x4
        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        ctx.check_hostname = False
        self.poolmanager = PoolManager(num_pools=connections, maxsize=maxsize, block=block, ssl_context=ctx)


retry_strategy = Retry(
    total=10,
    backoff_factor=2,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["HEAD", "GET", "OPTIONS"],
    connect=10,
)

session = requests.Session()
session.mount("https://", LegacyTLSAdapter(max_retries=retry_strategy))


# ---------------------------------------------------------------------------
# Fetch recording list from TiVo via TiVoToGo
# ---------------------------------------------------------------------------
def fetch_recordings() -> list[tuple[str, str, str]]:
    ns = {"tivo": "http://www.tivo.com/developer/calypso-protocol-1.6/"}
    norm_accepted = [normalize(s) for s in ACCEPTED_SHOWS]
    all_items = []
    offset = 0

    while True:
        url = (
            f"https://127.0.0.1:{LOCAL_HTTP_PORT}/TiVoConnect"
            f"?Command=QueryContainer&Container=%2FNowPlaying"
            f"&Recurse=Yes&AnchorOffset={offset}&ItemCount=50"
        )
        try:
            print(f"Querying TiVo at offset {offset}…")
            r = session.get(
                url,
                auth=HTTPDigestAuth("tivo", MEDIA_ACCESS_KEY),
                verify=False,
                timeout=25,
            )
            root = ET.fromstring(r.content)
            items = root.findall(".//tivo:Item", ns)
            all_items.extend(items)
            print(f"  Items on this page: {len(items)}")
            if len(items) < 50:
                break
            offset += 50
        except Exception as exc:
            print(f"Query error: {exc}")
            break

    print(f"Total recordings on TiVo: {len(all_items)}")

    tasks: list[tuple[str, str, str]] = []
    for item in all_items:
        details = item.find("tivo:Details", ns)
        if details is None:
            continue

        in_progress = details.find("tivo:InProgress", ns)
        if in_progress is not None and in_progress.text.lower() == "yes":
            continue

        title_tag = details.find("tivo:Title", ns)
        if title_tag is None:
            continue
        raw_title = title_tag.text

        if ACCEPTED_SHOWS and normalize(raw_title) not in norm_accepted:
            continue

        ep_tag = details.find("tivo:EpisodeTitle", ns)
        raw_ep = ep_tag.text if ep_tag is not None else "Unknown"
        clean_ep = " ".join(raw_ep.replace("/", "; ").replace(":", "; ").replace(";", "; ").split())

        capture_date = details.find("tivo:CaptureDate", ns)
        dt = datetime.fromtimestamp(int(capture_date.text, 16))
        ds = dt.strftime("%Y-%m-%d")
        ts = dt.strftime("%H%M")

        en = details.find("tivo:EpisodeNumber", ns)
        episode_suffix = f" - 1x{en.text}" if en is not None and en.text.isdigit() else ""

        url_tag = item.find(".//tivo:Links/tivo:Content/tivo:Url", ns)
        recording_url = url_tag.text if url_tag is not None else ""

        fn = f"[{ds}][{ts}] {raw_title}{episode_suffix} - {clean_ep}"

        if not check_remote_existence(fn, ds):
            tasks.append((fn, recording_url, ds))

    return tasks


# ---------------------------------------------------------------------------
# Download, decode, and upload a single recording
# ---------------------------------------------------------------------------
def process(tivo_file: str, fn: str, ds: str):
    decoded = f"{fn}.{OUTPUT_EXTENSION}"
    print(f"  Decoding…")
    subprocess.run(["tivodecode", "--mak", MEDIA_ACCESS_KEY, "--out", decoded, tivo_file])

    print(f"  Uploading to {RCLONE_REMOTE_PATH}/{ds}/")
    subprocess.run(
        [
            "rclone",
            "mkdir",
            f"{RCLONE_REMOTE_PATH}/{ds}/",
            "--config",
            RCLONE_CONFIG_PATH,
        ]
    )
    subprocess.run(
        [
            "rclone",
            "move",
            ".",
            f"{RCLONE_REMOTE_PATH}/{ds}/",
            "--include",
            f"*.{OUTPUT_EXTENSION}",
            "--config",
            RCLONE_CONFIG_PATH,
        ]
    )

    for f in (tivo_file, decoded):
        if os.path.exists(f):
            os.remove(f)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if not MEDIA_ACCESS_KEY or not TIVO_LAN_IP or not RELAY_TAILSCALE_IP:
        sys.exit(
            "Missing required configuration.\n"
            "Set TIVO_MAK, TIVO_LAN_IP, and RELAY_TAILSCALE_IP environment variables\n"
            "(or edit the defaults at the top of this script)."
        )

    check_system_dependencies()
    ensure_tailscale()

    tunnel = establish_ssh_tunnel()
    try:
        tasks = fetch_recordings()
        print(f"--- {len(tasks)} new recording(s) to process ---")

        for idx, (name, url, date) in enumerate(tasks, 1):
            print(f"\n[{idx}/{len(tasks)}] {name}")

            parsed = urlparse(url)
            path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            download_url = f"http://127.0.0.1:{LOCAL_DOWNLOAD_PORT}{path}"

            tivo_file = f"{name}.TiVo"
            print(f"  Downloading {tivo_file}…")

            result = subprocess.run(
                [
                    "curl",
                    "--digest",
                    "--user",
                    f"tivo:{MEDIA_ACCESS_KEY}",
                    "--http1.0",
                    "--header",
                    "Connection: close",
                    "--cookie-jar",
                    "/tmp/tivoarr_cookies",
                    "--cookie",
                    "/tmp/tivoarr_cookies",
                    "--retry",
                    "5",
                    "--retry-delay",
                    "5",
                    "--fail",
                    "-o",
                    tivo_file,
                    download_url,
                ]
            )

            if result.returncode != 0:
                print(f"  Download failed, skipping.")
                continue

            process(tivo_file, name, date)

    finally:
        tunnel.terminate()
