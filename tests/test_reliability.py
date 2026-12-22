"""P0 megbízhatósági teszt-öv (BACKEND + ADATELEMZŐ csomag).

Kis, fagyasztott szintetikus fixture-ök; NINCS hálózat és NINCS teljes pipeline.
A tesztek a TÉNYLEGES, tisztán importálható függvényaláírásokra épülnek:

  - src.features.window_dates / compute_features
  - src.build_panel.assign_crop_year / season_days / _parse_number
  - src.predict_live.current_crop_year / season_window
  - src.model.fit_panel_model (wb_deficit look-ahead-mentesség)
  - src.walkforward.band_calibration / v2_features

Futtatás:  .venv/bin/python -m pytest -q
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src import config
from src.build_panel import _parse_number, assign_crop_year, season_days
from src.features import compute_features, window_dates
from src.model import fit_panel_model
from src.predict_live import current_crop_year, season_window
from src.walkforward import band_calibration, v2_features


# --------------------------------------------------------------------------- #
# 1) Fenológiai ablak-dátumok — évhatár-átnyúló logika + tengelyek
# --------------------------------------------------------------------------- #
def test_window_dates_winter_dormancy_spans_year_boundary():
    """Búza téli nyugalom (12,1,2,28,-1): dec (Y-1) – feb (Y)."""
    start, end = window_dates(2004, (12, 1, 2, 28, -1))
    assert start == date(2003, 12, 1)
    assert end == date(2004, 2, 28)  # a záró hónap < kezdő -> +1 naptári év


def test_window_dates_autumn_offset_no_spill():
    """Búza vetés/kelés (10,1,11,15,-1): teljes egészében az előző naptári évben."""
    start, end = window_dates(2004, (10, 1, 11, 15, -1))
    assert start == date(2003, 10, 1)
    assert end == date(2003, 11, 15)  # m2>=m1 -> nincs évhatár-átnyúlás


def test_window_dates_same_calendar_year_corn():
    """Kukorica virágzás (7,1,7,31,0): azonos naptári év, eltolás nélkül."""
    start, end = window_dates(2010, (7, 1, 7, 31, 0))
    assert start == date(2010, 7, 1)
    assert end == date(2010, 7, 31)


def test_window_dates_grain_filling_current_year():
    start, end = window_dates(2004, (5, 1, 6, 20, 0))
    assert (start, end) == (date(2004, 5, 1), date(2004, 6, 20))


# --------------------------------------------------------------------------- #
# 2) Termésév-hozzárendelés — őszi vetés vs kukorica, évhatár, szökőév
# --------------------------------------------------------------------------- #
def _cy(dates: list[str], crop: str) -> list:
    s = assign_crop_year(pd.Series(pd.to_datetime(dates)), crop)
    return [None if pd.isna(v) else int(v) for v in s]


def test_assign_crop_year_wheat_boundary():
    """Búza: hónap>=10 -> Y+1; hónap<=6 -> Y; júl–szept a szezonon kívül (NA)."""
    got = _cy(["2003-10-01", "2003-12-31", "2004-01-01",
               "2004-06-30", "2004-07-01", "2004-09-15"], "wheat")
    assert got == [2004, 2004, 2004, 2004, None, None]


def test_assign_crop_year_corn_same_year():
    """Kukorica: 4<=hónap<=9 -> Y; azon kívül NA (nincs évhatár-átnyúlás)."""
    got = _cy(["2010-03-31", "2010-04-01", "2010-09-30", "2010-10-01"], "corn")
    assert got == [None, 2010, 2010, None]


def test_assign_crop_year_leap_day_wheat():
    """Szökőnap (2004-02-29) a búza-szezonban a tárgyévhez tartozik."""
    assert _cy(["2004-02-29"], "wheat") == [2004]


def test_season_days_positive_and_ordered():
    """A búza (évhatár-átnyúló) szezon hosszabb naptári ablak, mint a kukoricáé."""
    assert season_days("wheat") > 250
    assert season_days("corn") > 150
    # évhatár-átnyúló (okt–jún) hosszabb, mint a naptári éven belüli (ápr–szept)
    assert season_days("wheat") > season_days("corn")


# --------------------------------------------------------------------------- #
# 3) current_crop_year / szezonhatár edge-case
#    (dokumentáltan itt volt szezon eleji összeomlás — külön teszt)
# --------------------------------------------------------------------------- #
def test_current_crop_year_wheat():
    """Búza (évhatáron átnyúló): ősztől a következő év a futó termésév."""
    assert current_crop_year(date(2026, 7, 15), "wheat") == 2026   # nyár: most zárult
    assert current_crop_year(date(2025, 10, 1), "wheat") == 2026   # ősz: már a következő
    assert current_crop_year(date(2026, 1, 15), "wheat") == 2026   # tél: futó szezon


def test_current_crop_year_corn_preseason_does_not_crash():
    """Kukorica jan–márc: a szezon EL SEM kezdődött -> az előző, zárult év a futó.

    Audit-javítás: korábban ez a szezon eleji ág üres időjárással összeomlott.
    """
    assert current_crop_year(date(2026, 1, 15), "corn") == 2025   # szezon előtt
    assert current_crop_year(date(2026, 3, 31), "corn") == 2025   # közvetlen a start előtt
    assert current_crop_year(date(2026, 4, 1), "corn") == 2026    # szezonkezdet
    assert current_crop_year(date(2026, 9, 30), "corn") == 2026   # szezon vége
    assert current_crop_year(date(2026, 12, 1), "corn") == 2026   # utána: a most zárult


def test_season_window_bounds():
    ws, we = season_window(2026, "wheat")
    assert ws == date(2025, 10, 1) and we == date(2026, 6, 30)
    cs, ce = season_window(2026, "corn")
    assert cs == date(2026, 4, 1) and ce == date(2026, 9, 30)


# --------------------------------------------------------------------------- #
# 4) compute_features — hőstressz-ablak, szökőév-fagy kizárás, vízmérleg
# --------------------------------------------------------------------------- #
def _wheat_daily_2004() -> pd.DataFrame:
    """Egy vármegye teljes búza-2004 szezonja (2003-10-01 .. 2004-06-30), konstans
    alapidőjárással; célzott anomáliákkal a hőstressz- és fagy-tesztekhez.

    2004 SZÖKŐÉV -> feb 29. a szezonban van, de a téli ablak (12,1..2,28) kizárja.
    """
    days = pd.date_range("2003-10-01", "2004-06-30", freq="D").date
    df = pd.DataFrame({
        "nuts_id": "HU211",
        "date": days,
        "temperature_2m_mean": 10.0,
        "temperature_2m_max": 15.0,
        "temperature_2m_min": 5.0,
        "precipitation_sum": 1.0,
        "et0_fao_evapotranspiration": 2.0,
        "crop_year": 2004,
    })
    d = df["date"]
    # hőstressz CSAK a szemtelítődés (grain_filling, máj 1 – jún 20) ablakban számít
    df.loc[d == date(2004, 5, 15), "temperature_2m_max"] = 35.0   # BEszámít
    df.loc[d == date(2004, 4, 15), "temperature_2m_max"] = 35.0   # bokrosodás: NEM
    # téli fagynap (Tmin < -15): csak a téli ablakon belül és nem szökőnapon
    df.loc[d == date(2004, 2, 28), "temperature_2m_min"] = -20.0  # BEszámít
    df.loc[d == date(2004, 2, 29), "temperature_2m_min"] = -20.0  # szökőnap: KIZÁRVA
    df.loc[d == date(2004, 3, 15), "temperature_2m_min"] = -20.0  # ablakon kívül: NEM
    return df


def test_compute_features_heat_days_only_in_heat_window():
    feats = compute_features(_wheat_daily_2004(), "wheat")
    assert len(feats) == 1
    r = feats.iloc[0]
    # a máj 15-i tmax=35 az egyetlen hőstressznap a grain_filling ablakban
    assert int(r["heat_days"]) == 1
    # EDD = max(tmax - 30, 0) az ablakban = 35 - 30 = 5
    assert r["edd"] == pytest.approx(5.0)


def test_compute_features_frost_excludes_leap_day():
    """A feb 29-i fagy NEM számít (téli ablak feb 28-án zárul — dokumentált)."""
    feats = compute_features(_wheat_daily_2004(), "wheat")
    r = feats.iloc[0]
    # csak a feb 28. esik a téli nyugalom ablakba; feb 29. és márc 15. nem
    assert int(r["frost_days_winter"]) == 1


def test_compute_features_water_balance_sign_and_total():
    """wb_total = sum(precip - et0); konstans (1-2) mellett = -(napok száma)."""
    daily = _wheat_daily_2004()
    feats = compute_features(daily, "wheat")
    r = feats.iloc[0]
    n_days = len(daily)
    assert r["wb_total"] == pytest.approx(-(n_days))
    assert r["wb_total"] < 0  # aszályos jelleg (et0 > precip)


# --------------------------------------------------------------------------- #
# 5) wb_deficit konvex aszály-tag — a medián a TANÍTÓMINTÁBÓL (look-ahead-mentes)
# --------------------------------------------------------------------------- #
def _panel_for_wb(wb_by_year: dict[int, float]) -> pd.DataFrame:
    """Minimál panel egyetlen vármegyére: yield lineárisan nő, adott wb_total-ok."""
    rows = []
    for i, (year, wb) in enumerate(sorted(wb_by_year.items())):
        rows.append({"nuts_id": "HU211", "crop_year": year,
                     "yield_t_ha": 4.0 + 0.05 * i, "wb_total": wb})
    return pd.DataFrame(rows)


def test_wb_median_comes_from_training_only():
    """A wb_median a tanítómintából számolódik, a tesztév nem szivárog bele."""
    train = _panel_for_wb({2001: 10.0, 2002: 20.0, 2003: 30.0, 2004: 40.0})
    m = fit_panel_model(train, features=["wb_deficit"], trend_degree=1,
                        ridge_alpha=0.0)
    # a négy tanítóértéken (10,20,30,40) a medián 25
    assert m.wb_median["HU211"] == pytest.approx(25.0)

    # egy szélsőségesen nedves tesztév (wb_total=100) NEM módosítja a mediánt,
    # és a konvex deficit-tag rá 0 (min(100-25, 0) = 0)
    test = pd.DataFrame([{"nuts_id": "HU211", "crop_year": 2005,
                          "yield_t_ha": np.nan, "wb_total": 100.0}])
    derived = m._with_derived(test)
    assert derived["wb_deficit"].iloc[0] == pytest.approx(0.0)


def test_wb_deficit_is_concave_negative_side_only():
    """wb_deficit = min(wb_total - medián, 0): hiánynál negatív, többletnél 0.
    (Affin tagok minimuma → KONKÁV a wb-ben; a szezonközi Jensen-korrekció
    ezért felfelé-torzítás ellen véd — matematikai audit 3.1.)"""
    train = _panel_for_wb({2001: 10.0, 2002: 20.0, 2003: 30.0, 2004: 40.0})
    m = fit_panel_model(train, features=["wb_deficit"], trend_degree=1,
                        ridge_alpha=0.0)
    med = m.wb_median["HU211"]  # 25
    dry = pd.DataFrame([{"nuts_id": "HU211", "crop_year": 2006,
                         "yield_t_ha": np.nan, "wb_total": med - 15}])
    wet = pd.DataFrame([{"nuts_id": "HU211", "crop_year": 2007,
                         "yield_t_ha": np.nan, "wb_total": med + 15}])
    assert m._with_derived(dry)["wb_deficit"].iloc[0] == pytest.approx(-15.0)
    assert m._with_derived(wet)["wb_deficit"].iloc[0] == pytest.approx(0.0)


# --------------------------------------------------------------------------- #
# 6) Walk-forward / sáv-kalibráció invariánsai
# --------------------------------------------------------------------------- #
def _synthetic_residuals() -> pd.DataFrame:
    """Fagyasztott, determinisztikus reziduum-tábla több évre, több vármegyére."""
    rng = np.random.default_rng(0)
    counties = ["HU211", "HU212", "HU213", "HU321"]
    years = range(2011, 2026)
    rows = []
    for y in years:
        for c in counties:
            actual = 5.0 + rng.normal(0, 0.5)
            pred = actual - rng.normal(0, 0.4)  # kis hiba
            rows.append({"crop_year": y, "nuts_id": c,
                         "actual": actual, "pred": pred})
    return pd.DataFrame(rows)


def test_band_calibration_invariants():
    calib = band_calibration(_synthetic_residuals())
    # q10 < q90 (a sáv nem fordul meg)
    assert calib["q10"] < calib["q90"]
    # a standardizált q10 negatív, q90 pozitív oldal
    assert calib["q10"] < 0 < calib["q90"]
    # minden szórás szigorúan pozitív
    assert calib["sigma_pooled"] > 0
    assert all(s > 0 for s in calib["sigma_by_county"].values())
    # a lefedettség értelmes tartományban (0,1]
    assert 0.0 < calib["coverage_overall"] <= 1.0
    # évek száma és a >=80%-os évek konzisztensek
    assert calib["n_years"] == 15
    assert 0 <= calib["years_with_ge80_coverage"] <= calib["n_years"]
    lo, hi = calib["year_coverage_ci95"]
    assert 0.0 <= lo <= hi <= 1.0


def test_v2_features_mapping():
    """v2: gdd_* -> gddc_*, heat_days -> edd; warm=True hozzáfűzi a warm_nights-t."""
    v2 = v2_features("corn")
    assert "edd" in v2 and "heat_days" not in v2
    assert all(not f.startswith("gdd_") for f in v2)  # csak gddc_ marad
    assert "warm_nights" not in v2
    assert "warm_nights" in v2_features("corn", warm=True)


def test_v2_features_no_duplicate_warm_nights():
    """Ha a config.model_features MÁR tartalmazza a warm_nights-t (barley),
    a warm=True nem duplikálhatja — a duplikált (kollineáris) oszlop α=0-nál
    szinguláris mátrixot okozna (walk-forward barley-crash gyökéroka)."""
    for crop in config.CROPS:
        feats = v2_features(crop, warm=True)
        assert feats.count("warm_nights") <= 1, f"{crop}: duplikált warm_nights"


def test_fit_panel_model_robust_to_degenerate_weather_column():
    """A megoldó (lstsq) ne hasaljon el, ha egy időjárási oszlop egy foldban
    ~degenerált (majdnem csupa nulla) és nincs ridge (α=0) — ez volt a barley
    warm_nights walk-forward szingularitás oka."""
    rng = np.random.default_rng(1)
    rows = []
    for i, year in enumerate(range(2001, 2013)):
        for c in ("HU211", "HU212", "HU321"):
            rows.append({"nuts_id": c, "crop_year": year,
                         "yield_t_ha": 4.0 + 0.05 * i + rng.normal(0, 0.1),
                         "wb_total": rng.normal(-200, 40),
                         # majdnem csupa nulla oszlop: egyetlen nem-nulla érték
                         "warm_nights": 3.0 if (year == 2003 and c == "HU211")
                         else 0.0})
    train = pd.DataFrame(rows)
    # α=0 (nincs ridge) + degenerált oszlop: solve elhasalna, lstsq nem
    m = fit_panel_model(train, features=["wb_total", "warm_nights"],
                        trend_degree=1, ridge_alpha=0.0)
    assert np.all(np.isfinite(m.beta))


# --------------------------------------------------------------------------- #
# 7) KSH szám-parszolás (tiszta segédfüggvény)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cell,expected", [
    ("5 234", 5234.0),        # szóköz ezres elválasztó
    ("4,5", 4.5),             # tizedesvessző
    ("\xa01 000", 1000.0),    # nem törő szóköz
    ("..", None), ("…", None), ("–", None), ("", None), ("  ", None),
])
def test_parse_number(cell, expected):
    assert _parse_number(cell) == expected


# --------------------------------------------------------------------------- #
# 8) config konzisztencia — nincs duplikált fenológiai kulcs, wb_windows valid
# --------------------------------------------------------------------------- #
def test_wb_windows_reference_existing_phenology():
    for crop, spec in config.CROPS.items():
        for w in spec["wb_windows"]:
            assert w in spec["phenology"], f"{crop}: ismeretlen wb_window {w}"
        assert spec["heat_window"] in spec["phenology"]


# --------------------------------------------------------------------------- #
# 9) HTML-jelentés — szerkezeti füst-teszt
# --------------------------------------------------------------------------- #
def test_report_html_has_three_pages_and_all_crops():
    """A HTML-generátor 3 A4-oldalt ad, mindhárom terménnyel; a Playwright
    (PDF) importja lusta, így böngésző nélkül is fut. Az élő forecast-JSON-okból
    dolgozik (a repóban jelen vannak)."""
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    html = report_html.build_html(fcs, "2026-07-15", "2026-07-15 12:00")
    # két alapoldal + egy szezonközi oldal, ha van futó szezonú termény
    # (szezonon kívül 2 oldal: a kapu 2026 szeptemberében ezen bukott el)
    expected = 2 + (1 if any(fc.get("scenarios") for fc in fcs.values()) else 0)
    assert html.count('<section class="page">') == expected
    for fc in fcs.values():
        assert fc["crop"].capitalize() in html
    # a bizonytalansági sáv a szám mellett (agrárprofesszori elv) és a
    # forgatókönyv-tábla is jelen van
    assert "80%-os sáv" in html
    # a 3. oldal futó szezonban forgatókönyv-tábla, vetési időszakban vetési oldal
    if any(fc.get("season_phase") == "running" for fc in fcs.values()):
        assert "Terményben és forintban" in html
    elif any(fc.get("season_phase") == "sowing" for fc in fcs.values()):
        assert "évi termés" in html and (" között " in html or "Még nincs hozamszám" in html)
        # a rögzített kezdőnapot sem vetésnek, sem termésév-kezdetnek nem nevezzük
        low = html.lower()
        assert "vetés óta" not in low and "vetési időszak" not in low
        assert "termésév kezdete" not in low and "termésév eleje" not in low


# --------------------------------------------------------------------------- #
# 10) Piaci árjegyzések — ár-parszolás, dátumformázás, szanity-kapu
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,expected", [
    ("€209,13", 209.13),      # EU-vesszős
    ("€224.29", 224.29),      # pontos
    ("630", 630.0),           # csupasz
    ("€1.234,56", 1234.56),   # ezres pont + tizedes vessző
    ("€1,234.56", 1234.56),   # ezres vessző + tizedes pont
])
def test_market_price_num_parsing(raw, expected):
    from src.fetch_market_prices import _num
    assert _num(raw) == pytest.approx(expected)


def test_market_period_hu_formatting():
    from src.report_html import _period_hu
    assert _period_hu("2026-07-13 – 2026-07-19") == "júl. 13–19."
    assert _period_hu("2026-06-29 – 2026-07-05") == "jún. 29. – júl. 5."
    assert _period_hu("2026. 05. hó") == "2026. máj."


def test_market_sanity_gate_rejects_out_of_range():
    """A plauzibilis sávon kívüli vagy elavult jegyzés NEM kerülhet a kimenetbe."""
    from datetime import date as _date
    from src.fetch_market_prices import _weekly_item
    rows = [{"price": "€5000", "beginDate": "13/07/2026", "endDate": "19/07/2026"}]
    assert _weekly_item(rows, "teszt", "HU", 80, 600, "EUR/t",
                        _date(2026, 7, 27)) is None  # ár kilóg
    rows = [{"price": "€200", "beginDate": "01/03/2026", "endDate": "07/03/2026"}]
    assert _weekly_item(rows, "teszt", "HU", 80, 600, "EUR/t",
                        _date(2026, 7, 27)) is None  # elavult
    rows = [{"price": "€200", "beginDate": "13/07/2026", "endDate": "19/07/2026"}]
    it = _weekly_item(rows, "teszt", "HU", 80, 600, "EUR/t", _date(2026, 7, 27))
    assert it and it["price"] == 200.0  # friss + plauzibilis: átmegy


def test_market_cereal_regional_fallback_and_rename():
    """2026/27-től a forrás régiós árakat és 'Milling wheat' nevet használ:
    országos átlag híján a régiók átlagát közöljük, a körben jelölve."""
    from datetime import date as _date
    from src.fetch_market_prices import _cereal_item
    wk = {"beginDate": "07/09/2026", "endDate": "13/09/2026"}
    rows = [
        {**wk, "productName": "Milling wheat", "marketName": "Transdanubia", "price": "€200,00"},
        {**wk, "productName": "Milling wheat", "marketName": "Great Plain", "price": "€190,00"},
        # régi név, régi hét: nem keveredhet bele
        {"beginDate": "29/06/2026", "endDate": "05/07/2026",
         "productName": "Breadmaking common wheat", "marketName": "National Average",
         "price": "€170,00"},
    ]
    it = _cereal_item(rows, ("Milling wheat", "Breadmaking common wheat"),
                      "Étkezési búza", 80, 600, _date(2026, 9, 18))
    assert it["price"] == 195.0 and it["scope"] == "hazai, 2 régió átlaga"
    # ha van országos átlag a legfrissebb héten, az nyer
    rows.append({**wk, "productName": "Milling wheat",
                 "marketName": "National Average", "price": "€196,50"})
    it = _cereal_item(rows, ("Milling wheat", "Breadmaking common wheat"),
                      "Étkezési búza", 80, 600, _date(2026, 9, 18))
    assert it["price"] == 196.5 and it["scope"] == "hazai, országos átlag"
    # egyetlen kilógó régiós ár is kizárja a tételt
    rows = [{**wk, "productName": "Feed maize", "marketName": "Transdanubia", "price": "€245"},
            {**wk, "productName": "Feed maize", "marketName": "Great Plain", "price": "€2450"}]
    assert _cereal_item(rows, ("Feed maize",), "Takarmánykukorica", 80, 600,
                        _date(2026, 9, 18)) is None


# --------------------------------------------------------------------------- #
# 11) Forintosítási ár: friss heti ár elsőbbsége, elavulásnál éves tartalék
# --------------------------------------------------------------------------- #
def test_weekly_series_prefers_national_average():
    from src.fetch_market_prices import _weekly_series
    wk = {"beginDate": "07/09/2026", "endDate": "13/09/2026"}
    rows = [{**wk, "productName": "Feed maize", "marketName": "Transdanubia", "price": "€240"},
            {**wk, "productName": "Feed maize", "marketName": "Great Plain", "price": "€250"}]
    assert list(_weekly_series(rows, "productName", ("Feed maize",)).values()) == [245.0]
    rows.append({**wk, "productName": "Feed maize", "marketName": "National Average",
                 "price": "€247"})
    assert list(_weekly_series(rows, "productName", ("Feed maize",)).values()) == [247.0]


def test_load_price_fresh_then_stale_fallback(tmp_path, monkeypatch):
    import json as _json
    from datetime import date as _date, timedelta as _td
    from src import predict_live
    monkeypatch.setattr(config, "WEB_DATA", tmp_path)
    (tmp_path / "prices.json").write_text(_json.dumps(
        {"crops": {"corn": {"latest_year": 2024, "latest_huf_per_t": 69260}}}))
    val = {"fx": {"rate": 363.47, "source": "MNB", "date": "2026-09-18"},
           "crops": {"corn": {"eur_per_t": 240.28, "huf_per_t": 87330, "weeks": 4,
                              "period": "2026-08-17 – 2026-09-13", "basis": "x",
                              "phrase": "2026. szeptemberi termelői áron"}}}
    mp = tmp_path / "market_prices.json"
    mp.write_text(_json.dumps({"updated_at": _date.today().isoformat(), "valuation": val}))
    p = predict_live._load_price("corn")
    assert p["latest_huf_per_t"] == 87330 and "szeptemberi" in p["price_phrase"]
    # 10 napnál régebbi árfájl: vissza az éves átlagárra, és a felirat is azt mondja
    old = (_date.today() - _td(days=30)).isoformat()
    mp.write_text(_json.dumps({"updated_at": old, "valuation": val}))
    p = predict_live._load_price("corn")
    assert p["latest_huf_per_t"] == 69260 and "2024" in p["price_phrase"]
    # olyan termény, amire nincs friss ár: szintén éves tartalék
    mp.write_text(_json.dumps({"updated_at": _date.today().isoformat(),
                               "valuation": {"fx": val["fx"], "crops": {}}}))
    assert predict_live._load_price("corn")["latest_huf_per_t"] == 69260


# --------------------------------------------------------------------------- #
# 12) Hajtóerő-bontás: pontos számtan, nem közelítés; modelltartomány-jelző
# --------------------------------------------------------------------------- #
def _panel_two_counties() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    rows = []
    for c, lvl in (("HU211", 4.0), ("HU331", 5.0)):
        for i, y in enumerate(range(2001, 2016)):
            wb, heat = float(rng.normal(-100, 60)), float(rng.integers(0, 10))
            rows.append({"nuts_id": c, "crop_year": y, "wb_total": wb,
                         "heat_days": heat, "gdd_flowering": float(rng.normal(600, 40)),
                         "yield_t_ha": lvl + 0.05 * i + 0.004 * min(wb + 100, 0)
                                       - 0.05 * heat + float(rng.normal(0, 0.1))})
    return pd.DataFrame(rows)


def test_driver_contributions_sum_exactly_to_weather_part():
    """A tagok összege BITRE a modell időjárási része: becslés − (fixhatás + trend)."""
    from src import drivers
    train = _panel_two_counties()
    feats = ["wb_deficit", "heat_days", "gdd_flowering"]
    m = fit_panel_model(train, features=feats, trend_degree=1, ridge_alpha=5.0)
    now = train[train["crop_year"] == 2015].drop(columns="yield_t_ha")
    contrib = drivers.contributions(m, now)
    k = len(m.counties) + m.trend_degree
    base = m._design(now)[:, :k] @ m.beta[:k]          # fixhatás + trend
    assert np.allclose(contrib.sum(axis=1).to_numpy(), m.predict(now) - base, atol=1e-10)

    areas = pd.Series({"HU211": 100.0, "HU331": 300.0})
    d = drivers.national_drivers(contrib, areas, baseline_nat=5.0, anomaly_pct=-4.0)
    assert {g["key"] for g in d["groups"]} == {"water", "heat", "temp"}
    assert sum(g["pct"] for g in d["groups"]) == pytest.approx(d["weather_total_pct"], abs=0.11)
    assert d["weather_total_pct"] + d["baseline_shift_pct"] == pytest.approx(-4.0, abs=0.11)


def test_envelope_flags_only_out_of_range_features():
    from src import drivers
    train = _panel_two_counties()
    m = fit_panel_model(train, features=["wb_deficit", "heat_days"],
                        trend_degree=1, ridge_alpha=5.0)
    areas = pd.Series({"HU211": 100.0, "HU331": 300.0})
    inside = train[train["crop_year"] == 2010].drop(columns="yield_t_ha")
    # egy tanítóév definíció szerint a tanítóévek tartományán BELÜL van
    assert drivers.envelope_check(m, train, inside, areas) == []
    extreme = inside.assign(heat_days=99.0)                 # soha nem látott hőség
    flagged = drivers.envelope_check(m, train, extreme, areas)
    assert [e["feature"] for e in flagged if e["direction"] == "above"] == ["heat_days"]


# --------------------------------------------------------------------------- #
# 13) Árkontextus: 52 hetes sáv, éves változás, forint — a saját idősorból
# --------------------------------------------------------------------------- #
def test_attach_context_range_yoy_and_huf():
    from datetime import date as _date, timedelta as _td
    from src.fetch_market_prices import _attach_context
    newest = _date(2026, 9, 7)
    # 60 hét: egy éve 100, azóta lineárisan 200-ig emelkedik
    series = {newest - _td(weeks=k): 200.0 - (100.0 * k / 52) for k in range(0, 60)}
    items = [{"label": "x", "freq": "heti", "unit": "EUR/t", "price": 200.0,
              "period": "2026-09-07 – 2026-09-13", "_series": series},
             {"label": "hús", "freq": "heti", "unit": "EUR/100 kg", "price": 170.0,
              "period": "2026-09-07 – 2026-09-13", "_series": {newest: 170.0}}]
    _attach_context(items, {"rate": 360.0})
    a, b = items
    assert "_series" not in a and "_series" not in b        # privát kulcs nem szivárog
    assert a["huf"] == 72000 and a["huf_unit"] == "Ft/t"
    assert b["huf"] == pytest.approx(612.0) and b["huf_unit"] == "Ft/kg"
    assert a["pos52"] == 1.0 and a["hi52"] == 200.0          # az ár az éves csúcson
    assert a["yoy_pct"] == pytest.approx(100.0, abs=0.5)     # egy éve 100 volt
    assert "pos52" not in b and "yoy_pct" not in b           # kevés adat: nincs kontextus


# --------------------------------------------------------------------------- #
# 14) Időjárás-letöltő: 200-as, de nem JSON válasz = átmeneti hiba, újrapróba
# --------------------------------------------------------------------------- #
def test_get_daily_retries_on_non_json_response(monkeypatch):
    from src import fetch_weather

    class _Resp:
        def __init__(self, ok):
            self.status_code, self.headers, self._ok = 200, {}, ok
            self.text = "" if not ok else "{}"
        def raise_for_status(self): pass
        def json(self):
            if not self._ok:
                raise ValueError("Expecting value")
            return {"daily": {"time": ["2026-09-01"], "temperature_2m_max": [25.0]}}

    calls = iter([_Resp(False), _Resp(True)])
    monkeypatch.setattr(fetch_weather.requests, "get", lambda *a, **k: next(calls))
    monkeypatch.setattr(fetch_weather.time, "sleep", lambda s: None)
    df = fetch_weather.get_daily("http://x", {})
    assert len(df) == 1 and df["temperature_2m_max"].iloc[0] == 25.0


def test_envelope_ignores_marginal_exceedance():
    """A rekord hajszálnyi (a történeti terjedelem <5%-a) túllépése NEM szélsőség."""
    from src import drivers
    train = _panel_two_counties()
    m = fit_panel_model(train, features=["wb_deficit", "heat_days"],
                        trend_degree=1, ridge_alpha=5.0)
    areas = pd.Series({"HU211": 100.0, "HU331": 300.0})
    base = train[train["crop_year"] == 2010].drop(columns="yield_t_ha")
    w = base["nuts_id"].map(areas)
    yearly = (train["heat_days"] * train["nuts_id"].map(areas)).groupby(train["crop_year"]).sum() \
        / train["nuts_id"].map(areas).groupby(train["crop_year"]).sum()
    hi, rng_ = float(yearly.max()), float(yearly.max() - yearly.min())
    marginal = base.assign(heat_days=hi + 0.01 * rng_)     # +1%: zaj
    material = base.assign(heat_days=hi + 0.20 * rng_)     # +20%: érdemi
    assert drivers.envelope_check(m, train, marginal, areas) == []
    assert [e["feature"] for e in drivers.envelope_check(m, train, material, areas)] == ["heat_days"]


def test_lead_sentence_is_sign_aware():
    """A 3. oldal vezetőmondata nem égetheti be az 'elmarad / kiesés' szöveget."""
    from src.report_html import lead_sentence
    def fc(a, yoy, gap):
        return {"crop": "búza", "national": {
            "anomaly_pct": a, "yoy_pct": yoy, "predicted_yield_t_ha": 5.5, "prev_year": 2025,
            "value": {"trend_gap_bn_huf": gap, "price_year": 2026,
                      "price_phrase": "2026. októberi termelői áron"}}}
    low, high, flat = lead_sentence(fc(-10, 4, -40)), lead_sentence(fc(8, -5, 30)), lead_sentence(fc(0.4, 1, 2))
    assert "marad el" in low and "kiesést" in low and "javulás" in low
    assert "felett" in high and "többletet" in high and "visszaesés" in high and "kiesés" not in high
    assert "közelében" in flat and "kiesést jelent" not in flat and "marad el" not in flat


# --------------------------------------------------------------------------- #
# 15) Nyelvi őr: az ügyfélnek szóló szövegekben ne legyen idegen/gépi hatású elem
# --------------------------------------------------------------------------- #
def test_report_text_has_no_foreign_or_machine_like_phrases():
    import re as _re
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    html = report_html.build_html(fcs, "2026-09-19", "2026. 09. 19. 06:30")
    text = _re.sub(r"<style.*?</style>", " ", html, flags=_re.S)
    text = _re.sub(r"<[^>]+>", " ", text)
    for banned in ("—",                 # angol hosszú gondolatjel (a magyar: – szóközökkel)
                   "indikatív", "időjárás-informált", "A bar ", " vs", "agrifood adat",
                   "Tavalyhoz", "Trend-alapú", "időjárás-modell", "volumen alapú"):
        assert banned not in text, f"tiltott kifejezés a jelentésben: {banned!r}"


def test_web_texts_use_hungarian_dash_and_no_year_suffix():
    """A webes szövegekben magyar gondolatjel; évszámhoz nem ragasztunk toldalékot
    (2026-os, de 2027-es: a rag évszámonként változik, ezért rag nélküli alak kell)."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "web"
    for name in ("app.js", "tabla.js", "magyarazat.js", "magyarazat.html", "index.html", "tabla.html"):
        src = (root / name).read_text(encoding="utf-8")
        assert "—" not in src, f"angol hosszú gondolatjel: {name}"
        assert "_year}-es" not in src and 'crop_year + "-es' not in src, f"évszám-toldalék: {name}"


