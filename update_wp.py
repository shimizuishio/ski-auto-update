import os
import re
import json
import time
import asyncio
from html import escape
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse, quote
import requests
from playwright.async_api import async_playwright

# ==========================================
# 設定（有料枠・フル高速化版）
# ==========================================
TARGET_POST_ID = 4135
RESORTS_FILE = "resorts.json"
METEO_BATCH_SIZE = 50    # Open-Meteoの1回あたりの取得件数
GEMINI_BATCH_SIZE = 3    # Geminiで1回にまとめて解析する件数
FAST_MAX_WORKERS = 16    # 通常HTTP取得の並列数
PW_CONCURRENCY = 6       # Playwrightの同時タブ数（GitHub Actions向け最適値）
GEMINI_MAX_WORKERS = 8   # Gemini APIの並列リクエスト数（有料枠向け）

WP_URL = os.environ["WP_URL"].rstrip("/")
WP_USER = os.environ["WP_USER"]
WP_APP_PASSWORD = os.environ["WP_APP_PASSWORD"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

JST = timezone(timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]
SNOW_KEYWORDS = ("積雪", "リフト", "滑走", "運行", "営業", "cm", "コース")

HIGH_PRIORITY_KW = (
    "積雪", "ゲレンデ情報", "ゲレンデ状況", "運行状況", "リフト運行",
    "コース状況", "滑走状況", "本日のゲレンデ", "営業状況",
    "lift-status", "lift_status", "snow-report", "snow_report",
    "gelande", "condition", "status", "coursemap",
)
MID_PRIORITY_KW = ("コース", "リフト", "運行", "滑走", "course", "lift", "slope", "report")
EXCLUDE_KW = (
    "料金", "チケット", "リフト券", "アクセス", "宿泊", "ホテル", "レストラン",
    "レンタル", "スクール", "採用", "求人", "お問い合わせ", "プライバシー",
    "ticket", "price", "access", "hotel", "rental", "school", "contact", "news", "event",
)
EXCLUDE_EXT = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".zip")


def log(msg):
    print(msg, flush=True)


def load_resorts():
    with open(RESORTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def wmo_to_icon(code):
    """WMO天気コードを絵文字アイコンに変換"""
    if code is None:
        return "☁️"
    if code == 0:
        return "☀️"
    if code in (1, 2):
        return "⛅"
    if code == 3:
        return "☁️"
    if code in (45, 48):
        return "🌫️"
    if code in (71, 73, 75, 77, 85, 86):
        return "❄️"
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return "🌧️"
    if code in (95, 96, 99):
        return "⛈️"
    return "☁️"


def get_available_gemini_model():
    """高速・低コストなGemini Flashモデルを優先選択"""
    preferred = [
        "models/gemini-2.0-flash",
        "models/gemini-2.0-flash-lite",
        "models/gemini-1.5-flash",
        "models/gemini-1.5-flash-latest",
    ]
    try:
        res = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}",
            timeout=20,
        )
        res.raise_for_status()
        models = res.json().get("models", [])
        available = {
            m["name"]
            for m in models
            if "generateContent" in m.get("supportedGenerationMethods", [])
        }
        for p in preferred:
            if p in available:
                log(f"Selected Gemini model: {p}")
                return p
        stable_flash = [
            name for name in sorted(available)
            if "flash" in name.lower()
            and not any(x in name.lower() for x in ["preview", "exp", "omni", "thinking"])
        ]
        if stable_flash:
            log(f"Selected Gemini model: {stable_flash[-1]}")
            return stable_flash[-1]
    except Exception as e:
        log(f"Model list error: {e}")
    return "models/gemini-2.0-flash"


def get_all_open_meteo(resorts):
    """50スキー場ずつまとめてOpen-Meteoから気象データ（気温・体感・風速・雨量・推定積雪・7日間予報）を取得"""
    now_str = datetime.now(JST).strftime("%Y-%m-%dT%H:00")
    all_results = []
    empty_weather = {
        "snow_24h": "取得不可",
        "snow_24h_num": 0.0,
        "temp": "取得不可",
        "temp_num": None,
        "apparent_temp_num": None,
        "wind_speed_num": None,
        "rain_24h_num": 0.0,
        "est_snow_depth_cm": 0,
        "weekly": [],
    }

    for i in range(0, len(resorts), METEO_BATCH_SIZE):
        batch = resorts[i : i + METEO_BATCH_SIZE]
        lats = ",".join(str(r["lat"]) for r in batch)
        lons = ",".join(str(r["lon"]) for r in batch)
        elevs = ",".join(str(r["elevation"]) for r in batch)
        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={lats}&longitude={lons}&elevation={elevs}"
            f"&hourly=snowfall,temperature_2m,apparent_temperature,wind_speed_10m,rain,snow_depth"
            f"&daily=weather_code,temperature_2m_max,temperature_2m_min,snowfall_sum"
            f"&wind_speed_unit=ms"
            f"&timezone=Asia%2FTokyo&forecast_days=7"
        )
        batch_ok = False
        for attempt in range(3):
            try:
                res = requests.get(url, timeout=30)
                res.raise_for_status()
                data_list = res.json()
                if isinstance(data_list, dict):
                    data_list = [data_list]
                for item in data_list:
                    hourly = item.get("hourly", {})
                    times = hourly.get("time", [])
                    idx = times.index(now_str) if now_str in times else 0

                    snow_list = hourly.get("snowfall", [])
                    snow_24h = sum(x for x in snow_list[idx : idx + 24] if x is not None)

                    temp_list = hourly.get("temperature_2m", [])
                    temp_now = temp_list[idx] if idx < len(temp_list) else None

                    app_list = hourly.get("apparent_temperature", [])
                    app_now = app_list[idx] if idx < len(app_list) else None

                    wind_list = hourly.get("wind_speed_10m", [])
                    wind_now = wind_list[idx] if idx < len(wind_list) else None

                    rain_list = hourly.get("rain", [])
                    rain_24h = sum(x for x in rain_list[idx : idx + 24] if x is not None)

                    depth_list = hourly.get("snow_depth", [])
                    depth_m = (depth_list[idx] if idx < len(depth_list) else 0) or 0
                    est_depth_cm = int(round(depth_m * 100))

                    daily = item.get("daily", {})
                    d_times = daily.get("time", [])
                    d_codes = daily.get("weather_code", [])
                    d_tmax = daily.get("temperature_2m_max", [])
                    d_tmin = daily.get("temperature_2m_min", [])
                    d_snow = daily.get("snowfall_sum", [])

                    weekly = []
                    for dt_s, code, tmax, tmin, sn in zip(d_times, d_codes, d_tmax, d_tmin, d_snow):
                        dt_obj = datetime.strptime(dt_s, "%Y-%m-%d")
                        label = f"{dt_obj.month}/{dt_obj.day}({WEEKDAYS_JA[dt_obj.weekday()]})"
                        sn_val = sn or 0.0
                        weekly.append({
                            "date": label,
                            "icon": wmo_to_icon(code),
                            "snow": f"{sn_val:.0f}cm" if sn_val >= 1 else "-",
                            "temp": f"{tmax:.0f}°/{tmin:.0f}°" if (tmax is not None and tmin is not None) else "-",
                        })

                    all_results.append({
                        "snow_24h": f"{snow_24h:.1f} cm",
                        "snow_24h_num": float(snow_24h),
                        "temp": f"{temp_now:.1f} ℃" if temp_now is not None else "-",
                        "temp_num": float(temp_now) if temp_now is not None else None,
                        "apparent_temp_num": float(app_now) if app_now is not None else None,
                        "wind_speed_num": float(wind_now) if wind_now is not None else None,
                        "rain_24h_num": float(rain_24h),
                        "est_snow_depth_cm": est_depth_cm,
                        "weekly": weekly,
                    })
                batch_ok = True
                break
            except Exception as e:
                log(f"Open-Meteo batch {i} retry {attempt + 1}/3: {e}")
                time.sleep(2)
        if not batch_ok:
            all_results.extend([dict(empty_weather) for _ in batch])
        time.sleep(0.2)

    log(f"Open-Meteo fetched {len(all_results)} resorts.")
    return all_results


def get_target_url(resort):
    """データ取得用URL（scrape_urlがあれば優先、なければ公式url）"""
    return resort.get("scrape_url") or resort["url"]


