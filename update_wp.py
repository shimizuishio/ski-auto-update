import os
import re
import json
import time
from datetime import datetime, timezone, timedelta
import requests

# ==========================================
# 設定：一覧を表示するWordPressの投稿ID
# ==========================================
TARGET_POST_ID = 4135

WP_URL = os.environ["WP_URL"].rstrip("/")
WP_USER = os.environ["WP_USER"]
WP_APP_PASSWORD = os.environ["WP_APP_PASSWORD"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

JST = timezone(timedelta(hours=9))

# 全国主要23スキー場リスト
RESORTS = [
    # 北海道
    {"area": "北海道", "name": "ニセコ東急 グラン・ヒラフ", "lat": 42.8622, "lon": 140.7042, "elevation": 1200, "url": "https://www.grand-hirafu.jp/snow/status/"},
    {"area": "北海道", "name": "ルスツリゾート", "lat": 42.7536, "lon": 140.8964, "elevation": 994, "url": "https://rusutsu.com/snow-and-weather-report/"},
    {"area": "北海道", "name": "富良野スキー場", "lat": 43.3328, "lon": 142.3578, "elevation": 1074, "url": "https://www.princehotels.co.jp/ski/furano/winter/coursemap/"},
    {"area": "北海道", "name": "キロロスノーワールド", "lat": 43.0714, "lon": 140.9886, "elevation": 1180, "url": "https://www.kiroro.co.jp/ja/"},
    {"area": "北海道", "name": "星野リゾート トマム", "lat": 43.0631, "lon": 142.6317, "elevation": 1239, "url": "https://www.snowtomamu.jp/winter/ski/guide/"},
    # 東北
    {"area": "東北", "name": "安比高原スキー場", "lat": 40.0025, "lon": 140.9708, "elevation": 1304, "url": "https://www.appi.co.jp/ski/"},
    {"area": "東北", "name": "蔵王温泉スキー場", "lat": 38.1683, "lon": 140.3975, "elevation": 1661, "url": "https://zaomountainresort.com/ski/"},
    {"area": "東北", "name": "夏油高原スキー場", "lat": 39.2186, "lon": 140.8858, "elevation": 1070, "url": "https://www.getokogen.com/winter/"},
    {"area": "東北", "name": "星野リゾート ネコマ マウンテン", "lat": 37.6019, "lon": 140.0239, "elevation": 1390, "url": "https://www.nekoma.co.jp/"},
    # 新潟・群馬
    {"area": "新潟・群馬", "name": "苗場スキー場", "lat": 36.7917, "lon": 138.7844, "elevation": 1789, "url": "https://www.princehotels.co.jp/ski/naeba/winter/coursemap/"},
    {"area": "新潟・群馬", "name": "かぐらスキー場", "lat": 36.8778, "lon": 138.7328, "elevation": 1845, "url": "https://www.princehotels.co.jp/ski/kagura/winter/coursemap/"},
    {"area": "新潟・群馬", "name": "GALA湯沢スキー場", "lat": 36.9508, "lon": 138.7994, "elevation": 1181, "url": "https://gala.co.jp/winter/"},
    {"area": "新潟・群馬", "name": "妙高杉ノ原スキー場", "lat": 36.8472, "lon": 138.1656, "elevation": 1855, "url": "https://www.princehotels.co.jp/ski/myoko/winter/coursemap/"},
    {"area": "新潟・群馬", "name": "川場スキー場", "lat": 36.7589, "lon": 139.1153, "elevation": 1870, "url": "https://www.kawaba.co.jp/snow/"},
    # 長野
    {"area": "長野", "name": "白馬八方尾根スキー場", "lat": 36.7019, "lon": 137.8364, "elevation": 1830, "url": "https://www.happo-one.jp/gelande/condition/"},
    {"area": "長野", "name": "エイブル白馬五竜スキー場", "lat": 36.6631, "lon": 137.8386, "elevation": 1676, "url": "https://www.hakubagoryu.jp/ski/gelande/slope-conditions/"},
    {"area": "長野", "name": "Hakuba47", "lat": 36.6744, "lon": 137.8350, "elevation": 1614, "url": "https://hakuba47.co.jp/ja/mountain-report/"},
    {"area": "長野", "name": "野沢温泉スキー場", "lat": 36.9219, "lon": 138.4519, "elevation": 1650, "url": "https://nozawaski.com/winter/course/"},
    {"area": "長野", "name": "志賀高原 横手山・渋峠スキー場", "lat": 36.6708, "lon": 138.5269, "elevation": 2307, "url": "https://shigakogen-ski.or.jp/lift/yokoteyama-shibutoge/"},
    {"area": "長野", "name": "志賀高原 熊の湯スキー場", "lat": 36.6875, "lon": 138.5089, "elevation": 1960, "url": "https://shigakogen-ski.or.jp/lift/kumanoyu/"},
    {"area": "長野", "name": "志賀高原 焼額山スキー場", "lat": 36.7525, "lon": 138.5169, "elevation": 2000, "url": "https://www.princehotels.co.jp/ski/shiga/winter/coursemap/"},
    {"area": "長野", "name": "軽井沢プリンスホテルスキー場", "lat": 36.3389, "lon": 138.6378, "elevation": 1155, "url": "https://www.princehotels.co.jp/ski/karuizawa/winter/coursemap/"},
    # 岐阜・関西
    {"area": "岐阜・関西", "name": "高鷲スノーパーク", "lat": 35.9839, "lon": 136.8856, "elevation": 1550, "url": "https://www.takasu.gr.jp/"},
]


def get_available_gemini_model():
    """無料枠が安定しているGemini Flashモデルを優先選択"""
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
                print(f"Selected Gemini model: {p}")
                return p
        # フォールバック：preview / exp / omni を除いたflashモデル
        stable_flash = [
            name for name in sorted(available)
            if "flash" in name.lower()
            and not any(x in name.lower() for x in ["preview", "exp", "omni", "thinking"])
        ]
        if stable_flash:
            print(f"Selected Gemini model: {stable_flash[-1]}")
            return stable_flash[-1]
    except Exception as e:
        print(f"Model list error: {e}")
    return "models/gemini-2.0-flash"


def get_all_open_meteo(resorts):
    """全スキー場の気象データをOpen-Meteoから1回の通信で一括取得"""
    lats = ",".join(str(r["lat"]) for r in resorts)
    lons = ",".join(str(r["lon"]) for r in resorts)
    elevs = ",".join(str(r["elevation"]) for r in resorts)
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lats}&longitude={lons}&elevation={elevs}"
        f"&hourly=snowfall,temperature_2m&timezone=Asia%2FTokyo&forecast_days=2"
    )
    now_str = datetime.now(JST).strftime("%Y-%m-%dT%H:00")
    for attempt in range(3):
        try:
            res = requests.get(url, timeout=30)
            res.raise_for_status()
            data_list = res.json()
            if isinstance(data_list, dict):
                data_list = [data_list]
            weather_results = []
            for item in data_list:
                hourly = item["hourly"]
                idx = hourly["time"].index(now_str) if now_str in hourly["time"] else 0
                snow_24h = sum(x for x in hourly["snowfall"][idx : idx + 24] if x is not None)
                temp_now = hourly["temperature_2m"][idx]
                weather_results.append((f"{snow_24h:.1f} cm", f"{temp_now:.1f} ℃"))
            print("Open-Meteo batch fetch succeeded.")
            return weather_results
        except Exception as e:
            print(f"Open-Meteo batch retry {attempt + 1}/3: {e}")
            time.sleep(3)
    return [("取得不可", "取得不可")] * len(resorts)