def test_filter_regular_keeps_only_self_updating_weekly_quotes():
    """Felügyelet nélküli napi jelentés: csak friss, rendszeres, nem befagyott heti ár."""
    from datetime import date as _date, timedelta as _td
    from src.fetch_market_prices import _filter_regular
    today = _date(2026, 9, 19); w0 = _date(2026, 9, 7)
    weekly = {w0 - _td(weeks=k): 200.0 + k for k in range(10)}
    def mk(label, series, freq="heti"):
        nw = max(series)
        return {"label": label, "freq": freq, "_series": series,
                "period": f"{nw.isoformat()} – {(nw + _td(days=6)).isoformat()}"}
    items = [mk("friss", weekly),
             mk("régi", {k - _td(weeks=5): v for k, v in weekly.items()}),
             mk("rendszertelen", {w0: 1200.0, w0 - _td(weeks=9): 1100.0}),
             mk("befagyott", {w0 - _td(weeks=k): 44.31 for k in range(10)}),
             mk("lemaradt", {k - _td(weeks=1): v for k, v in weekly.items()}),
             mk("havi", {_date(2026, 6, 1): 500.0}, freq="havi")]
    skipped = []
    kept = _filter_regular(items, skipped, today)
    assert [i["label"] for i in kept] == ["friss"]
    # a "lemaradt" friss és rendszeres, de NEM a legfrissebb hétről való: kiesik
    assert skipped == ["régi", "rendszertelen", "befagyott", "havi", "lemaradt"]


