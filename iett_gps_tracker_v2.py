#!/usr/bin/env python3
"""
İETT 19EK Canlı GPS Takipçisi (V2 — SOAP GetHatOtoKonum_json)

V1 (iett_eta_tracker.py / iett.istanbul web ETA) korunmuştur.
Bu V2 sürümü her otobüsü benzersiz kapı numarası (kapino) ve gerçek GPS
yakinDurakKodu verisiyle takip eder; iki otobüsün karışması veya mükerrer
bildirim atması engellenmiştir.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Optional

import requests

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ==================== SABİTLER ====================
FLEET_URL = "https://api.ibb.gov.tr/iett/FiloDurum/SeferGerceklesme.asmx"
SOAP_ACTION = "GetHatOtoKonum_json"
REQUEST_TIMEOUT = 15
STALE_SIGNAL_MINUTES = 5  # Bundan eski GPS sinyallerini yok say

# 19EK -> UZUNÇAYIR METROBÜS (19EK_G_*) için doğrulanmış durak sırası (45..59)
ROUTE_STOPS_19EK: dict[str, tuple[int, str]] = {
    "211451": (45, "Uydukent"),
    "207851": (46, "3. Cadde"),
    "205792": (47, "TEB Ataşehir Anadolu Lisesi"),
    "205782": (48, "Ataşehir Siteler"),
    "205772": (49, "Ataşehir"),
    "205762": (50, "Ataşehir Plazalar"),
    "205752": (51, "Ataşehir Atatürk Mahallesi"),
    "205742": (52, "Ataşehir Bulvarı"),
    "205732": (53, "Mustafa Kanat Camii"),
    "205722": (54, "Siteler Girişi"),
    "205712": (55, "LÖSEV"),
    "210532": (56, "Zübeyde Hanım Öğretmenevi"),
    "226361": (57, "Ataşehir Hal"),
    "226331": (58, "Çayır Caddesi"),
    "225654": (59, "Kozyatağı Metro"),
}

TARGET_STOP_ORDER = 55
TARGET_STOP_SHORT_NAME = "LÖSEV"
ROUTE_CODE = "19EK"
BADGE = "🟦"

CHECKPOINTS = (
    {"id": "cp_45", "min_order": 45, "max_order": 49, "order": 45, "name": "Uydukent", "headline": "10 durak ötede."},
    {"id": "cp_50", "min_order": 50, "max_order": 52, "order": 50, "name": "Ataşehir Plazalar", "headline": "5 durak ötede."},
    {"id": "cp_53", "min_order": 53, "max_order": 55, "order": 53, "name": "Mustafa Kanat Camii", "headline": "2 durak ötede, çok yaklaştı."},
)

DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")
WMYBUS_URL = "https://iett.istanbul/WMyBus"
TARGET_STOP_CODE = "205712"
CHECKPOINT_MIN_ETA = {
    "cp_45": (8, "dk kaldı"),
    "cp_50": (4, "dk kaldı"),
    "cp_53": (1, "dk"),
}


class SoapApiError(RuntimeError):
    """İETT SOAP servisinden dönen anlamlı API hatası."""


def load_telegram_config(config_path: Path = DEFAULT_CONFIG_PATH) -> tuple[str, list[str]]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_raw = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if (not token or not chat_raw) and config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        token = token or str(data.get("TELEGRAM_BOT_TOKEN", "")).strip()
        chat_raw = chat_raw or str(data.get("TELEGRAM_CHAT_ID", "")).strip()

    chat_ids = [c.strip() for c in chat_raw.split(",") if c.strip()]
    return token, chat_ids


def send_telegram(token: str, chat_ids: list[str], text: str) -> bool:
    if not token or not chat_ids:
        print("[UYARI] Telegram bilgileri eksik; mesaj gönderilmedi.", file=sys.stderr)
        return False
    ok_all = True
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chat_id in chat_ids:
        try:
            r = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=12)
            if r.status_code != 200:
                print(f"[TELEGRAM HATA] chat_id={chat_id[:4]}*** HTTP {r.status_code}", file=sys.stderr)
                ok_all = False
        except Exception as exc:
            print(f"[TELEGRAM HATA] chat_id={chat_id[:4]}*** {exc}", file=sys.stderr)
            ok_all = False
    if ok_all:
        print(f"[TELEGRAM GÖNDERİLDİ] {text.replace(chr(10), ' | ')}")
    return ok_all


def fetch_route_locations(route_code: str = ROUTE_CODE, timeout: int = REQUEST_TIMEOUT) -> list[dict]:
    """GetHatOtoKonum_json üzerinden hattaki tüm araçların canlı GPS listesini döner."""
    envelope = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <{SOAP_ACTION} xmlns="http://tempuri.org/">
      <HatKodu>{route_code}</HatKodu>
    </{SOAP_ACTION}>
  </soap:Body>
</soap:Envelope>"""

    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": f'"http://tempuri.org/{SOAP_ACTION}"',
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/xml, application/xml, */*",
    }

    resp = requests.post(FLEET_URL, data=envelope.encode("utf-8"), headers=headers, timeout=timeout)
    if resp.status_code != 200:
        if "Policy Falsified" in resp.text:
            raise SoapApiError(f"{SOAP_ACTION}: İBB API Gateway 'Policy Falsified' (HTTP {resp.status_code}) döndürdü.")
        raise SoapApiError(f"{SOAP_ACTION}: HTTP {resp.status_code} hatası.")

    root = ET.fromstring(resp.text)
    for elem in root.iter():
        if elem.tag.endswith(f"{SOAP_ACTION}Result") and elem.text:
            parsed = json.loads(elem.text)
            if isinstance(parsed, list):
                return parsed
            return []
    raise SoapApiError(f"{SOAP_ACTION}: Yanıt içinde sonuç düğümü bulunamadı.")


def is_inbound_19ek(bus: dict) -> bool:
    """LÖSEV yönündeki (UZUNÇAYIR METROBÜS / 19EK_G_*) araçları seçer."""
    route = str(bus.get("guzergahkodu", "")).upper()
    yon = str(bus.get("yon", "")).upper()
    return route.startswith("19EK_G_") or "UZUNÇAYIR" in yon or "UZUNCAYIR" in yon


def parse_signal_time(raw: str) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def fetch_losev_etas(
    stop_code: str = TARGET_STOP_CODE,
    route_code: str = ROUTE_CODE,
    timeout: int = 6,
) -> list[int]:
    """iett.istanbul/WMyBus üzerinden hedef duraktaki yaklaşık varış dakikalarını (artan sırada) döner."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "tr-TR,tr;q=0.9",
    }
    try:
        r = requests.get(
            WMYBUS_URL,
            params={"dcode": stop_code, "hcode": route_code, "_": int(time.time() * 1000)},
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            return []
        matches = re.findall(r"\(\s*\d{1,2}[:.]\d{2}\s*\)\s*(\d+)\s*dk", r.text, flags=re.IGNORECASE)
        etas = sorted(int(m) for m in matches)
        return etas
    except Exception:
        return []


def pick_eta_for_checkpoint(cp_id: str, etas: list[int], rank: int = 0) -> Optional[int]:
    """Durak mesafesi (min_eta) ve sıraya göre en uygun tahmini dakikayı seçer."""
    if not etas or cp_id not in CHECKPOINT_MIN_ETA:
        return None
    min_eta, _ = CHECKPOINT_MIN_ETA[cp_id]
    candidates = [e for e in etas if e >= min_eta]
    if not candidates:
        return None
    if 0 <= rank < len(candidates):
        return candidates[rank]
    return candidates[0]


class GpsBusTracker:
    """Her otobüsü kapino kimliği ve sıralı durak indeksiyle tekil takip eder."""

    def __init__(
        self,
        route_stops: dict[str, tuple[int, str]] = ROUTE_STOPS_19EK,
        target_order: int = TARGET_STOP_ORDER,
        target_short_name: str = TARGET_STOP_SHORT_NAME,
        route_code: str = ROUTE_CODE,
        badge: str = BADGE,
        eta_fetcher=None,
    ):
        self.route_stops = route_stops
        self.target_order = target_order
        self.target_short_name = target_short_name
        self.route_code = route_code
        self.badge = badge
        self.eta_fetcher = eta_fetcher
        self._day = None
        self.bus_numbers: dict[str, int] = {}
        self.next_bus_num = 1
        self.sent_keys: set[tuple[str, str]] = set()
        self.max_order_seen: dict[str, int] = {}

    def _reset_if_new_day(self, now: datetime) -> None:
        if self._day != now.date():
            self._day = now.date()
            self.bus_numbers.clear()
            self.next_bus_num = 1
            self.sent_keys.clear()
            self.max_order_seen.clear()

    def _get_or_assign_num(self, kapino: str) -> int:
        if kapino not in self.bus_numbers:
            self.bus_numbers[kapino] = self.next_bus_num
            self.next_bus_num += 1
        return self.bus_numbers[kapino]

    def process(self, buses: list[dict], now: datetime) -> list[str]:
        self._reset_if_new_day(now)
        messages: list[str] = []
        cached_etas: Optional[list[int]] = None

        # Kararlı sıralama için yakın durak sırası azalan (hedefe en yakın önce)
        relevant: list[tuple[int, str, str, dict]] = []
        for bus in buses:
            if not is_inbound_19ek(bus):
                continue
            kapino = str(bus.get("kapino", "")).strip()
            stop_code = str(bus.get("yakinDurakKodu", "")).strip()
            if not kapino or stop_code not in self.route_stops:
                continue
            sig_dt = parse_signal_time(bus.get("son_konum_zamani", ""))
            if sig_dt and (now - sig_dt) > timedelta(minutes=STALE_SIGNAL_MINUTES):
                continue
            order, stop_name = self.route_stops[stop_code]
            relevant.append((order, kapino, stop_name, bus))

        relevant.sort(key=lambda x: (-x[0], x[1]))

        in_approach_rank = 0
        for order, kapino, stop_name, _bus in relevant:
            prev_max = self.max_order_seen.get(kapino, 0)

            # Daha önce 45..55 aralığında görülmediyse ve zaten 56+ ise (pencere başlamadan geçmiş araç) yok say
            if prev_max == 0 and order > self.target_order:
                continue

            # Monotonik ilerleme: GPS gürültüsüyle bir önceki durağa dönse bile geri gitme
            eff_order = max(prev_max, order)
            self.max_order_seen[kapino] = eff_order

            num = self._get_or_assign_num(kapino)
            label = f"{self.route_code} ({num}. otobüs • {kapino})"

            # 45..55 arası kontrol noktaları
            if eff_order <= self.target_order:
                current_rank = in_approach_rank
                in_approach_rank += 1
                for cp in CHECKPOINTS:
                    if cp["min_order"] <= eff_order <= cp["max_order"]:
                        key = (kapino, cp["id"])
                        if key not in self.sent_keys:
                            self.sent_keys.add(key)
                            eta_suffix = ""
                            if self.eta_fetcher is not None:
                                if cached_etas is None:
                                    cached_etas = self.eta_fetcher()
                                eta_val = pick_eta_for_checkpoint(cp["id"], cached_etas, rank=current_rank)
                                if eta_val is not None:
                                    _, eta_word = CHECKPOINT_MIN_ETA[cp["id"]]
                                    eta_suffix = f" ({self.target_short_name}'e ~{eta_val} {eta_word})"
                            actual_info = (
                                f"📍 {stop_name} ({eff_order}. durak){eta_suffix}"
                                if eff_order != cp["order"]
                                else f"📍 {cp['name']} ({cp['order']}. durak){eta_suffix}"
                            )
                            messages.append(f"{self.badge} {label} — {cp['headline']}\n{actual_info}")
                        break

            # 55. durağı (LÖSEV) terk ettiğinde -> 56+ (Zübeyde Hanım Öğretmenevi ve sonrası)
            if eff_order > self.target_order:
                key = (kapino, "passed")
                if key not in self.sent_keys:
                    self.sent_keys.add(key)
                    messages.append(
                        f"{self.badge} {label} — {self.target_short_name} durağından geçti.\n"
                        f"⏰ Listeden silindi\n"
                        f"📍 {self.target_short_name} ({self.target_order}. durak)"
                    )

        return messages


def parse_window(window_str: Optional[str]) -> Optional[tuple[dtime, dtime]]:
    if not window_str:
        return None
    start_s, end_s = window_str.strip().split("-")
    sh, sm = map(int, start_s.split(":"))
    eh, em = map(int, end_s.split(":"))
    return dtime(sh, sm), dtime(eh, em)


def in_window(now: datetime, window: Optional[tuple[dtime, dtime]]) -> bool:
    if window is None:
        return True
    s, e = window
    t = now.time()
    return s <= t <= e if s <= e else (t >= s or t <= e)


def parse_health_times(raw: str) -> list[dtime]:
    result: list[dtime] = []
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        hh, mm = map(int, p.split(":"))
        result.append(dtime(hh, mm))
    return sorted(result)


def format_snapshot(buses: list[dict]) -> str:
    inbound = [b for b in buses if is_inbound_19ek(b)]
    lines = [f"19EK Toplam: {len(buses)} | UZUNÇAYIR yönü: {len(inbound)}"]
    in_zone = []
    for b in inbound:
        code = str(b.get("yakinDurakKodu", "")).strip()
        if code in ROUTE_STOPS_19EK:
            order, name = ROUTE_STOPS_19EK[code]
            in_zone.append((order, b.get("kapino", "?"), name, code, b.get("son_konum_zamani", "")))
    in_zone.sort(key=lambda x: -x[0])
    if in_zone:
        for order, kapino, name, code, ts in in_zone:
            lines.append(f"  [{order}. durak] {kapino} | {name} ({code}) | {ts}")
    else:
        lines.append("  (45-58. durak aralığında şu an araç yok)")
    return "\n".join(lines)


def run_self_test() -> int:
    tracker = GpsBusTracker()
    base = datetime(2026, 12, 30, 7, 15, 0)

    def make_bus(kapino: str, code: str, dt: datetime, route: str = "19EK_G_D0") -> dict:
        return {
            "kapino": kapino,
            "guzergahkodu": route,
            "yon": "UZUNÇAYIR METROBÜS" if "G_" in route else "YENİDOĞAN PERONLAR",
            "yakinDurakKodu": code,
            "son_konum_zamani": dt.strftime("%Y-%m-%d %H:%M:%S"),
        }

    # 1) Ters yön ve bölge dışı (56. durakta zaten başlamış) araçlar bildirim üretmemeli
    assert tracker.process(
        [
            make_bus("C-9001", "211451", base, route="19EK_D_D0"),
            make_bus("C-9002", "210532", base),
        ],
        base,
    ) == []

    # 2) Yapışık çift otobüs: C-1001 ve C-1002 aynı anda 45. durakta -> iki ayrı numara ve 2 ayrı bildirim
    m1 = tracker.process(
        [
            make_bus("C-1001", "211451", base),
            make_bus("C-1002", "211451", base),
        ],
        base,
    )
    assert len(m1) == 2 and "1. otobüs • C-1001" in m1[0] and "2. otobüs • C-1002" in m1[1], m1

    # 3) Aynı araç aynı durakta kaldığında mükerrer bildirim atmamalı
    assert tracker.process([make_bus("C-1001", "211451", base + timedelta(seconds=20))], base + timedelta(seconds=20)) == []

    # 4) C-1001 50. durağa ilerler, sonra GPS gürültüsüyle 49. durağa dönerse geri bildirim atmamalı
    m2 = tracker.process([make_bus("C-1001", "205762", base + timedelta(minutes=3))], base + timedelta(minutes=3))
    assert len(m2) == 1 and "5 durak ötede." in m2[0] and "Ataşehir Plazalar (50. durak)" in m2[0], m2
    assert tracker.process([make_bus("C-1001", "205772", base + timedelta(minutes=3, seconds=15))], base + timedelta(minutes=3, seconds=15)) == []

    # 5) C-1001 53. durağa geçer, sonra 56. durağa geçtiğinde LÖSEV'den geçti bildirimi atar
    m3 = tracker.process([make_bus("C-1001", "205732", base + timedelta(minutes=6))], base + timedelta(minutes=6))
    assert len(m3) == 1 and "2 durak ötede" in m3[0] and "Mustafa Kanat Camii (53. durak)" in m3[0], m3
    m4 = tracker.process([make_bus("C-1001", "210532", base + timedelta(minutes=8))], base + timedelta(minutes=8))
    assert len(m4) == 1 and "LÖSEV durağından geçti." in m4[0] and "Listeden silindi" in m4[0], m4

    # 6) C-1002 doğrudan 50. durağı atlayıp 53'te görünürse ve sonra 56'ya geçerse de temiz bildirim vermeli
    m5 = tracker.process([make_bus("C-1002", "205732", base + timedelta(minutes=9))], base + timedelta(minutes=9))
    assert len(m5) == 1 and "2. otobüs • C-1002" in m5[0] and "2 durak ötede" in m5[0], m5
    m6 = tracker.process([make_bus("C-1002", "210532", base + timedelta(minutes=11))], base + timedelta(minutes=11))
    assert len(m6) == 1 and "2. otobüs • C-1002" in m6[0] and "LÖSEV durağından geçti." in m6[0], m6

    # 7) Eski GPS sinyali (> 5 dk) yok sayılmalı
    assert tracker.process([make_bus("C-1003", "211451", base - timedelta(minutes=10))], base) == []

    # 8) Hibrit ETA (Seçenek B): WMyBus verisi varsa eklenir, yoksa bildirim ETA'sız yine gider
    eta_tracker = GpsBusTracker(eta_fetcher=lambda: [3, 9, 18])
    em1 = eta_tracker.process([make_bus("C-2001", "205762", base)], base)
    assert len(em1) == 1 and "(LÖSEV'e ~9 dk kaldı)" in em1[0], em1
    empty_eta_tracker = GpsBusTracker(eta_fetcher=lambda: [])
    em2 = empty_eta_tracker.process([make_bus("C-2002", "205732", base)], base)
    assert len(em2) == 1 and "LÖSEV'e" not in em2[0], em2

    print("V2 SELF-TEST PASS (kapino tekilliği, yapışık çift otobüs, monotonik sıra, geçti, bayat sinyal ve hibrit ETA doğrulandı)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="İETT 19EK Canlı GPS Takipçisi (V2 — SOAP)")
    parser.add_argument("--once", action="store_true", help="Tek seferlik canlı durum yazdır ve çık")
    parser.add_argument("--self-test", action="store_true", help="Birim testlerini çalıştır")
    parser.add_argument("--window", default=None, help="Takip penceresi, ör. 07:10-07:50")
    parser.add_argument("--weekdays-only", action="store_true", help="Yalnızca hafta içi çalış")
    parser.add_argument("--interval", type=int, default=12, help="Sorgu aralığı (saniye)")
    parser.add_argument("--notify-telegram", action="store_true", help="Telegram bildirimi gönder")
    parser.add_argument("--health-alert-at", default="", help="Veri alınamazsa uyarı saatleri, ör. 07:20,07:30")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if args.once:
        buses = fetch_route_locations(ROUTE_CODE)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] SOAP OK")
        print(format_snapshot(buses))
        return 0

    now = datetime.now()
    if args.weekdays_only and now.weekday() >= 5:
        print("Hafta sonu olduğu için takip başlatılmadı.")
        return 0

    window = parse_window(args.window)
    health_times = parse_health_times(args.health_alert_at)
    sent_health: set[dtime] = set()
    token, chat_ids = load_telegram_config() if args.notify_telegram else ("", [])
    tracker = GpsBusTracker(eta_fetcher=fetch_losev_etas)
    entered_window = False
    got_valid_data = False

    print(
        f"V2 GPS Takip Başlatıldı | Hat: {ROUTE_CODE} | Hedef: {TARGET_STOP_SHORT_NAME} ({TARGET_STOP_ORDER}. durak)\n"
        f"Pencere: {args.window or 'Sürekli'} | Aralık: {args.interval}s | Telegram: {'Açık' if args.notify_telegram else 'Kapalı'}\n"
        + "-" * 80
    )

    while True:
        now = datetime.now()
        if window:
            if in_window(now, window):
                entered_window = True
            elif entered_window:
                print(f"[{now.strftime('%H:%M:%S')}] V2 takip penceresi ({args.window}) tamamlandı; temiz çıkış yapılıyor.")
                return 0
            else:
                time.sleep(min(args.interval, 15))
                continue

        try:
            buses = fetch_route_locations(ROUTE_CODE)
            got_valid_data = True
            print(f"\n[{now.strftime('%H:%M:%S')}] [Kaynak: SOAP GPS]\n{format_snapshot(buses)}")
            alerts = tracker.process(buses, now)
            for msg in alerts:
                if args.notify_telegram:
                    send_telegram(token, chat_ids, msg)
                else:
                    print(f"[BİLDİRİM ÖNİZLEME] {msg.replace(chr(10), ' | ')}")
        except Exception as exc:
            print(f"[{now.strftime('%H:%M:%S')}] [SOAP HATA] {exc}", file=sys.stderr)

        if args.notify_telegram and not got_valid_data:
            for ht in health_times:
                if ht not in sent_health and now.time() >= ht:
                    sent_health.add(ht)
                    send_telegram(
                        token,
                        chat_ids,
                        f"{BADGE} {ROUTE_CODE} (V2 GPS) — Şu an İETT SOAP servisinden veri alınamıyor.\n"
                        f"Veri alınır alınmaz bildirimler gönderilecektir.",
                    )

        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
