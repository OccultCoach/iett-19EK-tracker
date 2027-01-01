#!/usr/bin/env python3
"""
KBK (226391) Canlı Harita Sunucusu ve Yayınlayıcısı (Hibrit SOAP + Web ETA)

- Başlangıçta ve 5 dk'da bir GetHatOtoKonum_json (4 hat) ile kapino -> hat eşleşmesi kurar.
  (14A-2 / Kozyatağı Metro elenir; yalnızca Uzunçayır / Harem yönleri tutulur.)
- Her 10 sn'de bir tekil GetFiloAracKonum_json çağrısıyla 4 hattın tamamının canlı GPS,
  hız ve plaka bilgisini günceller (~68 SOAP istek / 10 dk; ~90-100 sınırının altında).
- Her 20 sn'de bir iett.istanbul GetStationInfo?dcode=226391 ile ETA çeker (0 SOAP kotası).
- Policy Falsified gelirse otomatik 60 sn backoff uygular.
- Yerel tarayıcı için http://127.0.0.1:8080 sunar; config.json içinde GITHUB_GIST_ID varsa
  aynı JSON'u ev dışından telefonla izlemek için otomatik Gist'e PATCH eder.
"""

from __future__ import annotations

import argparse
import collections
import html
import json
import math
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import requests

from iett_gps_tracker_v2 import (
    FLEET_URL,
    GpsBusTracker,
    fetch_losev_etas,
    fetch_route_locations,
    in_window,
    load_telegram_config,
    parse_health_times,
    parse_window,
    send_telegram,
)
from iett_kucukbakkalkoy_v2 import KucukbakkalkoyTracker, ROUTES, is_valid_uzuncayir_bus

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ==================== SABİTLER ====================
PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "config.json"
MAP_HTML_PATH = PROJECT_DIR / "index.html"

MAP_ROUTES = ("11T", "19T", "320A", "14A", "19EK")

TARGET_STOP = {"code": "226391", "name": "Küçükbakkalköy", "lat": 40.978988, "lon": 29.113780}
TARGETS = {
    "kbk": {"code": "226391", "name": "Küçükbakkalköy", "lat": 40.978988, "lon": 29.113780},
    "losev": {"code": "205712", "name": "LÖSEV (19EK)", "lat": 40.986113, "lon": 29.108365},
    "mem": {"code": "210231", "name": "Ataşehir İlçe MEM (19T-1)", "lat": 40.983079, "lon": 29.114609},
}
STOPS = [
    {"code": "226431", "name": "İçerenköy Metro", "lat": 40.979545, "lon": 29.126511, "role": "cp4"},
    {"code": "226421", "name": "100. Yıl CAL", "lat": 40.978756, "lon": 29.124818, "role": "mid"},
    {"code": "226411", "name": "Fevzipaşa", "lat": 40.978235, "lon": 29.121690, "role": "cp2"},
    {"code": "226401", "name": "Meskenler", "lat": 40.978621, "lon": 29.117982, "role": "mid"},
    {"code": "226391", "name": "Küçükbakkalköy", "lat": 40.978988, "lon": 29.113780, "role": "target"},
    {"code": "226381", "name": "Acıbadem Üni.", "lat": 40.979194, "lon": 29.110015, "role": "past"},
    {"code": "226371", "name": "Karaman Çiftlik Yolu", "lat": 40.979503, "lon": 29.105478, "role": "past"},
    {"code": "226361", "name": "Ataşehir Hal", "lat": 40.977769, "lon": 29.103721, "role": "past"},
    {"code": "266891", "name": "Uzunçayır Metrobüs", "lat": 40.998730, "lon": 29.057791, "role": "end"},
    {"code": "205712", "name": "LÖSEV (19EK)", "lat": 40.986113, "lon": 29.108365, "role": "target_losev"},
    {"code": "210231", "name": "Ataşehir İlçe MEM (19T-1)", "lat": 40.983079, "lon": 29.114609, "role": "target_mem"},
    {"code": "213861", "name": "Dilek Sabancı MTAL (19T-1)", "lat": 40.985614, "lon": 29.118629, "role": "cp_mem"},
]