def test_history_series_filters_by_crop_year(tmp_path, monkeypatch):
    """Október 1-jén új termésév: az ábra nem keverheti a régi szezon záróértékeit
    az új szezon első napjaival (2026 októberében ezen bukott el a 3. oldal)."""
    import json as _json
    from src import report_html
    monkeypatch.setattr(config, "WEB_DATA", tmp_path)
    h = tmp_path / "history" / "wheat"; h.mkdir(parents=True)
    for day, cy, val in (("2026-09-23", 2026, 5.18), ("2026-09-24", 2026, 5.18), ("2026-10-06", 2027, 5.63)):
        (h / f"{day}.json").write_text(_json.dumps({"crop_year": cy, "national": {"predicted_yield_t_ha": val}}))
    assert [x["pred"] for x in report_html.history_series("wheat", 30)] == [5.18, 5.18, 5.63]
    assert [x["pred"] for x in report_html.history_series("wheat", 30, crop_year=2027)] == [5.63]


# --------------------------------------------------------------------------- #
# 16) Szezonfázis: vetési időszakban nincs hozamszám (hamis pontosság)
# --------------------------------------------------------------------------- #
def test_season_phase_transitions():
    from src.predict_live import season_phase
    assert season_phase("wheat", 2027, date(2026, 10, 6), True, False) == "sowing"
    assert season_phase("wheat", 2027, date(2027, 3, 1), True, False) == "running"
    assert season_phase("wheat", 2027, date(2027, 7, 15), False, False) == "final"
    assert season_phase("corn", 2027, date(2027, 4, 20), True, False) == "sowing"
    assert season_phase("corn", 2027, date(2027, 6, 1), True, False) == "running"
    assert season_phase("rapeseed", 2027, date(2026, 10, 6), False, True) == "trend"


