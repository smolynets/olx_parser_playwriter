import argparse
import base64
import os
import json
import hashlib
import re
import math
import time
import random
import requests
from datetime import datetime, timedelta, timezone
from bs4 import BeautifulSoup
from fake_useragent import UserAgent
from io import BytesIO
from PIL import Image

from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync

import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from settings import settings
# from mongo_atlas import OlxAdsRepository  # commented out for local testing
from gemini import PropertyConsultant
from qroq_logic import TextAssistant, VisionAssistant
from google_sheets import GoogleSheetManager


current_date = datetime.now()
current_hour = current_date.strftime("%H")
week_day = datetime.now().weekday()

ALLOWED_DISTRICTS = ["шевченківський"]

CACHE_FILE = ".olx_first_page_cache.json"


mail_subject = "Test HTML Email"
smtp_server = 'smtp.gmail.com'
smtp_port = 587

# mongo_repo = OlxAdsRepository(mongo_uri=settings.mongo_url)  # commented out for local testing

ai_bot = PropertyConsultant()

vision_assistant = VisionAssistant()

google_sheets_manager = GoogleSheetManager('google_credentials.json', 'olx-parser')


# helpers

def send_html_email(email_subject, records):
    to_email = settings.to_email.split(",")
    prices = [
        ad["Вартість одного квадрату"]
        for ad in records.values()
        if "Вартість одного квадрату" in ad and ad["Вартість одного квадрату"] is not None
    ]
    price_per_square_average = round(sum(prices) / len(prices)) if prices else 0
    ads_count = len(records)
    duplicates_count = sum(
        "!!! Ймовірний дублікат" in ad
        for ad in records.values()
    )
    is_some_duplicated = f"!!!!!! Є ймовірні дублікати - {duplicates_count}" if duplicates_count else "Немає дублікатів"
    email_html_body = f"""
    <html>
    <body>
    <h1>{current_date.strftime("%d %B")} - OLX python parser</h1>
    <h2> Кількість оголошень - {ads_count}</h2>
    <h3> Середня вартість кв. метра - {price_per_square_average}</h3>
    <h4>{is_some_duplicated}</h4>
    <ul>
    """
    for k, v in records.items():
        # rm hash
        v.pop('Хеш заголовку', None)
        description = v.get("Опис")
        short_desc = f'{" ".join(v.get("Опис").split()[:5])}...' if description else None
        email_html_body += f"<li><strong>Опис - {short_desc}</strong></li>\n"
        email_html_body += f"<li><strong>Посилання - {k}</strong></li>\n"
        for v_k, v_v in v.items():
            if v_k not in ["Опис", "Фото"]:
                email_html_body += f"<li><strong>{v_k} - {v_v}</strong></li>\n"
        email_html_body += "<li>----------------------------</li>\n"
        email_html_body += "<br>"
    email_html_body += """
        </ul>
        </body>
        </html>
    """

    # Create the MIME message
    message = MIMEMultipart()
    message['From'] = settings.from_email
    message['To'] = ", ".join(to_email)
    message['Subject'] = email_subject

    # Attach the HTML body with UTF-8 encoding
    message.attach(MIMEText(email_html_body, 'html', 'utf-8'))

    # Send the email
    with smtplib.SMTP(smtp_server, smtp_port) as server:
        server.starttls()  # Start TLS Encryption
        server.login(settings.from_email, settings.email_app_password)
        server.send_message(message)  # Use send_message to automatically handle encodings


def get_update_mongo_atlas(link: str, value: dict):
    # stub for local testing without MongoDB
    return None


def get_prev_day_str():
    yesterday = datetime.today() - timedelta(days=1)
    months = [
        'січня', 'лютого', 'березня', 'квітня', 'травня', 'червня',
        'липня', 'серпня', 'вересня', 'жовтня', 'листопада', 'грудня'
    ]
    return f"{yesterday.day} {months[yesterday.month - 1]}"