# Telegram bildirim motorları için doğrulanmış durak koordinatları (sıfır ek SOAP isteği)
KBK_STOP_COORDS: dict[str, tuple[float, float]] = {
    s["code"]: (s["lat"], s["lon"])
    for s in STOPS
    if s["code"] in {"226431", "226421", "226411", "226401", "226391", "226381", "226371", "226361"}
}
LOSEV_STOP_COORDS: dict[str, tuple[float, float]] = {
    "211451": (40.986529, 29.133509),  # 45. Uydukent
    "207851": (40.987327, 29.133920),  # 46. 3. Cadde
    "205792": (40.990716, 29.135698),  # 47. TEB Ataşehir AL
    "205782": (40.991621, 29.131774),  # 48. Ataşehir Siteler
    "205772": (40.992420, 29.128377),  # 49. Ataşehir
    "205762": (40.993085, 29.123110),  # 50. Ataşehir Plazalar
    "205752": (40.992695, 29.118090),  # 51. Ataşehir Atatürk Mah.
    "205742": (40.991693, 29.114094),  # 52. Ataşehir Bulvarı
    "205732": (40.989420, 29.111942),  # 53. Mustafa Kanat Camii
    "205722": (40.987421, 29.109157),  # 54. Siteler Girişi
    "205712": (40.986113, 29.108365),  # 55. LÖSEV
    "210532": (40.981864, 29.104695),  # 56. Zübeyde Hanım Öğretmenevi
    "226361": (40.977769, 29.103721),  # 57. Ataşehir Hal
    "226331": (40.975701, 29.102126),  # 58. Çayır Caddesi
    "225654": (40.976096, 29.099186),  # 59. Kozyatağı Metro
}


def nearest_stop_code(lat: float, lon: float, stop_coords: dict[str, tuple[float, float]], max_km: float = 0.5) -> str:
    """Canlı GPS konumuna en yakın koridor durak kodunu döner (max_km üstündeyse boş)."""
    best_code = ""
    best_dist = max_km
    for code, (slat, slon) in stop_coords.items():
        d = haversine_km(lat, lon, slat, slon)
        if d <= best_dist:
            best_dist = d
            best_code = code
    return best_code


def build_alert_payloads(buses: list[dict], now_dt: datetime) -> tuple[list[dict], dict[str, list[dict]]]:
    """Tek filo çıktısından 19EK ve KBK Telegram takipçilerinin beklediği kayıtları üretir (+0 SOAP)."""
    losev_rows: list[dict] = []
    kbk_rows: dict[str, list[dict]] = {}
    date_prefix = now_dt.strftime("%Y-%m-%d")

    for b in buses:
        clk = str(b.get("signal_clock", "")).strip()
        ts_full = f"{date_prefix} {clk}" if re.match(r"^\d{2}:\d{2}:\d{2}$", clk) else ""
        grp = b.get("group", "kbk")
        if grp == "losev" and b.get("route") == "19EK":
            near = nearest_stop_code(b["lat"], b["lon"], LOSEV_STOP_COORDS)
            if near:
                losev_rows.append({
                    "kapino": b["kapino"],
                    "guzergahkodu": b.get("guzergah", "19EK_G_D0"),
                    "yon": b.get("direction", "UZUNÇAYIR METROBÜS"),
                    "yakinDurakKodu": near,
                    "son_konum_zamani": ts_full,
                })
        elif grp == "kbk":
            near = nearest_stop_code(b["lat"], b["lon"], KBK_STOP_COORDS)
            if near:
                rc = b["route"]
                kbk_rows.setdefault(rc, []).append({
                    "kapino": b["kapino"],
                    "guzergahkodu": b.get("guzergah", f"{rc}_G_D0"),
                    "yon": b.get("direction", ""),
                    "yakinDurakKodu": near,
                    "son_konum_zamani": ts_full,
                })
    return losev_rows, kbk_rows