def test_autumn_layout_uses_previous_year_finals_and_no_yield_for_sowing():
    """Ősszel: lezárt 2026-os blokk (a búza/árpa záró pillanatképéből) + induló
    2027-es vetési kártyák hozamszám nélkül; a 3. oldal a vetési oldal."""
    import copy, re as _re
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    if not any(f.get("season_phase") == "sowing" for f in fcs.values()):
        pytest.skip("csak vetési időszakban értelmezhető (élő JSON-okból)")
    prev = [copy.deepcopy(f) for f in fcs.values() if f.get("season_phase") == "sowing"]
    for f in prev:  # egy lezárt előző év szimulálása a friss fájlból
        f["crop_year"] -= 1; f["scenarios"] = None; f["season_phase"] = "final"
    html = report_html.build_html(fcs, "2026-10-06", "2026. 10. 06.", final_prev=prev)
    text = _re.sub(r"<[^>]+>", " ", html)
    assert html.count('<section class="page">') == 3
    assert "évi betakarítás · lezárt szezonok" in text and "évi termés · még nincs hozamszám" in text
    assert (" között " in text or "Még nincs hozamszám" in text)
    # a vetési kártyán nincs "a szokásoshoz" eltérés és nincs forint-kiesés
    sow_part = html.split("évi termés · még nincs hozamszám")[1].split("További termények")[0]
    assert "a szokásoshoz" not in sow_part and "mrd Ft" not in sow_part