def extract_title(card):
    for a in card.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/d/uk/obyavlenie/"):
            title = a.get_text(strip=True)
            if title:
                return title
    return None


def get_price(card):
    price_tag = card.select_one('[data-testid="ad-price"]')
    if not price_tag:
        return None
    price_text = price_tag.get_text(strip=True)
    # get all exceot digits
    cleaned = re.sub(r"[^\d.]", "", price_text)
    try:
        price = math.floor(float(cleaned))
    except ValueError:
        return None
    return price


def normalize_text(text: str) -> str:
    text = text.lower()
    text = re.sub(r'\s+', '', text)
    text = re.sub(r'[^\wа-я0-9]', '', text)
    return text

def get_text_hash(text: str) -> str:
    if not text:
        return None
    norm = normalize_text(text)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


# Playwright factory
def create_stealth_context(headless=True, use_system_chromium=False):
    ua = UserAgent()
    p = sync_playwright().start()
    launch_kwargs = {
        "headless": headless,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
    }
    # System Chromium only for local testing on Ubuntu 26.04 (flag --first-page-only)
    if use_system_chromium:
        launch_kwargs["executable_path"] = "/usr/bin/chromium-browser"
    browser = p.chromium.launch(**launch_kwargs)
    context = browser.new_context(
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        locale="uk-UA",
        viewport={"width": 1920, "height": 1080},
        extra_http_headers={
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7',
            'Referer': 'https://www.olx.ua/',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
        }
    )
    return p, browser, context


def get_district(card):
    location_element = card.find('p', {'data-testid': 'location-date'})
    if not location_element:
        return None
    full_text = location_element.get_text()
    parts = full_text.split(',')
    if len(parts) < 2:
        return None
    district = parts[1].split('-')[0].strip()
    return district.lower()


# Parsers
def parse_listing_page(html, prev_day_str):
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.find_all("div", {"data-cy": "l-card"})
    ads = {}
    found_yesterday = False
    for card in cards:
        district = get_district(card)
        # if district not in ALLOWED_DISTRICTS:
        #     continue
        if not any(
            prev_day_str.lower() in p.get_text(strip=True).lower()
            for p in card.find_all("p")
        ):
            continue
        if any(
            "сьогодні " in p.get_text(strip=True).lower()
            for p in card.find_all("p")
        ):
            continue
        # miss "ТОП"
        # if card.find("div", string=lambda t: t and t.strip().lower() == "топ"):
        #     continue
        found_yesterday = True
        price = get_price(card)
        # if not price or price < 20000:
        #     continue
        title = extract_title(card)
        link = card.find("a", href=True)
        full_link = f"https://www.olx.ua{link['href']}" if link else None
        size_text = "Площа не знайдена"
        for span in card.find_all("span"):
            text = span.get_text(strip=True)
            if "м²" in text:
                size_text = text
                break
        try:
            size_int = int(float(size_text.split()[0]))
        except:
            size_int = None
        price_per_square = round(price / size_int) if size_int else None
        ads[full_link] = {
            "Заголовок": title,
            "Ціна": price,
            "Площа": size_text,
            "Вартість одного квадрату": price_per_square,
        }
    return ads, found_yesterday


def parse_detailed(html):
    soup = BeautifulSoup(html, "html.parser")
    data = {}
    ld = soup.find("script", type="application/ld+json")
    if ld is not None:
        data = json.loads(ld.string)
        # Extract __PRERENDERED_STATE__ (it's DOUBLE-ESCAPED JSON!)
        try:
            match = re.search(r'window\.__PRERENDERED_STATE__\s*=\s*"(.+?)";', html, re.DOTALL)
            if match:
                json_string = match.group(1)
                decoded_string = json.loads(f'"{json_string}"')
                prerendered = json.loads(decoded_string)
                ad_data = prerendered.get("ad", {}).get("ad", {})
                user_data = ad_data.get("user", {})
                data["author"] = user_data.get("name")
                # params!
                params = ad_data.get("params", [])
                for param in params:
                    name = param.get("name")
                    value = param.get("value")
                    if name and value:
                        data[name] = value
                location_data = ad_data.get("location", {})
                if location_data:
                    district = location_data.get("district", {})
                    if district:
                        data["Район"] = district.get("name")
        except Exception as e:
            print(f"⚠️ Помилка парсингу __PRERENDERED_STATE__: {e}")
            import traceback
            traceback.print_exc()
    else:
        data = {}
    return data