def html_to_clean_text(raw_html):
    """HTMLから不要タグを除去しつつ、画像のalt属性（運行中・○等）を残してテキスト化"""
    html = re.sub(
        r"<(script|style|noscript|svg|header|nav|footer|aside)[^>]*>.*?</\1>",
        " ",
        raw_html,
        flags=re.S | re.I,
    )
    html = re.sub(
        r'<img[^>]+alt=["\']([^"\']{1,20})["\'][^>]*>',
        r" [\1] ",
        html,
        flags=re.I,
    )
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text).strip()


def find_snow_report_url(base_url, raw_html):
    """トップページのHTMLから積雪・リフト運行ページの最有力URLを1件探す"""
    if not raw_html:
        return None

    base_domain = urlparse(base_url).netloc.replace("www.", "")
    base_norm = base_url.rstrip("/")
    best_url = None
    best_score = 0

    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', raw_html, flags=re.S | re.I):
        href = m.group(1).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue

        full_url = urljoin(base_url, href).split("#")[0].rstrip("/")
        if full_url == base_norm:
            continue

        parsed = urlparse(full_url)
        if base_domain not in parsed.netloc:
            continue
        if parsed.path.lower().endswith(EXCLUDE_EXT):
            continue

        link_text = re.sub(r"<[^>]+>", " ", m.group(2))
        link_text = re.sub(r"\s+", " ", link_text).strip().lower()
        url_path = parsed.path.lower()
        combined = f"{link_text} {url_path}"

        if any(ex in combined for ex in EXCLUDE_KW):
            continue

        score = 0
        for kw in HIGH_PRIORITY_KW:
            if kw in link_text:
                score += 10
            if kw in url_path:
                score += 8
        for kw in MID_PRIORITY_KW:
            if kw in link_text:
                score += 4
            if kw in url_path:
                score += 3

        if score > best_score and score >= 8:
            best_score = score
            best_url = full_url

    return best_url


def fetch_page_text_fast(resort):
    """通常通信（requests）で取得。トップページに運行情報が少なければ下層ページを自動探索"""
    url = get_target_url(resort)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    }
    try:
        res = requests.get(url, headers=headers, timeout=12)
        res.raise_for_status()
        res.encoding = res.apparent_encoding
        raw_html = res.text
        text = html_to_clean_text(raw_html)

        lift_hits = sum(1 for kw in ("運行中", "運休", "営業中", "滑走可", "運行状況", "運行予定") if kw in text)
        if not resort.get("scrape_url") and lift_hits < 2:
            sub_url = find_snow_report_url(url, raw_html)
            if sub_url:
                try:
                    sub_res = requests.get(sub_url, headers=headers, timeout=12)
                    sub_res.raise_for_status()
                    sub_res.encoding = sub_res.apparent_encoding
                    sub_text = html_to_clean_text(sub_res.text)
                    if len(sub_text) > 200:
                        log(f"  [Auto-Discover] {resort['name']} -> {sub_url}")
                        combined = f"{sub_text[:7500]} {text[:2500]}".strip()
                        return combined[:18000], sub_url
                except Exception as e:
                    log(f"  [Auto-Discover Error] {resort['name']} ({sub_url}): {e}")

        return text[:18000], url
    except Exception as e:
        log(f"Fast fetch error ({url}): {e}")
        return "", url


def needs_playwright(resort, text):
    """Playwrightでの再取得が必要か判定"""
    if resort.get("use_js"):
        return True
    if len(text) < 500:
        return True
    hit_count = sum(1 for kw in SNOW_KEYWORDS if kw in text)
    return hit_count < 2


async def _fetch_single_url_async(context, sem, visit_url, resort_names):
    """1URLを非同期Playwrightで取得（セマフォで同時タブ数を制御）"""
    label = resort_names[0] if len(resort_names) == 1 else f"{resort_names[0]} (+{len(resort_names) - 1})"
    async with sem:
        log(f"  [Playwright] Visiting {label} ({visit_url})...")
        page = await context.new_page()
        page.set_default_timeout(15000)
        try:
            async def _handle_route(route):
                if route.request.resource_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", _handle_route)
            await page.goto(visit_url, wait_until="domcontentloaded", timeout=20000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            await page.wait_for_timeout(1500)

            texts = []
            for frame in page.frames[:6]:
                try:
                    raw_html = await frame.locator("html").inner_html(timeout=3000)
                    if raw_html:
                        t = html_to_clean_text(raw_html)
                        if t:
                            texts.append(t)
                except Exception:
                    pass

            full_text = re.sub(r"\s+", " ", " ".join(texts)).strip()[:18000]
            log(f"  [Playwright OK] {label}: {len(full_text)} chars")
            return visit_url, full_text
        except Exception as e:
            log(f"  [Playwright Error] {label} ({visit_url}): {e}")
            return visit_url, ""
        finally:
            try:
                await page.close()
            except Exception:
                pass


async def _fetch_with_playwright_async(targets):
    """ユニークURLごとにグルーピングし、非同期並列で高速取得"""
    results = {}
    if not targets:
        return results

    url_to_names = defaultdict(list)
    for r, visit_url in targets:
        url_to_names[visit_url].append(r["name"])

    log(f"Launching Playwright (async x{PW_CONCURRENCY}) for {len(url_to_names)} unique URLs ({len(targets)} resorts)...")
    sem = asyncio.Semaphore(PW_CONCURRENCY)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            locale="ja-JP",
            ignore_https_errors=True,
        )

        tasks = [
            _fetch_single_url_async(context, sem, visit_url, names)
            for visit_url, names in url_to_names.items()
        ]
        fetched = await asyncio.gather(*tasks)
        await browser.close()

    for visit_url, full_text in fetched:
        for name in url_to_names[visit_url]:
            results[name] = full_text

    return results


def fetch_with_playwright(targets):
    """非同期Playwrightのラッパー"""
    if not targets:
        return {}
    return asyncio.run(_fetch_with_playwright_async(targets))


def analyze_batch_with_gemini(model_name, batch_items, allow_fallback=True):
    """複数スキー場（最大3件）を1回のGemini API呼び出しでまとめて解析。失敗時は1件ずつ個別リトライで救済"""
    default_info = {
        "status": "公式サイト参照",
        "snow_depth": "-",
        "lifts": "-",
        "summary": "最新情報は公式サイトをご確認ください。",
    }
    results_map = {item["name"]: dict(default_info) for item in batch_items}

    valid_items = [item for item in batch_items if item["page_text"]]
    if not valid_items:
        return results_map

    blocks = []
    for item in valid_items:
        total_l = item.get("total_lifts") or "不明"
        blocks.append(f"### スキー場名: {item['name']}（総リフト数: {total_l}基）\n{item['page_text'][:15000]}")
    combined_text = "\n\n".join(blocks)

    prompt = f"""
以下は複数のスキー場公式サイトまたはゲレンデ情報ページから取得したテキストです。
各スキー場ごとに最新の滑走・積雪・リフト運行情報を抽出し、必ず以下のJSON配列形式のみで返してください（マークダウンや説明文は不要）。
※テキスト内に複数スキー場（エリア）の情報がまとまって記載されている場合は、必ず見出しで指定された「スキー場名」に該当するエリアの積雪量とリフト本数のみを抽出してください。
※営業開始前の時間帯に取得している場合があるため、「運行」「運行中」「運転中」「営業中」「○」「OPEN」に加えて、「運行待ち」「運行予定」「準備中」「待機中」（本日運行予定時間が記載されているもの）もすべて「運行リフト」として合算してカウントしてください（「運休」「終日運休」「停止」「×」のみ除外）。
※ページ内に「運行中 2/17」などの集計数字があっても、表の中に「運行待ち」のリフトがある場合は、必ず「運行中」と「運行待ち」の合計本数を数えてliftsに記載してください。
※上記に該当するリフトが1本でも確認できれば、statusは「一部滑走可」または「全面滑走可」とし、liftsに運行本数（例: 12/15基）を記載してください。
※テキスト内にリフトの運行状況が全く見当たらない場合は、推測で「0/○基」とせず、必ず lifts は "-" としてください（「全リフト運休」と明記されている場合のみ 0/○基）。
※テキストが「アクセス制限」「403 Forbidden」「Access Denied」「認証」「ロボット」などのエラー画面だった場合は、絶対に「クローズ」「滑走不可」とせず、statusは「公式サイト参照」、snow_depthとliftsは"-"、summaryは「最新情報は公式サイトをご確認ください。」としてください。

[
  {{
    "name": "入力されたスキー場名と完全一致させる",
    "status": "全面滑走可 / 一部滑走可 / 滑走不可 / クローズ などの短い表現",
    "snow_depth": "積雪量（例: 190 cm）",
    "lifts": "運行リフト数（例: 12/15基、読み取れない場合は -）",
    "summary": "雪質や天候・運行状況などの30文字以内の簡潔な要約"
  }}
]

テキスト:
{combined_text}
"""
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    parsed_names = set()
    for attempt in range(4):
        try:
            res = requests.post(endpoint, json=payload, timeout=60)
            if res.status_code in (429, 500, 502, 503, 504):
                wait_sec = 4 * (attempt + 1)
                log(f"Gemini {res.status_code} error, retrying in {wait_sec}s ({attempt + 1}/4)...")
                time.sleep(wait_sec)
                continue
            res.raise_for_status()
            raw = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed_list = json.loads(raw)
            if isinstance(parsed_list, list):
                for p in parsed_list:
                    name = p.get("name")
                    if name in results_map:
                        results_map[name] = {
                            "status": p.get("status") or "公式サイト参照",
                            "snow_depth": p.get("snow_depth") or "-",
                            "lifts": p.get("lifts") or "-",
                            "summary": p.get("summary") or "最新情報は公式サイトをご確認ください。",
                        }
                        parsed_names.add(name)
                        log(f"  -> {name}: {results_map[name]['status']} / 積雪:{results_map[name]['snow_depth']} / リフト:{results_map[name]['lifts']}")
            break
        except Exception as e:
            log(f"Gemini batch error (attempt {attempt + 1}/4): {e}")
            time.sleep(2)

    if allow_fallback and len(valid_items) > 1:
        missed = [item for item in valid_items if item["name"] not in parsed_names]
        if missed:
            log(f"  [Fallback] Retrying {len(missed)} missed resorts individually...")
            for item in missed:
                time.sleep(0.5)
                single_res = analyze_batch_with_gemini(model_name, [item], allow_fallback=False)
                results_map[item["name"]] = single_res[item["name"]]

    return results_map