# --------------------------------------------------------------------------- #
# 17) Kiírt időjárás: csak eltelt napok; HungaroMet ellenpróba csak hiánytalan állomással
# --------------------------------------------------------------------------- #
def test_observed_cutoff_excludes_forecast_days():
    """2026. okt. 8-án a jelentés 'okt. 1–14.' csapadékot írt 'esett'-ként: a
    7 napos előrejelzés tényként jelent meg. A kiírt időszak legfeljebb tegnapig tart,
    és friss állomási adat esetén annak utolsó napjáig (közös időszak)."""
    from datetime import date as _d
    from src.predict_live import observed_cutoff
    today, known = _d(2026, 10, 8), _d(2026, 10, 14)
    assert observed_cutoff(today, known, None) == _d(2026, 10, 7)
    assert observed_cutoff(today, _d(2026, 6, 30), None) == _d(2026, 6, 30)  # lezárt szezon


def test_station_window_requires_complete_series_and_min_stations():
    from datetime import date as _d, timedelta as _td
    from src.fetch_hungaromet import window_sums
    s, e = _d(2026, 10, 1), _d(2026, 10, 3)
    days = [s + _td(days=i) for i in range(3)]
    series = {1: {d: 1.0 for d in days}, 2: {d: 3.0 for d in days},          # Békés, teljes
              3: {days[0]: 5.0, days[1]: -999.0, days[2]: 5.0},              # Békés, hiányos
              4: {d: 2.0 for d in days}}                                     # Fejér, egyetlen
    county = {1: "Békés", 2: "Békés", 3: "Békés", 4: "Fejér"}
    w = window_sums(series, s, e, county)
    assert w["counties"] == {"Békés": {"mm": 6.0, "n": 2}}   # a hiányos kimarad, Fejér <2 állomás
    assert w["national"] == {"mm": 6.0, "n": 3} and w["days"] == 3   # (3 + 9 + 6) / 3


