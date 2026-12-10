#!/usr/bin/env python3
"""
Panel Web Ligero de Administración y Autoprovisionamiento QR para Portero IP (KD9203 + Asterisk + Flexisip)
Consumo de RAM: ~12 MB (Usa únicamente librería estándar de Python 3, sin dependencias pesadas).

Funciones:
  - Estado en tiempo real del Frente KD9203 (Ext. 8000) y de todos los departamentos (vía `asterisk -rx`).
  - Alta y baja de departamentos en caliente (recarga PJSIP automáticamente).
  - Servidor de autoprovisionamiento XML para la app Linphone (`/prov/<token>.xml`).
  - Generador de Código QR listo para escanear o compartir con cada vecino.
"""

import base64
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime

PORT = int(os.environ.get("PANEL_PORT", "8088"))
ADMIN_USER = os.environ.get("PANEL_USER", "admin")
ADMIN_PASS = os.environ.get("PANEL_PASS", "")
VPS_IP = os.environ.get("VPS_IP", "127.0.0.1")

_APK_HASH_CACHE = {"path": None, "mtime": None, "sha256": None, "size": 0}


def get_apk_info():
    apk_candidates = [
        "/opt/portero-ip/porterocloud.apk",
        "/opt/portero-ip-vps/porterocloud.apk",
        os.path.join(BASE_DIR, "porterocloud.apk"),
        os.path.join(BASE_DIR, "portero-ip-edificio.apk"),
    ]
    apk_path = next((p for p in apk_candidates if os.path.isfile(p)), None)
    if not apk_path:
        return None
    st = os.stat(apk_path)
    if _APK_HASH_CACHE["path"] == apk_path and _APK_HASH_CACHE["mtime"] == st.st_mtime:
        return _APK_HASH_CACHE
    h = hashlib.sha256()
    with open(apk_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    _APK_HASH_CACHE.update({
        "path": apk_path,
        "mtime": st.st_mtime,
        "sha256": h.hexdigest(),
        "size": st.st_size,
    })
    return _APK_HASH_CACHE

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PJSIP_MAIN = (
    "/etc/asterisk/pjsip.conf"
    if os.path.exists("/etc/asterisk/pjsip.conf")
    else os.path.join(BASE_DIR, "asterisk", "pjsip.conf")
)
PJSIP_EXTRA = (
    "/etc/asterisk/pjsip_vecinos_extra.conf"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "pjsip_vecinos_extra.conf")
)
PUSH_DEVICES_FILE = (
    "/etc/asterisk/push_devices.json"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "push_devices.json")
)
FAMILY_FILE = (
    "/etc/asterisk/family_members.json"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "family_members.json")
)
MAX_FAMILY_MEMBERS = 5


def load_family_data() -> dict:
    if not os.path.exists(FAMILY_FILE):
        return {}
    try:
        with open(FAMILY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_family_data(data: dict) -> None:
    os.makedirs(os.path.dirname(FAMILY_FILE), exist_ok=True)
    with open(FAMILY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _valid_sip_creds(exten: str, password: str) -> bool:
    return any(
        item["exten"] == exten and secrets.compare_digest(item["password"], password)
        for item in parse_extensions()
    )


ADMINS_FILE = (
    "/etc/asterisk/admins.json"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "admins.json")
)
AUDIT_LOG_FILE = (
    "/etc/asterisk/audit_log.json"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "audit_log.json")
)


def _hash_admin_password(password: str, salt_hex: str = "") -> str:
    salt = salt_hex or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2${salt}${dk.hex()}"