def resolve_snow_depth(official_val, est_cm):
    """公式積雪量が取得できない場合のみ気象推定値で補完。(表示HTML, ソート用数値cm)を返す"""
    val = (official_val or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)", val)
    is_missing = (
        not val
        or not m
        or val in ("-", "－", "–", "不明", "なし", "N/A")
        or "参照" in val
        or "確認" in val
    )
    if is_missing:
        if est_cm and est_cm > 0:
            return f'{est_cm} cm<span class="sm-est-tag">(気象推定)</span>', float(est_cm)
        return "-", 0.0
    return val, float(m.group(1))


def resolve_lifts(official_val, total_lifts):
    """リフト運行状況が取得できない場合は「- / ○基 (公式サイト参照)」で表示"""
    val = (official_val or "").strip()
    is_missing = (
        not val
        or val in ("-", "－", "–", "不明", "なし", "N/A")
        or "参照" in val
        or "確認" in val
    )
    if is_missing:
        if total_lifts:
            return f'- / {total_lifts}基<span class="sm-est-tag">(公式サイト参照)</span>'
        return "公式サイト参照"
    if total_lifts and "/" not in val:
        m = re.fullmatch(r"(\d+)\s*[本基]?", val)
        if m:
            return f"{m.group(1)}/{total_lifts}基"
    return val


def resolve_road_status(temp_num, snow_24h_num):
    """気温と24h降雪予報から周辺道路・冬タイヤの目安を自動判定"""
    if snow_24h_num >= 5.0 or (snow_24h_num >= 1.0 and temp_num is not None and temp_num <= 0.0):
        return ("⚠️ 積雪・凍結注意", "積雪・圧雪の恐れ（冬タイヤ＋チェーン携行推奨）", "sm-tag-warn")
    if temp_num is not None and temp_num <= 1.0:
        return ("❄️ 路面凍結注意", "朝晩の路面凍結に注意（冬タイヤ必須）", "sm-tag-ice")
    return ("🚗 冬タイヤ推奨", "山間部につき冬タイヤでの来場を推奨", "sm-tag-road")


def build_course_ratio_html(ratio):
    """course_ratio（初級・中級・上級）がある場合に比率バーを生成"""
    if not isinstance(ratio, dict):
        return ""
    b = ratio.get("beginner")
    m = ratio.get("intermediate")
    a = ratio.get("advanced")
    if b is None or m is None or a is None:
        return ""
    return (
        '<div class="sm-ratio-wrap">'
        '<div class="sm-ratio-bar">'
        f'<span class="sm-rb-beg" style="width:{b}%;"></span>'
        f'<span class="sm-rb-int" style="width:{m}%;"></span>'
        f'<span class="sm-rb-adv" style="width:{a}%;"></span>'
        '</div>'
        '<div class="sm-ratio-legend">'
        f'<span><i class="sm-dot sm-dot-beg"></i>初級 {b}%</span>'
        f'<span><i class="sm-dot sm-dot-int"></i>中級 {m}%</span>'
        f'<span><i class="sm-dot sm-dot-adv"></i>上級 {a}%</span>'
        '</div>'
        '</div>'
    )


def get_badge_color(status):
    if "全面" in status:
        return "#10b981"  # エメラルドグリーン
    if "一部" in status or "滑走可" in status or "営業" in status:
        return "#0284c7"  # アルパインブルー
    if "不可" in status or "クローズ" in status or "終了" in status:
        return "#94a3b8"  # クールグレー
    return "#64748b"


def get_area_style(area):
    """エリア別のカラーバッジ配色（背景色, 文字色）"""
    if "北海道" in area:
        return ("#e0f2fe", "#0369a1")  # アイスブルー
    if "東北" in area:
        return ("#ccfbf1", "#0f766e")  # ティール
    if "新潟" in area or "群馬" in area or "関東" in area or "栃木" in area:
        return ("#ffedd5", "#c2410c")  # アンバー
    if "長野" in area:
        return ("#dbeafe", "#1d4ed8")  # ロイヤルブルー
    if "岐阜" in area or "東海" in area or "北陸" in area:
        return ("#f3e8ff", "#7e22ce")  # パープル
    return ("#f1f5f9", "#475569")      # スレート