def test_station_window_must_match_the_displayed_period():
    from datetime import date as _d
    from src.predict_live import station_window
    st = {"windows": {"2026-10-01": {"from": "2026-10-01", "to": "2026-10-07"}}}
    assert station_window(st, _d(2026, 10, 1), _d(2026, 10, 7))["to"] == "2026-10-07"
    assert station_window(st, _d(2026, 10, 1), _d(2026, 10, 6)) is None   # túlnyúlna a kiírt időszakon
    assert station_window(st, _d(2026, 10, 1), _d(2026, 10, 8))["to"] == "2026-10-07"  # saját ablakával
    assert station_window(None, _d(2026, 10, 1), _d(2026, 10, 7)) is None


def test_sowing_page_first_day_has_no_numbers_and_no_crash():
    """A szezon első napján nincs eltelt nap: nem írunk ki csapadékot (előrejelzést
    sem), a lap gondolatjelet mutat és nem áll le."""
    import copy, re as _re
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    sow = [k for k, f in fcs.items() if f.get("season_phase") == "sowing"]
    if not sow:
        pytest.skip("csak vetési időszakban értelmezhető (élő JSON-okból)")
    for k in sow:
        f = copy.deepcopy(fcs[k]); f["national"].pop("sowing", None); f["national"].pop("stations", None)
        for c in f["counties"]:
            c["weather_todate"] = {k2: None for k2 in c["weather_todate"]}
        fcs[k] = f
    html = report_html.build_html(fcs, "2026-10-01", "2026. 10. 01.")
    text = _re.sub(r"<[^>]+>", " ", html)
    assert "Még nincs hozamszám" in text and "nem esett" not in text
    assert "None" not in text


def test_sowing_lead_uses_measured_mm_and_model_only_relative():
    """2026. okt.: a modell (rácspontos ERA5) 48 mm-t adott, az állomások 40 mm-t mértek
    (ápr. 1. óta tartósan +20%). Abszolút "esett" mennyiség csak mérésből szerepel, a
    modellből a sokéves átlaghoz mért arány; a vízmérleg nem lehet "−0 mm"."""
    from src import report_html
    sw = {"since": "2026-10-01", "until": "2026-10-30", "prec_mm": 48.2, "prec_normal_mm": 48.3,
          "prec_pct_of_normal": 100, "wb_mm": -12.7, "wb_normal_mm": -0.5}
    st = {"mm": 40.1, "n": 264, "from": "2026-10-01", "to": "2026-10-29", "model_mm": 47.7,
          "source": "HungaroMet"}
    m = report_html.measured_sentence(st)
    assert "264 állomásán okt. 1. 8:00 – okt. 30. 7:00 között átlagosan 40 mm" in m
    assert report_html.measured_sentence(None) == ""
    assert report_html.wb_vs_normal(sw) == "A vízmérleg a modell szerint 12 mm-rel a sokéves átlag alatt van."
    assert "szintjén" in report_html.wb_vs_normal({"wb_mm": -0.4, "wb_normal_mm": 0.0})
    assert "felett" in report_html.wb_vs_normal({"wb_mm": 5.0, "wb_normal_mm": -3.0})
    fc = {"crop": "búza", "crop_year": 2027, "national": {"sowing": sw, "stations": st},
          "counties": [{"county_name": k, "weather_todate": {"station_prec_mm": 40.0, "gdd_total": 350.0}}
                       for k in report_html.FOCUS]}
    html = report_html.sowing_page([fc], 3, 4, lambda a, b: "", "")
    assert "48 mm csapadék esett" not in html and "−0 mm" not in html
    assert "a csapadék a modell szerint a sokéves átlag 100%-a" in html


def test_observed_cutoff_stops_before_gap_filled_day():
    """Ha az ERA5 archívumból hiányzik egy nap, a kód sokéves átlaggal pótolja; a
    kiírt 'eddig' időszak ennél a napnál korábban véget ér."""
    from datetime import date as _d
    from src.predict_live import observed_cutoff, first_gap_before
    filled = [_d(2026, 10, 3), _d(2026, 10, 20)]
    assert first_gap_before(filled, _d(2026, 10, 14)) == _d(2026, 10, 3)
    assert first_gap_before([_d(2026, 10, 20)], _d(2026, 10, 14)) is None   # a jövőbeli pótlás nem számít
    assert observed_cutoff(_d(2026, 10, 9), _d(2026, 10, 14), _d(2026, 10, 3)) == _d(2026, 10, 2)


def test_running_page_tolerates_missing_weather_values():
    """Futó szezonban sem omolhat össze a 3. oldal, ha nincs kiírható időjárás."""
    import copy
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    corn = copy.deepcopy(fcs["corn"])
    corn["season_phase"] = "running"
    corn["scenarios"] = corn.get("scenarios") or {
        "remaining_days": 30, "national": {"p10": 5.0, "p50": 5.3, "p90": 5.6},
        "counties": {}, "analogs": None, "method": "teszt"}
    for c in corn["counties"]:
        c["weather_todate"] = {k: None for k in c["weather_todate"]}
    fcs["corn"] = corn
    html = report_html.build_html(fcs, "2027-07-01", "2027. 07. 01.")
    assert "None" not in html and "–" in html


def test_last_week_of_season_is_not_called_closed():
    """A szezon utolsó hetében már nincs forgatókönyv (az előrejelzés a végéig ér),
    de még vannak hátralévő napok: a jelentés nem mondhatja, hogy lezárult."""
    import copy
    from src import report_html
    fcs = {c: copy.deepcopy(report_html.load_fc(c)) for c in config.REPORT_CROPS}
    for k, f in fcs.items():
        f.update(scenarios=None, season_phase="final", days_to_season_end=5 if k == "corn" else 0)
        f["national"].pop("actual", None)  # a szezon végén még nincs KSH/EU ráhelyezés
    html = report_html.build_html(fcs, "2026-09-25", "2026. 09. 25.")
    assert "Mindhárom termény szezonja lezárult" not in html
    assert "5 nap van hátra, az előrejelzés lefedi" in html


