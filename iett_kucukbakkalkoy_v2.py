#!/usr/bin/env python3
"""
İETT Küçükbakkalköy (226391) Canlı GPS Takipçisi (V2 — SOAP GetHatOtoKonum_json)

Uzunçayır (266891) yönüne giden 4 hattı (11T, 19T, 320A, 14A-1 / 14A-3; 14A-2 hariç)
benzersiz kapı numarası (kapino) ve gerçek GPS yakinDurakKodu verisiyle takip eder.
19EK / LÖSEV (iett_gps_tracker_v2.py) dosyasına dokunulmadan bağımsız çalışır.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, time as dtime, timedelta
from typing import Optional

from iett_gps_tracker_v2 import (
    STALE_SIGNAL_MINUTES,
    fetch_losev_etas,
    fetch_route_locations,
    in_window,
    load_telegram_config,
    parse_health_times,
    parse_signal_time,
    parse_window,
    send_telegram,
)

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# ==================== SABİTLER ====================
TARGET_STOP_CODE = "226391"
TARGET_STOP_SHORT_NAME = "Küçükbakkalköy"
ROUTES = ("11T", "19T", "320A", "14A")
BADGE = "🟩"

# 11T, 19T, 14A (-1/-3) ve 320A için doğrulanmış ortak koridor (226431 -> 226391 -> 226361)
CORRIDOR_STOPS_226391: dict[str, tuple[int, str]] = {
    "226431": (1, "İçerenköy Metro"),
    "226421": (2, "100. Yıl CAL"),
    "226411": (3, "Fevzipaşa"),
    "226401": (4, "Meskenler"),
    "226391": (5, "Küçükbakkalköy"),
    "226381": (6, "Acıbadem Üni."),
    "226371": (7, "Karaman Çiftlik Yolu"),
    "226361": (8, "Ataşehir Hal"),
}

TARGET_REL_ORDER = 5

CHECKPOINTS = (
    {"id": "cp_4_left", "min_order": 1, "max_order": 2, "order": 1, "name": "İçerenköy Metro", "headline": "4 durak kala."},
    {"id": "cp_2_left", "min_order": 3, "max_order": 5, "order": 3, "name": "Fevzipaşa", "headline": "2 durak kala, çok yaklaştı."},
)

CHECKPOINT_MIN_ETA = {
    "cp_4_left": (3, "dk kaldı"),
    "cp_2_left": (1, "dk"),
}


def is_valid_uzuncayir_bus(route_code: str, bus: dict) -> bool:
    """Hedef yönde (Uzunçayır / Harem) giden araçları seçer; 14A-2 (Kozyatağı Metro) hariç tutulur."""
    rc = route_code.strip().upper()
    gk = str(bus.get("guzergahkodu", "")).strip().upper()
    yon = str(bus.get("yon", "")).strip().upper()

    if rc == "14A":
        # 14A-2 (5652) Kozyatağı Metro'da biter; yalnızca Uzunçayır yönü (14A-1 / 14A-3) kabul edilir
        if "D5652" in gk or "KOZYATAĞI" in yon or "KOZYATAGI" in yon:
            return False
        return gk.startswith("14A_G_") or "UZUNÇAYIR" in yon or "UZUNCAYIR" in yon

    if rc == "19T":
        return gk.startswith("19T_G_") or "UZUNÇAYIR" in yon or "UZUNCAYIR" in yon

    if rc == "11T":
        return gk.startswith("11T_G_") or "HAREM" in yon

    if rc == "320A":
        return gk.startswith("320A_G_") or "HAREM" in yon

    return False


def pick_eta(cp_id: str, etas: list[int], rank: int = 0) -> Optional[int]:
    if not etas or cp_id not in CHECKPOINT_MIN_ETA:
        return None
    min_eta, _ = CHECKPOINT_MIN_ETA[cp_id]
    candidates = [e for e in etas if e >= min_eta]
    if not candidates:
        return None
    if 0 <= rank < len(candidates):
        return candidates[rank]
    return candidates[0]


class KucukbakkalkoyTracker:
    """4 hattı (11T, 19T, 320A, 14A-1/3) tek ortak sırayla ve kapino tekilliğiyle takip eder."""

    def __init__(
        self,
        stops: dict[str, tuple[int, str]] = CORRIDOR_STOPS_226391,
        target_order: int = TARGET_REL_ORDER,
        target_stop_code: str = TARGET_STOP_CODE,
        target_short_name: str = TARGET_STOP_SHORT_NAME,
        badge: str = BADGE,
        eta_fetcher=None,
    ):
        self.stops = stops
        self.target_order = target_order
        self.target_stop_code = target_stop_code
        self.target_short_name = target_short_name
        self.badge = badge
        self.eta_fetcher = eta_fetcher
        self._day = None
        self.bus_numbers: dict[tuple[str, str], int] = {}
        self.next_bus_num = 1
        self.sent_keys: set[tuple[str, str, str]] = set()
        self.max_order_seen: dict[tuple[str, str], int] = {}

    def _reset_if_new_day(self, now: datetime) -> None:
        if self._day != now.date():
            self._day = now.date()
            self.bus_numbers.clear()
            self.next_bus_num = 1
            self.sent_keys.clear()
            self.max_order_seen.clear()

    def _get_or_assign_num(self, bus_id: tuple[str, str]) -> int:
        if bus_id not in self.bus_numbers:
            self.bus_numbers[bus_id] = self.next_bus_num
            self.next_bus_num += 1
        return self.bus_numbers[bus_id]

    def process(self, buses_by_route: dict[str, list[dict]], now: datetime) -> list[str]:
        self._reset_if_new_day(now)
        messages: list[str] = []
        eta_cache: dict[str, list[int]] = {}

        relevant: list[tuple[int, str, str, str, str]] = []
        for route_code, buses in buses_by_route.items():
            rc = route_code.strip().upper()
            for bus in buses:
                if not is_valid_uzuncayir_bus(rc, bus):
                    continue
                kapino = str(bus.get("kapino", "")).strip()
                stop_code = str(bus.get("yakinDurakKodu", "")).strip()
                if not kapino or stop_code not in self.stops:
                    continue
                sig_dt = parse_signal_time(bus.get("son_konum_zamani", ""))
                if sig_dt and (now - sig_dt) > timedelta(minutes=STALE_SIGNAL_MINUTES):
                    continue
                order, stop_name = self.stops[stop_code]
                relevant.append((order, rc, kapino, stop_code, stop_name))

        # En yakın araç önce (tek ortak sıra)
        relevant.sort(key=lambda x: (-x[0], x[1], x[2]))

        route_rank: dict[str, int] = {}
        for order, rc, kapino, stop_code, stop_name in relevant:
            bus_id = (rc, kapino)
            prev_max = self.max_order_seen.get(bus_id, 0)

            # Pencere başlamadan zaten 226391'i geçmiş araçları yok say
            if prev_max == 0 and order > self.target_order:
                continue

            eff_order = max(prev_max, order)
            self.max_order_seen[bus_id] = eff_order

            num = self._get_or_assign_num(bus_id)
            label = f"{rc} ({num}. otobüs • {kapino})"

            if eff_order <= self.target_order:
                rank_in_route = route_rank.get(rc, 0)
                route_rank[rc] = rank_in_route + 1
                for cp in CHECKPOINTS:
                    if cp["min_order"] <= eff_order <= cp["max_order"]:
                        key = (rc, kapino, cp["id"])
                        if key not in self.sent_keys:
                            self.sent_keys.add(key)
                            eta_suffix = ""
                            if self.eta_fetcher is not None:
                                if rc not in eta_cache:
                                    eta_cache[rc] = self.eta_fetcher(self.target_stop_code, rc)
                                eta_val = pick_eta(cp["id"], eta_cache[rc], rank=rank_in_route)
                                if eta_val is not None:
                                    _, eta_word = CHECKPOINT_MIN_ETA[cp["id"]]
                                    eta_suffix = f" ({self.target_short_name}'e ~{eta_val} {eta_word})"
                            actual_code = stop_code if eff_order == order else next(
                                (k for k, (o, _) in self.stops.items() if o == eff_order),
                                stop_code,
                            )
                            actual_name = stop_name if eff_order == order else next(
                                (n for o, n in self.stops.values() if o == eff_order),
                                cp["name"],
                            )
                            messages.append(
                                f"{self.badge} {label} — {cp['headline']}\n"
                                f"📍 {actual_name} ({actual_code}){eta_suffix}"
                            )
                        break

            if eff_order > self.target_order:
                key = (rc, kapino, "passed")
                if key not in self.sent_keys:
                    self.sent_keys.add(key)
                    messages.append(
                        f"{self.badge} {label} — {self.target_short_name} durağından geçti.\n"
                        f"⏰ Listeden silindi\n"
                        f"📍 {self.target_short_name} ({self.target_stop_code})"
                    )

        return messages


def fetch_all_routes(routes: tuple[str, ...] = ROUTES) -> tuple[dict[str, list[dict]], int]:
    """Her hat için canlı GPS listesini çeker; (sonuçlar, başarılı_hat_sayısı) döner."""
    data: dict[str, list[dict]] = {}
    ok_count = 0
    for rc in routes:
        try:
            data[rc] = fetch_route_locations(rc)
            ok_count += 1
        except Exception as exc:
            print(f"[SOAP HATA] {rc}: {exc}", file=sys.stderr)
            data[rc] = []
    return data, ok_count


def format_snapshot(buses_by_route: dict[str, list[dict]]) -> str:
    rows: list[tuple[int, str, str, str, str, str]] = []
    totals = []
    for rc in ROUTES:
        buses = buses_by_route.get(rc, [])
        valid = [b for b in buses if is_valid_uzuncayir_bus(rc, b)]
        totals.append(f"{rc}:{len(valid)}/{len(buses)}")
        for b in valid:
            code = str(b.get("yakinDurakKodu", "")).strip()
            if code in CORRIDOR_STOPS_226391:
                order, name = CORRIDOR_STOPS_226391[code]
                rows.append((order, rc, b.get("kapino", "?"), name, code, b.get("son_konum_zamani", "")))
    rows.sort(key=lambda x: (-x[0], x[1], x[2]))
    lines = ["Koridor (" + ", ".join(totals) + ")"]
    if rows:
        for order, rc, kapino, name, code, ts in rows:
            lines.append(f"  [{order}/5] {rc:<4} {kapino} | {name} ({code}) | {ts}")
    else:
        lines.append("  (226431-226361 aralığında şu an araç yok)")
    return "\n".join(lines)


def run_self_test() -> int:
    tracker = KucukbakkalkoyTracker(eta_fetcher=lambda _s, rc: [2, 6] if rc == "19T" else [4, 9])
    base = datetime(2026, 12, 31, 7, 15, 0)

    def mk(rc: str, kapino: str, code: str, dt: datetime, gk: Optional[str] = None, yon: str = "") -> dict:
        if gk is None:
            gk = f"{rc}_G_D0"
        if not yon:
            yon = "HAREM PERONLAR 2" if rc == "11T" else ("HAREM PERONLAR 3" if rc == "320A" else "UZUNÇAYIR METROBÜS")
        return {
            "kapino": kapino,
            "guzergahkodu": gk,
            "yon": yon,
            "yakinDurakKodu": code,
            "son_konum_zamani": dt.strftime("%Y-%m-%d %H:%M:%S"),
        }

    # 1) 14A-2 (Kozyatağı Metro), ters yön ve önceden geçmiş (226381) araçlar elenmeli
    assert tracker.process(
        {
            "14A": [mk("14A", "C-9001", "226431", base, gk="14A_G_D5652", yon="KOZYATAĞI METRO")],
            "19T": [
                mk("19T", "C-9002", "226431", base, gk="19T_D_D0", yon="ATATÜRK BULVARI"),
                mk("19T", "C-9003", "226381", base),
            ],
        },
        base,
    ) == []

    # 2) Ortak sıra: 320A (226411 - 2 durak kala) 1. otobüs, 19T (226431 - 4 durak kala) 2. otobüs
    m1 = tracker.process(
        {
            "320A": [mk("320A", "C-1734", "226411", base)],
            "19T": [mk("19T", "C-1512", "226431", base)],
        },
        base,
    )
    assert len(m1) == 2, m1
    assert m1[0].startswith("🟩 320A (1. otobüs • C-1734) — 2 durak kala"), m1[0]
    assert m1[1].startswith("🟩 19T (2. otobüs • C-1512) — 4 durak kala"), m1[1]

    # 3) Mükerrer bildirim yok
    assert tracker.process({"320A": [mk("320A", "C-1734", "226411", base + timedelta(seconds=20))]}, base + timedelta(seconds=20)) == []

    # 4) 320A 226391'i geçip 226381'e ilerleyince 'geçti' atmalı
    m2 = tracker.process({"320A": [mk("320A", "C-1734", "226381", base + timedelta(minutes=3))]}, base + timedelta(minutes=3))
    assert len(m2) == 1 and "Küçükbakkalköy durağından geçti." in m2[0] and "320A (1. otobüs • C-1734)" in m2[0], m2

    # 5) 14A-1/3 (Uzunçayır) kabul edilmeli ve ortak sıradan 3. otobüs almalı
    m3 = tracker.process({"14A": [mk("14A", "C-1600", "226431", base + timedelta(minutes=4), gk="14A_G_D0", yon="UZUNÇAYIR METROBÜS")]}, base + timedelta(minutes=4))
    assert len(m3) == 1 and "14A (3. otobüs • C-1600)" in m3[0], m3

    # 6) 11T 226431'i atlayıp doğrudan 226411'de görünürse 4. otobüs ve 2 durak kala vermeli
    m4 = tracker.process({"11T": [mk("11T", "C-1800", "226411", base + timedelta(minutes=5))]}, base + timedelta(minutes=5))
    assert len(m4) == 1 and "11T (4. otobüs • C-1800)" in m4[0] and "2 durak kala" in m4[0], m4

    print("KBK V2 SELF-TEST PASS (14A-2 filtresi, tek ortak sıra, 320A/11T/19T/14A kapino tekilliği, geçti ve hibrit ETA doğrulandı)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="İETT Küçükbakkalköy (226391) Canlı GPS Takipçisi (V2)")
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
        data, ok_count = fetch_all_routes(ROUTES)
        if ok_count == 0:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] SOAP FAIL (hiçbir hattan veri alınamadı)", file=sys.stderr)
            return 1
        print(f"[{datetime.now().strftime('%H:%M:%S')}] SOAP OK ({ok_count}/{len(ROUTES)} hat)")
        print(format_snapshot(data))
        return 0

    now = datetime.now()
    if args.weekdays_only and now.weekday() >= 5:
        print("Hafta sonu olduğu için takip başlatılmadı.")
        return 0

    window = parse_window(args.window)
    health_times = parse_health_times(args.health_alert_at)
    sent_health: set[dtime] = set()
    token, chat_ids = load_telegram_config() if args.notify_telegram else ("", [])
    tracker = KucukbakkalkoyTracker(eta_fetcher=fetch_losev_etas)
    entered_window = False
    got_valid_data = False

    print(
        f"KBK V2 GPS Takip Başlatıldı | Durak: {TARGET_STOP_SHORT_NAME} ({TARGET_STOP_CODE})\n"
        f"Hatlar: {', '.join(ROUTES)} (14A-2 hariç) | Pencere: {args.window or 'Sürekli'} | Aralık: {args.interval}s | Telegram: {'Açık' if args.notify_telegram else 'Kapalı'}\n"
        + "-" * 80
    )

    while True:
        now = datetime.now()
        if window:
            if in_window(now, window):
                entered_window = True
            elif entered_window:
                print(f"[{now.strftime('%H:%M:%S')}] KBK V2 takip penceresi ({args.window}) tamamlandı; temiz çıkış yapılıyor.")
                return 0
            else:
                time.sleep(min(args.interval, 15))
                continue

        data, ok_count = fetch_all_routes(ROUTES)
        if ok_count > 0:
            got_valid_data = True
            print(f"\n[{now.strftime('%H:%M:%S')}] [Kaynak: SOAP GPS]\n{format_snapshot(data)}")
            alerts = tracker.process(data, now)
            for msg in alerts:
                if args.notify_telegram:
                    send_telegram(token, chat_ids, msg)
                else:
                    print(f"[BİLDİRİM ÖNİZLEME] {msg.replace(chr(10), ' | ')}")

        if args.notify_telegram and not got_valid_data:
            for ht in health_times:
                if ht not in sent_health and now.time() >= ht:
                    sent_health.add(ht)
                    send_telegram(
                        token,
                        chat_ids,
                        f"{BADGE} Küçükbakkalköy ({TARGET_STOP_CODE}) V2 — Şu an İETT SOAP servisinden veri alınamıyor.\n"
                        f"Veri alınır alınmaz bildirimler gönderilecektir.",
                    )

        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