def build_html(results, updated_str):
    """案A（アルパイン・ブルー）＋MapLibre GL JS 3Dコースマップモーダル＋スクール・検定＋託児所情報"""
    areas = []
    area_counts = {}
    for r in results:
        a = r["area"]
        if a not in area_counts:
            areas.append(a)
            area_counts[a] = 0
        area_counts[a] += 1

    css = (
        "<style>"
        ".sm-snow-wrap{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Hiragino Sans',sans-serif;color:#1e293b;}"
        ".sm-filter-panel{background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 58%,#0284c7 100%);border-radius:16px;padding:20px;margin-bottom:26px;color:#fff;box-shadow:0 8px 24px rgba(15,23,42,.14);}"
        ".sm-panel-top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:14px;}"
        ".sm-panel-title{font-size:16px;font-weight:700;letter-spacing:.02em;display:flex;align-items:center;gap:6px;}"
        ".sm-snow-updated{font-size:12px;color:#bae6fd;}"
        ".sm-area-badges{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px;}"
        ".sm-area-btn{border:1px solid rgba(255,255,255,.28);background:rgba(255,255,255,.12);color:#f8fafc;font-size:13px;font-weight:600;padding:6px 14px;border-radius:999px;cursor:pointer;transition:all .15s;backdrop-filter:blur(4px);}"
        ".sm-area-btn:hover{background:rgba(255,255,255,.24);}"
        ".sm-area-btn.is-active{background:#fff;color:#0f172a;border-color:#fff;box-shadow:0 2px 8px rgba(15,23,42,.2);}"
        ".sm-area-count{font-size:11px;opacity:.82;margin-left:4px;}"
        ".sm-controls-row{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;}"
        ".sm-search-input{flex:1;min-width:190px;padding:9px 14px;border:none;border-radius:10px;font-size:14px;background:rgba(255,255,255,.96);color:#0f172a;box-shadow:0 2px 6px rgba(15,23,42,.1);}"
        ".sm-search-input:focus{outline:2px solid #7dd3fc;}"
        ".sm-sort-select{padding:9px 12px;border:none;border-radius:10px;font-size:13px;font-weight:600;background:rgba(255,255,255,.96);color:#0f172a;cursor:pointer;box-shadow:0 2px 6px rgba(15,23,42,.1);}"
        ".sm-sort-select:focus{outline:2px solid #7dd3fc;}"
        ".sm-check-group{display:flex;flex-wrap:wrap;gap:12px;align-items:center;}"
        ".sm-check-label{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;color:#e0f2fe;cursor:pointer;user-select:none;}"
        ".sm-result-count{font-size:12.5px;font-weight:600;color:#bae6fd;margin-left:auto;background:rgba(15,23,42,.28);padding:4px 10px;border-radius:999px;}"
        ".sm-snow-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(295px,1fr));gap:18px;}"
        ".sm-snow-card{background:#fff;border:1px solid #e2e8f0;border-top:4px solid #0284c7;border-radius:12px;padding:16px;box-shadow:0 2px 8px rgba(15,23,42,.05);display:flex;flex-direction:column;justify-content:space-between;transition:transform .18s ease,box-shadow .18s ease,border-color .18s ease;}"
        ".sm-snow-card:hover{transform:translateY(-3px);box-shadow:0 10px 24px rgba(2,132,199,.12);border-color:#bae6fd;}"
        ".sm-card-meta{display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:8px;}"
        ".sm-card-badges{display:flex;align-items:center;gap:5px;flex-wrap:wrap;justify-content:flex-end;}"
        ".sm-card-area{font-size:11px;font-weight:700;padding:3px 9px;border-radius:6px;white-space:nowrap;}"
        ".sm-badge{font-size:11px;font-weight:700;color:#fff;padding:3px 10px;border-radius:999px;white-space:nowrap;}"
        ".sm-powder-badge{font-size:10.5px;font-weight:800;letter-spacing:.04em;color:#fff;background:linear-gradient(135deg,#ef4444 0%,#dc2626 100%);padding:3px 8px;border-radius:999px;white-space:nowrap;box-shadow:0 2px 6px rgba(239,68,68,.28);}"
        ".sm-resort-name{font-size:16px;font-weight:700;margin:0 0 8px;line-height:1.35;}"
        ".sm-resort-name a{color:#0f172a;text-decoration:none;}"
        ".sm-resort-name a:hover{color:#0284c7;text-decoration:underline;}"
        ".sm-tags{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:10px;}"
        ".sm-tag{font-size:10.5px;font-weight:600;padding:2px 7px;border-radius:4px;white-space:nowrap;}"
        ".sm-tag-night{background:#eef2ff;color:#4338ca;}"
        ".sm-tag-onsen{background:#fff1f2;color:#be123c;}"
        ".sm-tag-school{background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;}"
        ".sm-tag-nursery{background:#fff7ed;color:#c2410c;border:1px solid #fed7aa;}"
        ".sm-tag-warn{background:#fef3c7;color:#b45309;}"
        ".sm-tag-ice{background:#e0f2fe;color:#0369a1;}"
        ".sm-tag-road{background:#f1f5f9;color:#475569;}"
        ".sm-tag-wind{background:#fee2e2;color:#b91c1c;}"
        ".sm-tag-rain{background:#dbeafe;color:#1d4ed8;}"
        ".sm-metrics{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px;}"
        ".sm-metric{background:#f8fafc;border:1px solid #f1f5f9;border-radius:8px;padding:8px 10px;}"
        ".sm-metric-powder{background:linear-gradient(135deg,#e0f2fe 0%,#f0f9ff 100%);border-color:#7dd3fc;}"
        ".sm-metric-powder .sm-metric-label{color:#0369a1;font-weight:600;}"
        ".sm-metric-powder .sm-metric-val{color:#0284c7;}"
        ".sm-metric-label{font-size:11px;color:#64748b;display:block;margin-bottom:2px;}"
        ".sm-metric-val{font-size:15px;font-weight:700;color:#0f172a;}"
        ".sm-est-tag{display:block;font-size:10px;font-weight:500;color:#64748b;margin-top:1px;}"
        ".sm-ratio-wrap{margin:2px 0 10px;}"
        ".sm-ratio-bar{display:flex;height:6px;border-radius:999px;overflow:hidden;background:#e2e8f0;}"
        ".sm-rb-beg{background:#22c55e;}"
        ".sm-rb-int{background:#ef4444;}"
        ".sm-rb-adv{background:#1e293b;}"
        ".sm-ratio-legend{display:flex;flex-wrap:wrap;gap:10px;margin-top:5px;font-size:11px;color:#475569;}"
        ".sm-dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:4px;vertical-align:middle;}"
        ".sm-dot-beg{background:#22c55e;}"
        ".sm-dot-int{background:#ef4444;}"
        ".sm-dot-adv{background:#1e293b;}"
        ".sm-summary{font-size:12.5px;color:#475569;margin:0 0 10px;line-height:1.5;border-top:1px solid #f1f5f9;padding-top:10px;}"
        ".sm-fc-details{border-top:1px solid #f1f5f9;padding-top:8px;margin-top:6px;font-size:12px;}"
        ".sm-fc-details summary{cursor:pointer;font-weight:600;color:#0284c7;list-style:none;display:flex;justify-content:space-between;align-items:center;padding:2px 0;}"
        ".sm-fc-details summary::-webkit-details-marker{display:none;}"
        ".sm-fc-details summary::after{content:'▾';font-size:11px;}"
        ".sm-fc-details[open] summary::after{content:'▴';}"
        ".sm-fc-table{width:100%;border-collapse:collapse;margin-top:8px;font-size:11.5px;}"
        ".sm-fc-table td{padding:5px 2px;border-bottom:1px solid #f1f5f9;text-align:center;}"
        ".sm-fc-table td:first-child{text-align:left;color:#334155;font-weight:600;}"
        ".sm-fc-snow{color:#0284c7;font-weight:700;}"
        ".sm-guide-list{margin:8px 0 0;padding:0;list-style:none;font-size:11.5px;color:#334155;line-height:1.55;}"
        ".sm-guide-list li{padding:4px 0;border-bottom:1px solid #f1f5f9;}"
        ".sm-guide-list li:last-child{border-bottom:none;}"
        ".sm-guide-k{font-weight:700;color:#0f172a;margin-right:4px;}"
        ".sm-guide-note{margin:6px 0 0;font-size:10.5px;color:#64748b;line-height:1.4;}"
        ".sm-school-tests{display:flex;flex-wrap:wrap;gap:4px;margin:4px 0;}"
        ".sm-school-test-pill{font-size:10px;font-weight:700;background:#ecfdf5;color:#047857;border:1px solid #a7f3d0;padding:1px 6px;border-radius:999px;}"
        ".sm-school-link{display:inline-block;margin-top:3px;color:#0284c7;font-weight:700;text-decoration:none;}"
        ".sm-school-link:hover{text-decoration:underline;}"
        ".sm-card-actions{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px;}"
        ".sm-3d-btn,.sm-map-btn{display:inline-flex;align-items:center;justify-content:center;gap:4px;box-sizing:border-box;padding:8px 8px;border-radius:8px;font-size:11.5px;font-weight:700;text-decoration:none;cursor:pointer;transition:all .15s;white-space:nowrap;}"
        ".sm-3d-btn{background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%);border:1px solid #1e3a8a;color:#fff;}"
        ".sm-3d-btn:hover{background:linear-gradient(135deg,#1e293b 0%,#0284c7 100%);border-color:#0284c7;}"
        ".sm-map-btn{background:#f0f9ff;border:1px solid #bae6fd;color:#0369a1;}"
        ".sm-map-btn:hover{background:#e0f2fe;color:#0c4a6e;}"
        # 3Dコースマップモーダル
        ".sm-3d-modal{position:fixed;inset:0;z-index:99999;background:rgba(2,6,23,.78);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;padding:12px;box-sizing:border-box;}"
        ".sm-3d-modal.is-open{display:flex;}"
        ".sm-3d-dialog{width:100%;max-width:860px;max-height:94vh;background:#0f172a;color:#f8fafc;border:1px solid rgba(148,163,184,.25);border-radius:16px;overflow:hidden;display:flex;flex-direction:column;box-shadow:0 24px 60px rgba(0,0,0,.55);}"
        ".sm-3d-head{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 16px;border-bottom:1px solid rgba(148,163,184,.18);background:#0b1120;}"
        ".sm-3d-title-wrap{min-width:0;}"
        ".sm-3d-title{margin:0;font-size:15px;font-weight:700;color:#fff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}"
        ".sm-3d-sub{font-size:11px;color:#94a3b8;margin-top:2px;}"
        ".sm-3d-close{border:1px solid rgba(148,163,184,.3);background:rgba(255,255,255,.08);color:#fff;width:32px;height:32px;border-radius:999px;font-size:18px;line-height:1;cursor:pointer;flex-shrink:0;}"
        ".sm-3d-close:hover{background:rgba(255,255,255,.2);}"
        ".sm-3d-bars{padding:10px 14px;display:flex;flex-direction:column;gap:8px;background:#0f172a;border-bottom:1px solid rgba(148,163,184,.15);}"
        ".sm-3d-bar-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;}"
        ".sm-3d-seg{display:inline-flex;background:#1e293b;border-radius:999px;padding:3px;gap:2px;}"
        ".sm-3d-seg-btn{border:none;background:transparent;color:#cbd5e1;font-size:12px;font-weight:700;padding:5px 12px;border-radius:999px;cursor:pointer;transition:all .15s;}"
        ".sm-3d-seg-btn.is-active{background:#fff;color:#0f172a;}"
        ".sm-3d-diff-group{display:flex;flex-wrap:wrap;gap:6px;}"
        ".sm-3d-diff-btn{border:1px solid rgba(148,163,184,.3);background:#1e293b;color:#e2e8f0;font-size:11.5px;font-weight:600;padding:4px 10px;border-radius:999px;cursor:pointer;display:inline-flex;align-items:center;gap:5px;}"
        ".sm-3d-diff-btn.is-active{border-color:#38bdf8;background:rgba(56,189,248,.18);color:#fff;}"
        ".sm-3d-canvas-wrap{position:relative;width:100%;height:440px;max-height:56vh;background:#1e293b;}"
        "#sm-3d-map{width:100%;height:100%;}"
        ".sm-3d-status{position:absolute;top:10px;left:10px;z-index:5;background:rgba(15,23,42,.82);color:#e0f2fe;font-size:11.5px;font-weight:600;padding:5px 10px;border-radius:999px;border:1px solid rgba(125,211,252,.3);pointer-events:none;}"
        ".sm-3d-foot{padding:10px 14px;background:#0b1120;border-top:1px solid rgba(148,163,184,.18);}"
        ".sm-3d-info{font-size:12px;color:#cbd5e1;line-height:1.5;min-height:20px;}"
        ".sm-3d-info strong{color:#fff;}"
        ".sm-3d-legend{display:flex;flex-wrap:wrap;gap:12px;margin-top:8px;font-size:11px;color:#94a3b8;align-items:center;}"
        ".sm-3d-leg-item{display:inline-flex;align-items:center;gap:5px;}"
        ".sm-3d-line{display:inline-block;width:14px;height:3px;border-radius:2px;}"
        ".sm-3d-line-lift{border-top:2px dashed #e2e8f0;height:0;}"
        "@media(max-width:600px){.sm-3d-canvas-wrap{height:52vh;}.sm-3d-seg-btn{padding:5px 9px;font-size:11.5px;}}"
        "</style>"
    )

    badge_buttons = [
        f'<button type="button" class="sm-area-btn is-active" data-area="ALL">すべて<span class="sm-area-count">({len(results)})</span></button>'
    ]
    for a in areas:
        badge_buttons.append(
            f'<button type="button" class="sm-area-btn" data-area="{escape(a)}">{escape(a)}<span class="sm-area-count">({area_counts[a]})</span></button>'
        )

    cards_html = []
    for idx, r in enumerate(results):
        color = get_badge_color(r["status"])
        area_bg, area_fg = get_area_style(r["area"])
        is_full = "1" if "全面" in r["status"] else "0"
        snow_display, depth_num = resolve_snow_depth(r["snow_depth"], r.get("est_snow_depth_cm", 0))
        lifts_display = resolve_lifts(r["lifts"], r.get("total_lifts"))
        ratio_html = build_course_ratio_html(r.get("course_ratio"))
        elev_num = r.get("elevation") or 0
        safe_name = escape(r["name"])
        safe_area = escape(r["area"])

        snow_24h_num = r.get("snow_24h_num", 0.0)
        is_powder = snow_24h_num >= 10.0
        is_powder_attr = "1" if is_powder else "0"
        powder_badge_html = '<span class="sm-powder-badge">❄️ POWDER</span>' if is_powder else ""
        snow24_cls = "sm-metric sm-metric-powder" if is_powder else "sm-metric"
        snow24_val = f'❄️ {r["snow_24h"]}' if is_powder else r["snow_24h"]

        school_info = r.get("school")
        has_school = isinstance(school_info, dict) and bool(school_info.get("name"))
        is_school_attr = "1" if has_school else "0"

        family_info = r.get("family")
        has_nursery = isinstance(family_info, dict) and bool(family_info.get("nursery"))
        is_nursery_attr = "1" if has_nursery else "0"

        temp_num = r.get("temp_num")
        wind_num = r.get("wind_speed_num")
        rain_24h_num = r.get("rain_24h_num", 0.0)
        road_short, road_detail, road_cls = resolve_road_status(temp_num, snow_24h_num)
        tags = [f'<span class="sm-tag {road_cls}">{road_short}</span>']
        if wind_num is not None and wind_num >= 10.0:
            tags.append('<span class="sm-tag sm-tag-wind">💨 強風注意</span>')
        if rain_24h_num >= 2.0 or (rain_24h_num >= 0.5 and temp_num is not None and temp_num >= 1.0):
            tags.append('<span class="sm-tag sm-tag-rain">☔ 雨・湿雪注意</span>')
        nighter_val = r.get("nighter") or ""
        if nighter_val.startswith("あり"):
            tags.append('<span class="sm-tag sm-tag-night">🌙 ナイター</span>')
        onsen_val = r.get("onsen") or ""
        if onsen_val.startswith("あり"):
            tags.append('<span class="sm-tag sm-tag-onsen">♨️ 温泉あり</span>')
        if has_school:
            tags.append('<span class="sm-tag sm-tag-school">🏅 検定・スクール</span>')
        if has_nursery:
            tags.append('<span class="sm-tag sm-tag-nursery">👶 託児所あり</span>')
        tags_html = f'<div class="sm-tags">{"".join(tags)}</div>'

        sub_parts = []
        if r.get("apparent_temp_num") is not None:
            sub_parts.append(f'体感 {r["apparent_temp_num"]:.1f}℃')
        if wind_num is not None:
            sub_parts.append(f'風 {wind_num:.1f}m/s')
        temp_sub_html = f'<span class="sm-est-tag">{" / ".join(sub_parts)}</span>' if sub_parts else ""

        fc_rows = "".join(
            f'<tr><td>{d["date"]}</td><td>{d["icon"]}</td><td class="sm-fc-snow">{d["snow"]}</td><td>{d["temp"]}</td></tr>'
            for d in r.get("weekly", [])
        )
        fc_html = (
            f'<details class="sm-fc-details"><summary>週間予報を見る（降雪・気温）</summary>'
            f'<table class="sm-fc-table"><tbody>{fc_rows}</tbody></table></details>'
            if fc_rows else ""
        )

        guide_items = []
        if r.get("parking"):
            guide_items.append(f'<li><span class="sm-guide-k">🅿️ 駐車場：</span>{escape(r["parking"])}</li>')
        guide_items.append(f'<li><span class="sm-guide-k">🚗 道路目安：</span>{road_detail}</li>')
        if nighter_val:
            guide_items.append(f'<li><span class="sm-guide-k">🌙 ナイター：</span>{escape(nighter_val)}</li>')
        if onsen_val:
            guide_items.append(f'<li><span class="sm-guide-k">♨️ 温泉：</span>{escape(onsen_val)}</li>')
        if r.get("feature"):
            guide_items.append(f'<li><span class="sm-guide-k">⛷️ 特徴：</span>{escape(r["feature"])}</li>')
        if isinstance(family_info, dict) and family_info.get("info"):
            guide_items.append(f'<li><span class="sm-guide-k">👶 託児所・キッズ：</span>{escape(family_info["info"])}</li>')
        if has_school:
            sc_name = escape(school_info.get("name", ""))
            sc_tests = school_info.get("tests") or []
            sc_pills = "".join(
                f'<span class="sm-school-test-pill">{escape(t)}</span>'
                for t in sc_tests
            )
            sc_tests_html = f'<div class="sm-school-tests">{sc_pills}</div>' if sc_pills else ""
            sc_tel = school_info.get("tel")
            sc_tel_html = (
                f'<div>📞 <a class="sm-school-link" href="tel:{escape(sc_tel)}">{escape(sc_tel)}</a></div>'
                if sc_tel else ""
            )
            sc_url = school_info.get("url")
            sc_url_html = (
                f'<div><a class="sm-school-link" href="{escape(sc_url)}" target="_blank" rel="noopener noreferrer">公式サイト・検定日程を見る ↗</a></div>'
                if sc_url else ""
            )
            guide_items.append(
                f'<li><span class="sm-guide-k">🏅 スキー学校・検定：</span>{sc_name}'
                f'{sc_tests_html}{sc_tel_html}{sc_url_html}</li>'
            )
        guide_html = (
            f'<details class="sm-fc-details"><summary>🅿️ 駐車場・温泉・施設ガイド</summary>'
            f'<ul class="sm-guide-list">{"".join(guide_items)}</ul>'
            f'<p class="sm-guide-note">※駐車料金・ナイター営業・検定日程・託児所等の施設情報は変動する場合があるため、来場前に公式サイトをご確認ください。</p>'
            f'</details>'
        )

        dest = quote(r["map_destination"]) if r.get("map_destination") else f'{r["lat"]},{r["lon"]}'
        map_url = f'https://www.google.com/maps/dir/?api=1&destination={dest}'
        actions_html = (
            '<div class="sm-card-actions">'
            f'<button type="button" class="sm-3d-btn" data-lat="{r["lat"]}" data-lon="{r["lon"]}" data-name="{safe_name}" data-elev="{elev_num}">🏔️ 3Dコースマップ</button>'
            f'<a class="sm-map-btn" href="{map_url}" target="_blank" rel="noopener noreferrer">📍 ルート案内</a>'
            '</div>'
        )

        cards_html.append(
            f'<div class="sm-snow-card" style="border-top-color:{color};" '
            f'data-order="{idx}" data-area="{safe_area}" data-name="{safe_name.lower()}" '
            f'data-full="{is_full}" data-powder="{is_powder_attr}" data-school="{is_school_attr}" data-nursery="{is_nursery_attr}" '
            f'data-snow24="{snow_24h_num:.1f}" data-depth="{depth_num:.1f}" data-elev="{elev_num}">'
            f'<div>'
            f'<div class="sm-card-meta"><span class="sm-card-area" style="background:{area_bg};color:{area_fg};">{safe_area}</span><div class="sm-card-badges">{powder_badge_html}<span class="sm-badge" style="background:{color};">{escape(r["status"])}</span></div></div>'
            f'<h3 class="sm-resort-name"><a href="{r["url"]}" target="_blank" rel="noopener noreferrer">{safe_name}</a></h3>'
            f'{tags_html}'
            f'<div class="sm-metrics">'
            f'<div class="sm-metric"><span class="sm-metric-label">積雪量</span><span class="sm-metric-val">{snow_display}</span></div>'
            f'<div class="sm-metric"><span class="sm-metric-label">リフト運行</span><span class="sm-metric-val">{lifts_display}</span></div>'
            f'<div class="{snow24_cls}"><span class="sm-metric-label">24h降雪予報</span><span class="sm-metric-val">{snow24_val}</span></div>'
            f'<div class="sm-metric"><span class="sm-metric-label">山頂付近気温</span><span class="sm-metric-val">{r["temp"]}{temp_sub_html}</span></div>'
            f'</div>{ratio_html}</div>'
            f'<div><p class="sm-summary">{escape(r["summary"])}</p>{fc_html}{guide_html}{actions_html}</div>'
            f'</div>'
        )

    modal_html = (
        '<div class="sm-3d-modal" id="sm-3d-modal" role="dialog" aria-modal="true" aria-labelledby="sm-3d-title">'
        '<div class="sm-3d-dialog">'
        '<div class="sm-3d-head">'
        '<div class="sm-3d-title-wrap"><h4 class="sm-3d-title" id="sm-3d-title">3Dコースマップ</h4><div class="sm-3d-sub" id="sm-3d-sub">ドラッグで移動・右ドラッグ/2本指で3D回転</div></div>'
        '<button type="button" class="sm-3d-close" id="sm-3d-close" aria-label="閉じる">×</button>'
        '</div>'
        '<div class="sm-3d-bars">'
        '<div class="sm-3d-bar-row">'
        '<div class="sm-3d-seg" id="sm-3d-style-seg">'
        '<button type="button" class="sm-3d-seg-btn is-active" data-style="photo">航空写真</button>'
        '<button type="button" class="sm-3d-seg-btn" data-style="topo">地形図</button>'
        '<button type="button" class="sm-3d-seg-btn" data-style="flat">平面図</button>'
        '</div>'
        '<div class="sm-3d-diff-group" id="sm-3d-diff-group">'
        '<button type="button" class="sm-3d-diff-btn is-active" data-diff="all">すべて <span data-cnt="all"></span></button>'
        '<button type="button" class="sm-3d-diff-btn" data-diff="beginner"><i class="sm-dot sm-dot-beg"></i>初級 <span data-cnt="beginner"></span></button>'
        '<button type="button" class="sm-3d-diff-btn" data-diff="intermediate"><i class="sm-dot sm-dot-int"></i>中級 <span data-cnt="intermediate"></span></button>'
        '<button type="button" class="sm-3d-diff-btn" data-diff="advanced"><i class="sm-dot sm-dot-adv" style="border:1px solid #94a3b8;"></i>上級 <span data-cnt="advanced"></span></button>'
        '</div>'
        '</div>'
        '</div>'
        '<div class="sm-3d-canvas-wrap"><div id="sm-3d-map"></div><div class="sm-3d-status" id="sm-3d-status">読み込み中...</div></div>'
        '<div class="sm-3d-foot">'
        '<div class="sm-3d-info" id="sm-3d-info">コースの線をタップすると、名前・難易度・長さがここに表示されます。</div>'
        '<div class="sm-3d-legend">'
        '<span class="sm-3d-leg-item"><i class="sm-3d-line" style="background:#22c55e;"></i>初級</span>'
        '<span class="sm-3d-leg-item"><i class="sm-3d-line" style="background:#ef4444;"></i>中級</span>'
        '<span class="sm-3d-leg-item"><i class="sm-3d-line" style="background:#111827;border:1px solid #cbd5e1;"></i>上級・最上級</span>'
        '<span class="sm-3d-leg-item"><i class="sm-3d-line sm-3d-line-lift"></i>リフト・ゴンドラ</span>'
        '</div>'
        '</div>'
        '</div>'
        '</div>'
    )

    js = (
        "<script>"
        "document.addEventListener('DOMContentLoaded',function(){"
        "var w=document.querySelector('.sm-snow-wrap');if(!w)return;"
        "var grid=w.querySelector('.sm-snow-grid'),btns=w.querySelectorAll('.sm-area-btn'),"
        "cards=Array.prototype.slice.call(w.querySelectorAll('.sm-snow-card')),"
        "si=w.querySelector('.sm-search-input'),ss=w.querySelector('.sm-sort-select'),"
        "fc=w.querySelector('.sm-full-only'),pc=w.querySelector('.sm-powder-only'),"
        "sc=w.querySelector('.sm-school-only'),nc=w.querySelector('.sm-nursery-only'),"
        "ce=w.querySelector('.sm-result-count'),ca='ALL';"
        "function sortCards(){var mode=ss.value;"
        "cards.sort(function(a,b){"
        "if(mode==='snow24')return parseFloat(b.dataset.snow24)-parseFloat(a.dataset.snow24);"
        "if(mode==='depth')return parseFloat(b.dataset.depth)-parseFloat(a.dataset.depth);"
        "if(mode==='elev')return parseFloat(b.dataset.elev)-parseFloat(a.dataset.elev);"
        "return parseInt(a.dataset.order,10)-parseInt(b.dataset.order,10);});"
        "cards.forEach(function(c){grid.appendChild(c);});}"
        "function f(){var q=(si.value||'').trim().toLowerCase(),fo=fc.checked,po=pc.checked,so=sc&&sc.checked,no=nc&&nc.checked,v=0;"
        "cards.forEach(function(c){var s=(ca==='ALL'||c.dataset.area===ca)&&(!q||c.dataset.name.indexOf(q)!==-1)&&(!fo||c.dataset.full==='1')&&(!po||c.dataset.powder==='1')&&(!so||c.dataset.school==='1')&&(!no||c.dataset.nursery==='1');"
        "c.style.display=s?'':'none';if(s)v++;});ce.textContent=v+'件表示中';}"
        "btns.forEach(function(b){b.addEventListener('click',function(){"
        "btns.forEach(function(x){x.classList.remove('is-active');});b.classList.add('is-active');ca=b.dataset.area;si.value='';f();});});"
        "si.addEventListener('input',function(){"
        "if(ca!=='ALL'){ca='ALL';btns.forEach(function(x){x.classList.toggle('is-active',x.dataset.area==='ALL');});}"
        "f();});"
        "ss.addEventListener('change',function(){sortCards();f();});"
        "fc.addEventListener('change',f);pc.addEventListener('change',f);if(sc)sc.addEventListener('change',f);if(nc)nc.addEventListener('change',f);"
        # 3Dコースマップモーダル（MapLibre GL JS 遅延ロード＋CDN爆速読込＋正面アングル自動調整）
        "var modal=document.getElementById('sm-3d-modal'),closeBtn=document.getElementById('sm-3d-close'),"
        "titleEl=document.getElementById('sm-3d-title'),subEl=document.getElementById('sm-3d-sub'),"
        "statusEl=document.getElementById('sm-3d-status'),infoEl=document.getElementById('sm-3d-info'),"
        "styleBtns=modal.querySelectorAll('.sm-3d-seg-btn'),diffBtns=modal.querySelectorAll('.sm-3d-diff-btn');"
        "var mlLoaded=false,mlLoading=false,mlQueue=[],map=null,marker=null,cache={},curMode='photo',curDiff='all',curKey='',curFc={type:'FeatureCollection',features:[]};"
        "function loadMapLibre(cb){"
        "if(mlLoaded&&window.maplibregl){cb();return;}"
        "mlQueue.push(cb);if(mlLoading)return;mlLoading=true;"
        "var l=document.createElement('link');l.rel='stylesheet';l.href='https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css';document.head.appendChild(l);"
        "var s=document.createElement('script');s.src='https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js';"
        "s.onload=function(){mlLoaded=true;mlLoading=false;mlQueue.forEach(function(fn){fn();});mlQueue=[];};"
        "s.onerror=function(){mlLoading=false;statusEl.textContent='地図ライブラリの読込に失敗しました';};"
        "document.head.appendChild(s);}"
        "function diffLabel(k){return k==='beginner'?'初級':(k==='advanced'?'上級・最上級':'中級');}"
        "function applyDiffFilter(){"
        "if(!map||!map.getLayer('pistes-line'))return;"
        "var flt=curDiff==='all'?['==',['get','kind'],'piste']:['all',['==',['get','kind'],'piste'],['==',['get','diff'],curDiff]];"
        "map.setFilter('pistes-line',flt);map.setFilter('pistes-casing',flt);}"
        "function updateCounts(fc){"
        "var c={all:0,beginner:0,intermediate:0,advanced:0};"
        "fc.features.forEach(function(ft){if(ft.properties.kind==='piste'){c.all++;c[ft.properties.diff]=(c[ft.properties.diff]||0)+1;}});"
        "['all','beginner','intermediate','advanced'].forEach(function(k){"
        "var sp=modal.querySelector('[data-cnt=\"'+k+'\"]');if(sp)sp.textContent=c[k]>0?c[k]:'';});}"
        "function applyStyleMode(mode){"
        "curMode=mode;styleBtns.forEach(function(b){b.classList.toggle('is-active',b.dataset.style===mode);});"
        "if(!map)return;"
        "map.setLayoutProperty('sat-layer','visibility',mode==='photo'?'visible':'none');"
        "map.setLayoutProperty('topo-layer','visibility',mode==='topo'?'visible':'none');"
        "map.setLayoutProperty('osm-layer','visibility',mode==='flat'?'visible':'none');"
        "if(mode==='flat'){map.setTerrain(null);map.easeTo({pitch:0,bearing:0,duration:450});}"
        "else{map.setTerrain({source:'dem',exaggeration:1.35});map.easeTo({pitch:55,duration:450});}}"
        "function initMap(lat,lon){"
        "map=new maplibregl.Map({container:'sm-3d-map',center:[lon,lat],zoom:13.6,pitch:55,bearing:0,maxPitch:80,"
        "style:{version:8,sources:{"
        "sat:{type:'raster',tiles:['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'],tileSize:256,attribution:'Esri'},"
        "topo:{type:'raster',tiles:['https://a.tile.opentopomap.org/{z}/{x}/{y}.png'],tileSize:256,attribution:'OpenTopoMap'},"
        "osm:{type:'raster',tiles:['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],tileSize:256,attribution:'OpenStreetMap'},"
        "opensnow:{type:'raster',tiles:['https://tiles.opensnowmap.org/pistes/{z}/{x}/{y}.png'],tileSize:256,attribution:'OpenSnowMap'},"
        "dem:{type:'raster-dem',tiles:['https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png'],encoding:'terrarium',tileSize:256,maxzoom:14},"
        "courses:{type:'geojson',data:{type:'FeatureCollection',features:[]}}"
        "},layers:["
        "{id:'sat-layer',type:'raster',source:'sat',layout:{visibility:'visible'}},"
        "{id:'topo-layer',type:'raster',source:'topo',layout:{visibility:'none'}},"
        "{id:'osm-layer',type:'raster',source:'osm',layout:{visibility:'none'}},"
        "{id:'opensnow-layer',type:'raster',source:'opensnow',paint:{'raster-opacity':0.72}},"
        "{id:'lifts-casing',type:'line',source:'courses',filter:['==',['get','kind'],'lift'],paint:{'line-color':'#0f172a','line-width':4.5,'line-opacity':0.8}},"
        "{id:'lifts-line',type:'line',source:'courses',filter:['==',['get','kind'],'lift'],paint:{'line-color':'#f8fafc','line-width':2.2,'line-dasharray':[2,2]}},"
        "{id:'pistes-casing',type:'line',source:'courses',filter:['==',['get','kind'],'piste'],paint:{'line-color':'#ffffff','line-width':5.5,'line-opacity':0.9}},"
        "{id:'pistes-line',type:'line',source:'courses',filter:['==',['get','kind'],'piste'],paint:{'line-color':['match',['get','diff'],'beginner','#22c55e','advanced','#111827','#ef4444'],'line-width':3.4}}"
        "],terrain:{source:'dem',exaggeration:1.35}}});"
        "map.addControl(new maplibregl.NavigationControl({visualizePitch:true}),'top-right');"
        "map.on('click','pistes-line',function(e){"
        "var p=e.features&&e.features[0]?e.features[0].properties:null;if(!p)return;"
        "infoEl.innerHTML='<strong>'+p.name+'</strong>（'+diffLabel(p.diff)+'） / 約 '+p.len+'m';});"
        "map.on('click','lifts-line',function(e){"
        "var p=e.features&&e.features[0]?e.features[0].properties:null;if(!p)return;"
        "infoEl.innerHTML='<strong>'+p.name+'</strong> / 約 '+p.len+'m';});"
        "['pistes-line','lifts-line'].forEach(function(id){"
        "map.on('mouseenter',id,function(){map.getCanvas().style.cursor='pointer';});"
        "map.on('mouseleave',id,function(){map.getCanvas().style.cursor='';});});}"
        "function focusResortFront(fc){"
        "if(!map||!fc||!fc.features||fc.features.length===0)return;"
        "var vx=0,vy=0,minLon=180,maxLon=-180,minLat=90,maxLat=-90,hasPiste=false;"
        "fc.features.forEach(function(ft){"
        "var cs=ft.geometry&&ft.geometry.coordinates;if(!cs||cs.length<2)return;"
        "cs.forEach(function(p){"
        "if(p[0]<minLon)minLon=p[0];if(p[0]>maxLon)maxLon=p[0];"
        "if(p[1]<minLat)minLat=p[1];if(p[1]>maxLat)maxLat=p[1];});"
        "if(ft.properties&&ft.properties.kind==='piste'){"
        "hasPiste=true;var s=cs[0],e=cs[cs.length-1];"
        "var cosLat=Math.cos(((s[1]+e[1])/2)*Math.PI/180);"
        "vx+=(s[0]-e[0])*cosLat;vy+=(s[1]-e[1]);}});"
        "if(minLon>=maxLon||minLat>=maxLat)return;"
        "var bearing=hasPiste&&(vx!==0||vy!==0)?(Math.atan2(vx,vy)*180/Math.PI):0;"
        "map.fitBounds([[minLon,minLat],[maxLon,maxLat]],{padding:45,pitch:curMode==='flat'?0:55,bearing:bearing,duration:650,maxZoom:14.5});}"
        "function setCourseData(fc){"
        "curFc=fc;updateCounts(fc);"
        "if(map&&map.getSource('courses')){map.getSource('courses').setData(fc);}"
        "if(map&&map.getLayer('opensnow-layer')){map.setPaintProperty('opensnow-layer','raster-opacity',fc.features.length>0?0.35:0.85);}"
        "applyDiffFilter();focusResortFront(fc);}"
        "function fetchCourses(lat,lon,key){"
        "if(cache[key]){setCourseData(cache[key]);statusEl.textContent=cache[key].features.length>0?'コース線表示中（タップで詳細）':'コース図タイル表示中';return;}"
        "statusEl.textContent='コースデータを読み込み中...';"
        "var fileKey=lat.toFixed(4)+'_'+lon.toFixed(4);"
        "var cdnUrl='https://cdn.jsdelivr.net/gh/shimizuishio/ski-auto-update@main/courses/'+fileKey+'.json';"
        "fetch(cdnUrl)"
        ".then(function(r){if(!r.ok)throw new Error(r.status);return r.json();})"
        ".then(function(fc){cache[key]=fc;"
        "if(curKey===key){setCourseData(fc);statusEl.textContent=fc.features.length>0?'コース線表示中（タップで詳細）':'コース図タイル表示中';}})"
        ".catch(function(){if(curKey===key){statusEl.textContent='コース図タイル表示中';}});}"
        "function open3D(lat,lon,name,elev){"
        "curKey=lat+','+lon;curDiff='all';"
        "diffBtns.forEach(function(b){b.classList.toggle('is-active',b.dataset.diff==='all');});"
        "titleEl.textContent=name;"
        "subEl.textContent=(elev&&elev>0?'標高目安 '+elev+'m / ':'')+'ドラッグで移動・右ドラッグまたは2本指で3D回転';"
        "infoEl.textContent='コースの線をタップすると、名前・難易度・長さがここに表示されます。';"
        "modal.classList.add('is-open');document.body.style.overflow='hidden';"
        "loadMapLibre(function(){"
        "if(!map){initMap(lat,lon);map.once('load',function(){applyStyleMode(curMode);fetchCourses(lat,lon,curKey);});}"
        "else{setCourseData({type:'FeatureCollection',features:[]});map.resize();map.jumpTo({center:[lon,lat],zoom:13.6,pitch:curMode==='flat'?0:55,bearing:0});fetchCourses(lat,lon,curKey);}"
        "if(marker)marker.remove();marker=new maplibregl.Marker({color:'#0284c7'}).setLngLat([lon,lat]).addTo(map);});}"
        "function close3D(){modal.classList.remove('is-open');document.body.style.overflow='';}"
        "w.addEventListener('click',function(e){"
        "var btn=e.target.closest('.sm-3d-btn');if(!btn)return;"
        "open3D(parseFloat(btn.dataset.lat),parseFloat(btn.dataset.lon),btn.dataset.name,parseInt(btn.dataset.elev||'0',10));});"
        "closeBtn.addEventListener('click',close3D);"
        "modal.addEventListener('click',function(e){if(e.target===modal)close3D();});"
        "document.addEventListener('keydown',function(e){if(e.key==='Escape'&&modal.classList.contains('is-open'))close3D();});"
        "styleBtns.forEach(function(b){b.addEventListener('click',function(){applyStyleMode(b.dataset.style);});});"
        "diffBtns.forEach(function(b){b.addEventListener('click',function(){"
        "curDiff=b.dataset.diff;diffBtns.forEach(function(x){x.classList.toggle('is-active',x===b);});applyDiffFilter();});});"
        "});"
        "</script>"
    )

    return (
        "<!-- wp:html -->\n"
        f"{css}"
        '<div class="sm-snow-wrap">'
        '<div class="sm-filter-panel">'
        f'<div class="sm-panel-top"><div class="sm-panel-title">⛷️ 全国ゲレンデ積雪・運行速報</div><div class="sm-snow-updated">最終更新：{updated_str}（毎日自動更新）</div></div>'
        f'<div class="sm-area-badges">{"".join(badge_buttons)}</div>'
        '<div class="sm-controls-row">'
        '<input type="text" class="sm-search-input" placeholder="スキー場名で検索（例：白馬、志賀、ニセコ）">'
        '<select class="sm-sort-select" aria-label="並び替え">'
        '<option value="default">並び替え：標準（エリア順）</option>'
        '<option value="snow24">❄️ 24h降雪が多い順</option>'
        '<option value="depth">☃️ 積雪量が多い順</option>'
        '<option value="elev">🏔️ 標高が高い順</option>'
        '</select>'
        '<div class="sm-check-group">'
        '<label class="sm-check-label"><input type="checkbox" class="sm-full-only"> 全面滑走可のみ</label>'
        '<label class="sm-check-label"><input type="checkbox" class="sm-powder-only"> ❄️ パウダー予報のみ</label>'
        '<label class="sm-check-label"><input type="checkbox" class="sm-school-only"> 🏅 検定・スクールあり</label>'
        '<label class="sm-check-label"><input type="checkbox" class="sm-nursery-only"> 👶 託児所あり</label>'
        '</div>'
        f'<span class="sm-result-count">{len(results)}件表示中</span>'
        '</div></div>'
        f'<div class="sm-snow-grid">{"".join(cards_html)}</div>'
        '</div>'
        f"{modal_html}{js}\n"
        "<!-- /wp:html -->"
    )


