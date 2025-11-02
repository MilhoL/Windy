# server.py
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ----------------- Helpers -----------------

def to_int(s: str) -> Optional[int]:
    s = (s or "").strip().replace(",", ".")
    if not s:
        return None
    m = re.search(r"-?\d+", s)
    return int(m.group(0)) if m else None

def parse_int_first(s: str) -> Optional[int]:
    if not s:
        return None
    m = re.search(r"-?\d+", s.replace(",", "."))
    return int(m.group(0)) if m else None

def extract_rotate_deg(style: str) -> Optional[float]:
    m = re.search(r"rotate\(([-+]?\d+(?:\.\d+)?)deg\)", style or "")
    return float(m.group(1)) if m else None

def expand_by_colspan(tds) -> List[str]:
    out: List[str] = []
    for td in tds:
        title = ""
        try:
            title_el = td.locator(".sticky-title")
            title = (title_el.nth(0).inner_text().strip()
                     if title_el.count() > 0 else td.inner_text().strip())
        except Exception:
            pass
        try:
            cs = int(td.get_attribute("colspan") or "1")
        except ValueError:
            cs = 1
        out.extend([title] * max(cs, 1))
    return out

def fit_length(lst: List[Any], n: int, fill=None) -> List[Any]:
    if not lst:
        return [fill] * n
    if len(lst) < n:
        lst = lst + [fill] * (n - len(lst))
    return lst[:n]

def clean_text_keep_numbers(s: str) -> str:
    return re.sub(r"[^\d\.\s\-]", " ", s or "").strip()

# --- conversion kt -> km/h ---
KT_TO_KMH = 1.852

def kt_to_kmh(v: Optional[int]) -> Optional[int]:
    """Convertit un entier en kt vers km/h (arrondi à l'entier le plus proche)."""
    if v is None:
        return None
    return int(round(v * KT_TO_KMH))

def convert_list_kt_to_kmh(values: List[Optional[int]]) -> List[Optional[int]]:
    return [kt_to_kmh(v) for v in values]

# ----------------- Scraper détaillé + agrégation -----------------