def is_olx_blocked(html: str) -> bool:
    html_l = html.lower()

    # HTML so small - antibot
    if len(html) < 50_000:
        print("######## html so small")
        return True

    # no cards
    if "data-cy=\"l-card\"" not in html:
        print("######## no cards in html")
        return True

    # blocking signals
    anti_signals = [
        "please verify you are a human",
        "access denied",
        "unusual traffic",
        "check your browser before accessing",
    ]
    if any(signal in html_l for signal in anti_signals):
        print("255########")
        return True
    print("257########")
    return False


def get_image_for_llm(image_url):
    """
    Fetches the image, verifies integrity, and returns a base64 string ready for LLM.
    """
    base_url = settings.image_server_url
    api_token = settings.image_server_api_token
    # --- Health Check Loop (Ping) ---
    max_retries = 12
    proxy_ready = False
    for attempt in range(1, max_retries + 1):
        try:
            # Short timeout for ping to check if server is alive
            ping_response = requests.get(f"{base_url}/ping", timeout=5)
            if ping_response.status_code == 200:
                proxy_ready = True
                break
            else:
                print(f"Attempt {attempt}: Proxy returned {ping_response.status_code}.")
        except requests.exceptions.RequestException:
            print(f"Attempt {attempt}: Proxy is starting up or unreachable...")
        # If not the last attempt, wait before trying again
        if attempt < max_retries:
            time.sleep(30)

    if not proxy_ready:
        print(f"Error: Proxy unavailable after {max_retries} attempts.")
        return None
    # --- Fetching the Image ---
    headers = {
        "accept": "application/json",
        "Authorization": f"Bearer {api_token}"
    }
    params = {"url": image_url}

    try:
        response = requests.get(f"{base_url}/proxy-image", headers=headers, params=params, timeout=15)
        response.raise_for_status()
        
        content_type = response.headers.get("Content-Type", "image/jpeg")
        image_bytes = response.content
        
        # Verify integrity
        img = Image.open(BytesIO(image_bytes))
        img.verify() 
        
        # Return raw bytes and content type
        return image_bytes, content_type

    except Exception as e:
        print(f"Error processing image for LLM: {e}")
        return None, None