def test_sowing_page_first_days_without_stats_names_fixed_start():
    """Az első napokban (még nincs national.sowing) a kezdőnapot a configból
    írja ("október 1. óta"), nem üres szöveget."""
    import copy
    from src import report_html
    fcs = {c: report_html.load_fc(c) for c in config.REPORT_CROPS}
    sow = [copy.deepcopy(f) for f in fcs.values() if f.get("season_phase") == "sowing"]
    if not sow:
        pytest.skip("csak vetési időszakban értelmezhető (élő JSON-okból)")
    for f in sow:
        f["national"].pop("sowing", None); f["national"].pop("stations", None)
        for c in f["counties"]:
            for k in ("prec_total_mm", "wb_total_mm", "gdd_total"):
                c["weather_todate"][k] = None
    html = report_html.sowing_page(sow, 3, 4, lambda *a, **k: "", "")
    assert "Még nincs hozamszám" in html and "None" not in html and "– óta" not in html


# --------------------------------------------------------------------------- #
# KSH-tény a lezárt termésévekre (src/ksh_actuals.py)
# --------------------------------------------------------------------------- #
def _ksh_csv(tmp_path, level="megye"):
    """Szintetikus KSH-tábla a 2026. szept. 30-i formátumban ("megye" szintjelölés)."""
    names = [n for n in config.KSH_TO_NUTS3 if n != "Budapest"][:19]
    head = "Területi egység neve;Területi egység szintje;2025;2026"
    lines = ["19.1.2.4. A búza termelése megye és régió szerint;;;", head]
    for title, f in (("Betakarított terület, hektár", lambda i: (1000, 1000)),
                     ("Betakarított összes termés, tonna", lambda i: (5500, 4000 + 10 * i)),
                     ("Termésátlag, kg/hektár", lambda i: (5500, 4000 + 10 * i))):
        lines.append(f"{title};;;")
        lines.append("Budapest;főváros, régió;3 000;2 970")
        for i, n in enumerate(names):
            a, b = f(i)
            lines.append(f"{n};{level};{a:,};{b:,}".replace(",", " "))
        tot = {"Betakarított terület, hektár": "19 000;19 000",
               "Betakarított összes termés, tonna": "104 500;77 710",
               "Termésátlag, kg/hektár": "5 500;4 090"}[title]
        lines.append(f"Ország összesen;ország;{tot}")
    p = tmp_path / "mez0071.csv"
    p.write_bytes("\n".join(lines).encode(config.KSH_ENCODING))
    return p, names


def test_ksh_actuals_parses_new_megye_labels(tmp_path):
    from src import ksh_actuals
    p, names = _ksh_csv(tmp_path)
    years = ksh_actuals.parse_file("wheat", p)
    assert set(years) == {2025, 2026}
    assert years[2026]["national"]["yield_t_ha"] == pytest.approx(4.09)
    assert len(years[2026]["counties"]) == 20  # 19 vármegye + Budapest


def _fc_for_apply():
    rows = [{"nuts_id": "HU211", "county_name": "Fejér", "predicted_yield_t_ha": 5.57,
             "anomaly_pct": -5.0, "low": 5.0, "high": 6.0, "value_bn_huf": 30.0, "trend_gap_bn_huf": -1.0},
            {"nuts_id": "HU212", "county_name": "Komárom-Esztergom", "predicted_yield_t_ha": 5.2,
             "anomaly_pct": -4.0, "low": 4.8, "high": 5.6},
            {"nuts_id": "HU110", "county_name": "Budapest", "predicted_yield_t_ha": None,
             "anomaly_pct": None, "low": None, "high": None}]
    nat = {"predicted_yield_t_ha": 5.18, "pred_low_t_ha": 4.62, "pred_high_t_ha": 5.74,
           "anomaly_pct": -10.0, "trend_t_ha": 5.75, "yoy_pct": -5.8, "prev_year": 2025,
           "prev_year_yield_t_ha": 5.5, "rank_from_worst": 8, "rank_total": 27,
           "official_estimate": {"yield_t_ha": 4.19},
           "value": {"price_huf_per_t": 73000, "area_ha": 1046156, "area_year": 2025,
                     "production_mt": 5.42, "production_value_bn_huf": 395.0,
                     "trend_gap_bn_huf": -44.0, "note": "ár: x; terület: a 2025. évi"}}
    return {"crop": "búza", "crop_year": 2026, "national": nat, "counties": rows}


_KSH_DATA = {"crops": {"wheat": {"table": "19.1.2.4.", "updated": "2026. szeptember 30.", "years": {
    "2026": {"national": {"yield_t_ha": 4.38, "area_ha": 1051848.0, "production_t": 4604299.0},
             "counties": {"HU211": {"yield_t_ha": 3.95, "area_ha": 72641.0, "production_t": 286802.0}}}}}}}


def test_ksh_actuals_replaces_model_with_fact_and_is_idempotent():
    import copy
    from src import ksh_actuals
    fc = _fc_for_apply()
    assert ksh_actuals.apply(fc, _KSH_DATA)
    n = fc["national"]
    assert n["predicted_yield_t_ha"] == 4.38 and n["actual"]["model_yield_t_ha"] == 5.18
    assert n["anomaly_pct"] == pytest.approx(100 * (4.38 - 5.75) / 5.75, abs=0.05)
    assert n["pred_low_t_ha"] is None and "official_estimate" not in n
    assert n["value"]["production_value_bn_huf"] == pytest.approx(4604299 * 73000 / 1e9, abs=0.05)
    assert n["value"]["area_year"] == 2026
    fej, kom, bud = fc["counties"]
    base = 5.57 / 0.95
    assert fej["predicted_yield_t_ha"] == 3.95 and fej["model_yield_t_ha"] == 5.57
    assert fej["anomaly_pct"] == pytest.approx(100 * (3.95 - base) / base, abs=0.05)
    assert fej["low"] is None and fej["value_bn_huf"] == pytest.approx(286802 * 73000 / 1e9, abs=0.05)
    # a KSH-ban hiányzó vármegyénél nem keverünk modellszámot a tények közé
    assert kom["predicted_yield_t_ha"] is None and "KSH" in kom["note"]
    assert bud["predicted_yield_t_ha"] is None and "model_yield_t_ha" not in bud
    snap = copy.deepcopy(fc)
    ksh_actuals.apply(fc, _KSH_DATA)  # ismételt hívás: ugyanaz
    assert fc == snap


def test_ksh_actuals_updates_previous_year_fact_for_new_crop_year():
    from src import ksh_actuals
    fc = _fc_for_apply(); fc["crop_year"] = 2027
    assert not ksh_actuals.apply(fc, _KSH_DATA)  # 2027-re nincs tény
    n = fc["national"]
    assert n["prev_year"] == 2026 and n["prev_year_yield_t_ha"] == 4.38
    assert n["predicted_yield_t_ha"] == 5.18  # a modell száma marad


def test_final_card_shows_ksh_fact_and_model_line():
    from src import ksh_actuals, report_html
    fc = _fc_for_apply()
    ksh_actuals.apply(fc, _KSH_DATA)
    html = report_html.final_card(fc)
    assert "KSH-adat" in html and "4,38" in html and "Modellbecslés" in html
    assert "80%-os sáv" not in html and "EU-becslés" not in html


# --------------------------------------------------------------------------- #
# HungaroMet ellenpróba: ugyanaz az időablak (06 UTC – 06 UTC), helyi időben kiírva
# --------------------------------------------------------------------------- #
def test_station_window_local_time_summer_and_winter():
    from src.report_html import station_window_hu
    assert station_window_hu({"from": "2026-10-01", "to": "2026-10-10"}) == "okt. 1. 8:00 – okt. 11. 8:00"
    # a téli időszámítás (okt. 25.) után 06 UTC = 7:00
    assert station_window_hu({"from": "2026-10-01", "to": "2026-11-09"}) == "okt. 1. 8:00 – nov. 10. 7:00"