def fetch_page_text(url):
    """公式サイトのHTMLからテキストのみを軽量抽出"""
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        }
        res = requests.get(url, headers=headers, timeout=15)
        res.raise_for_status()
        res.encoding = res.apparent_encoding
        html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", res.text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:10000]
    except Exception as e:
        print(f"Fetch error ({url}): {e}")
        return ""


def analyze_with_gemini(model_name, resort_name, page_text):
    """Gemini APIで公式サイトテキストから最新情報をJSON抽出（429リトライ付）"""
    fallback = {
        "status": "公式サイト参照",
        "snow_depth": "-",
        "lifts": "-",
        "summary": "最新情報は公式サイトをご確認ください。",
    }
    if not page_text:
        return fallback

    prompt = f"""
以下は「{resort_name}」の公式サイトから取得したテキストです。
最新の滑走・積雪情報を抽出し、必ず以下のJSON形式のみで返してください（マークダウンや説明文は不要）。
情報が読み取れない項目は「-」または「公式サイト参照」としてください。

{{
  "status": "全面滑走可 / 一部滑走可 / 滑走不可 / クローズ などの短い表現",
  "snow_depth": "積雪量（例: 190 cm）",
  "lifts": "運行リフト数（例: 12/15本）",
  "summary": "雪質や天候・注意点などの30文字以内の簡潔な要約"
}}

テキスト:
{page_text}
"""
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    for attempt in range(2):
        try:
            res = requests.post(endpoint, json=payload, timeout=30)
            if res.status_code == 429:
                print(f"Gemini 429 rate limit ({resort_name}), waiting 15s...")
                time.sleep(15)
                continue
            res.raise_for_status()
            raw = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw)
            return {
                "status": parsed.get("status") or "公式サイト参照",
                "snow_depth": parsed.get("snow_depth") or "-",
                "lifts": parsed.get("lifts") or "-",
                "summary": parsed.get("summary") or "最新情報は公式サイトをご確認ください。",
            }
        except Exception as e:
            print(f"Gemini error ({resort_name}): {e}")
            break
    return fallback