def getch_olx_data(all_steps_ads, base_url, context, first_page_only=False):
    prev_day_str = get_prev_day_str()
    page_num = 1
    while True:
        print("388###################")
        print(page_num)
        print("390###################")
        # create page obj for main page
        list_page = context.new_page()
        stealth_sync(list_page)
        # create url for each page number
        url = base_url if page_num == 1 else f"{base_url}&page={page_num}"
        ####
        # slow human start
        time.sleep(random.randint(120, 153))

        list_page.goto(url, wait_until="domcontentloaded", timeout=60000)
        list_page.wait_for_timeout(3000)

        # minimal scroll for rendering
        list_page.mouse.wheel(0, 800)
        list_page.wait_for_timeout(2000)

        html = list_page.content()

        # logs for debaging
        print("HTML size:", len(html))
        print("l-card count:", html.count('data-cy="l-card"'))
        print("Blocked?", is_olx_blocked(html))

        if is_olx_blocked(html):
            list_page.close()
            raise RuntimeError("OLX anti-bot / empty listing page detected")
        ads, found_yesterday = parse_listing_page(html, prev_day_str)
        for full_link, ad_data in ads.items():
            # get clean url without params
            full_link = full_link.split(".html")[0] + ".html"
            if full_link not in all_steps_ads:
                time.sleep(random.randint(65, 153))
                # create detailed page
                detailed_page = context.new_page()
                stealth_sync(detailed_page)
                print(f"Завантаження: {full_link}")
                detailed_page.goto(full_link, timeout=60000, wait_until="networkidle")
                detailed_html = detailed_page.content()
                details = parse_detailed(detailed_html)
                # hash_obj = get_text_hash(details.get("description"))
                hash_obj = get_text_hash(ad_data["Заголовок"])
                # add to main dict
                ad_data["Опис"] = details.get("description")
                ad_data["Хеш заголовку"] = hash_obj
                ad_data["Вид об'єкта"] = details.get("Вид об'єкта")
                ad_data["Поверх"] = details.get("Поверх")
                ad_data["Поверховість"] = details.get("Поверховість")
                ad_data["Кількість кімнат"] = details.get("Кількість кімнат")
                ad_data["Опалення"] = details.get("Опалення")
                ad_data["Клас житла"] = details.get("Клас житла")
                ad_data["Район"] = details.get("offers", {}).get("areaServed", {}).get("name")
                ad_data["Автор"] = details.get("author")
                ad_data["Площа кухні"] = details.get("Площа кухні")
                ad_data["Фото"] = details.get("image")
                ad_data["Ремонт"] = details.get("Ремонт")
                ad_data["Меблювання"] = details.get("Меблювання")
                ad_data["Тип стін"] = details.get("Тип стін")
                all_steps_ads[full_link] = ad_data
                detailed_page.close()
                is_duplicate = get_update_mongo_atlas(full_link, ad_data)
                if is_duplicate is not None and is_duplicate != full_link:
                    ad_data["!!! Ймовірний дублікат"] = is_duplicate
        list_page.close()

        # Тестовий режим: обробляємо тільки першу сторінку списку
        if first_page_only:
            print("🧪 Test mode: processing only first page, stopping.")
            break

        if not ads:
            break
        if not found_yesterday:
            break
        page_num += 1
        time.sleep(random.randint(67, 133))