def update_wordpress_post(post_id, html_content):
    endpoint = f"{WP_URL}/wp-json/wp/v2/posts/{post_id}"
    res = requests.post(
        endpoint,
        auth=(WP_USER, WP_APP_PASSWORD),
        json={"content": html_content},
        timeout=30,
    )
    res.raise_for_status()
    log(f"WordPress post {post_id} updated successfully.")


def main():
    t0 = time.time()
    resorts = load_resorts()
    model_name = get_available_gemini_model()
    weather_list = get_all_open_meteo(resorts)

    log(f"Fetching resort websites (fast pass x{FAST_MAX_WORKERS} + auto-discover)...")
    with ThreadPoolExecutor(max_workers=FAST_MAX_WORKERS) as executor:
        fast_results = list(executor.map(fetch_page_text_fast, resorts))

    fast_texts = [t for t, _ in fast_results]
    discovered_urls = [u for _, u in fast_results]

    pw_targets = [
        (r, u)
        for r, t, u in zip(resorts, fast_texts, discovered_urls)
        if needs_playwright(r, t)
    ]
    pw_texts = fetch_with_playwright(pw_targets)

    enriched_items = []
    for r, w, fast_t in zip(resorts, weather_list, fast_texts):
        final_text = pw_texts.get(r["name"]) or fast_t
        enriched_items.append({
            **r,
            "snow_24h": w["snow_24h"],
            "snow_24h_num": w["snow_24h_num"],
            "temp": w["temp"],
            "temp_num": w["temp_num"],
            "apparent_temp_num": w["apparent_temp_num"],
            "wind_speed_num": w["wind_speed_num"],
            "rain_24h_num": w["rain_24h_num"],
            "est_snow_depth_cm": w["est_snow_depth_cm"],
            "weekly": w["weekly"],
            "page_text": final_text,
        })

    batches = [
        enriched_items[i : i + GEMINI_BATCH_SIZE]
        for i in range(0, len(enriched_items), GEMINI_BATCH_SIZE)
    ]
    log(f"Analyzing {len(enriched_items)} resorts in {len(batches)} batches (parallel x{GEMINI_MAX_WORKERS})...")

    all_parsed = {}
    with ThreadPoolExecutor(max_workers=GEMINI_MAX_WORKERS) as executor:
        future_to_idx = {
            executor.submit(analyze_batch_with_gemini, model_name, batch): idx
            for idx, batch in enumerate(batches, 1)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                parsed_map = future.result()
                all_parsed.update(parsed_map)
            except Exception as e:
                log(f"Batch {idx} unexpected error: {e}")

    default_info = {
        "status": "公式サイト参照",
        "snow_depth": "-",
        "lifts": "-",
        "summary": "最新情報は公式サイトをご確認ください。",
    }
    results = [
        {**item, **all_parsed.get(item["name"], default_info)}
        for item in enriched_items
    ]

    missing_lifts = [r["name"] for r in results if (r.get("lifts") or "").strip() in ("", "-", "－", "不明")]
    log(f"--- Missing lifts summary ({len(missing_lifts)}/{len(results)}) ---")
    if missing_lifts:
        log(", ".join(missing_lifts))

    updated_str = datetime.now(JST).strftime("%Y年%m月%d日 %H:%M")
    html = build_html(results, updated_str)
    update_wordpress_post(TARGET_POST_ID, html)

    elapsed = time.time() - t0
    log(f"Total elapsed time: {elapsed:.1f}s ({elapsed / 60:.1f} min)")


if __name__ == "__main__":
    main()