def get_badge_color(status):
    if "全面" in status:
        return "#16a34a"  # 緑
    if "一部" in status or "滑走可" in status:
        return "#2563eb"  # 青
    if "不可" in status or "クローズ" in status or "終了" in status:
        return "#6b7280"  # グレー
    return "#475569"


def build_html(results, updated_str):
    """エリア別のレスポンシブカード一覧HTMLを生成"""
    css = """
<style>
.sm-snow-wrap { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: #1e293b; }
.sm-snow-updated { font-size: 13px; color: #64748b; margin-bottom: 24px; text-align: right; }
.sm-area-title { font-size: 20px; font-weight: 700; border-left: 4px solid #0f172a; padding-left: 10px; margin: 32px 0 16px; }
.sm-snow-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 16px; }
.sm-snow-card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px; box-shadow: 0 1px 3px rgba(0,0,0,0.05); display: flex; flex-direction: column; justify-content: space-between; }
.sm-card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 12px; }
.sm-resort-name { font-size: 16px; font-weight: 700; margin: 0; line-height: 1.3; }
.sm-resort-name a { color: #0f172a; text-decoration: none; }
.sm-resort-name a:hover { text-decoration: underline; }
.sm-badge { font-size: 11px; font-weight: 700; color: #fff; padding: 3px 8px; border-radius: 999px; white-space: nowrap; }
.sm-metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px; }
.sm-metric { background: #f8fafc; border-radius: 6px; padding: 8px 10px; }
.sm-metric-label { font-size: 11px; color: #64748b; display: block; }
.sm-metric-val { font-size: 15px; font-weight: 700; color: #0f172a; }
.sm-summary { font-size: 12.5px; color: #475569; margin: 0; line-height: 1.5; border-top: 1px solid #f1f5f9; padding-top: 10px; }
</style>
"""
    areas = []
    for r in results:
        if r["area"] not in areas:
            areas.append(r["area"])

    parts = [css, '<div class="sm-snow-wrap">', f'<div class="sm-snow-updated">最終更新：{updated_str}（毎日自動更新）</div>']

    for area in areas:
        parts.append(f'<h2 class="sm-area-title">{area}</h2>')
        parts.append('<div class="sm-snow-grid">')
        for r in [x for x in results if x["area"] == area]:
            color = get_badge_color(r["status"])
            parts.append(f"""
<div class="sm-snow-card">
  <div>
    <div class="sm-card-head">
      <h3 class="sm-resort-name"><a href="{r['url']}" target="_blank" rel="noopener noreferrer">{r['name']}</a></h3>
      <span class="sm-badge" style="background:{color};">{r['status']}</span>
    </div>
    <div class="sm-metrics">
      <div class="sm-metric"><span class="sm-metric-label">公式積雪量</span><span class="sm-metric-val">{r['snow_depth']}</span></div>
      <div class="sm-metric"><span class="sm-metric-label">リフト運行</span><span class="sm-metric-val">{r['lifts']}</span></div>
      <div class="sm-metric"><span class="sm-metric-label">24h降雪予報</span><span class="sm-metric-val">{r['snow_24h']}</span></div>
      <div class="sm-metric"><span class="sm-metric-label">山頂付近気温</span><span class="sm-metric-val">{r['temp']}</span></div>
    </div>
  </div>
  <p class="sm-summary">{r['summary']}</p>
</div>
""")
        parts.append("</div>")

    parts.append("</div>")
    return "\n".join(parts)


def update_wordpress_post(post_id, html_content):
    endpoint = f"{WP_URL}/wp-json/wp/v2/posts/{post_id}"
    res = requests.post(
        endpoint,
        auth=(WP_USER, WP_APP_PASSWORD),
        json={"content": html_content},
        timeout=30,
    )
    res.raise_for_status()
    print(f"WordPress post {post_id} updated successfully.")


def main():
    model_name = get_available_gemini_model()
    weather_list = get_all_open_meteo(RESORTS)
    results = []
    for r, (snow_24h, temp) in zip(RESORTS, weather_list):
        print(f"Processing: {r['name']}...")
        page_text = fetch_page_text(r["url"])
        info = analyze_with_gemini(model_name, r["name"], page_text)
        results.append({
            **r,
            "snow_24h": snow_24h,
            "temp": temp,
            **info,
        })
        time.sleep(4)  # 無料枠（15回/分）に収める間隔

    updated_str = datetime.now(JST).strftime("%Y年%m月%d日 %H:%M")
    html = build_html(results, updated_str)
    update_wordpress_post(TARGET_POST_ID, html)


if __name__ == "__main__":
    main()