def test_window_sums_adds_model_on_same_station_sample():
    from datetime import date
    from src.fetch_hungaromet import window_sums
    s = {1: {date(2026, 10, 1): 2.0, date(2026, 10, 2): 3.0},
         2: {date(2026, 10, 1): 1.0, date(2026, 10, 2): 1.0},
         3: {date(2026, 10, 1): 0.0, date(2026, 10, 2): 0.0}}
    county = {1: "Békés", 2: "Békés", 3: "Zala"}
    w = window_sums(s, date(2026, 10, 1), date(2026, 10, 2), county, {"Békés": 4.0, "Zala": 1.0})
    assert w["national"] == {"mm": 2.3, "n": 3}
    # országos modellérték: állomásonként a saját megye modellértéke (4, 4, 1)
    assert w["model"]["national"] == 3.0 and w["model"]["counties"] == {"Békés": 4.0}
    assert "model" not in window_sums(s, date(2026, 10, 1), date(2026, 10, 2), county)


def test_period_single_day_and_range():
    from src.report_html import _period_hu
    assert _period_hu("2026-10-01 – 2026-10-01") == "okt. 1."
    assert _period_hu("2026-10-01 – 2026-10-11") == "okt. 1–11."
    assert _period_hu("2026-10-28 – 2026-11-03") == "okt. 28. – nov. 3."


def test_between_wording_single_day():
    from src.report_html import _between
    assert _between("okt. 1–10.") == "Okt. 1–10. között"
    assert _between("okt. 1.") == "Okt. 1. napján"
    assert _between("okt. 28. – nov. 3.") == "Okt. 28. – nov. 3. között"


def test_closed_season_without_ksh_uses_eu_estimate_no_county_numbers():
    import copy
    from src import ksh_actuals
    fc = _fc_for_apply(); fc["season_phase"] = "final"
    fc["national"]["official_estimate"] = {"year": 2026, "yield_t_ha": 3.36, "production_kt": 2013.2,
                                           "area_kha": 599.2, "as_of": __import__("datetime").date.today().isoformat()}
    assert ksh_actuals.apply(fc, {"crops": {}})
    n = fc["national"]
    assert n["predicted_yield_t_ha"] == 3.36 and n["actual"]["source"] == "EU"
    assert n["actual"]["model_yield_t_ha"] == 5.18 and n["pred_low_t_ha"] is None
    assert n["value"]["production_value_bn_huf"] == pytest.approx(2013200 * 73000 / 1e9, abs=0.05)
    assert all(c["predicted_yield_t_ha"] is None for c in fc["counties"])  # nincs megyei bontás
    snap = copy.deepcopy(fc); ksh_actuals.apply(fc, {"crops": {}}); assert fc == snap
    # később megjelenik a KSH: az átáll rá, a modellszám megmarad
    assert ksh_actuals.apply(fc, _KSH_DATA)
    assert fc["national"]["actual"]["source"] == "KSH" and fc["national"]["predicted_yield_t_ha"] == 4.38
    assert fc["national"]["actual"]["model_yield_t_ha"] == 5.18
    assert fc["counties"][0]["predicted_yield_t_ha"] == 3.95


def test_running_season_never_uses_eu_estimate():
    from src import ksh_actuals
    fc = _fc_for_apply(); fc["season_phase"] = "running"
    fc["national"]["official_estimate"] = {"year": 2026, "yield_t_ha": 3.36,
                                           "as_of": __import__("datetime").date.today().isoformat()}
    assert not ksh_actuals.apply(fc, {"crops": {}})
    assert fc["national"]["predicted_yield_t_ha"] == 5.18


def test_stale_eu_estimate_is_not_used_as_headline(monkeypatch):
    from src import ksh_actuals
    monkeypatch.setattr(ksh_actuals, "_eu_estimate", lambda crop: None)
    fc = _fc_for_apply(); fc["season_phase"] = "final"; fc["days_to_season_end"] = 0
    fc["national"]["official_estimate"] = {"year": 2026, "yield_t_ha": 3.36, "as_of": "2026-01-01"}
    assert not ksh_actuals.apply(fc, {"crops": {}})
    assert fc["national"]["predicted_yield_t_ha"] == 5.18


def test_price_phrase_names_exact_period():
    """Az ár felirata a tényleges árperiódust mondja, nem egy részben fedő hónapot."""
    from datetime import date as _date
    from src.fetch_market_prices import _period_phrase
    assert (_period_phrase(_date(2026, 9, 14), _date(2026, 10, 11))
            == "a 2026. szept. 14. és okt. 11. közötti termelői átlagáron")
    assert (_period_phrase(_date(2026, 12, 21), _date(2027, 1, 17))
            == "a 2026. dec. 21. és 2027. jan. 17. közötti termelői átlagáron")


def test_official_letoltesi_hiba_nem_torli_a_becslest():
    """Heti ellenőr 2026-11-07: a cereal végpont 404-e után a búza és a kukorica
    EU-becslése kiesett a fájlból, a kukorica lezárt szezonjában a modell lett a
    főszám. Letöltési hibánál az utolsó sikeres érték marad (legfeljebb 45 napig)."""
    from datetime import date
    from src.fetch_market_prices import merge_official
    today = date(2026, 11, 7)
    old = {"corn": {"year": 2026, "yield_t_ha": 3.36, "as_of": "2026-11-04"},
           "wheat": {"year": 2026, "yield_t_ha": 4.19, "as_of": "2026-09-01"}}
    fresh = {"sunflower": {"year": 2026, "yield_t_ha": 1.91}}
    out = merge_official(fresh, ["corn", "wheat"], today, last=lambda c, t: old.get(c))
    assert out["corn"]["yield_t_ha"] == 3.36 and out["corn"]["as_of"] == "2026-11-04"
    assert "wheat" not in out  # 67 napos: túl régi
    assert out["sunflower"]["as_of"] == "2026-11-07"
    # sikeres letöltésből hiányzó termény nem jön vissza a régiből
    assert "corn" not in merge_official(fresh, [], today, last=lambda c, t: old.get(c))


def test_eu_becsles_kora_termenyenkent(tmp_path, monkeypatch):
    import json
    from datetime import date, timedelta
    from src import config, ksh_actuals
    old = (date.today() - timedelta(days=60)).isoformat()
    (tmp_path / "official_estimates.json").write_text(json.dumps({
        "updated_at": date.today().isoformat(),
        "crops": {"corn": {"year": 2026, "yield_t_ha": 3.36, "as_of": old}}}), encoding="utf-8")
    monkeypatch.setattr(config, "WEB_DATA", tmp_path)
    assert ksh_actuals._eu_estimate("corn") is None


def test_ar_felirat_termenyenkenti_periodussal():
    from src.report_html import prices_phrase
    a = {"price_phrase": "a 2026. okt. 5. és nov. 1. közötti termelői átlagáron"}
    b = {"price_phrase": "a 2026. szept. 28. és okt. 25. közötti termelői átlagáron"}
    fs = [{"crop": "búza", "national": {"value": a}}, {"crop": "kukorica", "national": {"value": a}},
          {"crop": "őszi árpa", "national": {"value": b}}]
    assert prices_phrase(fs, "x") == ("Búza és kukorica a 2026. okt. 5. és nov. 1. közötti termelői "
                                      "átlagáron, őszi árpa a 2026. szept. 28. és okt. 25. közötti "
                                      "termelői átlagáron")
    assert prices_phrase(fs[:2], "x") == "A 2026. okt. 5. és nov. 1. közötti termelői átlagáron"