def scrape_windy_detailed_agg(lat: float, lon: float, zoom: int = 15,
                              headless: bool = True, timeout_ms: int = 25000) -> Dict[str, Any]:
    url = f"https://www.windy.com/{lat:.3f}/{lon:.3f}/wind?{lat:.3f},{lon:.3f},{zoom}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (compatible; WindyScraper/1.3; +https://example.org/bot)"
        )
        page = context.new_page()
        page.goto(url, wait_until="load", timeout=timeout_ms)

        try:
            page.wait_for_selector("table.forecast-table__table", timeout=timeout_ms)
            page.wait_for_selector("tr.tr--hour", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            page.mouse.wheel(0, 2000)
            page.wait_for_selector("tr.tr--hour", timeout=timeout_ms)

        # Légende -> ordre des modèles (ECMWF, GFS, ICON...)
        legend_items = page.locator(".legend .legend-item--windCombined .legend-left")
        models: List[str] = [legend_items.nth(i).inner_text().strip()
                             for i in range(legend_items.count())]

        # Jours + Heures
        row_days = page.locator("tr.tr--days").nth(0)
        row_hours = page.locator("tr.tr--hour").nth(0)
        days_expanded = expand_by_colspan(row_days.locator("td").all()) if row_days else []
        hours = [td.inner_text().strip() for td in row_hours.locator("td").all()]
        ncols = len(hours)

        if not days_expanded or len(days_expanded) < ncols:
            base = days_expanded or [""]
            while len(base) < ncols:
                base.extend(base)
            days_expanded = base[:ncols]

        # Lignes vent combiné
        wind_rows = page.locator("tr.tr--windCombined")
        n_wind_rows = wind_rows.count()
        use_rows = min(n_wind_rows, len(models))

        # --------- Lecture séparée du vent et de la rafale ----------
        def text_nodes_only(page_td) -> str:
            # Texte direct du <td> (exclut <small>, <div>, etc.)
            return page_td.evaluate(
                """(td) => Array.from(td.childNodes)
                      .filter(n => n.nodeType === Node.TEXT_NODE)
                      .map(n => n.textContent)
                      .join(' ')"""
            ) or ""

        def parse_wind_row(row_index: int) -> Tuple[List[Optional[int]],
                                                    List[Optional[int]],
                                                    List[Optional[float]]]:
            tr = wind_rows.nth(row_index)
            tds = tr.locator("td").all()
            wind_vals_kt: List[Optional[int]] = []
            gust_vals_kt: List[Optional[int]] = []
            wind_dir_degs: List[Optional[float]] = []

            for td in tds:
                # direction
                deg = None
                try:
                    divs = td.locator("div")
                    if divs.count() > 0:
                        style = divs.nth(0).get_attribute("style") or ""
                        deg = extract_rotate_deg(style)
                except Exception:
                    pass
                wind_dir_degs.append(deg)

                # rafale dans <small> (kt)
                gust = None
                try:
                    s = td.locator("small")
                    if s.count() > 0:
                        gust = parse_int_first(s.nth(0).inner_text())
                except Exception:
                    pass
                gust_vals_kt.append(gust)

                # vent = texte direct (hors <small>) (kt)
                try:
                    plain = text_nodes_only(td)      # ex: "17   "
                    wind = parse_int_first(plain)
                except Exception:
                    wind = None
                wind_vals_kt.append(wind)

            # Ajuste la longueur et CONVERTIT en km/h
            wind_vals_kt = fit_length(wind_vals_kt, ncols, None)
            gust_vals_kt = fit_length(gust_vals_kt, ncols, None)
            wind_vals_kmh = convert_list_kt_to_kmh(wind_vals_kt)
            gust_vals_kmh = convert_list_kt_to_kmh(gust_vals_kt)

            return (wind_vals_kmh,
                    gust_vals_kmh,
                    fit_length(wind_dir_degs, ncols, None))
        # -------------------------------------------------------------------

        # Séries par modèle (en km/h)
        per_model_series: Dict[str, Dict[str, List[Optional[float]]]] = {}
        for i in range(use_rows):
            model_name = models[i]
            wind_vals_kmh, gust_vals_kmh, dir_vals = parse_wind_row(i)
            per_model_series[model_name] = {
                "wind_kmh": wind_vals_kmh,
                "gust_kmh": gust_vals_kmh,
                "wind_dir_deg": dir_vals,
            }

        # Agrégation par (jour, heure) -> optimistic/pessimistic
        def pick_best(winds: List[Tuple[str, Optional[int], Optional[int], Optional[float]]],
                      want_min: bool):
            # winds: (model, wind_kmh, gust_kmh, dir)
            usable = [(m, w, g, d) for (m, w, g, d) in winds if w is not None]
            if not usable:
                return None
            # tri primaire par vent; secondaire par rafale (min -> rafale plus faible, max -> rafale plus forte)
            if want_min:
                usable.sort(key=lambda x: (x[1], x[2] if x[2] is not None else 10**9))
                chosen = usable[0]
            else:
                usable.sort(key=lambda x: (x[1], -(x[2] if x[2] is not None else -10**9)))
                chosen = usable[-1]
            m, w, g, d = chosen
            return {"model": m, "wind_kmh": w, "gust_kmh": g, "wind_dir_deg": d}

        summaries: List[Dict[str, Any]] = []
        model_names = list(per_model_series.keys())
        for col in range(ncols):
            day = days_expanded[col] if col < len(days_expanded) else ""
            hour = hours[col] if col < len(hours) else ""
            panel: List[Tuple[str, Optional[int], Optional[int], Optional[float]]] = []
            for m in model_names:
                s = per_model_series[m]
                panel.append((m, s["wind_kmh"][col], s["gust_kmh"][col], s["wind_dir_deg"][col]))
            optimistic = pick_best(panel, want_min=True)
            pessimistic = pick_best(panel, want_min=False)
            summaries.append({
                "day_label": day,
                "hour_local": hour,
                "optimistic": optimistic,
                "pessimistic": pessimistic,
            })

        result = {
            "source": url,
            "scraped_at": int(time.time()),
            "columns": ["day_label", "hour_local", "optimistic", "pessimistic"],
            "models_seen": model_names,
            "data": summaries,
        }

        context.close()
        browser.close()
        return result


# ----------------- FastAPI -----------------
app = FastAPI(title="Windy Detailed Unofficial API", version="1.2")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # restreindre en prod
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/forecast_summary")
def forecast_summary(lat: float = Query(...), lon: float = Query(...), zoom: int = 15):
    """Retourne, pour chaque heure, optimistic/pessimistic triés (vent & rafales) en km/h."""
    data = scrape_windy_detailed_agg(lat=lat, lon=lon, zoom=zoom, headless=True)
    return data


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