def save_to_google_sheets(all_steps_ads):
    # get existing links
    first_data = google_sheets_manager.get_first_rows(200)
    headers = first_data[0]
    link_index = headers.index('Лінк')
    existing_links = {row[link_index] for row in first_data[1:]}
    # iterate over all ads
    for k, v in all_steps_ads.items():
        if k not in existing_links:
            now = datetime.now()
            yesterday = now - timedelta(days=1)
            yesterday_str = yesterday.strftime("%Y-%m-%d")
            new_row = {}
            # prepare new row
            new_row["Дата додавання"] = yesterday_str
            new_row["Лінк"] = k
            new_row["Заголовок"] = v.get("Заголовок")
            new_row["Ціна"] = v.get("Ціна")
            new_row["Вид об'єкта"] = v.get("Вид об'єкта")
            new_row["Площа"] = v.get("Площа")
            new_row["Опис"] = v.get("Опис")
            new_row["Хеш заголовку"] = v.get("Хеш заголовку")
            new_row["Поверх"] = v.get("Поверх")
            new_row["Поверховість"] = v.get("Поверховість")
            new_row["Кількість кімнат"] = v.get("Кількість кімнат")
            new_row["Опалення"] = v.get("Опалення", "невідомо")
            new_row["Клас житла"] = v.get("Клас житла")
            new_row["Район"] = v.get("Район")
            new_row["Автор"] = v.get("Автор")
            new_row["Площа кухні"] = v.get("Площа кухні")
            new_row["Фото"] = v.get("Фото")
            new_row["Ремонт"] = v.get("Ремонт")
            new_row["Меблювання"] = v.get("Меблювання")
            new_row["Тип стін"] = v.get("Тип стін", "невідомо")
            new_row["Тип планування (llm)"] = v.get("Тип планування (llm)", "невідомо")
            new_row["Кількість фото"] = len(v.get("Фото")) if v.get("Фото") else "0"
            new_row["Житловий стан на фото (llm)"] = v.get("Житловий стан на фото (llm)", "невідомо")
            # # additional data
            # additional_data = {
            #     "Ймовірний дублікат": v.get("!!! Ймовірний дублікат", "Ні")
            # }
            # new_row["Додатково"] = json.dumps(additional_data, ensure_ascii=False)
            # add to sheets
            google_sheets_manager.add_row(new_row)
            # wait to avoid limits
            time.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OLX parser")
    parser.add_argument(
        "--first-page-only",
        action="store_true",
        help="For local testing: process only the first page of listings",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Use cached data from .olx_first_page_cache.json instead of scraping OLX",
    )
    args = parser.parse_args()

    start = time.perf_counter()
    base_url = (
        "https://www.olx.ua/uk/nedvizhimost/kvartiry/"
        "prodazha-kvartir/lvov/"
        "?currency=USD"
        "&search[filter_enum_number_of_rooms_string][0]=odnokomnatnye"
        "&search[filter_enum_number_of_rooms_string][1]=dvuhkomnatnye"
        "&search%5Border%5D=created_at%3Adesc"
        # "&search[filter_enum_apartments_object_type][0]=secondary_market"
        "&search[filter_enum_eoselia][0]=1"
    )
    all_steps_ads = {}

    if args.use_cache:
        if not os.path.exists(CACHE_FILE):
            print(f"❌ Cache file not found: {CACHE_FILE}")
            print("Run first with --first-page-only to create the cache.")
            raise SystemExit(1)
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            all_steps_ads = json.load(f)
        print(f"📦 Loaded {len(all_steps_ads)} ads from cache {CACHE_FILE}")
    else:
        use_system_chromium = args.first_page_only or os.environ.get("USE_SYSTEM_CHROMIUM") == "1"
        p, browser, context = create_stealth_context(headless=True, use_system_chromium=use_system_chromium)
        try:
            for step in range(2):
                time.sleep(random.randint(60, 115))
                step += 1
                print(f"Step number {step}")
                getch_olx_data(all_steps_ads, base_url, context, first_page_only=args.first_page_only)
        finally:
            browser.close()
            p.stop()

    if args.first_page_only:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(all_steps_ads, f, ensure_ascii=False, indent=2)
        print(f"💾 Cache saved to {CACHE_FILE}")

    print(f"\nЗнайдено {len(all_steps_ads)} оголошень:")
    # add planning type by llm for each ads
    ai_response = ai_bot.ask_planning_type(all_steps_ads)
    for link, p_type in ai_response.items():
        if link in all_steps_ads:
            all_steps_ads[link]['Тип планування (llm)'] = p_type
    # check all images by llm
    for link, v in all_steps_ads.items():
        if v["Вид об'єкта"] == "Вторинний ринок":
            images_list = []
            for photo in v["Фото"]:
                image_bytes, content_type = get_image_for_llm(photo)
                if image_bytes and content_type:
                    image_tuple = (image_bytes, content_type)
                    images_list.append(image_tuple)
            v["Кількість фото "] = len(v.get("Фото"))
            # TODO: Implement batch processing logic to handle more than 3 images
            # Current limit: 3 images per request due to model restriction
            images_to_process = images_list[:3]
            try:
                v["Житловий стан на фото (llm)"] = vision_assistant.check_condition(images_to_process)
            except Exception as e:
                time.sleep(60)
                #TODO: Implement retry logic with exponential backoff for better error handling
                v["Житловий стан на фото (llm)"] = vision_assistant.check_condition(images_to_process)
            time.sleep(20)
    # show all ads in terminal
    for k, v in all_steps_ads.items():
        print(f"{k}---{v}")
    # save to google sheet
    save_to_google_sheets(all_steps_ads)
    # send ads to email
    send_html_email("Test olx", all_steps_ads)
    # calculate spended time
    end = time.perf_counter()
    print(f"Час виконання: {end - start:.3f} сек")