FLEET_ACTION = "GetFiloAracKonum_json"
STATION_INFO_URL = "https://iett.istanbul/tr/RouteStation/GetStationInfo"
HEADERS_WEB = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "tr-TR,tr;q=0.9",
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def parse_float(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def fetch_fleet_all(timeout: int = 18) -> list[dict]:
    envelope = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <{FLEET_ACTION} xmlns="http://tempuri.org/" />
  </soap:Body>
</soap:Envelope>"""
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": f'"http://tempuri.org/{FLEET_ACTION}"',
        "User-Agent": HEADERS_WEB["User-Agent"],
        "Accept": "text/xml, application/xml, */*",
    }
    resp = requests.post(FLEET_URL, data=envelope.encode("utf-8"), headers=headers, timeout=timeout)
    if resp.status_code != 200:
        if "Policy Falsified" in resp.text:
            raise RuntimeError(f"Policy Falsified (HTTP {resp.status_code})")
        raise RuntimeError(f"HTTP {resp.status_code}")
    root = ET.fromstring(resp.text)
    for elem in root.iter():
        if elem.tag.endswith(f"{FLEET_ACTION}Result") and elem.text:
            parsed = json.loads(elem.text)
            return parsed if isinstance(parsed, list) else []
    raise RuntimeError("GetFiloAracKonum_jsonResult bulunamadı")


def classify_bus(route_code: str, bus: dict) -> Optional[tuple[str, str]]:
    """(display_route, group) döner; geçersiz yön / 14A-2 ise None döner."""
    rc = route_code.strip().upper()
    gk = str(bus.get("guzergahkodu", "")).strip().upper()
    yon = str(bus.get("yon", "")).strip().upper()

    if rc == "19EK":
        if gk.startswith("19EK_G_") or "UZUNÇAYIR" in yon or "UZUNCAYIR" in yon:
            return ("19EK", "losev")
        return None

    if rc == "19T":
        if not (gk.startswith("19T_G_") or "UZUNÇAYIR" in yon or "UZUNCAYIR" in yon):
            return None
        if "D4600" in gk or "D4604" in gk:
            return ("19T-1", "mem")
        return ("19T", "kbk")

    if is_valid_uzuncayir_bus(rc, bus):
        return (rc, "kbk")
    return None


def fetch_stop_etas(stop_code: str, route_regex: str) -> list[dict]:
    """iett.istanbul/GetStationInfo (0 SOAP kotası) üzerinden verilen duraktaki yaklaşan ETA'ları döner."""
    try:
        r = requests.get(
            STATION_INFO_URL,
            params={"dcode": stop_code, "langid": 1, "_": int(time.time() * 1000)},
            headers=HEADERS_WEB,
            timeout=10,
        )
        if r.status_code != 200:
            return []
        text = r.text
        items = re.findall(r'<div class="line-item"[^>]*>(.*?)</div>\s*</div>', text, flags=re.S | re.I)
        if not items:
            items = re.findall(r'<div class="line-item"[^>]*>(.*?)</div>', text, flags=re.S | re.I)
        out = []
        for block in items:
            plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", block))).strip()
            m_route = re.match(route_regex, plain, flags=re.I)
            if not m_route:
                continue
            m_dk = re.search(r"(\d+)\s*dk", plain, flags=re.I)
            m_clock = re.search(r"\((\d{1,2}:\d{2})\)", plain)
            out.append({
                "route": m_route.group(1).upper(),
                "eta_min": int(m_dk.group(1)) if m_dk else None,
                "clock": m_clock.group(1) if m_clock else "",
                "stop": stop_code,
            })
        out.sort(key=lambda x: x["eta_min"] if x["eta_min"] is not None else 999)
        return out
    except Exception:
        return []


def fetch_kbk_etas() -> list[dict]:
    return fetch_stop_etas("226391", r"^(11T|19T|320A|14A(?:-\d+)?)\b")


def fetch_all_etas() -> dict[str, list[dict]]:
    return {
        "kbk": fetch_stop_etas("226391", r"^(11T|19T|320A|14A(?:-\d+)?)\b"),
        "losev": fetch_stop_etas("205712", r"^(19EK)\b"),
        "mem": fetch_stop_etas("210231", r"^(19T(?:-\d+)?)\b"),
    }


def load_gist_config() -> tuple[str, str]:
    if not CONFIG_PATH.exists():
        return "", ""
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    return str(data.get("GITHUB_VARIABLES_TOKEN", "")).strip(), str(data.get("GITHUB_GIST_ID", "")).strip()


def publish_to_gist(token: str, gist_id: str, payload: dict) -> bool:
    if not token or not gist_id:
        return False
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "iett-kbk-map",
    }
    body = {"files": {"live_kbk.json": {"content": json.dumps(payload, ensure_ascii=False)}}}
    try:
        r = requests.patch(f"https://api.github.com/gists/{gist_id}", headers=headers, json=body, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


class LiveMapState:
    def __init__(self, fleet_interval: int = 10, route_refresh_sec: int = 300, eta_interval: int = 20):
        self.fleet_interval = max(8, fleet_interval)
        self.route_refresh_sec = max(60, route_refresh_sec)
        self.eta_interval = max(12, eta_interval)
        self.lock = threading.Lock()
        self.soap_timestamps: collections.deque[float] = collections.deque()
        self.kapino_map: dict[str, dict] = {}
        self.last_route_refresh = 0.0
        self.last_eta_refresh = 0.0
        self.backoff_until = 0.0
        self.error_streak = 0
        self.last_good_mono = 0.0
        self.last_error = ""
        self.etas: list[dict] = []
        self.etas_by_group: dict[str, list[dict]] = {"kbk": [], "losev": [], "mem": []}
        self.snapshot: dict = {
            "updated_at": "",
            "status": "starting",
            "error": "",
            "soap_req_last_10m": 0,
            "fleet_interval_sec": self.fleet_interval,
            "target": TARGET_STOP,
            "targets": TARGETS,
            "stops": STOPS,
            "etas": [],
            "etas_by_group": self.etas_by_group,
            "buses": [],
        }

    def _record_soap(self) -> None:
        now = time.monotonic()
        self.soap_timestamps.append(now)
        while self.soap_timestamps and (now - self.soap_timestamps[0]) > 600:
            self.soap_timestamps.popleft()

    def _count_soap_10m(self) -> int:
        now = time.monotonic()
        while self.soap_timestamps and (now - self.soap_timestamps[0]) > 600:
            self.soap_timestamps.popleft()
        return len(self.soap_timestamps)

    def _trigger_backoff(self, err_msg: str) -> int:
        """İlk hatada isteği anında kesip kademeli soğuma (30 -> 60 -> 120 -> 300 sn) uygular."""
        self.error_streak += 1
        delays = (30, 60, 120, 300)
        delay = delays[min(self.error_streak - 1, len(delays) - 1)]
        self.backoff_until = time.monotonic() + delay
        self.last_error = err_msg
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [BACKOFF {delay}s | seri={self.error_streak}] {err_msg}", file=sys.stderr)
        return delay

    def _clear_backoff(self) -> None:
        self.error_streak = 0
        self.backoff_until = 0.0
        self.last_good_mono = time.monotonic()
        self.last_error = ""

    def refresh_route_map(self) -> bool:
        new_map: dict[str, dict] = {}
        ok_any = False
        for rc in MAP_ROUTES:
            if time.monotonic() < self.backoff_until:
                return False
            try:
                self._record_soap()
                rows = fetch_route_locations(rc, timeout=15)
                ok_any = True
                for b in rows:
                    cls = classify_bus(rc, b)
                    if cls is None:
                        continue
                    display_route, group = cls
                    kapino = str(b.get("kapino", "")).strip()
                    if not kapino:
                        continue
                    new_map[kapino] = {
                        "route": display_route,
                        "group": group,
                        "direction": str(b.get("yon", "")).strip(),
                        "guzergah": str(b.get("guzergahkodu", "")).strip(),
                        "near_stop": str(b.get("yakinDurakKodu", "")).strip(),
                        "lat": parse_float(b.get("enlem")),
                        "lon": parse_float(b.get("boylam")),
                        "ts": str(b.get("son_konum_zamani", "")).strip(),
                    }
            except Exception as exc:
                # Hangi hata olursa olsun kalan hatlara istek atmayı ANINDA kes!
                self._trigger_backoff(f"{rc}: {exc}")
                return False
            time.sleep(0.5)
        if ok_any:
            self.kapino_map = new_map
            self.last_route_refresh = time.monotonic()
            self._clear_backoff()
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Hat-kapino eşleşmesi güncellendi: {len(new_map)} araç ({self._count_soap_10m()}/10dk SOAP)")
        return ok_any

    def tick(self) -> dict:
        now_m = time.monotonic()
        now_dt = datetime.now()

        if (now_m - self.last_eta_refresh) >= self.eta_interval:
            self.etas_by_group = fetch_all_etas()
            self.etas = self.etas_by_group.get("kbk", [])
            self.last_eta_refresh = now_m

        if now_m < self.backoff_until:
            wait_s = int(self.backoff_until - now_m)
            # Son geçerli veriyi 300 sn boyunca stale olarak koru (sonra temizle)
            buses_cached = self.snapshot.get("buses", []) if (now_m - self.last_good_mono) <= 300 else []
            with self.lock:
                self.snapshot = {
                    **self.snapshot,
                    "updated_at": now_dt.isoformat(timespec="seconds"),
                    "status": "backoff",
                    "stale": True,
                    "error": f"İstek durduruldu — soğuma ({wait_s} sn kaldı): {self.last_error}",
                    "soap_req_last_10m": self._count_soap_10m(),
                    "etas": self.etas,
                    "etas_by_group": self.etas_by_group,
                    "buses": buses_cached,
                }
                return self.snapshot

        if not self.kapino_map or (now_m - self.last_route_refresh) >= self.route_refresh_sec:
            ok = self.refresh_route_map()
            if not ok and not self.kapino_map:
                with self.lock:
                    self.snapshot = {
                        **self.snapshot,
                        "updated_at": now_dt.isoformat(timespec="seconds"),
                        "status": "error",
                        "error": self.last_error,
                        "soap_req_last_10m": self._count_soap_10m(),
                        "etas": self.etas,
                    }
                    return self.snapshot

        # Tekil GetFiloAracKonum_json ile tüm 4 hattın canlı GPS koordinatları
        buses_out = []
        status = "live"
        err = ""
        try:
            self._record_soap()
            fleet = fetch_fleet_all()
            fleet_by_kapi = {str(x.get("KapiNo", "")).strip(): x for x in fleet if x.get("KapiNo")}
            for kapino, meta in self.kapino_map.items():
                f = fleet_by_kapi.get(kapino)
                lat = parse_float(f.get("Enlem")) if f else meta["lat"]
                lon = parse_float(f.get("Boylam")) if f else meta["lon"]
                if lat is None or lon is None:
                    continue
                speed = parse_float(f.get("Hiz")) if f else None
                clock = str(f.get("Saat", "")).strip() if f else (meta["ts"].split(" ")[-1] if meta["ts"] else "")
                plate = str(f.get("Plaka", "")).strip() if f else ""
                group = meta.get("group", "kbk")
                tgt = TARGETS.get(group, TARGET_STOP)
                dist_km = haversine_km(lat, lon, tgt["lat"], tgt["lon"])
                dist_kbk_km = haversine_km(lat, lon, TARGET_STOP["lat"], TARGET_STOP["lon"])
                # Hedef durağın doğusundaysa (yaklaşıyorsa) ve 8 km içindeyse "approaching"
                approaching = lon >= (tgt["lon"] - 0.002) and dist_km <= 8.0
                buses_out.append({
                    "kapino": kapino,
                    "route": meta["route"],
                    "group": group,
                    "target_name": tgt["name"],
                    "direction": meta["direction"],
                    "guzergah": meta["guzergah"],
                    "near_stop": meta["near_stop"],
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                    "speed_kmh": int(speed) if speed is not None else None,
                    "plate": plate,
                    "signal_clock": clock,
                    "dist_target_km": round(dist_km, 2),
                    "dist_kbk_km": round(dist_kbk_km, 2),
                    "approaching": approaching,
                })
            buses_out.sort(key=lambda b: (not b["approaching"], b["dist_target_km"]))
            self._clear_backoff()
        except Exception as exc:
            delay = self._trigger_backoff(str(exc))
            err = f"İstek durduruldu — {delay} sn soğuma: {exc}"
            status = "backoff"
            buses_out = self.snapshot.get("buses", []) if (time.monotonic() - self.last_good_mono) <= 300 else []

        with self.lock:
            self.snapshot = {
                "updated_at": now_dt.isoformat(timespec="seconds"),
                "status": status,
                "error": err,
                "soap_req_last_10m": self._count_soap_10m(),
                "fleet_interval_sec": self.fleet_interval,
                "target": TARGET_STOP,
                "targets": TARGETS,
                "stops": STOPS,
                "etas": self.etas,
                "etas_by_group": self.etas_by_group,
                "buses": buses_out,
            }
            return self.snapshot


def start_http_server(state: LiveMapState, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/map.html", "/index.html"):
                content = MAP_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
            elif path == "/api/live.json":
                with state.lock:
                    data = json.dumps(state.snapshot, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer((host, port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main() -> int:
    parser = argparse.ArgumentParser(description="KBK (226391) Canlı Harita Sunucusu ve Gist Yayınlayıcısı")
    parser.add_argument("--interval", type=int, default=60, help="GetFiloAracKonum_json aralığı (sn, varsayılan 60)")
    parser.add_argument("--route-refresh", type=int, default=600, help="GetHatOtoKonum_json eşleşme yenileme (sn, varsayılan 600)")
    parser.add_argument("--sync-second", type=int, default=4, help="Her dakikanın hangi saniyesinde filo verisi çekilsin (0-59; -1 kapalı)")
    parser.add_argument("--port", type=int, default=8080, help="Yerel web sunucu portu")
    parser.add_argument("--host", default="127.0.0.1", help="Dinlenecek adres")
    parser.add_argument("--duration-min", type=int, default=0, help="0 ise sürekli çalışır; >0 ise belirtilen dk sonunda çıkar")
    parser.add_argument("--window", default=None, help="Takip penceresi, ör. 07:10-07:50")
    parser.add_argument("--weekdays-only", action="store_true", help="Yalnızca hafta içi çalış")
    parser.add_argument("--notify-telegram", action="store_true", help="Aynı filo döngüsünden 19EK ve KBK Telegram bildirimi gönder")
    parser.add_argument("--health-alert-at", default="", help="Veri alınamazsa Telegram uyarı saatleri, ör. 07:20,07:30")
    parser.add_argument("--once", action="store_true", help="Tek tur çekip özet yaz ve çık")
    args = parser.parse_args()

    state = LiveMapState(fleet_interval=args.interval, route_refresh_sec=args.route_refresh)

    if args.once:
        snap = state.tick()
        print(f"[{snap['updated_at']}] status={snap['status']} | SOAP(10dk)={snap['soap_req_last_10m']} | buses={len(snap['buses'])} | etas={len(snap['etas'])}")
        for b in snap["buses"][:6]:
            dist_val = b.get("dist_target_km", b.get("dist_kbk_km", 0))
            print(f"  {b['route']:<5} {b['kapino']} | {dist_val:>4.2f} km | {b['speed_kmh']} km/s | {b['signal_clock']} | yaklasiyor={b['approaching']}")
        return 0 if snap["status"] == "live" else 1

    now = datetime.now()
    if args.weekdays_only and now.weekday() >= 5:
        print("Hafta sonu olduğu için birleşik V2 başlatılmadı.")
        return 0

    window = parse_window(args.window)
    health_times = parse_health_times(args.health_alert_at)
    sent_health: set[dtime] = set()
    entered_window = False
    got_valid_data = False

    tg_token, tg_chats = load_telegram_config() if args.notify_telegram else ("", [])
    tracker_19ek = GpsBusTracker(eta_fetcher=fetch_losev_etas) if args.notify_telegram else None
    tracker_kbk = KucukbakkalkoyTracker(eta_fetcher=fetch_losev_etas) if args.notify_telegram else None

    gh_token, gist_id = load_gist_config()
    gist_enabled = bool(gh_token and gist_id)
    start_http_server(state, args.host, args.port)
    print(
        f"Birleşik V2 Canlı Harita Başlatıldı | http://{args.host}:{args.port}\n"
        f"Yenileme: {state.fleet_interval}s (filo :04) / {state.route_refresh_sec}s (hat eşleşme) | "
        f"Gist: {'AÇIK' if gist_enabled else 'Kapalı'} | Telegram: {'AÇIK (19EK + KBK)' if args.notify_telegram else 'Kapalı'} | "
        f"Pencere: {args.window or 'Sürekli'}"
    )

    end_time = time.monotonic() + args.duration_min * 60 if args.duration_min > 0 else None
    while True:
        now = datetime.now()
        if window:
            if in_window(now, window):
                entered_window = True
            elif entered_window:
                print(f"[{now.strftime('%H:%M:%S')}] Birleşik V2 penceresi ({args.window}) tamamlandı; temiz çıkış yapılıyor.")
                return 0
            else:
                time.sleep(min(state.fleet_interval, 15))
                continue

        snap = state.tick()
        app_cnt = sum(1 for b in snap["buses"] if b["approaching"])
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] {snap['status'].upper()} | "
            f"SOAP(10dk)={snap['soap_req_last_10m']} | araç={len(snap['buses'])} (yaklaşan={app_cnt}) | "
            f"ETA={len(snap['etas'])}"
            + (f" | HATA={snap['error']}" if snap["error"] else "")
        )
        if snap["status"] == "live":
            got_valid_data = True
            if args.notify_telegram and tracker_19ek is not None and tracker_kbk is not None:
                losev_rows, kbk_rows = build_alert_payloads(snap["buses"], now)
                for msg in tracker_19ek.process(losev_rows, now):
                    send_telegram(tg_token, tg_chats, msg)
                for msg in tracker_kbk.process(kbk_rows, now):
                    send_telegram(tg_token, tg_chats, msg)
            if gist_enabled:
                ok = publish_to_gist(gh_token, gist_id, snap)
                if not ok:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [GIST HATA] güncelleme başarısız.", file=sys.stderr)

        if args.notify_telegram and not got_valid_data:
            for ht in health_times:
                if ht not in sent_health and now.time() >= ht:
                    sent_health.add(ht)
                    send_telegram(
                        tg_token,
                        tg_chats,
                        "🟦🟩 İETT Takip (V2) — Şu an İETT SOAP servisinden veri alınamıyor.\n"
                        "Veri alınır alınmaz bildirimler gönderilecektir.",
                    )

        if end_time and time.monotonic() >= end_time:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Süre tamamlandı; temiz çıkış.")
            return 0
        if args.sync_second >= 0 and state.fleet_interval >= 55:
            # İETT GPS verisi her dakikanın :50-:59 saniyelerinde tazelenir; bir sonraki :04'e hizala
            now_s = datetime.now().second + datetime.now().microsecond / 1_000_000.0
            sleep_s = (args.sync_second - now_s) % 60.0
            if sleep_s < 10.0:
                sleep_s += 60.0
            time.sleep(sleep_s)
        else:
            time.sleep(state.fleet_interval)


if __name__ == "__main__":
    raise SystemExit(main())
