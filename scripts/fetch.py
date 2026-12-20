#!/usr/bin/env python3
"""
Aggregates fuel-station price data from the public APIs of Spain, France and
Andorra into a single canonical JSON shape, written to the repo root as
`stations-{es,fr,ad}.json`. Designed to run on a GitHub Actions cron every
6 hours; jsDelivr serves the resulting files to the Fuelo mobile app, so the
app makes one fast CDN request per country instead of hitting three different
government APIs from every device.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent.parent
BRAND_TYPOS: dict[str, str] = {
    k: v
    for k, v in json.loads((ROOT / "brand-typos.json").read_text(encoding="utf-8")).items()
    if not k.startswith("_")
}

# Browser-like UA — some endpoints (notably Spain's Ministry) appear to drop
# connections from obvious bot agents. The +URL stays so server admins can
# trace the traffic.
UA = (
    "Mozilla/5.0 (compatible; fuelo-data/1.0; +https://github.com/getFuelo/fuelo-data)"
)
# (connect, read). A short connect timeout: when a host refuses us (the
# Ministry drops non-EU IPs since Dec 2026) waiting two minutes per retry
# only burns runner time.
TIMEOUT = (20, 120)


def make_session() -> requests.Session:
    """Session with sensible retries: 4 attempts, exponential backoff, retries on
    connection errors and 5xx responses. The Spain endpoint occasionally resets
    the TCP connection — once usually works after a short wait."""
    s = requests.Session()
    retries = Retry(
        total=4,
        connect=4,
        read=4,
        status=4,
        backoff_factor=2.0,  # 2s, 4s, 8s, 16s
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=4, pool_maxsize=4)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update({"User-Agent": UA})
    return s


SESSION = make_session()


# ── Helpers ───────────────────────────────────────────────────────────────────

def parse_decimal_es(s: Any) -> float | None:
    """Spanish Ministry uses comma-decimal floats stored as strings."""
    if not s:
        return None
    try:
        v = float(str(s).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if v == v and v != float("inf") and v != float("-inf") else None


def canonicalize_brand(raw: str) -> str:
    """Exact uppercase lookup against BRAND_TYPOS. Unknown brands pass through."""
    trimmed = (raw or "").strip()
    if not trimmed:
        return ""
    upper = trimmed.upper()
    return BRAND_TYPOS.get(upper, trimmed)


def prices_dict(items: dict[str, float | None]) -> dict[str, float]:
    """Drop None entries so the wire format stays compact."""
    return {k: v for k, v in items.items() if v is not None}


# ── Source dates ─────────────────────────────────────────────────────────────
# Every station carries `sourceUpdatedAt` (ISO 8601, UTC): when the official
# source published the snapshot it comes from. Spain's reuse terms (Ley
# 37/2007, art. 8) require citing the date of the last update, and the app's
# freshness label must describe the data, not the download. It lives on each
# station (identical within a file) so it can never drift from the prices the
# CDN serves; gzip absorbs the repetition (~2-3 %), and older apps ignore the
# unknown field.

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_source_date(stations: list[dict[str, Any]], when: datetime) -> list[dict[str, Any]]:
    value = iso_utc(when)
    for station in stations:
        station["sourceUpdatedAt"] = value
    return stations


def parse_es_fecha(value: Any) -> datetime | None:
    """The Ministry's dataset-level "Fecha", e.g. "10/10/2026 9:13:41", is
    Spanish local time."""
    try:
        return datetime.strptime(str(value).strip(), "%d/%m/%Y %H:%M:%S").replace(
            tzinfo=ZoneInfo("Europe/Madrid")
        )
    except (TypeError, ValueError):
        return None


# ── Spain (Ministerio para la Transición Ecológica) ──────────────────────────

ES_URL = (
    # Current endpoint published in the Ministry's API catalogue. The old
    # sedeaplicaciones.minetur.gob.es host intermittently resets connections.
    "https://energia.serviciosmin.gob.es"
    "/ServiciosRESTCarburantes/PreciosCarburantes/EstacionesTerrestres/"
)


def get_es_payload() -> Any:
    """Since Dec 2026 the Ministry only accepts connections from EU IPs, and
    GitHub's runners are in the US. When ES_RELAY_URL is set we go through the
    relay on our n8n server (Helsinki), which returns the Ministry response
    untouched; the direct call stays as a fallback for local runs."""
    relay = os.environ.get("ES_RELAY_URL")
    if relay:
        try:
            res = SESSION.get(
                relay,
                timeout=TIMEOUT,
                headers={"x-relay-token": os.environ.get("ES_RELAY_TOKEN", "")},
            )
            res.raise_for_status()
            return res.json()
        except (requests.RequestException, ValueError) as e:
            print(f"[es] relay failed ({e}); trying the Ministry directly", file=sys.stderr)
    res = SESSION.get(ES_URL, timeout=TIMEOUT)
    res.raise_for_status()
    return res.json()


def fetch_es() -> list[dict[str, Any]]:
    t = time.time()
    payload = get_es_payload()
    raw = payload.get("ListaEESSPrecio") if isinstance(payload, dict) else None
    if not isinstance(raw, list) or not raw:
        raise ValueError("Spain API returned no station list; preserving previous snapshot")
    out: list[dict[str, Any]] = []
    for r in raw:
        lat = parse_decimal_es(r.get("Latitud"))
        lng = parse_decimal_es(r.get("Longitud (WGS84)"))
        if lat is None or lng is None:
            continue
        out.append(
            {
                "id": f"ES-{r.get('IDEESS') or f'{lat},{lng}'}",
                "country": "ES",
                "brand": canonicalize_brand(r.get("Rótulo") or "Sin marca"),
                "address": (r.get("Dirección") or "").strip(),
                "city": (r.get("Localidad") or "").strip(),
                "province": (r.get("Provincia") or "").strip(),
                "schedule": (r.get("Horario") or "").strip(),
                "lat": lat,
                "lng": lng,
                "prices": prices_dict(
                    {
                        "diesel": parse_decimal_es(r.get("Precio Gasoleo A")),
                        "dieselPremium": parse_decimal_es(r.get("Precio Gasoleo Premium")),
                        "gasoline95": parse_decimal_es(r.get("Precio Gasolina 95 E5")),
                        "gasoline98": parse_decimal_es(r.get("Precio Gasolina 98 E5")),
                        "lpg": parse_decimal_es(r.get("Precio Gases licuados del petróleo")),
                    }
                ),
            }
        )
    if not out:
        raise ValueError("Spain API returned no valid stations; preserving previous snapshot")
    published = parse_es_fecha(payload.get("Fecha"))
    if published is None:
        print("[es] no usable 'Fecha' in the response; using the fetch time", file=sys.stderr)
    stamp_source_date(out, published or now_utc())
    print(f"[es] {len(out):,} stations in {time.time() - t:.1f}s")
    return out


# ── France (data.economie.gouv.fr) ───────────────────────────────────────────

FR_URL = (
    "https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/"
    "prix-des-carburants-en-france-flux-instantane-v2/exports/json"
)
# Dataset metadata: `data_processed` is when the portal last refreshed it.
FR_META_URL = (
    "https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/"
    "prix-des-carburants-en-france-flux-instantane-v2"
)


def fr_processed_at() -> datetime | None:
    try:
        res = SESSION.get(FR_META_URL, timeout=TIMEOUT, headers={"Accept": "application/json"})
        res.raise_for_status()
        value = res.json()["metas"]["default"]["data_processed"]
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else None
    except Exception:  # noqa: BLE001 - metadata is best effort; fall back to fetch time
        return None


def fetch_fr() -> list[dict[str, Any]]:
    t = time.time()
    res = SESSION.get(FR_URL, timeout=TIMEOUT, headers={"Accept": "application/json"})
    res.raise_for_status()
    arr = res.json()
    out: list[dict[str, Any]] = []
    for r in arr:
        geom = r.get("geom") or {}
        lat = geom.get("lat")
        lng = geom.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
            continue
        city = (r.get("ville") or "").strip()
        brand = city or "Station"
        # SP95 phased out for E10 — surface E10 as gasoline95 when SP95 missing.
        sp95 = r.get("sp95_prix")
        e10 = r.get("e10_prix")
        gas95 = sp95 if sp95 is not None else (e10 if e10 is not None else None)
        out.append(
            {
                "id": f"FR-{r.get('id') or f'{lat},{lng}'}",
                "country": "FR",
                "brand": brand,
                "address": (r.get("adresse") or "").strip(),
                "city": city,
                "province": (r.get("cp") or "")[:2],
                "schedule": "",
                "lat": float(lat),
                "lng": float(lng),
                "prices": prices_dict(
                    {
                        "diesel": r.get("gazole_prix"),
                        "gasoline95": gas95,
                        "gasoline98": r.get("sp98_prix"),
                        "lpg": r.get("gplc_prix"),
                    }
                ),
            }
        )
    processed = fr_processed_at()
    if processed is None:
        print("[fr] no dataset processing date; using the fetch time", file=sys.stderr)
    stamp_source_date(out, processed or now_utc())
    print(f"[fr] {len(out):,} stations in {time.time() - t:.1f}s")
    return out


# ── Andorra (sig.govern.ad ArcGIS FeatureServer) ─────────────────────────────

AD_URL = (
    "https://sig.govern.ad/server/rest/services/CARBURANTS/CARBURANTS/FeatureServer/1/query"
    "?where=1%3D1&outFields=*&f=geojson&returnGeometry=true&outSR=4326"
)

AD_FUEL_MAP = {
    "Gasoil de locomoció": "diesel",
    "Gasoil de locomoció millorat": "dieselPremium",
    "Gasolina sense plom 95 octans": "gasoline95",
    "Gasolina sense plom 98 octans": "gasoline98",
    "GLP": "lpg",
}


def _polygon_centroid(geom: dict[str, Any]) -> tuple[float, float] | None:
    typ = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return None
    if typ == "Polygon":
        ring = coords[0]
    elif typ == "MultiPolygon":
        ring = coords[0][0] if coords and coords[0] else []
    else:
        return None
    sx = sy = 0.0
    n = 0
    for pt in ring:
        if isinstance(pt, list) and len(pt) >= 2:
            sx += pt[0]
            sy += pt[1]
            n += 1
    if n == 0:
        return None
    return sy / n, sx / n  # (lat, lng)


def _title_case(s: str) -> str:
    words = [w for w in s.split() if w]
    out = []
    for w in words:
        out.append(w.upper() if len(w) <= 2 else w[0].upper() + w[1:].lower())
    return " ".join(out)


def fetch_ad() -> list[dict[str, Any]]:
    t = time.time()
    res = SESSION.get(AD_URL, timeout=TIMEOUT)
    res.raise_for_status()
    features = res.json().get("features", []) or []

    # Aggregate by CESI station id, taking the latest price per fuel (max DataFi).
    by_cesi: dict[str, dict[str, Any]] = {}
    for f in features:
        p = f.get("properties") or {}
        cesi = p.get("CESI")
        preu = p.get("PREU")
        if not cesi or preu is None:
            continue
        fuel = AD_FUEL_MAP.get(p.get("Tipus_carburant") or "")
        if not fuel:
            continue
        centroid = _polygon_centroid(f.get("geometry") or {})
        if not centroid:
            continue
        lat, lng = centroid
        acc = by_cesi.get(cesi)
        if not acc:
            acc = {
                "id": cesi,
                "name": (p.get("NOM") or "").strip(),
                "parish": (p.get("Parroquia") or "").strip(),
                "brand_raw": (p.get("Marca_importador") or "").strip() or (p.get("NOM") or "").strip(),
                "lat": lat,
                "lng": lng,
                "prices_by_fuel": {},  # fuel -> (price, dataFi)
            }
            by_cesi[cesi] = acc
        prev = acc["prices_by_fuel"].get(fuel)
        cur_dt = p.get("DataFi") or 0
        if not prev or cur_dt > prev[1]:
            acc["prices_by_fuel"][fuel] = (preu, cur_dt)

    out: list[dict[str, Any]] = []
    for acc in by_cesi.values():
        brand = canonicalize_brand(acc["brand_raw"]) or _title_case(acc["brand_raw"])
        prices = {fuel: price for fuel, (price, _) in acc["prices_by_fuel"].items()}
        out.append(
            {
                "id": f"AD-{acc['id']}",
                "country": "AD",
                "brand": brand,
                "address": "",
                "city": acc["name"],
                "province": acc["parish"],
                "schedule": "",
                "lat": acc["lat"],
                "lng": acc["lng"],
                "prices": prices,
            }
        )
    # The Govern's live service has no snapshot timestamp: the read is the snapshot.
    stamp_source_date(out, now_utc())
    print(f"[ad] {len(out):,} stations in {time.time() - t:.1f}s")
    return out


# ── Portugal (DGEG precoscombustiveis) ───────────────────────────────────────

PT_URL = "https://precoscombustiveis.dgeg.gov.pt/api/PrecoComb/PesquisarPostos"
PT_PAGE = 1000

# Map DGEG fuel names → our keys. One value per key per station; the tuple's
# second element is a priority (lower wins) so the standard grade beats the
# "especial" fallback when both exist. Road fuels only — colorido (agricultural),
# heating oil, biodiesel, 2-stroke mix and CNG/LNG are intentionally excluded.
PT_FUEL_MAP = {
    "Gasóleo simples": ("diesel", 0),
    "Gasóleo especial": ("dieselPremium", 0),
    "Gasolina simples 95": ("gasoline95", 0),
    "Gasolina especial 95": ("gasoline95", 1),
    "Gasolina 98": ("gasoline98", 0),
    "Gasolina especial 98": ("gasoline98", 1),
    "GPL Auto": ("lpg", 0),
}


def parse_price_pt(s: Any) -> float | None:
    """DGEG prices look like '1,749 €' or '0,810 €/litro' — comma decimal."""
    if not s:
        return None
    txt = str(s).split("€")[0].strip().replace(",", ".")
    try:
        v = float(txt)
    except (TypeError, ValueError):
        return None
    return v if v == v and 0 < v < 100 else None


def fetch_pt() -> list[dict[str, Any]]:
    t = time.time()
    # PesquisarPostos returns one row per (station, fuel), price-sorted and
    # paginated, so we page through everything and aggregate by station Id.
    by_id: dict[Any, dict[str, Any]] = {}
    n = 1
    while True:
        res = SESSION.get(
            PT_URL, params={"pagina": n, "qtdPorPagina": PT_PAGE}, timeout=TIMEOUT
        )
        res.raise_for_status()
        arr = res.json().get("resultado") or []
        if not arr:
            break
        for r in arr:
            mapped = PT_FUEL_MAP.get(r.get("Combustivel"))
            if not mapped:
                continue
            price = parse_price_pt(r.get("Preco"))
            if price is None:
                continue
            lat = r.get("Latitude")
            lng = r.get("Longitude")
            if (
                not isinstance(lat, (int, float))
                or not isinstance(lng, (int, float))
                or (lat == 0 and lng == 0)
            ):
                continue
            key, prio = mapped
            sid = r.get("Id")
            acc = by_id.get(sid)
            if not acc:
                acc = {
                    "id": sid,
                    "lat": float(lat),
                    "lng": float(lng),
                    "brand_raw": (r.get("Marca") or "").strip(),
                    "address": (r.get("Morada") or "").strip(),
                    "city": (r.get("Localidade") or r.get("Municipio") or "").strip(),
                    "province": (r.get("Distrito") or "").strip(),
                    "prices": {},  # key -> (price, prio)
                }
                by_id[sid] = acc
            prev = acc["prices"].get(key)
            if prev is None or prio < prev[1]:
                acc["prices"][key] = (price, prio)
        if len(arr) < PT_PAGE:
            break
        n += 1
        if n > 60:  # safety stop
            break

    out: list[dict[str, Any]] = []
    for acc in by_id.values():
        prices = {k: p for k, (p, _) in acc["prices"].items()}
        if not prices:
            continue
        out.append(
            {
                "id": f"PT-{acc['id']}",
                "country": "PT",
                "brand": canonicalize_brand(acc["brand_raw"]) or "Sin marca",
                "address": acc["address"],
                "city": acc["city"],
                "province": acc["province"],
                "schedule": "",
                "lat": acc["lat"],
                "lng": acc["lng"],
                "prices": prices,
            }
        )
    # DGEG's search API has no snapshot timestamp: the read is the snapshot.
    stamp_source_date(out, now_utc())
    print(f"[pt] {len(out):,} stations in {time.time() - t:.1f}s")
    return out


# ── Output ───────────────────────────────────────────────────────────────────

def write(country: str, stations: list[dict[str, Any]]) -> None:
    path = ROOT / f"stations-{country}.json"
    # Compact JSON (no indentation) keeps the CDN payload small. The file is
    # read by the mobile app, never by a human.
    path.write_text(
        json.dumps(stations, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = path.stat().st_size / 1024
    print(f"      -> {path.name} ({size_kb:,.0f} KB)")


FETCHERS = {"es": fetch_es, "fr": fetch_fr, "ad": fetch_ad, "pt": fetch_pt}


def main() -> int:
    """CLI: `python scripts/fetch.py [country ...]`. With no args, runs all
    three (useful for local validation). With args, runs only the requested
    countries — used by the per-country GitHub Actions matrix jobs so each
    country has its own visibility, retry, and pass/fail status."""
    countries = [c.lower() for c in sys.argv[1:]] or list(FETCHERS.keys())
    failures: list[str] = []
    for country in countries:
        fetcher = FETCHERS.get(country)
        if not fetcher:
            print(f"[{country}] unknown country (expected one of {list(FETCHERS)})", file=sys.stderr)
            failures.append(country)
            continue
        try:
            write(country, fetcher())
        except Exception as e:  # noqa: BLE001
            print(f"[{country}] FAILED: {e}", file=sys.stderr)
            failures.append(country)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