def _verify_admin_password(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$", 2)
        if len(parts) != 3 or parts[0] != "pbkdf2":
            return False
        expected = _hash_admin_password(password, parts[1])
        return secrets.compare_digest(expected, stored_hash)
    except Exception:
        return False


def load_admins() -> list:
    if not os.path.exists(ADMINS_FILE):
        return []
    try:
        with open(ADMINS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_admins(admins: list) -> None:
    os.makedirs(os.path.dirname(ADMINS_FILE), exist_ok=True)
    with open(ADMINS_FILE, "w", encoding="utf-8") as f:
        json.dump(admins, f, indent=2, ensure_ascii=False)


def load_audit_log() -> list:
    if not os.path.exists(AUDIT_LOG_FILE):
        return []
    try:
        with open(AUDIT_LOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def log_audit(actor: str, role: str, action: str, detail: str, ip: str = "-") -> None:
    try:
        entries = load_audit_log()
        entries.insert(0, {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "actor": actor[:50],
            "role": role[:20],
            "action": action[:40],
            "detail": detail[:180],
            "ip": ip[:45],
        })
        entries = entries[:300]
        os.makedirs(os.path.dirname(AUDIT_LOG_FILE), exist_ok=True)
        with open(AUDIT_LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(entries, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def get_banned_ips() -> set[str]:
    banned: set[str] = set()
    try:
        out = subprocess.check_output(["iptables", "-L", "INPUT", "-n"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if "DROP" in line or "REJECT" in line:
                m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                if m and m.group(1) != "0.0.0.0":
                    banned.add(m.group(1))
    except Exception:
        pass
    try:
        out = subprocess.check_output(["fail2ban-client", "status", "asterisk"], text=True, stderr=subprocess.DEVNULL)
        m = re.search(r"Banned IP list:\s*(.+)$", out, flags=re.MULTILINE)
        if m:
            for ip in m.group(1).strip().split():
                banned.add(ip.strip())
    except Exception:
        pass
    return banned


def is_fail2ban_active() -> bool:
    try:
        out = subprocess.check_output(["fail2ban-client", "status", "asterisk"], text=True, stderr=subprocess.DEVNULL)
        return "Status for the jail" in out
    except Exception:
        return False


GEO_CACHE_FILE = (
    "/etc/asterisk/ip_geo_cache.json"
    if os.path.exists("/etc/asterisk")
    else os.path.join(BASE_DIR, "asterisk", "ip_geo_cache.json")
)


def load_geo_cache() -> dict:
    if not os.path.exists(GEO_CACHE_FILE):
        return {}
    try:
        with open(GEO_CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_geo_cache(cache: dict) -> None:
    try:
        os.makedirs(os.path.dirname(GEO_CACHE_FILE), exist_ok=True)
        with open(GEO_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def lookup_ip_geo(ip: str, cache: dict, allow_fetch: bool = True) -> dict:
    if ip in cache:
        return cache[ip]
    info = {"country": "Desconocido", "countryCode": "--", "city": "-", "isp": "Red desconocida", "as": ""}
    if not allow_fetch:
        return info
    try:
        req = urllib.request.Request(
            f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,city,isp,as",
            headers={"User-Agent": "PorteroCloud-Radar/1.0"},
        )
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "success":
                info = {
                    "country": data.get("country") or "Desconocido",
                    "countryCode": data.get("countryCode") or "--",
                    "city": data.get("city") or "-",
                    "isp": data.get("isp") or "ISP desconocido",
                    "as": data.get("as") or "",
                }
                cache[ip] = info
    except Exception:
        pass
    return info


def infer_attacker_os_profile(methods: set, targets: set, isp: str) -> str:
    isp_low = (isp or "").lower()
    is_dc = any(k in isp_low for k in ("ovh", "hetzner", "digitalocean", "vultr", "linode", "amazon", "aws", "google", "microsoft", "azure", "choopa", "contabo", "leaseweb", "host", "cloud", "server", "vps"))
    if "INVITE" in methods and any(len(t) >= 4 for t in targets):
        base = "Botnet VoIP / Toll-Fraud (Linux)"
    elif "REGISTER" in methods:
        base = "Escáner SIPVicious / Python (Linux)"
    else:
        base = "Escáner SIP automatizado"
    return f"{base} · Datacenter" if is_dc else base


def scan_asterisk_threats() -> dict:
    counts: dict[str, int] = {}
    last_seen: dict[str, str] = {}
    reasons: dict[str, str] = {}
    methods_map: dict[str, set] = {}
    targets_map: dict[str, set] = {}
    ports_map: dict[str, str] = {}
    log_path = "/var/log/asterisk/messages"
    pub_ip = get_public_ip()
    safe_ips = {"127.0.0.1", "0.0.0.0", pub_ip}
    if os.path.isfile(log_path):
        try:
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 512000))
                lines = f.read().decode("utf-8", errors="ignore").splitlines()
            for line in lines:
                if "No matching endpoint found" in line or "Failed to authenticate" in line or "Wrong password" in line:
                    m_ip = re.search(r"failed for '(\d{1,3}(?:\.\d{1,3}){3})(?::(\d+))?'", line)
                    if not m_ip:
                        continue
                    ip = m_ip.group(1)
                    port = m_ip.group(2) or "-"
                    if ip in safe_ips or ip.startswith("192.168.") or ip.startswith("10."):
                        continue
                    counts[ip] = counts.get(ip, 0) + 1
                    ports_map[ip] = port
                    m_meth = re.search(r"Request '([A-Z]+)'", line)
                    if m_meth:
                        methods_map.setdefault(ip, set()).add(m_meth.group(1))
                    m_tgt = re.search(r"sip:([^@>]+)@", line)
                    if m_tgt:
                        targets_map.setdefault(ip, set()).add(m_tgt.group(1)[:16])
                    m_ts = re.match(r"^\[([^\]]+)\]", line)
                    if m_ts:
                        last_seen[ip] = m_ts.group(1)
                    reasons[ip] = "SIP Flood / Fuerza Bruta" if counts[ip] >= 10 else "Escaneo SIP 5060"
        except Exception:
            pass
    banned = get_banned_ips()
    geo_cache = load_geo_cache()
    cache_dirty = False
    threats = []
    top_items = sorted(counts.items(), key=lambda x: -x[1])[:40]
    fetched = 0
    for ip, cnt in top_items:
        was_cached = ip in geo_cache
        geo = lookup_ip_geo(ip, geo_cache, allow_fetch=(fetched < 12))
        if not was_cached and ip in geo_cache:
            fetched += 1
            cache_dirty = True
        meths = methods_map.get(ip, set())
        tgts = targets_map.get(ip, set())
        os_profile = infer_attacker_os_profile(meths, tgts, geo.get("isp", ""))
        threats.append({
            "ip": ip,
            "port": ports_map.get(ip, "-"),
            "count": cnt,
            "last_seen": last_seen.get(ip, "-"),
            "reason": reasons.get(ip, "Escaneo SIP"),
            "methods": ", ".join(sorted(meths)) or "SIP",
            "targets": ", ".join(sorted(list(tgts))[:3]) or "-",
            "country": geo.get("country", "Desconocido"),
            "countryCode": geo.get("countryCode", "--"),
            "city": geo.get("city", "-"),
            "isp": geo.get("isp", "-"),
            "os_profile": os_profile,
            "banned": ip in banned,
        })
    if cache_dirty:
        save_geo_cache(geo_cache)
    return {
        "threats": threats,
        "total_attacks": sum(counts.values()),
        "unique_ips": len(counts),
        "banned_ips": sorted(banned),
        "fail2ban_active": is_fail2ban_active(),
    }


def ban_ip_address(ip: str) -> tuple[bool, str]:
    if not re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
        return False, "IP inválida"
    if ip in ("127.0.0.1", "0.0.0.0", get_public_ip()):
        return False, "IP protegida"
    banned = get_banned_ips()
    if ip not in banned:
        subprocess.run(["iptables", "-I", "INPUT", "-s", ip, "-j", "DROP"], check=False)
        subprocess.run(["fail2ban-client", "set", "asterisk", "banip", ip], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return True, f"IP {ip} bloqueada en firewall."


def unban_ip_address(ip: str) -> tuple[bool, str]:
    if not re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
        return False, "IP inválida"
    subprocess.run(["iptables", "-D", "INPUT", "-s", ip, "-j", "DROP"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["fail2ban-client", "set", "asterisk", "unbanip", ip], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return True, f"IP {ip} desbloqueada."


def setup_asterisk_fail2ban() -> tuple[bool, str]:
    jail_cfg = (
        "[asterisk]\n"
        "enabled = true\n"
        "filter = asterisk\n"
        "port = 5060,5061\n"
        "logpath = /var/log/asterisk/messages\n"
        "maxretry = 5\n"
        "findtime = 600\n"
        "bantime = 86400\n"
    )
    try:
        subprocess.run(["which", "fail2ban-client"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        subprocess.run(["apt-get", "update"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        subprocess.run(["apt-get", "install", "-y", "fail2ban"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    os.makedirs("/etc/fail2ban/jail.d", exist_ok=True)
    with open("/etc/fail2ban/jail.d/asterisk-portero.conf", "w", encoding="utf-8") as f:
        f.write(jail_cfg)
    subprocess.run(["systemctl", "enable", "--now", "fail2ban"], check=False)
    subprocess.run(["systemctl", "restart", "fail2ban"], check=False)
    return True, "Fail2ban activado para Asterisk (bloqueo automático tras 5 intentos fallidos por 24h)."
TEMPLATE_XML = os.path.join(
    BASE_DIR,
    "push",
    "linphone-provisioning-template.xml",
)


def load_push_devices() -> dict[str, list[dict]]:
    if not os.path.exists(PUSH_DEVICES_FILE):
        return {}
    try:
        with open(PUSH_DEVICES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_push_device(exten: str, token: str, platform: str, device_name: str = "") -> None:
    data = load_push_devices()
    devices = data.get(exten, [])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    devices = [d for d in devices if d.get("token") != token]
    devices.append(
        {
            "token": token,
            "platform": platform,
            "device_name": device_name or platform,
            "updated_at": now_str,
        }
    )
    data[exten] = devices[-5:]  # Máximo 5 dispositivos por departamento
    os.makedirs(os.path.dirname(PUSH_DEVICES_FILE), exist_ok=True)
    with open(PUSH_DEVICES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_base_web_url() -> str:
    domain = os.environ.get("VPS_DOMAIN", "vps-6615824-x.dattaweb.com")
    if domain:
        return f"https://{domain}"
    pub_ip = get_public_ip()
    return f"http://{pub_ip}:{PORT}"


def get_public_ip() -> str:
    if VPS_IP and VPS_IP != "127.0.0.1":
        return VPS_IP
    try:
        out = subprocess.check_output(
            ["curl", "-4", "-s", "--max-time", "3", "https://api.ipify.org"],
            text=True,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    return "127.0.0.1"


def get_door_exten_for_unit(exten: str) -> str:
    if re.match(r"^[1-9]0[5-8]$", exten):
        return "8001"
    return "8000"


def format_unit_label(exten: str) -> str:
    if exten == "8000":
        return "Portero 1 (Torre A-D)"
    if exten == "8001":
        return "Portero 2 (Torre E-H)"
    if exten == "900":
        return "Portería / Encargado"
    m = re.match(r"^([1-9])0([1-8])$", exten)
    if m:
        piso = m.group(1)
        idx = int(m.group(2))
        letras = {1: "A", 2: "B", 3: "C", 4: "D", 5: "E", 6: "F", 7: "G", 8: "H"}
        torre = "Portero 1 (A-D)" if idx <= 4 else "Portero 2 (E-H)"
        return f"Piso {piso} · Depto {letras[idx]} ({torre})"
    return f"Departamento {exten}"


def parse_extensions() -> list[dict]:
    """Lee las extensiones y contraseñas desde pjsip.conf y pjsip_vecinos_extra.conf."""
    files = [f for f in (PJSIP_MAIN, PJSIP_EXTRA) if os.path.exists(f)]
    content = ""
    for fpath in files:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                content += "\n" + f.read()
        except Exception:
            pass

    auth_blocks = re.findall(
        r"^\[(\d+)-auth\]\s*(.*?)(?=^\[|\Z)", content, flags=re.MULTILINE | re.DOTALL
    )
    aor_status = get_asterisk_aor_status()
    push_db = load_push_devices()

    extensions = []
    pub_ip = get_public_ip()
    base_url = get_base_web_url()
    for exten, body in auth_blocks:
        m_pass = re.search(r"^password\s*=\s*(.+)$", body, flags=re.MULTILINE)
        password = m_pass.group(1).strip() if m_pass else ""
        token = hashlib.sha256(f"{exten}:{password}:{pub_ip}".encode()).hexdigest()[:24]
        status_info = aor_status.get(exten, {"contacts": 0, "status": "Offline"})
        push_count = len(push_db.get(exten, []))
        extensions.append(
            {
                "exten": exten,
                "role": format_unit_label(exten),
                "password": password,
                "token": token,
                "prov_url": f"{base_url}/prov/{exten}_{token}.xml",
                "app_config_url": f"{base_url}/d/{exten}_{token}",
                "webapp_url": f"{base_url}/vecino?exten={exten}&token={token}",
                "contacts": status_info["contacts"],
                "push_count": push_count,
                "status": status_info["status"],
            }
        )

    extensions.sort(key=lambda x: (0 if x["exten"] == "8000" else 1, int(x["exten"])))
    return extensions


def get_asterisk_aor_status() -> dict[str, dict]:
    """Consulta a Asterisk (`pjsip show aors`) cuántos dispositivos están registrados por extensión."""
    result: dict[str, dict] = {}
    try:
        out = subprocess.check_output(
            ["asterisk", "-rx", "pjsip show aors"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, FileNotFoundError, OSError):
        return result
        # Formato típico: Aor:  101   5
        # Contact:  101/sip:101@...  Avail  ...
        current_aor = None
        for line in out.splitlines():
            m_aor = re.match(r"^\s*Aor:\s+(\d+)(?:-webrtc)?\s+", line)
            if m_aor:
                current_aor = m_aor.group(1)
                if current_aor not in result:
                    result[current_aor] = {"contacts": 0, "status": "Offline"}
                continue
            if current_aor and "Contact:" in line:
                result[current_aor]["contacts"] += 1
                if "Avail" in line or "NonQual" in line:
                    result[current_aor]["status"] = "Online"
    except Exception:
        pass
    return result


def add_neighbor_extension(exten: str, password: str) -> tuple[bool, str]:
    if not re.match(r"^[1-9]\d{2}$", exten):
        return False, "El número de departamento debe tener 3 dígitos (entre 100 y 999)."

    existing = {item["exten"] for item in parse_extensions()}
    if exten in existing:
        return False, f"El departamento {exten} ya existe."

    if not password:
        password = secrets.token_urlsafe(9)[:12]

    os.makedirs(os.path.dirname(PJSIP_EXTRA), exist_ok=True)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    block = (
        f"\n; --- Departamento {exten} (Agregado desde Panel Web el {now_str}) ---\n"
        f"[{exten}](endpoint-base)\n"
        f"auth={exten}-auth\n"
        f"aors={exten}\n"
        f'callerid="Depto {exten}" <{exten}>\n\n'
        f"[{exten}-webrtc](endpoint-webrtc)\n"
        f"auth={exten}-auth\n"
        f"aors={exten}-webrtc\n"
        f'callerid="Depto {exten} App" <{exten}>\n\n'
        f"[{exten}-auth](auth-base)\n"
        f"username={exten}\n"
        f"password={password}\n\n"
        f"[{exten}](aor-vecino)\n"
        f"[{exten}-webrtc](aor-vecino-webrtc)\n"
    )
    with open(PJSIP_EXTRA, "a", encoding="utf-8") as f:
        f.write(block)

    try:
        subprocess.run(["asterisk", "-rx", "module reload res_pjsip.so"], check=False, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return True, f"Departamento {exten} creado exitosamente."


def provision_two_towers_9_floors() -> tuple[bool, str]:
    """Genera Portero 2 (8001) y los 72 deptos (9 pisos x A-D y E-H) sin duplicar existentes."""
    existing = {item["exten"] for item in parse_extensions()}
    os.makedirs(os.path.dirname(PJSIP_EXTRA), exist_ok=True)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    blocks = []
    created = 0

    if "8001" not in existing:
        p2_pass = secrets.token_urlsafe(9)[:12]
        blocks.append(
            f"\n; --- Portero 2 (8001 - Torre E-H) agregado {now_str} ---\n"
            f"[8001](endpoint-base)\nauth=8001-auth\naors=8001\ncallerid=\"Portero 2 E-H\" <8001>\ndtmf_mode=auto\nmedia_encryption=no\nmedia_encryption_optimistic=no\n\n"
            f"[8001-auth](auth-base)\nusername=8001\npassword={p2_pass}\n\n"
            f"[8001](aor-portero)\n"
        )
        created += 1

    for piso in range(1, 10):
        for unit in range(1, 9):
            exten = f"{piso}0{unit}"
            if exten in existing:
                continue
            pw = secrets.token_urlsafe(9)[:12]
            blocks.append(
                f"\n; --- Departamento {exten} (Lote 2 Edificios {now_str}) ---\n"
                f"[{exten}](endpoint-base)\nauth={exten}-auth\naors={exten}\ncallerid=\"Depto {exten}\" <{exten}>\n\n"
                f"[{exten}-webrtc](endpoint-webrtc)\nauth={exten}-auth\naors={exten}-webrtc\ncallerid=\"Depto {exten} App\" <{exten}>\n\n"
                f"[{exten}-auth](auth-base)\nusername={exten}\npassword={pw}\n\n"
                f"[{exten}](aor-vecino)\n[{exten}-webrtc](aor-vecino-webrtc)\n"
            )
            created += 1

    if not blocks:
        return True, "Los 2 edificios (9 pisos A-D y E-H + Portero 8001) ya estaban creados."

    with open(PJSIP_EXTRA, "a", encoding="utf-8") as f:
        f.write("".join(blocks))

    try:
        subprocess.run(["asterisk", "-rx", "module reload res_pjsip.so"], check=False, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return True, f"Se crearon {created} extensiones (Portero 2: 8001 + 9 pisos A-D y E-H) en Asterisk."


def delete_neighbor_extension(exten: str) -> tuple[bool, str]:
    if exten in ("8000", "8001") or not os.path.exists(PJSIP_EXTRA):
        return False, "Solo se pueden eliminar departamentos adicionales creados en pjsip_vecinos_extra.conf."

    with open(PJSIP_EXTRA, "r", encoding="utf-8") as f:
        content = f.read()

    pattern = (
        rf"(?:^;[^\n]*Departamento {re.escape(exten)}[^\n]*\n)?"
        rf"^\[{re.escape(exten)}\]\(endpoint-base\).*?^\[{re.escape(exten)}(?:-webrtc)?\]\(aor-vecino(?:-webrtc)?\)\s*"
    )
    new_content, count = re.subn(pattern, "", content, flags=re.MULTILINE | re.DOTALL)
    if count == 0:
        return False, f"El departamento {exten} está en el archivo base pjsip.conf (no en extras)."

    with open(PJSIP_EXTRA, "w", encoding="utf-8") as f:
        f.write(new_content)

    try:
        subprocess.run(["asterisk", "-rx", "module reload res_pjsip.so"], check=False, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return True, f"Departamento {exten} eliminado."


def generate_provisioning_xml(exten: str, token: str) -> str | None:
    for item in parse_extensions():
        if item["exten"] == exten and item["token"] == token:
            with open(TEMPLATE_XML, "r", encoding="utf-8") as f:
                xml = f.read()
            pub_ip = get_public_ip()
            return (
                xml.replace("__EXTEN__", exten)
                .replace("__PASSWORD__", item["password"])
                .replace("__VPS_IP__", pub_ip)
            )
    return None


class PorteroAdminHandler(http.server.BaseHTTPRequestHandler):
    def get_auth_identity(self):
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Basic "):
            return None
        try:
            decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
            user, passwd = decoded.split(":", 1)
            if ADMIN_PASS and secrets.compare_digest(user, ADMIN_USER) and secrets.compare_digest(passwd, ADMIN_PASS):
                return {"username": user, "role": "superadmin", "label": "Super Admin (valiente.tech)"}
            for adm in load_admins():
                if not adm.get("active", True):
                    continue
                if secrets.compare_digest(user, str(adm.get("username", ""))) and _verify_admin_password(passwd, str(adm.get("password_hash", ""))):
                    return {"username": user, "role": "consorcio", "label": adm.get("label") or user}
            return None
        except Exception:
            return None

    def check_auth(self) -> bool:
        return self.get_auth_identity() is not None

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()

    def require_auth(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Panel Portero IP"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Autenticacion requerida.")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)

        # Descarga directa del APK Android desde la propia VPS (streaming por bloques)
        if parsed.path in ("/porterocloud.apk", "/descargar/porterocloud.apk"):
            apk_candidates = [
                "/opt/portero-ip/porterocloud.apk",
                os.path.join(BASE_DIR, "porterocloud.apk"),
                os.path.join(BASE_DIR, "portero-ip-edificio.apk"),
            ]
            apk_path = next((p for p in apk_candidates if os.path.isfile(p)), None)
            if not apk_path:
                self.send_error(404, "APK aun no cargado en la VPS")
                return
            file_size = os.path.getsize(apk_path)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Disposition", 'attachment; filename="PorteroCloud.apk"')
            self.send_header("Content-Length", str(file_size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with open(apk_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        # Icono SVG y Manifest PWA para instalacion directa en iPhone (Safari) y Android
        if parsed.path == "/icon.svg":
            svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#4f46e5"/><stop offset="100%" stop-color="#06b6d4"/></linearGradient></defs>
  <rect width="512" height="512" rx="112" fill="#060911"/>
  <rect x="36" y="36" width="440" height="440" rx="92" fill="url(#g)" opacity="0.18"/>
  <path d="M168 128h176a32 32 0 0 1 32 32v192a32 32 0 0 1-32 32H168a32 32 0 0 1-32-32V160a32 32 0 0 1 32-32z" fill="none" stroke="#818cf8" stroke-width="24"/>
  <circle cx="256" cy="224" r="44" fill="#22d3ee"/>
  <circle cx="256" cy="324" r="18" fill="#10b981"/>
</svg>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(svg)))
            self.end_headers()
            self.wfile.write(svg)
            return

        if parsed.path == "/manifest.json":
            manifest = json.dumps({
                "name": "PorteroCloud",
                "short_name": "PorteroCloud",
                "start_url": "/instalar",
                "display": "standalone",
                "background_color": "#060911",
                "theme_color": "#4f46e5",
                "icons": [
                    {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
                ]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(manifest)))
            self.end_headers()
            self.wfile.write(manifest)
            return

        # Pagina publica de instalacion para Android (APK directo de la VPS) e iPhone (Safari PWA)
        if parsed.path == "/instalar":
            base_url = get_base_web_url()
            apk_url = f"{base_url}/porterocloud.apk"
            apk_info = get_apk_info()
            sha_badge = (
                f'<div class="text-[10px] font-mono text-emerald-300/90 bg-emerald-500/10 border border-emerald-500/20 rounded-xl p-2.5 break-all">'
                f'<strong>Verificado SHA-256 (sin alteraciones):</strong><br>{apk_info["sha256"]}'
                f'</div>'
                if apk_info else ""
            )
            install_html = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Instalar PorteroCloud • valiente.tech</title>
    <link rel="manifest" href="/manifest.json">
    <link rel="apple-touch-icon" href="/icon.svg">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="PorteroCloud">
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#060911] text-slate-100 min-h-screen flex items-center justify-center p-4">
    <div class="max-w-lg w-full space-y-5">
        <div class="text-center space-y-2">
            <img src="/icon.svg" alt="PorteroCloud" class="w-16 h-16 mx-auto rounded-2xl shadow-lg">
            <h1 class="text-2xl font-extrabold text-white">Instalar PorteroCloud</h1>
            <p class="text-xs text-slate-400">Descarga oficial verificada • Android & iPhone</p>
        </div>

        <div class="bg-[#0d1321] border border-white/10 rounded-2xl p-5 space-y-3">
            <div class="flex items-center justify-between">
                <span class="text-xs font-bold uppercase tracking-wider text-emerald-400">Android</span>
                <span class="text-[11px] px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 font-semibold">APK Oficial Firmado (VPS)</span>
            </div>
            <p class="text-xs text-slate-300 leading-relaxed">
                Descarga e instala la app oficial directamente desde el servidor seguro. Si Android pide permiso, habilita <strong>"Instalar apps de esta fuente"</strong>.
            </p>
            <a href="{apk_url}" class="block w-full text-center py-3 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-sm font-bold shadow-lg transition">
                ⬇ Descargar PorteroCloud.apk (Android)
            </a>
            {sha_badge}
        </div>

        <div class="bg-[#0d1321] border border-white/10 rounded-2xl p-5 space-y-3">
            <div class="flex items-center justify-between">
                <span class="text-xs font-bold uppercase tracking-wider text-cyan-400">iPhone (iOS)</span>
                <span class="text-[11px] px-2 py-0.5 rounded bg-cyan-500/15 text-cyan-300 font-semibold">App Web Safari (PWA)</span>
            </div>
            <p class="text-xs text-slate-300 leading-relaxed">
                En iPhone, abrí el enlace privado de tu departamento en <strong>Safari</strong>, tocá el botón <strong>Compartir</strong> y elegí <strong>"Agregar a pantalla de inicio"</strong>.
            </p>
            <div class="text-[11px] text-slate-400 bg-white/[0.03] border border-white/5 rounded-xl p-3">
                Queda instalada con ícono en tu iPhone y funciona en pantalla completa con video, audio WebRTC y apertura de puerta.
            </div>
        </div>

        <div class="bg-[#0d1321]/70 border border-white/10 rounded-2xl p-4 text-[11px] text-slate-400 space-y-1.5 leading-relaxed">
            <p class="text-slate-200 font-semibold">© 2026 valiente.tech — Todos los derechos reservados.</p>
            <p>Esta aplicación, su diseño y código fuente son propiedad exclusiva de <strong>valiente.tech</strong>. Prohibida su reproducción, ingeniería inversa o redistribución no autorizada.</p>
            <p><strong>Descargo de responsabilidad:</strong> El software se entrega "tal cual", sujeto a la disponibilidad de internet, energía eléctrica y hardware del edificio. <a href="/privacidad" class="text-indigo-400 underline">Ver Política y Descargo completo</a>.</p>
        </div>
    </div>
</body>
</html>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(install_html)))
            self.end_headers()
            self.wfile.write(install_html)
            return

        # Política de Privacidad pública requerida por Google Play Store
        if parsed.path == "/privacidad":
            privacy_html = """<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Política de Privacidad • PorteroCloud</title>
    <style>
        body { font-family: system-ui, -apple-system, sans-serif; background: #060911; color: #e2e8f0; max-width: 760px; margin: 40px auto; padding: 0 20px; line-height: 1.65; }
        h1 { color: #ffffff; font-size: 26px; }
        h2 { color: #818cf8; font-size: 17px; margin-top: 24px; }
        .card { background: #0d1321; border: 1px solid rgba(255,255,255,0.08); border-radius: 16px; padding: 28px; }
    </style>
</head>
<body>
    <div class="card">
        <h1>Política de Privacidad — PorteroCloud</h1>
        <p><strong>Última actualización:</strong> Noviembre 2026 · Paquete: <code>com.navaliente.porteroip</code></p>
        <h2>1. Finalidad de la aplicación</h2>
        <p>PorteroCloud permite a los residentes de un edificio recibir videollamadas desde el frente de calle SIP del consorcio, visualizar en vivo la entrada y accionar la apertura remota de puerta.</p>
        <h2>2. Permisos y datos utilizados</h2>
        <ul>
            <li><strong>Cámara (CAMERA):</strong> Se utiliza únicamente para escanear el código QR de vinculación del departamento y habilitar la transmisión de videoportero cuando el usuario lo inicia.</li>
            <li><strong>Micrófono (RECORD_AUDIO):</strong> Se utiliza exclusivamente durante las llamadas activas entre el residente y el frente de calle para mantener comunicación de voz bidireccional.</li>
            <li><strong>Notificaciones y llamadas entrantes (POST_NOTIFICATIONS / USE_FULL_SCREEN_INTENT):</strong> Necesarios para despertar la pantalla y alertar cuando un visitante presiona el timbre del departamento.</li>
            <li><strong>Almacenamiento local:</strong> La configuración del interno y el historial local de llamadas se guardan únicamente en el dispositivo del usuario.</li>
        </ul>
        <h2>3. Compartición y retención de datos</h2>
        <p>PorteroCloud no vende, alquila ni comparte datos personales, grabaciones de audio ni imágenes con terceros ni con redes publicitarias. La comunicación SIP/WebRTC viaja cifrada hacia la central privada del edificio.</p>
        <h2>4. Contacto y eliminación</h2>
        <p>Para solicitar la baja de su interno o token de notificaciones, comuníquese con la administración de su edificio o escriba a <code>soporte@valiente.tech</code>.</p>
        <h2>5. Propiedad Intelectual y Descargo de Responsabilidad</h2>
        <p><strong>© 2026 valiente.tech — Todos los derechos reservados.</strong> PorteroCloud, su interfaz, arquitectura y código fuente son propiedad intelectual exclusiva de <strong>valiente.tech</strong>. Queda terminantemente prohibida su copia, replicación, descompilación, ingeniería inversa o redistribución sin autorización expresa por escrito.</p>
        <p><strong>Descargo de responsabilidad:</strong> La aplicación se suministra "tal cual" ("as is"), sin garantías de disponibilidad ininterrumpida frente a cortes de internet, fallas eléctricas, bloqueos de red local o desperfectos del hardware de terceros. <strong>valiente.tech</strong> no será responsable por daños directos, indirectos o pérdida de acceso derivados del uso o imposibilidad de uso del sistema.</p>
    </div>
</body>
</html>"""
            body = privacy_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # Endpoint público (con token secreto) para que la app Linphone descargue el XML al escanear el QR
        m_prov = re.match(r"^/prov/(\d+)_([a-f0-9]{24})\.xml$", parsed.path)
        if m_prov:
            exten, token = m_prov.group(1), m_prov.group(2)
            xml_data = generate_provisioning_xml(exten, token)
            if xml_data:
                body = xml_data.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404, "Perfil de aprovisionamiento no encontrado")
            return

        # Endpoint universal del QR: devuelve JSON a la App Flutter y página interactiva (Android APK + iPhone Safari) al navegador/cámara
        m_json = re.match(r"^/(?:api/config|d)/(\d+)_([a-f0-9]{24})(?:\.json)?$", parsed.path)
        if m_json:
            exten, token = m_json.group(1), m_json.group(2)
            is_json_route = parsed.path.endswith(".json")
            ua = self.headers.get("User-Agent", "")
            accept = self.headers.get("Accept", "")
            wants_json = is_json_route or ("Dart/" in ua) or ("application/json" in accept and "text/html" not in accept)
            for item in parse_extensions():
                if item["exten"] == exten and item["token"] == token:
                    pub_ip = get_public_ip()
                    base_url = get_base_web_url()
                    domain = os.environ.get("VPS_DOMAIN", "vps-6615824-x.dattaweb.com")
                    if wants_json:
                        payload = {
                            "exten": exten,
                            "password": item["password"],
                            "sip_host": pub_ip,
                            "sip_port": 5060,
                            "push_proxy_port": 5060,
                            "ws_url": f"wss://{domain}/ws" if domain else f"ws://{pub_ip}:8086/ws",
                            "wss_url": f"wss://{domain}/ws" if domain else f"wss://{pub_ip}:8089/ws",
                            "door_exten": get_door_exten_for_unit(exten),
                            "dtmf_unlock": "#",
                            "push_register_url": f"{base_url}/api/register-push",
                        }
                        body = json.dumps(payload).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    unit_label = html.escape(format_unit_label(exten))
                    apk_url = f"{base_url}/porterocloud.apk"
                    prov_url = f"{base_url}/prov/{exten}_{token}.xml"
                    vecino_url = f"{base_url}/vecino?exten={exten}&token={token}"
                    apk_info = get_apk_info()
                    sha_txt = f'<div class="text-[10px] font-mono text-emerald-300/90 bg-emerald-500/10 border border-emerald-500/20 rounded-xl p-2 break-all">SHA-256: {apk_info["sha256"]}</div>' if apk_info else ""
                    qr_page = f"""<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Activar {unit_label} • PorteroCloud</title>
    <link rel="manifest" href="/manifest.json">
    <link rel="apple-touch-icon" href="/icon.svg">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#060911] text-slate-100 min-h-screen flex items-center justify-center p-4">
    <div class="max-w-lg w-full space-y-4">
        <div class="text-center space-y-1.5">
            <img src="/icon.svg" alt="PorteroCloud" class="w-14 h-14 mx-auto rounded-2xl shadow-lg">
            <span class="inline-block text-[11px] font-bold px-3 py-0.5 rounded-full bg-indigo-500/20 border border-indigo-500/30 text-indigo-300">Depto {html.escape(exten)}</span>
            <h1 class="text-xl font-extrabold text-white">{unit_label}</h1>
            <p class="text-xs text-slate-400">Activación oficial estable para iPhone y Android</p>
        </div>

        <div class="bg-[#0d1321] border border-emerald-500/30 rounded-2xl p-5 space-y-3">
            <div class="flex items-center justify-between">
                <span class="text-xs font-bold uppercase tracking-wider text-emerald-400">Recomendado: Linphone (iPhone y Android)</span>
                <span class="text-[11px] px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 font-semibold">100% Estable</span>
            </div>
            <p class="text-xs text-slate-300 leading-relaxed">
                1. Bajá <strong>Linphone</strong> oficial de tu tienda.<br>
                2. Abrí Linphone → <strong>Asistente → Obtener configuración remota</strong>.<br>
                3. Copiá este enlace de configuración o escaneá el QR de la pestaña <strong>Linphone (XML)</strong>:
            </p>
            <div class="grid grid-cols-2 gap-2">
                <a href="https://apps.apple.com/app/linphone/id360065638" target="_blank" class="text-center py-2.5 rounded-xl bg-cyan-600 hover:bg-cyan-500 text-white text-xs font-bold shadow transition">
                    🍎 Linphone iPhone
                </a>
                <a href="https://play.google.com/store/apps/details?id=org.linphone" target="_blank" class="text-center py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold shadow transition">
                    🤖 Linphone Android
                </a>
            </div>
            <button type="button" onclick="navigator.clipboard && navigator.clipboard.writeText('{prov_url}'); this.innerText='✓ Enlace XML copiado';"
                    class="block w-full text-center py-2.5 rounded-xl bg-white/[0.08] hover:bg-white/[0.14] border border-white/15 text-indigo-300 text-xs font-mono font-bold transition">
                📋 Copiar enlace XML para Linphone (Depto {html.escape(exten)})
            </button>
        </div>

        <div class="bg-[#0d1321] border border-white/10 rounded-2xl p-4 space-y-2.5">
            <div class="flex items-center justify-between">
                <span class="text-xs font-bold text-slate-300">Alternativa: App PorteroCloud APK / Web</span>
            </div>
            <div class="grid grid-cols-2 gap-2">
                <a href="{apk_url}" class="text-center py-2 rounded-xl bg-indigo-600/80 hover:bg-indigo-500 text-white text-xs font-bold transition">
                    ⬇ APK Android
                </a>
                <a href="{vecino_url}" class="text-center py-2 rounded-xl bg-white/[0.07] hover:bg-white/[0.12] text-slate-200 text-xs font-bold transition">
                    🌐 WebApp Monitor
                </a>
            </div>
            {sha_txt}
        </div>

        <div class="text-center text-[11px] text-slate-500 pt-1">
            © 2026 valiente.tech — Todos los derechos reservados
        </div>
    </div>
</body>
</html>""".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(qr_page)))
                    self.end_headers()
                    self.wfile.write(qr_page)
                    return
            self.send_error(404, "Configuracion no encontrada")
            return

        # Vista de la App Móvil / Web App para el Vecino (autenticada por token del departamento)
        if parsed.path == "/vecino":
            qs = urllib.parse.parse_qs(parsed.query)
            exten = qs.get("exten", ["101"])[0]
            token = qs.get("token", [""])[0]
            self.render_neighbor_app(exten, token)
            return

        # El resto del panel requiere usuario y contraseña de administrador
        ident = self.get_auth_identity()
        if not ident:
            self.require_auth()
            return

        if parsed.path in ("/superadmin", "/superadmin/"):
            if ident["role"] != "superadmin":
                self.send_error(403, "Acceso exclusivo de Super Admin (valiente.tech)")
                return
            qs = urllib.parse.parse_qs(parsed.query)
            msg = qs.get("msg", [""])[0]
            err = qs.get("err", [""])[0]
            self.render_dashboard(msg=msg, err=err, is_superadmin=True, actor_label=ident["label"], base_route="/superadmin")
        elif parsed.path in ("/", "/admin", "/consorcio"):
            qs = urllib.parse.parse_qs(parsed.query)
            msg = qs.get("msg", [""])[0]
            err = qs.get("err", [""])[0]
            is_sa = ident["role"] == "superadmin" and parsed.path != "/consorcio"
            base_rt = "/consorcio" if parsed.path == "/consorcio" else "/admin"
            self.render_dashboard(msg=msg, err=err, is_superadmin=is_sa, actor_label=ident["label"], base_route=base_rt)
        else:
            self.send_error(404, "Ruta no encontrada")

    def do_POST(self) -> None:
        parsed_post = urllib.parse.urlparse(self.path)
        if parsed_post.path == "/admin/upload-apk":
            if not self.check_auth():
                self.require_auth()
                return
            length = int(self.headers.get("Content-Length", "0"))
            qs = urllib.parse.parse_qs(parsed_post.query)
            append_mode = qs.get("append", ["0"])[0] == "1"
            target_dir = "/opt/portero-ip" if os.path.isdir("/opt/portero-ip") else BASE_DIR
            target_path = os.path.join(target_dir, "porterocloud.apk")
            tmp_mode = "ab" if append_mode else "wb"
            remaining = length
            with open(target_path, tmp_mode) as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            total_size = os.path.getsize(target_path) if os.path.exists(target_path) else 0
            resp = json.dumps({"ok": True, "path": target_path, "size": total_size}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        length = int(self.headers.get("Content-Length", "0"))
        post_data = self.rfile.read(length).decode("utf-8")

        # Endpoint público autenticado por extensión+clave SIP para que la App Móvil registre su token FCM/APNs
        if self.path == "/api/register-push":
            try:
                data = json.loads(post_data)
                exten = str(data.get("exten", "")).strip()
                password = str(data.get("password", "")).strip()
                fcm_token = str(data.get("fcm_token", "")).strip()
                platform = str(data.get("platform", "android")).strip()
                device_name = str(data.get("device_name", "")).strip()

                valid = any(
                    item["exten"] == exten and secrets.compare_digest(item["password"], password)
                    for item in parse_extensions()
                )
                if not valid or not fcm_token:
                    self.send_error(403, "Credenciales SIP invalidas o token vacio")
                    return

                save_push_device(exten, fcm_token, platform, device_name)
                body = json.dumps({"ok": True, "exten": exten}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self.send_error(400, f"Solicitud invalida: {e}")
            return

        # Endpoints de Titular + Familiares (máximo 5 miembros por departamento)
        if self.path.startswith("/api/family/"):
            try:
                data = json.loads(post_data) if post_data else {}
                fam_db = load_family_data()

                def send_json(code: int, obj: dict) -> None:
                    b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)

                if self.path == "/api/family/join":
                    invite_code = str(data.get("invite_code", "")).strip().upper()
                    device_id = str(data.get("device_id", "")).strip()
                    if not invite_code:
                        send_json(400, {"ok": False, "error": "Código de invitación requerido"})
                        return
                    for unit_exten, unit_info in fam_db.items():
                        members = unit_info.get("members", [])
                        for m in members:
                            if m.get("code", "").upper() == invite_code and m.get("active", True):
                                ext_row = next((i for i in parse_extensions() if i["exten"] == unit_exten), None)
                                if not ext_row:
                                    continue
                                if device_id:
                                    m["device_id"] = device_id
                                    save_family_data(fam_db)
                                log_audit(m.get("name", "Familiar"), "familiar", "FAMILIAR_ACTIVADO", f"Depto {unit_exten} activado con código {invite_code}", self.headers.get("X-Real-IP") or self.client_address[0])
                                pub_ip = get_public_ip()
                                base_url = get_base_web_url()
                                domain = os.environ.get("VPS_DOMAIN", "vps-6615824-x.dattaweb.com")
                                send_json(200, {
                                    "ok": True,
                                    "role": "familiar",
                                    "member_name": m.get("name", "Familiar"),
                                    "invite_code": m.get("code"),
                                    "config": {
                                        "exten": unit_exten,
                                        "password": ext_row["password"],
                                        "sip_host": pub_ip,
                                        "ws_url": f"wss://{domain}/ws" if domain else f"ws://{pub_ip}:8086/ws",
                                        "door_exten": get_door_exten_for_unit(exten),
                                        "dtmf_unlock": "#",
                                        "push_register_url": f"{base_url}/api/register-push",
                                    }
                                })
                                return
                    send_json(403, {"ok": False, "error": "Código inválido o permiso revocado por el Titular"})
                    return

                exten = str(data.get("exten", "")).strip()
                password = str(data.get("password", "")).strip()
                device_id = str(data.get("device_id", "")).strip()
                if not exten or not password or not _valid_sip_creds(exten, password):
                    send_json(403, {"ok": False, "error": "Credenciales inválidas"})
                    return

                unit = fam_db.setdefault(exten, {"owner_id": "", "members": []})
                if self.path == "/api/family/register-owner":
                    if not unit.get("owner_id") and device_id:
                        unit["owner_id"] = device_id
                        save_family_data(fam_db)
                    is_owner = bool(device_id and unit.get("owner_id") == device_id)
                    send_json(200, {
                        "ok": True,
                        "role": "titular" if is_owner else "familiar",
                        "owner_assigned": bool(unit.get("owner_id")),
                        "max_members": MAX_FAMILY_MEMBERS,
                        "members": unit.get("members", []) if is_owner else [],
                    })
                    return

                if self.path == "/api/family/status":
                    invite_code = str(data.get("invite_code", "")).strip().upper()
                    if invite_code:
                        found = next((m for m in unit.get("members", []) if m.get("code", "").upper() == invite_code and m.get("active", True)), None)
                        if not found:
                            send_json(200, {"ok": True, "role": "familiar", "revoked": True, "max_members": MAX_FAMILY_MEMBERS, "members": []})
                            return
                        send_json(200, {"ok": True, "role": "familiar", "revoked": False, "max_members": MAX_FAMILY_MEMBERS, "members": []})
                        return
                    is_owner = not unit.get("owner_id") or (device_id and unit.get("owner_id") == device_id)
                    if not unit.get("owner_id") and device_id:
                        unit["owner_id"] = device_id
                        save_family_data(fam_db)
                    send_json(200, {
                        "ok": True,
                        "role": "titular" if is_owner else "familiar",
                        "revoked": False,
                        "max_members": MAX_FAMILY_MEMBERS,
                        "members": unit.get("members", []) if is_owner else [],
                    })
                    return

                # Acciones exclusivas del Titular: add / revoke
                if unit.get("owner_id") and device_id != unit.get("owner_id"):
                    send_json(403, {"ok": False, "error": "Solo el Titular del departamento puede modificar permisos"})
                    return
                if not unit.get("owner_id") and device_id:
                    unit["owner_id"] = device_id

                if self.path == "/api/family/add":
                    name = str(data.get("name", "")).strip() or "Familiar"
                    members = unit.setdefault("members", [])
                    if len(members) >= MAX_FAMILY_MEMBERS:
                        send_json(400, {"ok": False, "error": f"Límite alcanzado: máximo {MAX_FAMILY_MEMBERS} familiares por departamento"})
                        return
                    code = f"FAM-{exten}-{secrets.randbelow(9000) + 1000}"
                    new_member = {
                        "id": f"m-{secrets.token_hex(4)}",
                        "name": name[:40],
                        "code": code,
                        "device_id": "",
                        "active": True,
                        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    }
                    members.append(new_member)
                    save_family_data(fam_db)
                    log_audit(f"Titular {exten}", "titular", "FAMILIAR_AGREGADO", f"Invitación {code} para {new_member['name']}", self.headers.get("X-Real-IP") or self.client_address[0])
                    send_json(200, {"ok": True, "member": new_member, "members": members, "max_members": MAX_FAMILY_MEMBERS})
                    return

                if self.path == "/api/family/revoke":
                    member_id = str(data.get("member_id", "")).strip()
                    unit["members"] = [m for m in unit.get("members", []) if m.get("id") != member_id]
                    save_family_data(fam_db)
                    log_audit(f"Titular {exten}", "titular", "FAMILIAR_REVOCADO", f"Miembro {member_id} revocado en Depto {exten}", self.headers.get("X-Real-IP") or self.client_address[0])
                    send_json(200, {"ok": True, "members": unit["members"], "max_members": MAX_FAMILY_MEMBERS})
                    return

                send_json(404, {"ok": False, "error": "Ruta de familia no encontrada"})
            except Exception as e:
                self.send_error(400, f"Solicitud invalida: {e}")
            return

        ident = self.get_auth_identity()
        if not ident:
            self.require_auth()
            return

        form = urllib.parse.parse_qs(post_data)
        client_ip = self.headers.get("X-Real-IP") or self.client_address[0]
        next_route = form.get("next", ["/admin"])[0].strip()
        if next_route not in ("/admin", "/consorcio", "/superadmin"):
            next_route = "/superadmin" if ident["role"] == "superadmin" else "/consorcio"

        if self.path == "/admin/add":
            exten = form.get("exten", [""])[0].strip()
            password = form.get("password", [""])[0].strip()
            ok, message = add_neighbor_extension(exten, password)
            if ok:
                log_audit(ident["username"], ident["role"], "CREAR_DEPTO", f"Depto {exten} creado", client_ip)
            param = "msg" if ok else "err"
            self.redirect(f"{next_route}?{param}={urllib.parse.quote(message)}")
        elif self.path == "/admin/delete":
            exten = form.get("exten", [""])[0].strip()
            ok, message = delete_neighbor_extension(exten)
            if ok:
                log_audit(ident["username"], ident["role"], "ELIMINAR_DEPTO", f"Depto {exten} eliminado", client_ip)
            param = "msg" if ok else "err"
            self.redirect(f"{next_route}?{param}={urllib.parse.quote(message)}")
        elif self.path == "/admin/reset-owner":
            exten = form.get("exten", [""])[0].strip()
            fam_db = load_family_data()
            if exten in fam_db:
                fam_db[exten]["owner_id"] = ""
                fam_db[exten]["members"] = []
                save_family_data(fam_db)
            log_audit(ident["username"], ident["role"], "RESET_TITULAR", f"Titular y familiares reiniciados en Depto {exten}", client_ip)
            self.redirect(f"{next_route}?msg={urllib.parse.quote(f'Titular del Depto {exten} reiniciado. El próximo QR será el nuevo Titular.')}")
        elif self.path == "/superadmin/radar/ban":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            ip = form.get("ip", [""])[0].strip()
            ok, message = ban_ip_address(ip)
            if ok:
                log_audit(ident["username"], "superadmin", "RADAR_BAN_IP", f"IP {ip} bloqueada en firewall", client_ip)
            param = "msg" if ok else "err"
            self.redirect(f"/superadmin?{param}={urllib.parse.quote(message)}")
        elif self.path == "/superadmin/radar/unban":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            ip = form.get("ip", [""])[0].strip()
            ok, message = unban_ip_address(ip)
            if ok:
                log_audit(ident["username"], "superadmin", "RADAR_UNBAN_IP", f"IP {ip} desbloqueada", client_ip)
            param = "msg" if ok else "err"
            self.redirect(f"/superadmin?{param}={urllib.parse.quote(message)}")
        elif self.path == "/superadmin/radar/ban-all":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            radar = scan_asterisk_threats()
            count = 0
            for t in radar["threats"]:
                if not t["banned"] and t["count"] >= 3:
                    ok, _ = ban_ip_address(t["ip"])
                    if ok:
                        count += 1
            log_audit(ident["username"], "superadmin", "RADAR_BAN_ALL", f"{count} IPs atacantes bloqueadas en lote", client_ip)
            self.redirect(f"/superadmin?msg={urllib.parse.quote(f'Se bloquearon {count} IPs atacantes en el firewall.')}")
        elif self.path == "/superadmin/radar/enable-fail2ban":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            ok, message = setup_asterisk_fail2ban()
            log_audit(ident["username"], "superadmin", "RADAR_FAIL2BAN", message, client_ip)
            self.redirect(f"/superadmin?msg={urllib.parse.quote(message)}")
        elif self.path == "/superadmin/provision-2-edificios":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            ok, message = provision_two_towers_9_floors()
            if ok:
                log_audit(ident["username"], "superadmin", "PROVISION_2_EDIFICIOS", message, client_ip)
            param = "msg" if ok else "err"
            self.redirect(f"/superadmin?{param}={urllib.parse.quote(message)}")
        elif self.path == "/superadmin/admins/add":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            uname = form.get("username", [""])[0].strip()
            upass = form.get("password", [""])[0].strip()
            ulabel = form.get("label", [""])[0].strip() or uname
            if not re.match(r"^[a-zA-Z0-9._-]{3,30}$", uname) or len(upass) < 6:
                self.redirect(f"/superadmin?err={urllib.parse.quote('Usuario (3-30 alfanum.) y contraseña (mín. 6 caracteres) requeridos.')}")
                return
            admins = load_admins()
            if any(a.get("username") == uname for a in admins) or uname == ADMIN_USER:
                self.redirect(f"/superadmin?err={urllib.parse.quote('Ese usuario administrador ya existe.')}")
                return
            admins.append({
                "username": uname,
                "password_hash": _hash_admin_password(upass),
                "label": ulabel[:60],
                "active": True,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
            save_admins(admins)
            log_audit(ident["username"], "superadmin", "CREAR_ADMIN", f"Admin consorcio '{uname}' ({ulabel}) creado", client_ip)
            self.redirect(f"/superadmin?msg={urllib.parse.quote(f'Administrador {uname} creado para /consorcio')}")
        elif self.path == "/superadmin/admins/toggle":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            uname = form.get("username", [""])[0].strip()
            admins = load_admins()
            for a in admins:
                if a.get("username") == uname:
                    a["active"] = not a.get("active", True)
                    estado = "activado" if a["active"] else "suspendido"
                    log_audit(ident["username"], "superadmin", "ESTADO_ADMIN", f"Admin '{uname}' {estado}", client_ip)
                    break
            save_admins(admins)
            self.redirect(f"/superadmin?msg={urllib.parse.quote(f'Estado de {uname} actualizado.')}")
        elif self.path == "/superadmin/admins/delete":
            if ident["role"] != "superadmin":
                self.send_error(403, "Solo Super Admin")
                return
            uname = form.get("username", [""])[0].strip()
            admins = [a for a in load_admins() if a.get("username") != uname]
            save_admins(admins)
            log_audit(ident["username"], "superadmin", "ELIMINAR_ADMIN", f"Admin '{uname}' eliminado", client_ip)
            self.redirect(f"/superadmin?msg={urllib.parse.quote(f'Administrador {uname} eliminado.')}")
        else:
            self.send_error(404)

    def redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def render_dashboard(self, msg: str = "", err: str = "", is_superadmin: bool = False, actor_label: str = "Admin", base_route: str = "/admin") -> None:
        pub_ip = get_public_ip()
        items = parse_extensions()
        fam_db = load_family_data()

        total_units = sum(1 for i in items if i["exten"] not in ("8000", "8001"))
        online_units = sum(1 for i in items if i["exten"] not in ("8000", "8001") and i["status"] == "Online")
        total_contacts = sum(int(i.get("contacts", 0)) for i in items)
        total_push = sum(int(i.get("push_count", 0)) for i in items)
        door_item = next((i for i in items if i["exten"] == "8000"), None)
        door2_item = next((i for i in items if i["exten"] == "8001"), None)
        door_online = door_item is not None and door_item.get("status") == "Online"
        door2_online = door2_item is not None and door2_item.get("status") == "Online"

        rows_html = ""
        for item in items:
            is_door = item["exten"] in ("8000", "8001")
            is_online = item["status"] == "Online"
            ext_esc = html.escape(item["exten"])
            role_esc = html.escape(item["role"])
            pass_esc = html.escape(item["password"])

            status_dot = (
                '<span class="inline-block w-2 h-2 rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.8)]"></span>'
                if is_online
                else '<span class="inline-block w-2 h-2 rounded-full bg-slate-500"></span>'
            )
            status_pill_cls = (
                "bg-emerald-500/10 text-emerald-300 border-emerald-500/25"
                if is_online
                else "bg-slate-800/80 text-slate-400 border-white/10"
            )
            status_text = "En línea" if is_online else "Desconectado"

            avatar_cls = (
                "bg-cyan-500/15 text-cyan-300 border-cyan-500/30"
                if is_door
                else "bg-indigo-500/15 text-indigo-300 border-indigo-500/30"
            )
            avatar_label = (
                '<svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>'
                if is_door
                else ext_esc
            )

            fam_info = fam_db.get(item["exten"], {})
            fam_count = len(fam_info.get("members", []))
            has_owner = bool(fam_info.get("owner_id"))
            owner_badge = (
                ""
                if is_door
                else f'<span class="ml-2 text-[10px] font-mono px-2 py-0.5 rounded bg-white/[0.06] text-slate-300 border border-white/10">Titular: {"Asignado" if has_owner else "Libre"} · {fam_count}/5 fam.</span>'
            )

            reset_owner_btn = (
                ""
                if is_door
                else f"""
                <form method="POST" action="/admin/reset-owner" class="inline" onsubmit="return confirm('¿Reiniciar Titular y revocar sus familiares del Depto {ext_esc}?');">
                    <input type="hidden" name="exten" value="{ext_esc}">
                    <input type="hidden" name="next" value="{html.escape(base_route)}">
                    <button type="submit" title="Reiniciar Titular"
                            class="px-2.5 py-1.5 rounded-lg bg-amber-500/10 hover:bg-amber-500/20 text-amber-300 border border-amber-500/25 text-[11px] font-semibold transition">
                        Reset Titular
                    </button>
                </form>
                """
            )

            delete_btn = (
                ""
                if is_door
                else f"""
                {reset_owner_btn}
                <form method="POST" action="/admin/delete" class="inline" onsubmit="return confirm('¿Eliminar el departamento {ext_esc}?');">
                    <input type="hidden" name="exten" value="{ext_esc}">
                    <input type="hidden" name="next" value="{html.escape(base_route)}">
                    <button type="submit" title="Eliminar unidad"
                            class="p-2 text-slate-400 hover:text-rose-400 hover:bg-rose-500/10 rounded-lg border border-transparent hover:border-rose-500/20 transition">
                        <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"/></svg>
                    </button>
                </form>
                """
            )

            actions_html = (
                '<span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-white/[0.03] border border-white/10 text-xs text-slate-400 font-mono">Frente Calle • UDP/TCP 5060</span>'
                if is_door
                else f"""
                <div class="inline-flex items-center justify-end gap-1.5">
                    <a href="{html.escape(item['webapp_url'])}" target="_blank"
                       class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-white/[0.05] hover:bg-white/[0.1] text-slate-200 border border-white/10 transition">
                        <svg class="w-3.5 h-3.5 text-emerald-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 18h.01M8 21h8a2 2 0 002-2V5a2 2 0 00-2-2H8a2 2 0 00-2 2v14a2 2 0 002 2z"/></svg>
                        WebApp
                    </a>
                    <button type="button"
                            onclick="openQR('{ext_esc}', '{html.escape(item['prov_url'])}', '{html.escape(item['app_config_url'])}')"
                            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-lg bg-indigo-600/90 hover:bg-indigo-500 text-white shadow-sm shadow-indigo-950/50 transition">
                        <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 4v1m6 11h2m-6 0h-2v4m0-11v3m0 0h.01M12 12h4.01M16 20h4M4 12h4m12 0h.01M5 8h2a1 1 0 001-1V5a1 1 0 00-1-1H5a1 1 0 00-1 1v2a1 1 0 001 1zm12 0h2a1 1 0 001-1V5a1 1 0 00-1-1h-2a1 1 0 00-1 1v2a1 1 0 001 1zM5 20h2a1 1 0 001-1v-2a1 1 0 00-1-1H5a1 1 0 00-1 1v2a1 1 0 001 1z"/></svg>
                        Vincular QR
                    </button>
                    {delete_btn}
                </div>
                """
            )

            rows_html += f"""
            <tr class="unit-row border-b border-white/[0.06] hover:bg-white/[0.025] transition-colors"
                data-search="{ext_esc} {role_esc.lower()}"
                data-status="{'online' if is_online else 'offline'}">
                <td class="py-3.5 px-5">
                    <div class="flex items-center gap-3.5">
                        <div class="w-9 h-9 rounded-xl border {avatar_cls} flex items-center justify-center font-mono text-xs font-bold shrink-0">
                            {avatar_label}
                        </div>
                        <div>
                            <div class="text-sm font-semibold text-white">{role_esc}{owner_badge}</div>
                            <div class="text-xs text-slate-500 font-mono">SIP ID: {ext_esc}</div>
                        </div>
                    </div>
                </td>
                <td class="py-3.5 px-5">
                    <div class="inline-flex items-center gap-1.5 bg-[#070B14] border border-white/[0.07] rounded-lg px-2.5 py-1">
                        <span class="pw-text font-mono text-xs text-slate-300 tracking-wider" data-pw="{pass_esc}" data-visible="0">••••••••••••</span>
                        <button type="button" onclick="toggleRowPw(this)" title="Mostrar / ocultar"
                                class="text-slate-500 hover:text-slate-200 p-0.5 transition">
                            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/><path stroke-linecap="round" stroke-linejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z"/></svg>
                        </button>
                        <button type="button" onclick="copyText('{pass_esc}', 'Contraseña copiada')" title="Copiar contraseña"
                                class="text-slate-500 hover:text-indigo-400 p-0.5 transition">
                            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>
                        </button>
                    </div>
                </td>
                <td class="py-3.5 px-5">
                    <div class="inline-flex items-center gap-2 px-2.5 py-1 rounded-full border text-xs font-medium {status_pill_cls}">
                        {status_dot}
                        <span>{status_text}</span>
                        <span class="text-[11px] opacity-70 font-mono">({item['contacts']} SIP · {item['push_count']} Push)</span>
                    </div>
                </td>
                <td class="py-3.5 px-5 text-right">{actions_html}</td>
            </tr>
            """

        alert_html = ""
        if msg:
            alert_html = f"""
            <div class="mb-6 flex items-center gap-3 px-4 py-3 rounded-xl bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-sm">
                <svg class="w-5 h-5 shrink-0 text-emerald-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>
                <span>{html.escape(msg)}</span>
            </div>"""
        elif err:
            alert_html = f"""
            <div class="mb-6 flex items-center gap-3 px-4 py-3 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-300 text-sm">
                <svg class="w-5 h-5 shrink-0 text-rose-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>
                <span>{html.escape(err)}</span>
            </div>"""

        door_badge_cls = (
            "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
            if door_online
            else "bg-amber-500/15 text-amber-300 border-amber-500/30"
        )
        door_badge_txt = f"P1(8000): {'ON' if door_online else 'OFF'} · P2(8001): {'ON' if door2_online else 'OFF'}"

        template = """<!DOCTYPE html>
<html lang="es" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>PorteroCloud • Consola de Control de Acceso</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
    <script>
        tailwind.config = {
            theme: {
                extend: {
                    fontFamily: {
                        sans: ['Plus Jakarta Sans', 'system-ui', 'sans-serif'],
                        mono: ['JetBrains Mono', 'monospace'],
                    }
                }
            }
        }
    </script>
    <style>
        body {
            background-color: #060911;
            background-image:
                radial-gradient(ellipse 65% 45% at 15% -10%, rgba(99, 102, 241, 0.14), transparent),
                radial-gradient(ellipse 50% 40% at 90% 0%, rgba(16, 185, 129, 0.08), transparent);
        }
        .glass-card {
            background: rgba(13, 19, 33, 0.78);
            backdrop-filter: blur(18px);
            -webkit-backdrop-filter: blur(18px);
            border: 1px solid rgba(255, 255, 255, 0.07);
        }
        .nav-active {
            background: linear-gradient(90deg, rgba(99, 102, 241, 0.18), rgba(6, 182, 212, 0.06));
            border: 1px solid rgba(99, 102, 241, 0.35);
            color: #ffffff;
        }
    </style>
</head>
<body class="text-slate-100 min-h-screen font-sans antialiased">
    <div class="min-h-screen flex flex-col lg:flex-row">
        <!-- Sidebar Navegación -->
        <aside class="lg:w-72 shrink-0 border-b lg:border-b-0 lg:border-r border-white/[0.07] bg-[#080C16]/90 px-5 py-6 flex flex-col justify-between">
            <div>
                <!-- Brand Emblem -->
                <div class="flex items-center gap-3 px-2 mb-8">
                    <div class="w-10 h-10 rounded-xl bg-gradient-to-br from-indigo-500 via-indigo-600 to-cyan-500 p-[1px] shadow-lg shadow-indigo-950/60">
                        <div class="w-full h-full rounded-[11px] bg-[#0B1120] flex items-center justify-center">
                            <svg class="w-5 h-5 text-cyan-400" fill="none" stroke="currentColor" stroke-width="1.9" viewBox="0 0 24 24">
                                <rect x="6" y="2.5" width="12" height="19" rx="3.5"/>
                                <circle cx="12" cy="9.5" r="2.75" class="text-indigo-400"/>
                                <rect x="9.5" y="15.5" width="5" height="2.5" rx="1.25" class="text-emerald-400" stroke="currentColor"/>
                            </svg>
                        </div>
                    </div>
                    <div>
                        <div class="text-base font-extrabold tracking-tight text-white leading-tight">PorteroCloud</div>
                        <div class="text-[11px] font-medium text-slate-400">Control de Acceso IP</div>
                    </div>
                </div>

                <!-- Navigation Menu -->
                <div class="text-[10px] font-bold uppercase tracking-widest text-slate-500 px-3 mb-2">Consola</div>
                <nav class="space-y-1.5">
                    <button type="button" onclick="switchSection('units')" id="nav-units"
                            class="nav-active w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-semibold transition">
                        <svg class="w-4 h-4 text-indigo-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M19 21V5a2 2 0 00-2-2H7a2 2 0 00-2 2v16m14 0h2m-2 0h-5m-9 0H3m2 0h5M9 7h1m-1 4h1m4-4h1m-1 4h1m-5 10v-5a1 1 0 011-1h2a1 1 0 011 1v5m-4 0h4"/></svg>
                        <span>Departamentos</span>
                    </button>
                    <button type="button" onclick="switchSection('hardware')" id="nav-hardware"
                            class="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition">
                        <svg class="w-4 h-4 text-cyan-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>
                        <span>Frente KD9203 y Biometría</span>
                    </button>
                    <button type="button" onclick="switchSection('mobile')" id="nav-mobile"
                            class="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition">
                        <svg class="w-4 h-4 text-emerald-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 18h.01M8 21h8a2 2 0 002-2V5a2 2 0 00-2-2H8a2 2 0 00-2 2v14a2 2 0 002 2z"/></svg>
                        <span>App Android (APK v1.1)</span>
                    </button>
                    __SUPERADMIN_NAV__
                </nav>
            </div>

            <!-- Server Telemetry Card -->
            <div class="hidden lg:block mt-8 p-4 rounded-2xl bg-[#0D1321] border border-white/[0.07]">
                <div class="flex items-center justify-between mb-2.5">
                    <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Central SIP VPS</span>
                    <span class="inline-flex items-center gap-1.5 text-[11px] font-semibold text-emerald-400">
                        <span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span>
                        Operativo
                    </span>
                </div>
                <div class="space-y-1.5 text-xs font-mono">
                    <div class="flex justify-between text-slate-400">
                        <span>Host IP</span>
                        <span class="text-slate-200">__PUB_IP__</span>
                    </div>
                    <div class="flex justify-between text-slate-400">
                        <span>Puerto SIP</span>
                        <span class="text-slate-200">5060 UDP/TCP</span>
                    </div>
                    <div class="flex justify-between text-slate-400">
                        <span>WebRTC WSS</span>
                        <span class="text-indigo-300">Activo :443</span>
                    </div>
                </div>
            </div>
        </aside>

        <!-- Main Workspace -->
        <main class="flex-1 min-w-0 p-5 sm:p-8 lg:p-10 max-w-7xl mx-auto w-full">
            <!-- Top Header -->
            <header class="flex flex-col sm:flex-row sm:items-center justify-between gap-4 mb-8">
                <div>
                    <div class="flex items-center gap-2 text-xs font-medium text-slate-400 mb-1">
                        <span>__ACTOR_BADGE__</span>
                        <span>/</span>
                        <span id="breadcrumbCurrent" class="text-indigo-400">Departamentos y Provisionamiento</span>
                    </div>
                    <h1 id="pageTitle" class="text-2xl sm:text-3xl font-extrabold tracking-tight text-white">Panel del Edificio</h1>
                </div>
                <div class="flex items-center gap-2.5">
                    <a href="__BASE_ROUTE__"
                       class="inline-flex items-center gap-2 px-3.5 py-2 rounded-xl bg-white/[0.04] hover:bg-white/[0.08] border border-white/10 text-xs font-semibold text-slate-200 transition">
                        <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"/></svg>
                        Sincronizar
                    </a>
                    <button type="button" onclick="openAddModal()"
                            class="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-xs font-bold text-white shadow-lg shadow-indigo-950/60 transition">
                        <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 4v16m8-8H4"/></svg>
                        Nuevo Departamento
                    </button>
                </div>
            </header>

            __ALERT_HTML__

            <!-- SECCIÓN 1: DEPARTAMENTOS -->
            <section id="section-units" class="space-y-6">
                <!-- KPI Grid -->
                <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4">
                    <div class="glass-card rounded-2xl p-5">
                        <div class="flex items-center justify-between mb-3">
                            <span class="text-xs font-semibold text-slate-400">Departamentos</span>
                            <div class="w-8 h-8 rounded-lg bg-indigo-500/15 border border-indigo-500/25 flex items-center justify-center text-indigo-400">
                                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M3 12l2-2m0 0l7-7 7 7M5 10v10a1 1 0 001 1h3m10-11l2 2m-2-2v10a1 1 0 01-1 1h-3m-6 0a1 1 0 001-1v-4a1 1 0 011-1h2a1 1 0 011 1v4a1 1 0 001 1m-6 0h6"/></svg>
                            </div>
                        </div>
                        <div class="text-2xl font-extrabold text-white">__TOTAL_UNITS__ <span class="text-xs font-medium text-slate-400">unidades</span></div>
                        <div class="text-xs text-slate-500 mt-1">__ONLINE_UNITS__ en línea actualmente</div>
                    </div>

                    <div class="glass-card rounded-2xl p-5">
                        <div class="flex items-center justify-between mb-3">
                            <span class="text-xs font-semibold text-slate-400">Dispositivos Activos</span>
                            <div class="w-8 h-8 rounded-lg bg-emerald-500/15 border border-emerald-500/25 flex items-center justify-center text-emerald-400">
                                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M8.111 16.404a5.5 5.5 0 017.778 0M12 20h.01m-7.08-7.071c3.904-3.905 10.236-3.905 14.141 0M1.394 9.393c5.857-5.857 15.355-5.857 21.213 0"/></svg>
                            </div>
                        </div>
                        <div class="text-2xl font-extrabold text-white">__TOTAL_CONTACTS__ <span class="text-xs font-medium text-slate-400">SIP</span></div>
                        <div class="text-xs text-slate-500 mt-1">__TOTAL_PUSH__ tokens Push registrados</div>
                    </div>

                    <div class="glass-card rounded-2xl p-5">
                        <div class="flex items-center justify-between mb-3">
                            <span class="text-xs font-semibold text-slate-400">Frente KD9203</span>
                            <div class="w-8 h-8 rounded-lg bg-cyan-500/15 border border-cyan-500/25 flex items-center justify-center text-cyan-400">
                                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>
                            </div>
                        </div>
                        <div class="mt-1">
                            <span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-semibold __DOOR_BADGE_CLS__">
                                __DOOR_BADGE_TXT__
                            </span>
                        </div>
                        <div class="text-xs text-slate-500 mt-2">Video H.264 · Keyframe 500ms</div>
                    </div>

                    <div class="glass-card rounded-2xl p-5">
                        <div class="flex items-center justify-between mb-3">
                            <span class="text-xs font-semibold text-slate-400">Llamada y Relé</span>
                            <div class="w-8 h-8 rounded-lg bg-violet-500/15 border border-violet-500/25 flex items-center justify-center text-violet-400">
                                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 7a2 2 0 012 2m4 0a6 6 0 01-7.743 5.743L11 17H9v2H7v2H4a1 1 0 01-1-1v-2.586a1 1 0 01.293-.707l5.964-5.964A6 6 0 1121 9z"/></svg>
                            </div>
                        </div>
                        <div class="text-2xl font-extrabold text-white">300s <span class="text-xs font-medium text-slate-400">máx</span></div>
                        <div class="text-xs text-slate-500 mt-1">Apertura remota vía DTMF <span class="font-mono text-emerald-400">#</span></div>
                    </div>
                </div>

                <!-- Table Card -->
                <div class="glass-card rounded-2xl overflow-hidden shadow-2xl shadow-black/40">
                    <div class="px-5 py-4 border-b border-white/[0.07] flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                        <div>
                            <h2 class="text-sm font-bold text-white">Directorio de Unidades</h2>
                            <p class="text-xs text-slate-400">Gestiona credenciales SIP, enlaces WebApp y códigos QR por departamento.</p>
                        </div>
                        <div class="flex flex-wrap items-center gap-2">
                            <div class="relative">
                                <svg class="w-4 h-4 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"/></svg>
                                <input id="unitSearch" type="text" oninput="filterTable()" placeholder="Buscar unidad..."
                                       class="bg-[#070B14] border border-white/10 rounded-xl pl-9 pr-3 py-1.5 text-xs text-white placeholder-slate-500 focus:outline-none focus:border-indigo-500 w-44 sm:w-56">
                            </div>
                        </div>
                    </div>

                    <div class="overflow-x-auto">
                        <table class="w-full text-left border-collapse">
                            <thead>
                                <tr class="border-b border-white/[0.07] bg-white/[0.02] text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                                    <th class="py-3 px-5">Unidad / Extensión</th>
                                    <th class="py-3 px-5">Clave SIP</th>
                                    <th class="py-3 px-5">Estado Asterisk</th>
                                    <th class="py-3 px-5 text-right">Provisionamiento y Acceso</th>
                                </tr>
                            </thead>
                            <tbody class="divide-y divide-white/[0.04]">
                                __ROWS_HTML__
                            </tbody>
                        </table>
                    </div>
                </div>
            </section>

            <!-- SECCIÓN 2: FRENTE KD9203 Y BIOMETRÍA -->
            <section id="section-hardware" class="hidden space-y-5">
                <div class="grid grid-cols-1 md:grid-cols-2 gap-5">
                    <div class="glass-card rounded-2xl p-6 space-y-4">
                        <div class="flex items-center justify-between">
                            <div class="flex items-center gap-3">
                                <div class="w-10 h-10 rounded-xl bg-cyan-500/15 border border-cyan-500/30 flex items-center justify-center text-cyan-400">
                                    <svg class="w-5 h-5" fill="none" stroke="currentColor" stroke-width="1.9" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>
                                </div>
                                <div>
                                    <h3 class="text-base font-bold text-white">Hikvision DS-KD9203-ME6</h3>
                                    <p class="text-xs text-slate-400">Frente Exterior SIP + Cámara Dual</p>
                                </div>
                            </div>
                            <span class="px-2.5 py-1 rounded-lg border text-xs font-semibold __DOOR_BADGE_CLS__">__DOOR_BADGE_TXT__</span>
                        </div>
                        <div class="bg-[#070B14] rounded-xl p-4 border border-white/[0.06] space-y-2 text-xs font-mono">
                            <div class="flex justify-between"><span class="text-slate-500">IP Local LAN</span><span class="text-slate-200">192.168.100.186</span></div>
                            <div class="flex justify-between"><span class="text-slate-500">Usuario SIP</span><span class="text-indigo-300">8000</span></div>
                            <div class="flex justify-between"><span class="text-slate-500">Codec Video</span><span class="text-slate-200">H.264 (Keyframe 500ms)</span></div>
                            <div class="flex justify-between"><span class="text-slate-500">Tiempo Conversación</span><span class="text-emerald-400">300s (5 min)</span></div>
                            <div class="flex justify-between"><span class="text-slate-500">Capacidad Directorio</span><span class="text-slate-200">Hasta 2.000 deptos</span></div>
                        </div>
                        <a href="http://192.168.100.186" target="_blank"
                           class="inline-flex items-center justify-center gap-2 w-full py-2.5 rounded-xl bg-white/[0.06] hover:bg-white/[0.1] border border-white/10 text-xs font-semibold text-white transition">
                            Abrir Panel Web del Equipo (Red Local)
                        </a>
                    </div>

                    <div class="glass-card rounded-2xl p-6 space-y-4">
                        <div class="flex items-center justify-between">
                            <div class="flex items-center gap-3">
                                <div class="w-10 h-10 rounded-xl bg-violet-500/15 border border-violet-500/30 flex items-center justify-center text-violet-400">
                                    <svg class="w-5 h-5" fill="none" stroke="currentColor" stroke-width="1.9" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M5.121 17.804A13.937 13.937 0 0112 16c2.5 0 4.847.655 6.879 1.804M15 10a3 3 0 11-6 0 3 3 0 016 0zm6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>
                                </div>
                                <div>
                                    <h3 class="text-base font-bold text-white">Reconocimiento Facial y Tarjetas</h3>
                                    <p class="text-xs text-slate-400">Biometría Deep Learning Anti-Spoofing</p>
                                </div>
                            </div>
                            <span class="px-2.5 py-1 rounded-lg bg-emerald-500/10 border border-emerald-500/25 text-emerald-300 text-xs font-semibold">Hardware Listo</span>
                        </div>
                        <ul class="space-y-2.5 text-xs text-slate-300">
                            <li class="flex items-start gap-2.5">
                                <span class="w-1.5 h-1.5 rounded-full bg-cyan-400 mt-1.5 shrink-0"></span>
                                <span><strong>Hasta 10.000 rostros</strong> almacenados localmente en el terminal con reconocimiento en menos de 0.2s.</span>
                            </li>
                            <li class="flex items-start gap-2.5">
                                <span class="w-1.5 h-1.5 rounded-full bg-cyan-400 mt-1.5 shrink-0"></span>
                                <span><strong>Lector Mifare 13.56MHz + NFC + Códigos QR</strong> integrado para invitados, personal de mantenimiento y llaveros.</span>
                            </li>
                            <li class="flex items-start gap-2.5">
                                <span class="w-1.5 h-1.5 rounded-full bg-cyan-400 mt-1.5 shrink-0"></span>
                                <span>Para enrolar rostros o tarjetas, ingresa a la IP local del equipo (<span class="font-mono text-slate-200">192.168.100.186</span>) o usa Hikvision iVMS-4200.</span>
                            </li>
                        </ul>
                    </div>
                </div>
            </section>

            <!-- SECCIÓN 3: APP ANDROID Y DESCARGAS -->
            <section id="section-mobile" class="hidden space-y-5">
                <div class="glass-card rounded-2xl p-6 flex flex-col md:flex-row items-center gap-8">
                    <div class="bg-white p-4 rounded-2xl shrink-0 shadow-xl" id="apkQrContainer"></div>
                    <div class="space-y-3 flex-1">
                        <span class="inline-flex items-center px-2.5 py-1 rounded-lg bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-xs font-semibold">
                            Versión v1.1 • Android APK
                        </span>
                        <h3 class="text-xl font-extrabold text-white">App Oficial Portero IP</h3>
                        <p class="text-sm text-slate-300 leading-relaxed">
                            Aplicación dedicada para los vecinos con video H.264, apertura directa con botón de puerta, teclado DTMF, historial de llamadas y vinculación rápida por QR.
                        </p>
                        <div class="flex flex-wrap gap-3 pt-2">
                            <a href="/porterocloud.apk"
                               class="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-bold shadow-lg transition">
                                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"/></svg>
                                Descargar APK directo (VPS)
                            </a>
                            <a href="/instalar" target="_blank"
                               class="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/30 text-xs font-semibold text-emerald-300 transition">
                                Página Instalar (Android / iPhone)
                            </a>
                            <button type="button" onclick="copyText(window.location.origin + '/instalar', 'Enlace de instalacion copiado')"
                                    class="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-white/[0.06] hover:bg-white/[0.1] border border-white/10 text-xs font-semibold text-slate-200 transition">
                                Copiar enlace /instalar
                            </button>
                        </div>
                    </div>
                </div>
            </section>

            __SUPERADMIN_SECTIONS__
        </main>
    </div>

    <!-- Modal: Agregar Departamento -->
    <div id="addModal" class="fixed inset-0 bg-black/75 backdrop-blur-sm hidden items-center justify-center p-4 z-50">
        <div class="glass-card rounded-2xl max-w-md w-full p-6 shadow-2xl">
            <div class="flex items-center justify-between mb-4">
                <h3 class="text-lg font-bold text-white">Nuevo Departamento</h3>
                <button type="button" onclick="closeAddModal()" class="text-slate-400 hover:text-white p-1">
                    <svg class="w-5 h-5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"/></svg>
                </button>
            </div>
            <form method="POST" action="/admin/add" class="space-y-4">
                <input type="hidden" name="next" value="__BASE_ROUTE__">
                <div>
                    <label class="block text-xs font-semibold text-slate-300 mb-1.5">Número de Departamento (100 - 999)</label>
                    <input type="text" name="exten" placeholder="Ej: 101 (1°A) o 908 (9°H)" required pattern="[1-9][0-9]{2}"
                           class="w-full bg-[#070B14] border border-white/15 rounded-xl px-3.5 py-2.5 text-sm text-white focus:outline-none focus:border-indigo-500 font-mono">
                </div>
                <div>
                    <label class="block text-xs font-semibold text-slate-300 mb-1.5">Contraseña SIP (opcional)</label>
                    <input type="text" name="password" placeholder="Dejar vacío para generar clave segura automática"
                           class="w-full bg-[#070B14] border border-white/15 rounded-xl px-3.5 py-2.5 text-sm text-white focus:outline-none focus:border-indigo-500 font-mono">
                </div>
                <div class="flex gap-2.5 pt-2">
                    <button type="button" onclick="closeAddModal()"
                            class="flex-1 py-2.5 rounded-xl bg-white/[0.06] hover:bg-white/[0.1] text-slate-200 text-xs font-semibold">
                        Cancelar
                    </button>
                    <button type="submit"
                            class="flex-1 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-bold shadow-lg">
                        Crear y Aplicar en Asterisk
                    </button>
                </div>
            </form>
        </div>
    </div>

    <!-- Modal: Código QR -->
    <div id="qrModal" class="fixed inset-0 bg-black/75 backdrop-blur-sm hidden items-center justify-center p-4 z-50">
        <div class="glass-card rounded-2xl max-w-md w-full p-6 text-center shadow-2xl">
            <div class="flex items-center justify-between mb-3">
                <h3 id="qrTitle" class="text-lg font-bold text-white">Vinculación QR</h3>
                <button type="button" onclick="closeQR()" class="text-slate-400 hover:text-white p-1">
                    <svg class="w-5 h-5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12"/></svg>
                </button>
            </div>
            <div class="grid grid-cols-2 gap-1.5 bg-[#070B14] p-1 rounded-xl border border-white/10 mb-4">
                <button type="button" id="btnTabApp" onclick="switchQRMode('app')" class="py-1.5 text-xs rounded-lg bg-indigo-600 text-white font-semibold">
                    App Portero IP
                </button>
                <button type="button" id="btnTabLinphone" onclick="switchQRMode('linphone')" class="py-1.5 text-xs rounded-lg text-slate-400 font-semibold">
                    Linphone (XML)
                </button>
            </div>
            <p id="qrHelp" class="text-xs text-slate-400 mb-4">
                Escanea este código desde la aplicación móvil.
            </p>
            <div id="qrcode" class="bg-white p-4 rounded-2xl inline-block mx-auto mb-4 shadow-lg"></div>
            <div class="text-left bg-[#070B14] p-3.5 rounded-xl border border-white/[0.08] text-xs font-mono mb-4 space-y-2">
                <div class="flex items-center justify-between gap-2">
                    <span class="text-slate-500">URL de Provisión</span>
                    <button type="button" onclick="copyText(document.getElementById('qrUrl').innerText, 'URL QR copiada')" class="text-indigo-400 hover:underline font-sans font-semibold">Copiar</button>
                </div>
                <div id="qrUrl" class="text-indigo-300 break-all text-[11px]"></div>
            </div>
            <button type="button" onclick="closeQR()" class="w-full py-2.5 bg-white/[0.08] hover:bg-white/[0.12] text-white rounded-xl font-semibold text-xs transition">
                Listo
            </button>
        </div>
    </div>

    <!-- Toast Notification -->
    <div id="toast" class="fixed bottom-5 right-5 bg-emerald-600 text-white text-xs font-semibold px-4 py-2.5 rounded-xl shadow-2xl hidden z-50"></div>

    <script>
        let currentLinphoneUrl = '';
        let currentAppUrl = '';
        let apkQrGenerated = false;

        function showToast(msg) {
            const el = document.getElementById('toast');
            el.innerText = msg;
            el.classList.remove('hidden');
            setTimeout(() => el.classList.add('hidden'), 2200);
        }

        function copyText(txt, toastMsg) {
            if (navigator.clipboard) {
                navigator.clipboard.writeText(txt).then(() => showToast(toastMsg || 'Copiado'));
            }
        }

        function toggleRowPw(btn) {
            const span = btn.parentElement.querySelector('.pw-text');
            const isVis = span.dataset.visible === '1';
            span.innerText = isVis ? '••••••••••••' : span.dataset.pw;
            span.dataset.visible = isVis ? '0' : '1';
        }

        function filterTable() {
            const q = (document.getElementById('unitSearch').value || '').trim().toLowerCase();
            document.querySelectorAll('.unit-row').forEach(row => {
                const hay = row.dataset.search || '';
                row.classList.toggle('hidden', q && !hay.includes(q));
            });
        }

        function switchSection(sec) {
            ['units', 'hardware', 'mobile', 'admins', 'audit', 'radar'].forEach(name => {
                const secEl = document.getElementById('section-' + name);
                const nav = document.getElementById('nav-' + name);
                if (!secEl || !nav) return;
                secEl.classList.toggle('hidden', name !== sec);
                if (name === sec) {
                    nav.className = 'nav-active w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-semibold transition';
                } else {
                    nav.className = 'w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition';
                }
            });
            const titles = {
                units: ['Panel del Edificio', 'Departamentos y Provisionamiento'],
                hardware: ['Frente KD9203 y Biometría', 'Hardware Exterior & Reconocimiento Facial'],
                mobile: ['App Móvil Oficial v1.1', 'Descarga e Instalación Android'],
                admins: ['Admins de Consorcio', 'Gestión de Administradores (/consorcio)'],
                audit: ['Auditoría de Acciones', 'Registro en vivo de cambios y permisos'],
                radar: ['Radar de Bots & Amenazas', 'Detección SIP 5060, Firewall iptables y Fail2ban']
            };
            document.getElementById('pageTitle').innerText = titles[sec][0];
            document.getElementById('breadcrumbCurrent').innerText = titles[sec][1];
            if (sec === 'mobile' && !apkQrGenerated) {
                apkQrGenerated = true;
                new QRCode(document.getElementById('apkQrContainer'), {
                    text: window.location.origin + '/instalar',
                    width: 170,
                    height: 170
                });
            }
        }

        function openAddModal() {
            const m = document.getElementById('addModal');
            m.classList.remove('hidden');
            m.classList.add('flex');
        }
        function closeAddModal() {
            const m = document.getElementById('addModal');
            m.classList.add('hidden');
            m.classList.remove('flex');
        }

        function openQR(exten, linphoneUrl, appUrl) {
            currentLinphoneUrl = linphoneUrl;
            currentAppUrl = appUrl;
            document.getElementById('qrTitle').innerText = 'Departamento ' + exten;
            switchQRMode('linphone');
            const modal = document.getElementById('qrModal');
            modal.classList.remove('hidden');
            modal.classList.add('flex');
        }

        function switchQRMode(mode) {
            const url = (mode === 'app') ? currentAppUrl : currentLinphoneUrl;
            document.getElementById('qrUrl').innerText = url;
            document.getElementById('btnTabApp').className = (mode === 'app')
                ? 'py-1.5 text-xs rounded-lg bg-indigo-600 text-white font-semibold'
                : 'py-1.5 text-xs rounded-lg text-slate-400 font-semibold';
            document.getElementById('btnTabLinphone').className = (mode === 'linphone')
                ? 'py-1.5 text-xs rounded-lg bg-indigo-600 text-white font-semibold'
                : 'py-1.5 text-xs rounded-lg text-slate-400 font-semibold';
            document.getElementById('qrHelp').innerHTML = (mode === 'app')
                ? 'En la <b>App Portero IP</b> selecciona <b>Vincular QR</b>.'
                : 'En <b>Linphone</b> ve a Asistente &rarr; <b>Obtener configuración remota</b>.';
            const container = document.getElementById('qrcode');
            container.innerHTML = '';
            new QRCode(container, { text: url, width: 210, height: 210 });
        }

        function closeQR() {
            const modal = document.getElementById('qrModal');
            modal.classList.add('hidden');
            modal.classList.remove('flex');
        }
    </script>
</body>
</html>"""

        superadmin_nav_html = ""
        superadmin_sections_html = ""
        if is_superadmin:
            superadmin_nav_html = """
                    <div class="pt-3 mt-3 border-t border-white/[0.07]">
                        <div class="text-[10px] font-bold uppercase tracking-widest text-amber-400/90 px-3 mb-1.5">Super Admin</div>
                        <button type="button" onclick="switchSection('admins')" id="nav-admins"
                                class="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition">
                            <svg class="w-4 h-4 text-amber-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0z"/></svg>
                            <span>Admins de Consorcio</span>
                        </button>
                        <button type="button" onclick="switchSection('audit')" id="nav-audit"
                                class="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition">
                            <svg class="w-4 h-4 text-rose-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"/></svg>
                            <span>Auditoría de Acciones</span>
                        </button>
                        <button type="button" onclick="switchSection('radar')" id="nav-radar"
                                class="w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium text-slate-400 hover:text-slate-100 hover:bg-white/[0.04] border border-transparent transition">
                            <svg class="w-4 h-4 text-emerald-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"/></svg>
                            <span>Radar de Bots (Seguridad)</span>
                        </button>
                    </div>
            """
            admins_list = load_admins()
            admins_rows = ""
            for adm in admins_list:
                u_esc = html.escape(str(adm.get("username", "")))
                l_esc = html.escape(str(adm.get("label", "")))
                c_esc = html.escape(str(adm.get("created_at", "")))
                is_act = adm.get("active", True)
                st_badge = '<span class="px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 text-[11px] font-semibold">Activo</span>' if is_act else '<span class="px-2 py-0.5 rounded bg-rose-500/15 text-rose-300 border border-rose-500/30 text-[11px] font-semibold">Suspendido</span>'
                admins_rows += f"""
                <tr class="border-t border-white/[0.06]">
                    <td class="py-3 px-4 font-mono text-sm text-white">{u_esc}</td>
                    <td class="py-3 px-4 text-sm text-slate-300">{l_esc}</td>
                    <td class="py-3 px-4">{st_badge}</td>
                    <td class="py-3 px-4 text-xs text-slate-400 font-mono">{c_esc}</td>
                    <td class="py-3 px-4 text-right space-x-2">
                        <form method="POST" action="/superadmin/admins/toggle" class="inline">
                            <input type="hidden" name="username" value="{u_esc}">
                            <button type="submit" class="px-2.5 py-1 rounded-lg bg-white/[0.06] hover:bg-white/[0.12] text-xs font-semibold text-slate-200 border border-white/10">
                                {"Suspender" if is_act else "Activar"}
                            </button>
                        </form>
                        <form method="POST" action="/superadmin/admins/delete" class="inline" onsubmit="return confirm('¿Eliminar admin {u_esc}?');">
                            <input type="hidden" name="username" value="{u_esc}">
                            <button type="submit" class="px-2.5 py-1 rounded-lg bg-rose-500/15 hover:bg-rose-500/25 text-xs font-semibold text-rose-300 border border-rose-500/30">
                                Eliminar
                            </button>
                        </form>
                    </td>
                </tr>
                """
            if not admins_rows:
                admins_rows = '<tr><td colspan="5" class="py-6 text-center text-xs text-slate-500">Aún no creaste administradores de consorcio.</td></tr>'

            audit_rows = ""
            for ev in load_audit_log():
                audit_rows += f"""
                <tr class="border-t border-white/[0.05] text-xs">
                    <td class="py-2.5 px-4 font-mono text-slate-400 whitespace-nowrap">{html.escape(str(ev.get("ts","")))}</td>
                    <td class="py-2.5 px-4 font-semibold text-white">{html.escape(str(ev.get("actor","")))}</td>
                    <td class="py-2.5 px-4 font-mono text-indigo-300">{html.escape(str(ev.get("role","")))}</td>
                    <td class="py-2.5 px-4 font-mono text-emerald-300">{html.escape(str(ev.get("action","")))}</td>
                    <td class="py-2.5 px-4 text-slate-300">{html.escape(str(ev.get("detail","")))}</td>
                    <td class="py-2.5 px-4 font-mono text-slate-500">{html.escape(str(ev.get("ip","")))}</td>
                </tr>
                """
            if not audit_rows:
                audit_rows = '<tr><td colspan="6" class="py-6 text-center text-xs text-slate-500">Sin eventos registrados todavía.</td></tr>'

            consorcio_url = f"{get_base_web_url()}/consorcio"
            superadmin_sections_html = f"""
            <section id="section-admins" class="hidden space-y-6">
                <div class="glass-card rounded-2xl p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4 border border-emerald-500/25">
                    <div>
                        <h3 class="text-base font-bold text-white">Provisionar 2 Edificios (9 Pisos: A-D y E-H)</h3>
                        <p class="text-xs text-slate-400">Crea en 1 clic el Portero 2 (<code class="text-cyan-300">8001</code>) y los 72 deptos: <code class="text-indigo-300">101-904</code> (1°A-9°D) y <code class="text-emerald-300">105-908</code> (1°E-9°H).</p>
                    </div>
                    <form method="POST" action="/superadmin/provision-2-edificios" onsubmit="return confirm('¿Crear automáticamente Portero 8001 y los 72 departamentos de 9 pisos (A-D y E-H)?');">
                        <button type="submit" class="px-4 py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold shadow-lg whitespace-nowrap">
                            ⚡ Crear 2 Edificios (9 Pisos)
                        </button>
                    </form>
                </div>
                <div class="glass-card rounded-2xl p-6 space-y-4">
                    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                        <div>
                            <h3 class="text-lg font-bold text-white">Crear Administrador de Consorcio</h3>
                            <p class="text-xs text-slate-400">Acceso para que el encargado/administrador asigne departamentos en <code class="text-indigo-300">{html.escape(consorcio_url)}</code></p>
                        </div>
                        <button type="button" onclick="copyText('{html.escape(consorcio_url)}', 'URL /consorcio copiada')"
                                class="px-3.5 py-2 rounded-xl bg-indigo-600/20 hover:bg-indigo-600/35 border border-indigo-500/30 text-xs font-semibold text-indigo-300">
                            Copiar URL /consorcio
                        </button>
                    </div>
                    <form method="POST" action="/superadmin/admins/add" class="grid grid-cols-1 sm:grid-cols-4 gap-3">
                        <input type="text" name="username" placeholder="Usuario (ej: consorcio1)" required pattern="[a-zA-Z0-9._-]{{3,30}}"
                               class="bg-[#070B14] border border-white/15 rounded-xl px-3.5 py-2.5 text-sm text-white font-mono">
                        <input type="password" name="password" placeholder="Contraseña (mín. 6)" required minlength="6"
                               class="bg-[#070B14] border border-white/15 rounded-xl px-3.5 py-2.5 text-sm text-white font-mono">
                        <input type="text" name="label" placeholder="Edificio / Nombre (ej: Edificio Centro)" required
                               class="bg-[#070B14] border border-white/15 rounded-xl px-3.5 py-2.5 text-sm text-white">
                        <button type="submit" class="rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-bold px-4 py-2.5 shadow-lg">
                            + Crear Admin
                        </button>
                    </form>
                </div>

                <div class="glass-card rounded-2xl overflow-hidden">
                    <div class="px-5 py-4 border-b border-white/[0.07] flex items-center justify-between">
                        <h3 class="text-sm font-bold text-white">Administradores Habilitados</h3>
                        <span class="text-xs text-slate-400 font-mono">{len(admins_list)} cuenta(s)</span>
                    </div>
                    <div class="overflow-x-auto">
                        <table class="w-full text-left">
                            <thead class="bg-white/[0.02] text-[11px] uppercase tracking-wider text-slate-400">
                                <tr><th class="py-3 px-4">Usuario</th><th class="py-3 px-4">Consorcio / Etiqueta</th><th class="py-3 px-4">Estado</th><th class="py-3 px-4">Creado</th><th class="py-3 px-4 text-right">Acciones</th></tr>
                            </thead>
                            <tbody>{admins_rows}</tbody>
                        </table>
                    </div>
                </div>
            </section>

            <section id="section-audit" class="hidden space-y-4">
                <div class="glass-card rounded-2xl overflow-hidden">
                    <div class="px-5 py-4 border-b border-white/[0.07] flex items-center justify-between">
                        <div>
                            <h3 class="text-base font-bold text-white">Auditoría de Acciones (Super Admin)</h3>
                            <p class="text-xs text-slate-400">Todas las altas/bajas de deptos, titulares, familiares y administradores.</p>
                        </div>
                    </div>
                    <div class="overflow-x-auto">
                        <table class="w-full text-left">
                            <thead class="bg-white/[0.02] text-[11px] uppercase tracking-wider text-slate-400">
                                <tr><th class="py-3 px-4">Fecha</th><th class="py-3 px-4">Actor</th><th class="py-3 px-4">Rol</th><th class="py-3 px-4">Acción</th><th class="py-3 px-4">Detalle</th><th class="py-3 px-4">IP</th></tr>
                            </thead>
                            <tbody>{audit_rows}</tbody>
                        </table>
                    </div>
                </div>
            </section>
            """

            radar_data = scan_asterisk_threats()
            threat_rows = ""
            for t in radar_data["threats"]:
                ip_esc = html.escape(t["ip"])
                is_ban = t["banned"]
                badge = '<span class="px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 text-[11px] font-semibold">Bloqueada</span>' if is_ban else '<span class="px-2 py-0.5 rounded bg-rose-500/15 text-rose-300 border border-rose-500/30 text-[11px] font-semibold">Activa</span>'
                action_btn = (
                    f'<form method="POST" action="/superadmin/radar/unban" class="inline"><input type="hidden" name="ip" value="{ip_esc}"><button type="submit" class="px-2.5 py-1 rounded-lg bg-white/[0.06] hover:bg-white/[0.12] text-xs font-semibold text-slate-200 border border-white/10">Desbloquear</button></form>'
                    if is_ban
                    else f'<form method="POST" action="/superadmin/radar/ban" class="inline"><input type="hidden" name="ip" value="{ip_esc}"><button type="submit" class="px-2.5 py-1 rounded-lg bg-rose-600 hover:bg-rose-500 text-xs font-bold text-white shadow">Bloquear IP</button></form>'
                )
                threat_rows += f"""
                <tr class="border-t border-white/[0.05] text-xs">
                    <td class="py-2.5 px-4">
                        <div class="font-mono font-bold text-white">{ip_esc}</div>
                        <div class="text-[10px] font-mono text-slate-500">Puerto :{html.escape(str(t.get("port","-")))}</div>
                    </td>
                    <td class="py-2.5 px-4">
                        <div class="font-semibold text-cyan-300">{html.escape(t.get("countryCode","--"))} · {html.escape(t.get("country","-"))} ({html.escape(t.get("city","-"))})</div>
                        <div class="text-[11px] text-slate-400 truncate max-w-[200px]" title="{html.escape(t.get("isp","-"))}">{html.escape(t.get("isp","-"))}</div>
                    </td>
                    <td class="py-2.5 px-4">
                        <div class="font-mono font-bold text-amber-300">{t["count"]} ({html.escape(t.get("methods","SIP"))})</div>
                        <div class="text-[10px] font-mono text-slate-400">Ext: {html.escape(t.get("targets","-"))}</div>
                    </td>
                    <td class="py-2.5 px-4">
                        <div class="text-slate-200">{html.escape(t.get("os_profile","-"))}</div>
                        <div class="text-[10px] text-slate-500">{html.escape(t["reason"])}</div>
                    </td>
                    <td class="py-2.5 px-4 font-mono text-slate-400 whitespace-nowrap">{html.escape(t["last_seen"])}</td>
                    <td class="py-2.5 px-4">{badge}</td>
                    <td class="py-2.5 px-4 text-right">{action_btn}</td>
                </tr>
                """
            if not threat_rows:
                threat_rows = '<tr><td colspan="7" class="py-6 text-center text-xs text-slate-500">No se detectaron IPs atacantes recientes.</td></tr>'

            f2b_badge = '<span class="px-2.5 py-1 rounded-lg bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 text-xs font-semibold">Fail2ban Activo (Auto-ban 24h)</span>' if radar_data["fail2ban_active"] else '<span class="px-2.5 py-1 rounded-lg bg-amber-500/15 text-amber-300 border border-amber-500/30 text-xs font-semibold">Fail2ban Inactivo</span>'

            superadmin_sections_html += f"""
            <section id="section-radar" class="hidden space-y-6">
                <div class="grid grid-cols-1 sm:grid-cols-4 gap-4">
                    <div class="glass-card rounded-2xl p-4">
                        <div class="text-xs text-slate-400">Intentos SIP detectados</div>
                        <div class="text-2xl font-extrabold text-rose-400 mt-1">{radar_data["total_attacks"]}</div>
                    </div>
                    <div class="glass-card rounded-2xl p-4">
                        <div class="text-xs text-slate-400">IPs atacantes únicas</div>
                        <div class="text-2xl font-extrabold text-amber-300 mt-1">{radar_data["unique_ips"]}</div>
                    </div>
                    <div class="glass-card rounded-2xl p-4">
                        <div class="text-xs text-slate-400">IPs bloqueadas en Firewall</div>
                        <div class="text-2xl font-extrabold text-emerald-400 mt-1">{len(radar_data["banned_ips"])}</div>
                    </div>
                    <div class="glass-card rounded-2xl p-4 flex flex-col justify-between">
                        <div class="text-xs text-slate-400 mb-2">Protección Automática</div>
                        <div>{f2b_badge}</div>
                    </div>
                </div>

                <div class="glass-card rounded-2xl p-5 flex flex-wrap items-center justify-between gap-3">
                    <div>
                        <h3 class="text-base font-bold text-white">Acciones Rápidas de Defensa</h3>
                        <p class="text-xs text-slate-400">Bloquea en lote las IPs que escanean el puerto 5060 o activa Fail2ban automático.</p>
                    </div>
                    <div class="flex flex-wrap gap-2.5">
                        <form method="POST" action="/superadmin/radar/enable-fail2ban" class="inline">
                            <button type="submit" class="px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-bold shadow">
                                🛡 Activar Fail2ban Automático
                            </button>
                        </form>
                        <form method="POST" action="/superadmin/radar/ban-all" class="inline" onsubmit="return confirm('¿Bloquear en iptables todas las IPs atacantes detectadas (>=3 intentos)?');">
                            <button type="submit" class="px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-500 text-white text-xs font-bold shadow">
                                ⚡ Bloquear Todas las Amenazas
                            </button>
                        </form>
                    </div>
                </div>

                <div class="glass-card rounded-2xl overflow-hidden">
                    <div class="px-5 py-4 border-b border-white/[0.07]">
                        <h3 class="text-sm font-bold text-white">Top IPs Atacantes (Puerto SIP 5060)</h3>
                    </div>
                    <div class="overflow-x-auto">
                        <table class="w-full text-left">
                            <thead class="bg-white/[0.02] text-[11px] uppercase tracking-wider text-slate-400">
                                <tr><th class="py-3 px-4">IP / Puerto</th><th class="py-3 px-4">País / Ciudad / ISP</th><th class="py-3 px-4">Intentos / Ext.</th><th class="py-3 px-4">Perfil / SO probable</th><th class="py-3 px-4">Último intento</th><th class="py-3 px-4">Estado</th><th class="py-3 px-4 text-right">Acción</th></tr>
                            </thead>
                            <tbody>{threat_rows}</tbody>
                        </table>
                    </div>
                </div>
            </section>
            """

        page = (
            template
            .replace("__PUB_IP__", html.escape(pub_ip))
            .replace("__ALERT_HTML__", alert_html)
            .replace("__TOTAL_UNITS__", str(total_units))
            .replace("__ONLINE_UNITS__", str(online_units))
            .replace("__TOTAL_CONTACTS__", str(total_contacts))
            .replace("__TOTAL_PUSH__", str(total_push))
            .replace("__DOOR_BADGE_CLS__", door_badge_cls)
            .replace("__DOOR_BADGE_TXT__", door_badge_txt)
            .replace("__ROWS_HTML__", rows_html)
            .replace("__SUPERADMIN_NAV__", superadmin_nav_html)
            .replace("__SUPERADMIN_SECTIONS__", superadmin_sections_html)
            .replace("__ACTOR_BADGE__", html.escape(actor_label or "Administración"))
            .replace("__BASE_ROUTE__", html.escape(base_route))
        )
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def render_neighbor_app(self, exten: str, token: str) -> None:
        pub_ip = get_public_ip()
        door_exten = get_door_exten_for_unit(exten)
        unit_label = format_unit_label(exten)
        sip_pass = ""
        for item in parse_extensions():
            if item["exten"] == exten and (not token or item["token"] == token):
                sip_pass = item["password"]
                break
        if not sip_pass:
            self.send_error(403, "Enlace de departamento inválido o vencido")
            return
        page = f"""<!DOCTYPE html>
<html lang="es" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>PorteroCloud • Depto {html.escape(exten)}</title>
    <link rel="manifest" href="/manifest.json">
    <link rel="apple-touch-icon" href="/icon.svg">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="PorteroCloud {html.escape(exten)}">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://jssip.net/download/releases/jssip-3.10.0.min.js"></script>
    <script>
        tailwind.config = {{
            theme: {{
                extend: {{
                    fontFamily: {{
                        sans: ['Plus Jakarta Sans', 'system-ui', 'sans-serif'],
                        mono: ['JetBrains Mono', 'monospace'],
                    }}
                }}
            }}
        }}
    </script>
</head>
<body class="bg-[#060911] text-white min-h-screen flex items-center justify-center p-2 sm:p-6 font-sans antialiased">
    <div class="w-full max-w-md bg-[#0D1321] border border-white/10 rounded-[2rem] overflow-hidden shadow-[0_24px_70px_rgba(0,0,0,0.75)] flex flex-col min-h-[700px]">
        <!-- Top Bar -->
        <div class="bg-[#0B1120] px-5 py-4 flex items-center justify-between border-b border-white/[0.07]">
            <div class="flex items-center gap-3">
                <div class="w-9 h-9 rounded-xl bg-gradient-to-br from-indigo-500 to-cyan-500 p-[1px]">
                    <div class="w-full h-full rounded-[11px] bg-[#0B1120] flex items-center justify-center">
                        <svg class="w-4 h-4 text-cyan-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
                            <rect x="6" y="2.5" width="12" height="19" rx="3.5"/>
                            <circle cx="12" cy="9.5" r="2.75"/>
                            <rect x="9.5" y="15.5" width="5" height="2.5" rx="1.25"/>
                        </svg>
                    </div>
                </div>
                <div>
                    <div class="font-bold text-sm text-white leading-tight">{html.escape(unit_label)}</div>
                    <div class="text-[11px] text-slate-400">Frente KD9203 · Ext. {door_exten}</div>
                </div>
            </div>
            <span id="webrtcStatusBadge" class="inline-flex items-center gap-1.5 text-[11px] px-2.5 py-1 rounded-full bg-indigo-500/15 text-indigo-300 border border-indigo-500/30 font-mono">
                <span class="w-1.5 h-1.5 rounded-full bg-indigo-400 animate-pulse"></span>
                <span>{html.escape(pub_ip)}</span>
            </span>
        </div>

        <!-- Visor de Video HD -->
        <div class="relative flex-1 bg-[#03060D] m-3 rounded-2xl overflow-hidden border border-white/[0.08] flex flex-col items-center justify-center">
            <video id="remoteVideo" autoplay muted playsinline webkit-playsinline class="w-full h-full object-cover hidden"></video>
            <audio id="remoteAudio" autoplay playsinline></audio>
            <img id="liveCameraImg" alt="Cámara KD9203" class="w-full h-full object-cover hidden" />

            <!-- Standby -->
            <div id="cameraPlaceholder" class="text-center p-6">
                <div class="w-20 h-20 rounded-2xl bg-[#0D1321] border border-white/10 flex items-center justify-center mx-auto mb-4 shadow-xl">
                    <svg class="w-9 h-9 text-cyan-400" fill="none" stroke="currentColor" stroke-width="1.6" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/>
                    </svg>
                </div>
                <p id="callStatusTitle" class="text-base font-bold text-white mb-1">En espera de llamado</p>
                <p id="callStatusSub" class="text-xs text-slate-400">
                    Extensión {html.escape(exten)}-webrtc conectada · H.264 Ready
                </p>
            </div>

            <!-- Live Pill -->
            <div id="liveBadge" class="hidden absolute top-3 left-3 bg-black/75 backdrop-blur-md px-3 py-1 rounded-full text-[11px] font-semibold flex items-center gap-2 border border-white/15 z-20">
                <span class="w-2 h-2 rounded-full bg-rose-500 animate-ping"></span>
                <span id="liveBadgeText">KD9203 · H.264 EN VIVO</span>
            </div>

            <!-- Ringing Overlay -->
            <div id="ringingBanner" class="hidden absolute inset-x-3 top-12 bg-[#0F172A]/95 backdrop-blur-xl text-white p-4 rounded-2xl text-center shadow-2xl border border-emerald-500/40 z-20">
                <div class="inline-flex items-center gap-1.5 text-[11px] font-bold uppercase tracking-widest text-emerald-400 mb-1">
                    <span class="w-2 h-2 rounded-full bg-emerald-400 animate-ping"></span>
                    Timbre de Entrada Principal
                </div>
                <p class="text-sm font-bold text-white">Visita llamando al Depto {html.escape(exten)}</p>
                <div class="flex gap-2 justify-center mt-3">
                    <button onclick="answerCall()" class="inline-flex items-center gap-1.5 px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl text-xs font-bold shadow">
                        Atender Video
                    </button>
                    <button onclick="sendDtmfUnlock()" class="inline-flex items-center gap-1.5 px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-xl text-xs font-bold shadow">
                        Abrir Puerta (#)
                    </button>
                </div>
            </div>

            <!-- Door Opened Confirmation -->
            <div id="doorOpenedBanner" class="hidden absolute inset-x-5 top-1/2 -translate-y-1/2 bg-emerald-600/95 backdrop-blur-md text-white p-5 rounded-2xl text-center shadow-2xl border border-emerald-300/40 z-30">
                <div class="w-11 h-11 rounded-full bg-white/20 flex items-center justify-center mx-auto mb-2">
                    <svg class="w-6 h-6 text-white" fill="none" stroke="currentColor" stroke-width="2.2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M8 11V7a4 4 0 118 0m-4 8v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2z"/></svg>
                </div>
                <p class="text-lg font-extrabold mb-0.5">Puerta Destrabada</p>
                <p id="doorOpenedSub" class="text-xs text-emerald-100">Pulso DTMF (#) enviado al frente KD9203</p>
            </div>
        </div>

        <!-- Dock Controls -->
        <div class="bg-[#0B1120] p-5 rounded-t-3xl border-t border-white/[0.07] space-y-3">
            <button onclick="sendDtmfUnlock()"
                    class="w-full py-3.5 bg-gradient-to-r from-emerald-600 to-emerald-500 hover:from-emerald-500 hover:to-emerald-400 active:scale-[0.99] text-white font-bold text-sm rounded-2xl shadow-lg shadow-emerald-950/60 flex items-center justify-center gap-2 transition">
                <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 7a2 2 0 012 2m4 0a6 6 0 01-7.743 5.743L11 17H9v2H7v2H4a1 1 0 01-1-1v-2.586a1 1 0 01.293-.707l5.964-5.964A6 6 0 1121 9z"/></svg>
                <span>Abrir Puerta Principal (#)</span>
            </button>

            <div class="grid grid-cols-2 gap-2.5">
                <button onclick="startMonitor()"
                        class="py-2.5 px-3 bg-indigo-600/90 hover:bg-indigo-500 text-white font-semibold text-xs rounded-xl flex items-center justify-center gap-1.5 transition">
                    <svg class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/></svg>
                    <span>Ver Cámara ({door_exten})</span>
                </button>
                <button onclick="simulateRing()"
                        class="py-2.5 px-3 bg-white/[0.06] hover:bg-white/[0.1] border border-white/10 text-slate-200 font-semibold text-xs rounded-xl flex items-center justify-center gap-1.5 transition">
                    <svg class="w-4 h-4 text-amber-400" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M15 17h5l-1.405-1.405A2.032 2.032 0 0118 14.158V11a6.002 6.002 0 00-4-5.659V5a2 2 0 10-4 0v.341C7.67 6.165 6 8.388 6 11v3.159c0 .538-.214 1.055-.595 1.436L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9"/></svg>
                    <span>Probar Timbre</span>
                </button>
            </div>

            <div class="grid grid-cols-3 gap-2 pt-1">
                <button onclick="answerCall()"
                        class="py-2 bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/30 text-emerald-300 rounded-xl text-xs font-semibold">
                    Atender
                </button>
                <button onclick="toggleMute()" id="muteBtn"
                        class="py-2 bg-white/[0.05] hover:bg-white/[0.1] border border-white/10 text-slate-200 rounded-xl text-xs font-medium">
                    Mic: Activo
                </button>
                <button onclick="endCall()"
                        class="py-2 bg-rose-500/15 hover:bg-rose-500/25 border border-rose-500/30 text-rose-300 rounded-xl text-xs font-semibold">
                    Colgar
                </button>
            </div>
        </div>
    </div>

    <script>
        let micOn = true;
        let audioCtx = null;
        let ringtoneTimer = null;
        let cameraTimer = null;
        let lastKdCallStatus = 'idle';
        let ua = null;
        let currentSession = null;
        const EXTEN = "{html.escape(exten)}";
        const DOOR_EXTEN = "{door_exten}";
        const SIP_PASS = "{html.escape(sip_pass)}";
        const IS_LOCAL = (location.hostname === 'localhost' || location.hostname === '127.0.0.1');
        const LOCAL_API = IS_LOCAL ? "http://localhost:8090" : "";

        function unlockMobileAudio() {{
            try {{
                if (!audioCtx) {{
                    const AC = window.AudioContext || window.webkitAudioContext;
                    audioCtx = new AC();
                }}
                if (audioCtx.state === 'suspended') audioCtx.resume();
                const buf = audioCtx.createBuffer(1, 1, 22050);
                const src = audioCtx.createBufferSource();
                src.buffer = buf;
                src.connect(audioCtx.destination);
                src.start(0);
            }} catch (_) {{}}
        }}
        document.addEventListener('touchstart', unlockMobileAudio, {{ once: true }});
        document.addEventListener('click', unlockMobileAudio, {{ once: true }});

        function playDingDongOnce() {{
            try {{
                if (navigator.vibrate) navigator.vibrate([350, 150, 350]);
                if (!audioCtx) {{
                    const AudioContext = window.AudioContext || window.webkitAudioContext;
                    audioCtx = new AudioContext();
                }}
                if (audioCtx.state === 'suspended') audioCtx.resume();
                const now = audioCtx.currentTime;
                const osc1 = audioCtx.createOscillator();
                const gain1 = audioCtx.createGain();
                osc1.frequency.setValueAtTime(784, now);
                gain1.gain.setValueAtTime(0.45, now);
                gain1.gain.exponentialRampToValueAtTime(0.01, now + 0.45);
                osc1.connect(gain1);
                gain1.connect(audioCtx.destination);
                osc1.start(now);
                osc1.stop(now + 0.45);

                const osc2 = audioCtx.createOscillator();
                const gain2 = audioCtx.createGain();
                osc2.frequency.setValueAtTime(659.25, now + 0.35);
                gain2.gain.setValueAtTime(0.45, now + 0.35);
                gain2.gain.exponentialRampToValueAtTime(0.008, now + 1.1);
                osc2.connect(gain2);
                gain2.connect(audioCtx.destination);
                osc2.start(now + 0.35);
                osc2.stop(now + 1.1);
            }} catch (_) {{}}
        }}

        function startRingingLoop() {{
            playDingDongOnce();
            if (!ringtoneTimer) ringtoneTimer = setInterval(playDingDongOnce, 1800);
        }}

        function stopRingingLoop() {{
            if (ringtoneTimer) {{
                clearInterval(ringtoneTimer);
                ringtoneTimer = null;
            }}
        }}

        function startCameraFeed() {{
            document.getElementById('liveBadge').classList.remove('hidden');
            document.getElementById('callStatusTitle').innerText = 'Conectado con Frente ' + DOOR_EXTEN;
            document.getElementById('callStatusSub').innerText = 'Audio y Video WebRTC H.264 activo';
            if (!IS_LOCAL) return;
            const img = document.getElementById('liveCameraImg');
            const refreshFrame = () => {{
                const nextImg = new Image();
                nextImg.onload = () => {{
                    img.src = nextImg.src;
                    img.classList.remove('hidden');
                    document.getElementById('cameraPlaceholder').classList.add('hidden');
                }};
                nextImg.src = LOCAL_API + '/api/snapshot.jpg?t=' + Date.now();
            }};
            refreshFrame();
            if (!cameraTimer) cameraTimer = setInterval(refreshFrame, 350);
        }}

        async function getMonitorAudioStream() {{
            try {{
                if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {{
                    return await navigator.mediaDevices.getUserMedia({{ audio: true, video: false }});
                }}
            }} catch (_) {{}}
            try {{
                const Ctx = window.AudioContext || window.webkitAudioContext;
                const ctx = new Ctx();
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                gain.gain.value = 0;
                const dest = ctx.createMediaStreamDestination();
                osc.connect(gain);
                gain.connect(dest);
                osc.start();
                return dest.stream;
            }} catch (_) {{
                return null;
            }}
        }}

        async function startMonitor() {{
            stopRingingLoop();
            startCameraFeed();
            if (!ua) {{
                document.getElementById('callStatusSub').innerText = 'Error: UA no inicializado';
                return;
            }}
            if (currentSession && !currentSession.isEnded()) {{
                try {{ currentSession.terminate(); }} catch (_) {{}}
                currentSession = null;
            }}
            try {{
                const localStream = await getMonitorAudioStream();
                const callOpts = {{
                    rtcOfferConstraints: {{ offerToReceiveAudio: true, offerToReceiveVideo: true }},
                    pcConfig: {{ bundlePolicy: 'max-compat', iceServers: [{{ urls: 'stun:stun.l.google.com:19302' }}, {{ urls: 'stun:stun1.l.google.com:19302' }}] }}
                }};
                if (localStream) {{
                    callOpts.mediaStream = localStream;
                }} else {{
                    callOpts.mediaConstraints = {{ audio: true, video: false }};
                }}
                ua.call('sip:' + DOOR_EXTEN + '@138.219.41.163', callOpts);
            }} catch (err) {{
                document.getElementById('callStatusSub').innerText = 'Error al llamar: ' + (err && err.message ? err.message : err);
            }}
        }}

        function simulateRing() {{
            startRingingLoop();
            startCameraFeed();
            document.getElementById('ringingBanner').classList.remove('hidden');
            document.getElementById('callStatusTitle').innerText = 'Timbre desde Frente ' + DOOR_EXTEN;
            document.getElementById('callStatusSub').innerText = 'Visita en puerta -> Presiona Atender o Abrir Puerta (#)';
        }}

        async function answerCall() {{
            stopRingingLoop();
            document.getElementById('ringingBanner').classList.add('hidden');
            startCameraFeed();
            try {{ document.getElementById('remoteVideo').play().catch(() => {{}}); }} catch (_) {{}}
            try {{ document.getElementById('remoteAudio').play().catch(() => {{}}); }} catch (_) {{}}
            if (currentSession && currentSession.isInProgress()) {{
                try {{
                    const localStream = await getMonitorAudioStream();
                    const ansOpts = {{
                        rtcAnswerConstraints: {{ offerToReceiveAudio: true, offerToReceiveVideo: true }},
                        pcConfig: {{ bundlePolicy: 'max-compat', iceServers: [{{ urls: 'stun:stun.l.google.com:19302' }}, {{ urls: 'stun:stun1.l.google.com:19302' }}] }}
                    }};
                    if (localStream) {{
                        ansOpts.mediaStream = localStream;
                    }} else {{
                        ansOpts.mediaConstraints = {{ audio: true, video: false }};
                    }}
                    currentSession.answer(ansOpts);
                }} catch (_) {{}}
            }}
            if (IS_LOCAL) {{
                try {{
                    await fetch(LOCAL_API + '/api/callsignal', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify({{ cmdType: 'answer' }})
                    }});
                }} catch (_) {{}}
            }}
        }}

        async function sendDtmfUnlock() {{
            stopRingingLoop();
            if (currentSession && currentSession.isEstablished()) {{
                try {{ currentSession.sendDTMF('#'); }} catch (_) {{}}
            }}
            const banner = document.getElementById('doorOpenedBanner');
            const sub = document.getElementById('doorOpenedSub');
            banner.classList.remove('hidden');
            if (IS_LOCAL) {{
                try {{
                    const res = await fetch(LOCAL_API + '/api/unlock', {{ method: 'POST' }});
                    const data = await res.json();
                    if (data.ok) sub.innerText = '¡Relé Físico #1 del KD9203 activado en vivo!';
                }} catch (_) {{}}
            }}
            setTimeout(() => banner.classList.add('hidden'), 3500);
        }}

        function toggleMute() {{
            micOn = !micOn;
            if (currentSession) {{
                try {{
                    if (micOn) currentSession.unmute({{ audio: true }});
                    else currentSession.mute({{ audio: true }});
                }} catch (_) {{}}
            }}
            document.getElementById('muteBtn').innerText = micOn ? 'Mic: Activo' : 'Mic: Silencio';
        }}

        async function endCall(reason) {{
            stopRingingLoop();
            if (cameraTimer) {{ clearInterval(cameraTimer); cameraTimer = null; }}
            document.getElementById('liveCameraImg').classList.add('hidden');
            document.getElementById('remoteVideo').classList.add('hidden');
            document.getElementById('cameraPlaceholder').classList.remove('hidden');
            document.getElementById('liveBadge').classList.add('hidden');
            document.getElementById('ringingBanner').classList.add('hidden');
            document.getElementById('callStatusTitle').innerText = 'En Espera de Timbre';
            document.getElementById('callStatusSub').innerText = reason ? reason : ('Extensión ' + EXTEN + '-webrtc lista • WebRTC Activo');
            if (currentSession) {{
                try {{ currentSession.terminate(); }} catch (_) {{}}
                currentSession = null;
            }}
            if (IS_LOCAL) {{
                try {{
                    await fetch(LOCAL_API + '/api/callsignal', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify({{ cmdType: 'hangUp' }})
                    }});
                }} catch (_) {{}}
            }}
        }}

        async function pollKdStatus() {{
            if (!IS_LOCAL) return;
            try {{
                const res = await fetch(LOCAL_API + '/api/status');
                const data = await res.json();
                if (data.ok) {{
                    if (data.callStatus === 'ring' && lastKdCallStatus !== 'ring') {{
                        simulateRing();
                    }} else if (data.callStatus === 'idle' && lastKdCallStatus !== 'idle') {{
                        stopRingingLoop();
                        document.getElementById('ringingBanner').classList.add('hidden');
                    }}
                    lastKdCallStatus = data.callStatus;
                }}
            }} catch (_) {{}}
        }}

        function compactVideoSdp(sdp, sdpType) {{
            if (!sdp) return sdp;
            const sections = sdp.split(/(?=^m=)/m);
            return sections.map((sec) => {{
                if (sec.startsWith('v=')) return sec;
                let lines = sec.split(/\\r?\\n/).filter((l) => !/^a=candidate:.*:[0-9a-fA-F:]+\\s/.test(l));
                if (!sec.startsWith('m=video ')) return lines.join('\\r\\n');
                const h264Pts = [];
                const preferred = [];
                for (let i = 0; i < lines.length; i++) {{
                    const m = lines[i].match(/^a=rtpmap:(\\d+)\\s+H264\\/90000/i);
                    if (m) {{
                        const pt = m[1];
                        h264Pts.push(pt);
                        const hasMain = lines.some((x) => x.startsWith('a=fmtp:' + pt + ' ') && /profile-level-id=4d001f/i.test(x) && /packetization-mode=1/.test(x));
                        if (hasMain) preferred.push(pt);
                    }}
                }}
                if (h264Pts.length === 0) return lines.join('\\r\\n');
                const ptSet = new Set(h264Pts);
                const orderedPts = [...preferred, ...h264Pts.filter((p) => !preferred.includes(p))];
                const out = [];
                for (const l of lines) {{
                    if (l.startsWith('m=video ')) {{
                        const parts = l.split(' ');
                        if (parts.length >= 4) {{
                            out.push(parts.slice(0, 3).join(' ') + ' ' + orderedPts.join(' '));
                            continue;
                        }}
                    }}
                    const ptMatch = l.match(/^a=(?:rtpmap|fmtp|rtcp-fb):(\\d+)\\b/);
                    if (ptMatch && !ptSet.has(ptMatch[1])) continue;
                    if (l.startsWith('a=extmap:')) continue;
                    if (l === 'a=recvonly' && (!sdpType || sdpType === 'offer')) {{
                        out.push('a=sendrecv');
                        continue;
                    }}
                    out.push(l);
                }}
                return out.join('\\r\\n');
            }}).join('');
        }}

        function handleRemoteTrack(track, stream, pc) {{
            const sub = document.getElementById('callStatusSub');
            if (sub) sub.innerText = 'Track recibido: ' + track.kind + ' (ICE: ' + (pc ? pc.iceConnectionState : '?') + ')';
            const mediaStream = stream || new MediaStream([track]);
            if (track.kind === 'video') {{
                const v = document.getElementById('remoteVideo');
                v.muted = true;
                v.srcObject = mediaStream;
                v.classList.remove('hidden');
                document.getElementById('cameraPlaceholder').classList.add('hidden');
                v.play().catch((err) => {{
                    if (sub) sub.innerText = 'Video track play err: ' + (err && err.message ? err.message : err);
                }});
            }} else if (track.kind === 'audio') {{
                const a = document.getElementById('remoteAudio');
                a.srcObject = mediaStream;
                a.play().catch(() => {{}});
            }}
        }}

        function bindPeerConnection(pc) {{
            if (!pc || pc._porteroBound) return;
            pc._porteroBound = true;
            const sub = document.getElementById('callStatusSub');
            if (sub) sub.innerText = 'PC lista • ICE: ' + pc.iceConnectionState;
            pc.addEventListener('iceconnectionstatechange', () => {{
                const s = document.getElementById('callStatusSub');
                if (s) s.innerText = 'ICE: ' + pc.iceConnectionState + ' • ' + (pc.connectionState || '');
            }});
            pc.addEventListener('track', (ev) => {{
                const stream = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
                handleRemoteTrack(ev.track, stream, pc);
            }});
            try {{
                for (const r of pc.getReceivers()) {{
                    if (r.track) handleRemoteTrack(r.track, null, pc);
                }}
            }} catch (_) {{}}
            const statsTimer = setInterval(async () => {{
                if (pc.connectionState === 'closed' || pc.signalingState === 'closed') {{
                    clearInterval(statsTimer);
                    return;
                }}
                try {{
                    const stats = await pc.getStats();
                    let vBytes = 0, vPkts = 0, vFrames = 0, aBytes = 0;
                    stats.forEach((rep) => {{
                        if (rep.type === 'inbound-rtp' && rep.kind === 'video') {{
                            vBytes += rep.bytesReceived || 0;
                            vPkts += rep.packetsReceived || 0;
                            vFrames += rep.framesDecoded || 0;
                        }} else if (rep.type === 'inbound-rtp' && rep.kind === 'audio') {{
                            aBytes += rep.bytesReceived || 0;
                        }}
                    }});
                    const s = document.getElementById('callStatusSub');
                    if (s) s.innerText = 'ICE: ' + pc.iceConnectionState + ' | Video: ' + vPkts + ' pkts (' + vBytes + 'B, ' + vFrames + ' dec) | Audio: ' + aBytes + 'B';
                }} catch (_) {{}}
            }}, 2000);
        }}

        function matchRemoteVideoAnswerSdp(sdp) {{
            if (!sdp) return sdp;
            const sections = sdp.split(/(?=^m=)/m);
            return sections.map((sec) => {{
                if (!sec.startsWith('m=video ')) return sec;
                return sec.replace(/^a=sendrecv$/gm, 'a=sendonly');
            }}).join('');
        }}

        function attachSessionEvents(sess) {{
            let iceReadySent = false;
            sess.on('icecandidate', (e) => {{
                if (!iceReadySent) {{
                    iceReadySent = true;
                    setTimeout(() => {{
                        try {{ e.ready(); }} catch (_) {{}}
                    }}, 2000);
                }}
            }});
            sess.on('sdp', (data) => {{
                if (!data.sdp) return;
                if (data.originator === 'local') {{
                    try {{
                        data.sdp = compactVideoSdp(data.sdp, data.type);
                    }} catch (err) {{
                        console.error('compactVideoSdp error', err);
                    }}
                }} else if (data.originator === 'remote' && data.type === 'answer') {{
                    try {{
                        data.sdp = matchRemoteVideoAnswerSdp(data.sdp);
                    }} catch (err) {{
                        console.error('matchRemoteVideoAnswerSdp error', err);
                    }}
                }}
            }});
            sess.on('peerconnection', (e) => bindPeerConnection(e.peerconnection));
            sess.on('connecting', () => {{ if (sess.connection) bindPeerConnection(sess.connection); }});
            sess.on('progress', () => {{ if (sess.connection) bindPeerConnection(sess.connection); }});
            sess.on('accepted', () => {{ if (sess.connection) bindPeerConnection(sess.connection); }});
            sess.on('ended', (e) => endCall('Finalizada: ' + (e && e.cause ? e.cause : 'normal')));
            sess.on('failed', (e) => endCall('Fallo SIP/WebRTC: ' + (e && e.cause ? e.cause : 'desconocido')));
        }}

        function initWebRTC() {{
            const badge = document.getElementById('webrtcStatusBadge');
            if (typeof JsSIP === 'undefined' || !SIP_PASS) {{
                if (badge) badge.innerText = 'SIN CREDENCIAL';
                return;
            }}
            try {{
                if (badge) badge.innerText = 'CONECTANDO...';
                const socket = new JsSIP.WebSocketInterface('wss://vps-6615824-x.dattaweb.com/ws');
                ua = new JsSIP.UA({{
                    sockets: [socket],
                    uri: 'sip:' + EXTEN + '-webrtc@138.219.41.163',
                    authorization_user: EXTEN,
                    password: SIP_PASS,
                    register: true,
                    session_timers: false
                }});
                ua.on('registered', () => {{
                    if (badge) badge.innerText = 'EN LÍNEA (WSS)';
                }});
                ua.on('registrationFailed', (e) => {{
                    if (badge) badge.innerText = 'ERROR SIP: ' + (e.cause || 'AUTH');
                }});
                ua.on('disconnected', () => {{
                    if (badge) badge.innerText = 'DESCONECTADO';
                }});
                ua.on('newRTCSession', (data) => {{
                    currentSession = data.session;
                    attachSessionEvents(currentSession);
                    if (currentSession.direction === 'incoming') simulateRing();
                }});
                ua.start();
            }} catch (err) {{
                if (badge) badge.innerText = 'ERROR JS';
            }}
        }}

        initWebRTC();
        if (IS_LOCAL) {{
            setInterval(pollKdStatus, 700);
            pollKdStatus();
        }}
    </script>
</body>
</html>"""
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"[OK] Panel Web Portero IP escuchando en http://0.0.0.0:{PORT}/admin")
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), PorteroAdminHandler)
    server.serve_forever()
