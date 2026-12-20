import os
import json
import datetime
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

# GitHub Secretsから読み込み
WP_URL = os.environ["WP_URL"].rstrip("/")
WP_USER = os.environ["WP_USER"]
WP_APP_PASSWORD = os.environ["WP_APP_PASSWORD"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

client = genai.Client(api_key=GEMINI_API_KEY)

# テスト用スキー場設定（投稿ID: 4135）
RESORTS = [
    {
        "name": "ニセコ東急 グラン・ヒラフ",
        "wp_post_id": 4135,
        "lat": 42.8622,
        "lon": 140.7019,
        "elevation": 1200,
        # ※テストしたいスキー場の「公式ゲレンデ情報・積雪ページ」のURLに変更してください
        "condition_url": "https://www.grand-hirafu.jp/winter/gelande/business/",
    }
]


def fetch_weather(lat, lon, elevation):
    """Open-Meteo APIから今後24時間の降雪予報と現在気温を取得"""
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}&elevation={elevation}"
        f"&current=temperature_2m&daily=snowfall_sum&timezone=Asia%2FTokyo&forecast_days=1"
    )
    res = requests.get(url, timeout=15)
    res.raise_for_status()
    data = res.json()
    return {
        "temp_c": data["current"]["temperature_2m"],
        "forecast_snow_24h": data["daily"]["snowfall_sum"][0],
    }


def extract_official_info(condition_url):
    """公式サイトからテキストを取得し、Geminiで構造化抽出"""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; SkiInfoBot/1.0)"}
    res = requests.get(condition_url, headers=headers, timeout=20)
    res.raise_for_status()
    res.encoding = res.apparent_encoding

    soup = BeautifulSoup(res.text, "html.parser")
    for tag in soup(["script", "style", "header", "footer", "nav"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)[:8000]

    prompt = f"""
以下のスキー場公式ページのテキストから、本日の滑走情報をJSONで抽出してください。
記載がない項目は推測せず、null または "不明" にしてください。

必須キー:
- status: "全面滑走可" / "一部滑走可" / "準備中" / "クローズ" / "不明" のいずれか
- official_snow_cm: 公式積雪量（整数・cm単位、不明なら null）
- lifts_open: リフト運行状況（例: "8/10本"、不明なら "不明"）
- summary: 公式発表の1行要約（50文字以内）

テキスト:
{text}
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json"
        ),
    )
    return json.loads(response.text)


def update_wordpress_acf(post_id, resort, weather, official):
    """WordPress REST APIでACFフィールドの値だけを更新"""
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now_str = datetime.datetime.now(jst).strftime("%Y年%m月%d日 %H:%M")

    snow_text = (
        f"{official['official_snow_cm']} cm"
        if official.get("official_snow_cm") is not None
        else "公式サイトで確認"
    )

    endpoint = f"{WP_URL}/wp-json/wp/v2/posts/{post_id}"
    payload = {
        "acf": {
            "ski_status": official.get("status", "不明"),
            "ski_snow_cm": snow_text,
            "ski_lifts_open": official.get("lifts_open", "不明"),
            "ski_forecast_24h": f"{weather['forecast_snow_24h']} cm",
            "ski_temp_c": f"{weather['temp_c']} ℃",
            "ski_summary": official.get("summary", "最新情報は公式サイトをご確認ください。"),
            "ski_updated_at": now_str,
        }
    }

    res = requests.post(
        endpoint,
        auth=(WP_USER, WP_APP_PASSWORD),
        json=payload,
        timeout=20,
    )
    res.raise_for_status()
    print(f"ACF更新成功: {resort['name']} (Post ID: {post_id})")
    print("送信データ:", json.dumps(payload["acf"], ensure_ascii=False))


def main():
    for resort in RESORTS:
        try:
            weather = fetch_weather(resort["lat"], resort["lon"], resort["elevation"])
            official = extract_official_info(resort["condition_url"])
            update_wordpress_acf(resort["wp_post_id"], resort, weather, official)
        except Exception as e:
            print(f"エラー ({resort['name']}): {e}")
            raise


if __name__ == "__main__":
    main()
