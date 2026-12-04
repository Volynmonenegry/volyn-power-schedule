import argparse
import datetime
import io
import json
import os
import re
import sys
import time
import requests
from PIL import Image, ImageDraw, ImageFont

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = None

# --- НАЛАШТУВАННЯ TELEGRAM (токен і канал беремо ТІЛЬКИ зі змінних середовища) ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
STATE_FILE = "state.json"
TOMORROW_STATE_FILE = "state_tomorrow.json"
LOG_FILE = "history.log"

# --- НАЛАШТУВАННЯ API ВОЛИНЬОБЛЕНЕРГО ---
API_BASE_URL = "https://api-voe-poweron.inneti.net"

# --- НАЛАШТУВАННЯ ТАБЛИЦІ ---
CELL_WIDTH = 28
CELL_HEIGHT = 36
NUM_QUEUES = 12
NUM_INTERVALS = 48

MARGIN_LEFT = 90
MARGIN_TOP = 110
MARGIN_RIGHT = 140
MARGIN_BOTTOM = 250

IMG_WIDTH = MARGIN_LEFT + (NUM_INTERVALS * CELL_WIDTH) + MARGIN_RIGHT
IMG_HEIGHT = MARGIN_TOP + (NUM_QUEUES * CELL_HEIGHT) + MARGIN_BOTTOM

# Початкові кольори
COLOR_BG = (255, 255, 255)
COLOR_GRID = (200, 200, 200)
COLOR_TEXT = (30, 30, 30)
COLOR_TEXT_LIGHT = (120, 120, 120)
COLOR_POWER_ON = (232, 245, 233)
COLOR_POWER_OFF = (76, 175, 80)

# Кольори штрихування для змін
COLOR_ADDED_OFF = (56, 142, 60)
COLOR_REMOVED_OFF = (200, 230, 201)
COLOR_HATCH_DARK = (27, 94, 32)
COLOR_HATCH_LIGHT = (129, 199, 132)

# Смужки оновлення та поточного часу
COLOR_SITE_UPDATE_LINE = (234, 179, 8)
COLOR_NOW_LINE = (34, 197, 94)

queues = ["1.1", "1.2", "2.1", "2.2", "3.1", "3.2", "4.1", "4.2", "5.1", "5.2", "6.1", "6.2"]

DEBUG_QUEUES = {
    "1.1": "08:00-11:00, 18:00-21:00",
    "2.2": "12:00-15:30",
    "4.1": "00:00-02:00, 14:00-16:00",
}


def get_now():
    if KYIV_TZ is not None:
        return datetime.datetime.now(KYIV_TZ).replace(tzinfo=None)
    return datetime.datetime.now()


def parse_iso_to_kyiv_naive(iso_str):
    """
    Перетворює дату з API у київський час без tzinfo.
    Якщо після перерахунку з UTC час виходить у майбутньому,
    значить API вже віддав місцевий час із позначкою UTC — беремо його як є.
    """
    if not iso_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt

        raw = dt.replace(tzinfo=None)
        if KYIV_TZ is None:
            return raw

        converted = dt.astimezone(KYIV_TZ).replace(tzinfo=None)
        if converted > get_now() + datetime.timedelta(minutes=2):
            return raw
        return converted
    except Exception:
        return None


def serialize_data(data_dict):
    if data_dict is None:
        return None
    return {f"{r}:{c}": bool(v) for (r, c), v in data_dict.items() if v}


def deserialize_data(raw_dict):
    if raw_dict is None:
        return None
    result = {}
    for key, val in raw_dict.items():
        if val:
            r_str, c_str = key.split(":")
            result[(int(r_str), int(c_str))] = True
    return result


def load_state(path=STATE_FILE, schedule_date=None):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw or raw == "{}":
            return None
        payload = json.loads(raw)
        target_date = (schedule_date or get_now().date()).isoformat()
        if payload.get("date") != target_date:
            return None
        return deserialize_data(payload.get("data"))
    except Exception as e:
        print(f"⚠️ Не вдалося прочитати {path}: {e}")
        return None


def save_state(data_dict, path=STATE_FILE, schedule_date=None):
    target_date = (schedule_date or get_now().date()).isoformat()
    payload = {
        "date": target_date,
        "data": serialize_data(data_dict),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def load_state_raw(path=STATE_FILE):
    """Повертає (дата_у_файлі, дані) без перевірки на поточний день."""
    if not os.path.exists(path):
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw or raw == "{}":
            return None, None
        payload = json.loads(raw)
        return payload.get("date"), deserialize_data(payload.get("data"))
    except Exception:
        return None, None


def persist_state_to_git(paths):
    """
    У GitHub Actions одразу комітить файли стану в репозиторій.
    Без цього стан живе лише до кінця (або обриву) запуску, і новий запуск
    починає зі старого state.json та заново надсилає «новий» графік.
    """
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    import subprocess

    def run(*cmd, check=True):
        return subprocess.run(cmd, check=check, capture_output=True, text=True)

    try:
        branch = os.getenv("GITHUB_REF_NAME", "main")
        run("git", "config", "user.name", "github-actions[bot]")
        run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        for p in paths:
            if os.path.exists(p):
                run("git", "add", "-f", p)
        if run("git", "diff", "--cached", "--quiet", check=False).returncode == 0:
            return
        run("git", "commit", "-m", "Update schedule state [skip ci]")
        run("git", "pull", "--rebase", "--autostash", "origin", branch)
        run("git", "push", "origin", f"HEAD:{branch}")
        print("💾 Стан закомічено в репозиторій")
    except Exception as e:
        err = getattr(e, "stderr", "") or str(e)
        print(f"⚠️ Не вдалося закомітити стан: {err}")


def append_change_log(caption_html, log_path=LOG_FILE):
    plain_text = re.sub(r"<[^>]+>", "", caption_html).strip()
    timestamp = get_now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"[{timestamp}]\n{plain_text}\n{'-' * 40}\n"
    print(f"📝 Запис у {log_path}:\n{entry.strip()}")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(entry)


def draw_hatched_rect(draw, coords, base_color, hatch_color, step=8):
    x1, y1, x2, y2 = coords
    draw.rectangle([x1, y1, x2, y2], fill=base_color, outline=COLOR_GRID, width=1)

    width = int(x2 - x1)
    height = int(y2 - y1)
    if width <= 0 or height <= 0:
        return

    hatch_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    h_draw = ImageDraw.Draw(hatch_img)
    rgba_hatch = (*hatch_color, 210)

    for offset in range(-height, width + height, step):
        h_draw.line(
            [(offset, height), (offset + height, 0)],
            fill=rgba_hatch,
            width=2,
        )

    base_img = Image.new("RGBA", (width, height), (*base_color, 255))
    combined = Image.alpha_composite(base_img, hatch_img).convert("RGB")
    draw._image.paste(combined, (int(x1), int(y1)))
    draw.rectangle([x1, y1, x2, y2], outline=COLOR_GRID, width=1)


def time_to_x(dt_obj, schedule_date):
    if dt_obj.date() < schedule_date:
        return float(MARGIN_LEFT)
    if dt_obj.date() > schedule_date:
        return float(MARGIN_LEFT + NUM_INTERVALS * CELL_WIDTH)

    minutes_from_midnight = dt_obj.hour * 60 + dt_obj.minute + dt_obj.second / 60.0
    slots = minutes_from_midnight / 30.0
    slots = max(0.0, min(float(NUM_INTERVALS), slots))
    return MARGIN_LEFT + slots * CELL_WIDTH


def classify_cells(current_data, prev_data):
    cell_states = {}
    for row in range(NUM_QUEUES):
        for col in range(NUM_INTERVALS):
            key = (row, col)
            now_off = bool(current_data.get(key, False))

            if prev_data is None:
                cell_states[key] = "off" if now_off else "on"
            else:
                was_off = bool(prev_data.get(key, False))
                if now_off and not was_off:
                    cell_states[key] = "added_off"
                elif not now_off and was_off:
                    cell_states[key] = "removed_off"
                elif now_off:
                    cell_states[key] = "off"
                else:
                    cell_states[key] = "on"
    return cell_states


def count_main_queues_off_in_slot(cell_states, col_idx):
    active_groups = set()
    for row in range(NUM_QUEUES):
        if cell_states[(row, col_idx)] in ("off", "added_off"):
            main_group = queues[row].split(".")[0]
            active_groups.add(main_group)
    return len(active_groups)


def load_fonts():
    font_candidates = [
        ("segoeui.ttf", "segoeuib.ttf"),
        ("arial.ttf", "arialbd.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]
    for reg_path, bold_path in font_candidates:
        try:
            return (
                ImageFont.truetype(reg_path, 14),
                ImageFont.truetype(bold_path, 16),
                ImageFont.truetype(bold_path, 20),
                ImageFont.truetype(bold_path, 28),
                ImageFont.truetype(bold_path, 34),
            )
        except IOError:
            continue
    default_font = ImageFont.load_default()
    return default_font, default_font, default_font, default_font, default_font


def create_schedule_image(
    power_off_data,
    prev_data=None,
    site_update_dt=None,
    schedule_date=None,
    output_path=None,
    no_outages=False,
):
    print("Починаємо малювати картинку...")
    now = get_now()
    schedule_date = schedule_date or now.date()
    update_dt = site_update_dt or now

    img = Image.new("RGB", (IMG_WIDTH, IMG_HEIGHT), COLOR_BG)
    draw = ImageDraw.Draw(img)

    font_small, font_bold, font_title, font_logo, font_banner = load_fonts()

    effective_data = {} if no_outages else (power_off_data or {})
    cell_states = classify_cells(effective_data, prev_data)

    for row in range(NUM_QUEUES):
        for col in range(NUM_INTERVALS):
            x1 = MARGIN_LEFT + (col * CELL_WIDTH)
            y1 = MARGIN_TOP + (row * CELL_HEIGHT)
            x2 = x1 + CELL_WIDTH
            y2 = y1 + CELL_HEIGHT

            state = cell_states[(row, col)]
            if state == "off":
                draw.rectangle([x1, y1, x2, y2], fill=COLOR_POWER_OFF, outline=COLOR_GRID, width=1)
            elif state == "added_off":
                draw_hatched_rect(draw, (x1, y1, x2, y2), COLOR_ADDED_OFF, COLOR_HATCH_DARK)
            elif state == "removed_off":
                draw_hatched_rect(draw, (x1, y1, x2, y2), COLOR_REMOVED_OFF, COLOR_HATCH_LIGHT)
            else:
                draw.rectangle([x1, y1, x2, y2], fill=COLOR_POWER_ON, outline=COLOR_GRID, width=1)

    logo_text = "Волинь Вимкнення"
    draw.text((25, 35), logo_text, fill=COLOR_POWER_OFF, font=font_logo, anchor="lm")

    bbox = draw.textbbox((0, 0), logo_text, font=font_logo)
    bolt_x = 25 + (bbox[2] - bbox[0]) + 12
    bolt_points = [
        (bolt_x + 10, 18), (bolt_x + 20, 18), (bolt_x + 10, 30),
        (bolt_x + 22, 30), (bolt_x, 48), (bolt_x + 8, 34), (bolt_x - 2, 34),
    ]
    draw.polygon(bolt_points, fill=COLOR_POWER_OFF)

    sched_label = schedule_date.strftime("%d.%m.%Y")
    upd_label = update_dt.strftime("%d.%m.%Y %H:%M")
    update_badge_text = f"Графік: {sched_label} | Оновлено: {upd_label}"
    draw.text((IMG_WIDTH - 25, 35), update_badge_text, fill=COLOR_TEXT_LIGHT, font=font_title, anchor="rm")

    grid_bottom_y = MARGIN_TOP + (NUM_QUEUES * CELL_HEIGHT)
    grid_right_x = MARGIN_LEFT + (NUM_INTERVALS * CELL_WIDTH)
    for hour in range(24):
        x_start = MARGIN_LEFT + (hour * 2 * CELL_WIDTH)
        draw.text((x_start, 75), f"{hour:02d}", fill=COLOR_TEXT, font=font_bold, anchor="lm")
        draw.line([(x_start, MARGIN_TOP), (x_start, grid_bottom_y)], fill=COLOR_GRID, width=1)
        x_half = x_start + CELL_WIDTH
        draw.line([(x_half, MARGIN_TOP - 15), (x_half, MARGIN_TOP)], fill=COLOR_TEXT, width=2)

    x_last_col_start = MARGIN_LEFT + (47 * CELL_WIDTH)
    draw.text((x_last_col_start + (CELL_WIDTH / 2), 75), "24", fill=COLOR_TEXT, font=font_bold, anchor="mm")

    right_col_x1 = grid_right_x + 25
    right_col_x2 = IMG_WIDTH - 15
    right_col_center_x = right_col_x1 + ((right_col_x2 - right_col_x1) / 2)

    draw.rectangle([right_col_x1, MARGIN_TOP - 35, right_col_x2, MARGIN_TOP - 5], outline=COLOR_GRID, width=1)
    draw.text((right_col_center_x, MARGIN_TOP - 20), "год", fill=COLOR_TEXT, font=font_small, anchor="mm")

    for row in range(NUM_QUEUES):
        y1 = MARGIN_TOP + (row * CELL_HEIGHT)
        y_center = y1 + (CELL_HEIGHT / 2)
        draw.rectangle([right_col_x1, y1, right_col_x2, y_center + (CELL_HEIGHT / 2)], outline=COLOR_GRID, width=1)

        f = font_bold if queues[row].endswith(".1") else font_small
        draw.text((30, y_center), queues[row], fill=COLOR_TEXT, font=f, anchor="lm")

        off_slots = sum(1 for c in range(NUM_INTERVALS) if cell_states[(row, c)] in ("off", "added_off"))
        total_h = off_slots * 0.5
        sum_text = f"{total_h:.1f}"
        draw.text((right_col_center_x, y_center), sum_text, fill=COLOR_TEXT, font=font_bold if total_h > 0 else font_small, anchor="mm")

    summary_y = grid_bottom_y + 18
    draw.text((25, summary_y), "Черг:", fill=COLOR_TEXT, font=font_bold, anchor="lm")
    for hour in range(24):
        c1 = hour * 2
        c2 = c1 + 1
        q_count_first = count_main_queues_off_in_slot(cell_states, c1)
        q_count_second = count_main_queues_off_in_slot(cell_states, c2)
        q_val = max(q_count_first, q_count_second) * 1.0
        x_hour_center = MARGIN_LEFT + (hour * 2 * CELL_WIDTH) + CELL_WIDTH
        draw.text((x_hour_center, summary_y), f"{q_val:.1f}", fill=COLOR_TEXT if q_val > 0 else COLOR_TEXT_LIGHT, font=font_bold if q_val > 0 else font_small, anchor="mm")

    if no_outages or len(effective_data) == 0:
        banner_w = 420
        banner_h = 66
        bx1 = MARGIN_LEFT + ((grid_right_x - MARGIN_LEFT) - banner_w) / 2
        by1 = MARGIN_TOP + ((grid_bottom_y - MARGIN_TOP) - banner_h) / 2
        bx2 = bx1 + banner_w
        by2 = by1 + banner_h

        draw.rectangle([bx1, by1, bx2, by2], fill=(255, 255, 255), outline=(46, 125, 50), width=3)
        draw.text(((bx1 + bx2) / 2, (by1 + by2) / 2), "БЕЗ ВІДКЛЮЧЕНЬ!", fill=(27, 94, 32), font=font_banner, anchor="mm")

    site_x = time_to_x(update_dt, schedule_date)
    now_x = time_to_x(now, schedule_date)
    draw.line([(site_x, MARGIN_TOP - 8), (site_x, grid_bottom_y + 6)], fill=COLOR_SITE_UPDATE_LINE, width=3)
    if now.date() == schedule_date:
        draw.line([(now_x, MARGIN_TOP - 8), (now_x, grid_bottom_y + 6)], fill=COLOR_NOW_LINE, width=3)

    # Легенда у 3 широкі колонки без накладання текстів
    leg_y1 = summary_y + 34
    leg_y2 = leg_y1 + 28

    col1_x = 25
    col2_x = 500
    col3_x = IMG_WIDTH - 340

    draw.rectangle([col1_x, leg_y1, col1_x + 30, leg_y1 + 20], fill=COLOR_POWER_OFF)
    draw.text((col1_x + 40, leg_y1 + 10), "Відсутнє електропостачання", fill=COLOR_TEXT, font=font_small, anchor="lm")

    draw_hatched_rect(draw, (col1_x, leg_y2, col1_x + 30, leg_y2 + 20), COLOR_ADDED_OFF, COLOR_HATCH_DARK)
    draw.text((col1_x + 40, leg_y2 + 10), "Відсутнє світло (додано)", fill=COLOR_TEXT, font=font_small, anchor="lm")

    draw.rectangle([col2_x, leg_y1, col2_x + 30, leg_y1 + 20], fill=COLOR_POWER_ON, outline=COLOR_GRID)
    draw.text((col2_x + 40, leg_y1 + 10), "Наявне електропостачання", fill=COLOR_TEXT, font=font_small, anchor="lm")

    draw_hatched_rect(draw, (col2_x, leg_y2, col2_x + 30, leg_y2 + 20), COLOR_REMOVED_OFF, COLOR_HATCH_LIGHT)
    draw.text((col2_x + 40, leg_y2 + 10), "Наявне світло (прибрано)", fill=COLOR_TEXT, font=font_small, anchor="lm")

    draw.line([(col3_x, leg_y1), (col3_x, leg_y1 + 20)], fill=COLOR_SITE_UPDATE_LINE, width=3)
    draw.text((col3_x + 12, leg_y1 + 10), "Оновлення на сайті", fill=COLOR_TEXT, font=font_small, anchor="lm")
    draw.text((IMG_WIDTH - 25, leg_y1 + 10), update_dt.strftime("%d.%m %H:%M"), fill=COLOR_TEXT_LIGHT, font=font_small, anchor="rm")

    draw.line([(col3_x, leg_y2), (col3_x, leg_y2 + 20)], fill=COLOR_NOW_LINE, width=3)
    draw.text((col3_x + 12, leg_y2 + 10), "Поточний час", fill=COLOR_TEXT, font=font_small, anchor="lm")
    draw.text((IMG_WIDTH - 25, leg_y2 + 10), now.strftime("%d.%m %H:%M"), fill=COLOR_TEXT_LIGHT, font=font_small, anchor="rm")

    if not output_path:
        output_path = f"schedule_{schedule_date.isoformat()}_{update_dt.strftime('%H-%M')}.png"

    img.save(output_path)
    print(f"✅ Картинку успішно згенеровано та збережено як {output_path}!")
    return output_path


def _is_outage_pixel(rgb):
    r, g, b = [int(v) for v in rgb[:3]]
    brightness = (r + g + b) / 3.0
    return brightness < 125 and (b - r) >= 25


def _sample_cell_is_outage(pixels, width, height, cx, cy, slot_w, row_h):
    offsets = (-0.22, 0.0, 0.22)
    outage_votes = 0
    total_votes = 0

    for ox in offsets:
        for oy in offsets:
            px = int(cx + ox * slot_w)
            py = int(cy + oy * row_h)
            if 0 <= px < width and 0 <= py < height:
                total_votes += 1
                if _is_outage_pixel(pixels[px, py]):
                    outage_votes += 1

    return total_votes > 0 and outage_votes > (total_votes / 2.0)


def parse_gpv_image_to_data(image_bytes):
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    width, height = img.size
    pixels = img.load()

    # Межі сітки виміряні на реальній картинці ГПВ 1750x2250:
    # 24 колонки по ~65 px (x: 176..1736), 12 рядків по 60 px.
    if width == 1750 and height == 2250:
        top_bounds = (176, 420, 1736, 1140)
        bot_bounds = (176, 1311, 1736, 2031)
    else:
        x1 = int(width * 0.1006)
        x2 = int(width * 0.992)
        top_bounds = (x1, int(height * 0.1867), x2, int(height * 0.5067))
        bot_bounds = (x1, int(height * 0.5827), x2, int(height * 0.9027))

    power_off_data = {}
    blocks = [
        (top_bounds, 0),
        (bot_bounds, 24),
    ]

    for (bx1, by1, bx2, by2), col_offset in blocks:
        block_w = max(1, bx2 - bx1)
        block_h = max(1, by2 - by1)
        slot_w = block_w / 24.0
        row_h = block_h / float(NUM_QUEUES)

        for r in range(NUM_QUEUES):
            cy = by1 + (r + 0.5) * row_h
            for c in range(24):
                cx = bx1 + (c + 0.5) * slot_w
                if _sample_cell_is_outage(pixels, width, height, cx, cy, slot_w, row_h):
                    power_off_data[(r, col_offset + c)] = True

    return power_off_data, True


def describe_data(data, label=""):
    """Друкує розпізнані інтервали по чергах, щоб легко звірити з картинкою."""
    def t(c):
        return f"{c // 2:02d}:{30 * (c % 2):02d}"
    print(f"📋 Розпізнано {label}: {len(data)} слотів")
    for r, q in enumerate(queues):
        cols = sorted(c for (rr, c) in data if rr == r)
        if not cols:
            continue
        segs, start, prev = [], cols[0], cols[0]
        for c in cols[1:]:
            if c != prev + 1:
                segs.append((start, prev))
                start = c
            prev = c
        segs.append((start, prev))
        print(f"   {q}: " + ", ".join(f"{t(a)}-{t(b + 1)}" for a, b in segs))


def _fetch_single_option(option_key, headers):
    api_url = f"{API_BASE_URL}/api/options"
    resp = requests.get(api_url, params={"option_key": option_key}, headers=headers, timeout=20)
    resp.raise_for_status()
    payload = resp.json()

    # API інколи віддає просто список записів, інколи об'єкт Hydra
    if isinstance(payload, list):
        members = payload
    elif isinstance(payload, dict):
        members = None
        for key in ("hydra:member", "member", "items", "data"):
            if isinstance(payload.get(key), list):
                members = payload[key]
                break
        if members is None:
            if "value" in payload:
                members = [payload]
            else:
                raise ValueError(f"невідомий формат відповіді API: {str(payload)[:200]}")
    else:
        raise ValueError(f"невідомий тип відповіді API: {type(payload).__name__}")

    if not members:
        print(f"ℹ️ [{option_key}] API повернув порожній список: {str(payload)[:200]}")
    return [m for m in members if isinstance(m, dict)]


def _extract_schedule_from_member(item, default_date, save_as_name=None, headers=None):
    media_path = (item.get("value") or "").strip()
    print(f"RAW date з API: {item.get('date')}")
    site_update_dt = parse_iso_to_kyiv_naive(item.get("date"))
    sched_date = default_date

    if not media_path:
        return {}, site_update_dt, sched_date, False, True

    img_url = media_path if media_path.startswith("http") else f"{API_BASE_URL}{media_path}"
    print(f"Завантажуємо таблицю графіка: {img_url}")

    img_resp = requests.get(img_url, headers={"User-Agent": headers["User-Agent"]}, timeout=25)
    img_resp.raise_for_status()

    if save_as_name:
        with open(save_as_name, "wb") as f:
            f.write(img_resp.content)
        print(f"💾 Збережено оригінальну картинку як {save_as_name}")

    power_off_data, parsed_ok = parse_gpv_image_to_data(img_resp.content)
    if not parsed_ok:
        return {}, site_update_dt, sched_date, False, False
    describe_data(power_off_data, label=str(sched_date))

    return power_off_data, site_update_dt, sched_date, True, True


def fetch_schedules_from_site(save_source_gpv=False, prefer_tomorrow=False):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    now = get_now()
    today_date = now.date()
    tomorrow_date = today_date + datetime.timedelta(days=1)

    results = {}
    any_ok = False

    found_today = None
    today_had_error = False
    for k in ["pw_gpv_image_today", "gpv_image_today"]:
        try:
            print(f"Запитуємо API: {API_BASE_URL}/api/options?option_key={k} ...")
            members = _fetch_single_option(k, headers)
            any_ok = True
            if members:
                found_today = members[-1]
                break
        except Exception as e:
            today_had_error = True
            print(f"⚠️ Помилка запиту ключа {k}: {e}")

    # Якщо хоч один запит упав і даних не знайдено — це збій, а не "БЕЗ ВІДКЛЮЧЕНЬ"
    if found_today is None and today_had_error:
        any_ok = False

    if found_today is None:
        results["today"] = {
            "data": {},
            "update_dt": None,
            "date": today_date,
            "found": False,
            "ok": any_ok,
        }
    else:
        try:
            data, upd_dt, s_date, found_sched, parsed_ok = _extract_schedule_from_member(
                found_today,
                default_date=today_date,
                save_as_name=("source_gpv_today.png" if save_source_gpv else None),
                headers=headers,
            )
            if save_source_gpv and os.path.exists("source_gpv_today.png"):
                with open("source_gpv_today.png", "rb") as src, open("source_gpv.png", "wb") as dst:
                    dst.write(src.read())

            results["today"] = {
                "data": data if parsed_ok else {},
                "update_dt": upd_dt,
                "date": s_date,
                "found": found_sched if parsed_ok else False,
                "ok": parsed_ok,
            }
            if parsed_ok:
                print(f"✅ [today] Розпізнано слотів відключень: {len(data)}")
        except Exception as e:
            print(f"❌ Помилка завантаження/парсингу today: {e}")
            results["today"] = {
                "data": {},
                "update_dt": None,
                "date": today_date,
                "found": False,
                "ok": False,
            }

    found_tomorrow = None
    for k in ["pw_gpv_image_tomorrow", "gpv_image_tomorrow"]:
        try:
            print(f"Запитуємо API: {API_BASE_URL}/api/options?option_key={k} ...")
            members = _fetch_single_option(k, headers)
            if members:
                candidate = members[-1]
                cand_val = (candidate.get("value") or "").strip()
                cand_dt = parse_iso_to_kyiv_naive(candidate.get("date"))
                is_stale = cand_dt is not None and cand_dt.date() < today_date
                if cand_val and not is_stale:
                    found_tomorrow = candidate
                    break
        except Exception as e:
            print(f"⚠️ Помилка запиту ключа {k}: {e}")

    if found_tomorrow is None:
        results["tomorrow"] = None
    else:
        try:
            data, upd_dt, s_date, found_sched, parsed_ok = _extract_schedule_from_member(
                found_tomorrow,
                default_date=tomorrow_date,
                save_as_name=("source_gpv_tomorrow.png" if save_source_gpv else None),
                headers=headers,
            )
            if parsed_ok and found_sched:
                print(f"✅ [tomorrow] Розпізнано слотів відключень: {len(data)}")
                results["tomorrow"] = {
                    "data": data,
                    "update_dt": upd_dt,
                    "date": s_date,
                    "found": True,
                    "ok": True,
                }
            else:
                results["tomorrow"] = None
        except Exception as e:
            print(f"⚠️ Помилка завантаження/парсингу tomorrow: {e}")
            results["tomorrow"] = None

    return results


def fetch_data_from_site(save_source_gpv=False, tomorrow=False):
    schedules = fetch_schedules_from_site(save_source_gpv=save_source_gpv, prefer_tomorrow=tomorrow)
    chosen_key = "tomorrow" if (tomorrow and schedules.get("tomorrow")) else "today"
    entry = schedules.get(chosen_key) or {
        "data": {},
        "update_dt": None,
        "date": get_now().date(),
        "found": False,
        "ok": False,
    }
    return entry["data"], entry["update_dt"], entry["found"], entry["ok"]


def parse_intervals_into_data(data_dict, queue_name, time_ranges):
    if queue_name not in queues:
        print(f"⚠️ Чергу '{queue_name}' не знайдено у списку черг.")
        return

    row_idx = queues.index(queue_name)
    cleaned = time_ranges.replace("\xa0", " ").replace("\n", " ")
    intervals = re.findall(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", cleaned)

    for start_h, start_m, end_h, end_m in intervals:
        start_h, start_m, end_h, end_m = map(int, (start_h, start_m, end_h, end_m))
        start_col = start_h * 2 + (1 if start_m >= 30 else 0)
        end_col = end_h * 2 + (1 if end_m >= 30 else 0)
        if end_h == 24:
            end_col = 48

        for c in range(start_col, end_col):
            if 0 <= c < 48:
                data_dict[(row_idx, c)] = True


def build_debug_schedule(debug_queues):
    debug_data = {}
    for q_name, ranges_str in debug_queues.items():
        parse_intervals_into_data(debug_data, q_name, ranges_str)
    return debug_data


def apply_queue_overrides(base_data, overrides):
    data = dict(base_data)
    for queue_name, ranges_str in overrides:
        if queue_name not in queues:
            print(f"⚠️ Чергу '{queue_name}' не знайдено у списку черг.")
            continue

        row_idx = queues.index(queue_name)
        for key in [k for k in data if k[0] == row_idx]:
            del data[key]

        if ranges_str.strip():
            parse_intervals_into_data(data, queue_name, ranges_str)
            print(f"🛠️ Черга {queue_name}: задано інтервали '{ranges_str}'")
        else:
            print(f"🧹 Черга {queue_name}: інтервали очищено")

    return data


def build_queue_summary(current_data):
    """Рядок «в середньому N годин на чергу» + години по кожній черзі у 3 стовпці."""
    hours = {}
    for r, q in enumerate(queues):
        slots = sum(1 for c in range(NUM_INTERVALS) if current_data.get((r, c)))
        hours[q] = slots * 0.5

    avg = sum(hours.values()) / len(queues)
    lines = [f"🪫 В середньому {avg:.1f} годин на чергу"]

    # стовпці: 1.1-2.2 | 3.1-4.2 | 5.1-6.2
    for i in range(4):
        row = []
        for col in range(3):
            q = queues[col * 4 + i]
            row.append(f"◾️ <b>{q}</b> {hours[q]:.1f}")
        lines.append("  ".join(row))
    return "\n".join(lines)


def generate_caption(current_data, prev_data, is_empty, schedule_date=None):
    target_date = schedule_date or get_now().date()
    date_str = target_date.strftime("%d.%m.%Y")
    action = "Додано" if prev_data is None else "Оновлено"
    header = f"📌 <b>{date_str} - {action} ГПВ</b>"

    if is_empty:
        return header + "\n\n✅ <b>БЕЗ ВІДКЛЮЧЕНЬ!</b>"

    base = header + "\n" + build_queue_summary(current_data)

    if prev_data is None:
        return base

    added_slots = []
    removed_slots = []

    for row in range(NUM_QUEUES):
        for col in range(NUM_INTERVALS):
            now_off = bool(current_data.get((row, col), False))
            was_off = bool(prev_data.get((row, col), False))

            if now_off and not was_off:
                added_slots.append((row, col))
            elif not now_off and was_off:
                removed_slots.append((row, col))

    if not added_slots and not removed_slots:
        return base + "\n\n🤷‍♂️ Змін немає."

    def get_intervals(slots):
        by_row = {}
        for r, c in slots:
            by_row.setdefault(r, []).append(c)

        result = []
        for r, cols in by_row.items():
            cols.sort()
            start = cols[0]
            prev = cols[0]
            for c in cols[1:]:
                if c == prev + 1:
                    prev = c
                else:
                    result.append((r, start, prev))
                    start = c
                    prev = c
            result.append((r, start, prev))
        return result

    def build_section(slots, emoji, title, sign):
        total_h = len(slots) * 0.5
        groups = {}
        for r, st, en in get_intervals(slots):
            sh, sm = st // 2, 30 if st % 2 else 0
            eh, em = (en + 1) // 2, 30 if (en + 1) % 2 else 0
            if eh == 24:
                em = 0
            time_str = f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"
            dur = (en - st + 1) * 0.5
            groups.setdefault((time_str, dur), []).append(queues[r])

        text = f"{emoji} <b>{title} ({sign}{total_h:.1f}):</b>\n"
        for (time_str, dur), q_list in groups.items():
            text += f"◾️ {', '.join(q_list)}: {sign}{dur:.1f}  {time_str}\n"
        return text.strip()

    parts = [base]
    # 🔴 червоний — відключення додали, 🟢 зелений — відключення прибрали
    if added_slots:
        parts.append(build_section(added_slots, "🔴", "Додано відключення", "+"))
    if removed_slots:
        parts.append(build_section(removed_slots, "🟢", "Прибрано відключення", "-"))

    return "\n\n".join(parts)


TELEGRAM_CAPTION_LIMIT = 1024  # ліміт Telegram для підпису до фото
TELEGRAM_MESSAGE_LIMIT = 4000  # ліміт звичайного повідомлення (з запасом)


def _visible_len(html_text):
    return len(re.sub(r"<[^>]+>", "", html_text))


def split_caption(caption):
    """Ділить підпис на частину під фото (до 1024 символів) і решту."""
    if _visible_len(caption) <= TELEGRAM_CAPTION_LIMIT:
        return caption, ""

    blocks = caption.split("\n\n")
    head_blocks = []
    for block in blocks:
        candidate = "\n\n".join(head_blocks + [block])
        if _visible_len(candidate) > TELEGRAM_CAPTION_LIMIT:
            break
        head_blocks.append(block)

    if not head_blocks:
        head_blocks = [blocks[0]]

    rest = "\n\n".join(blocks[len(head_blocks):])
    return "\n\n".join(head_blocks), rest


def _chunk_text(text, limit=TELEGRAM_MESSAGE_LIMIT):
    chunks, current = [], ""
    for line in text.split("\n"):
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def send_to_telegram(image_path, caption="Оновлений графік відключень ⚡"):
    if not BOT_TOKEN or not CHANNEL_ID:
        print("⚠️ Не задано BOT_TOKEN або CHANNEL_ID — пропускаємо відправку в Telegram.")
        return

    head, rest = split_caption(caption)

    print(f"Відправляємо {image_path} в Telegram...")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(image_path, "rb") as photo:
            files = {"photo": photo}
            data = {
                "chat_id": CHANNEL_ID,
                "caption": head,
                "parse_mode": "HTML",
            }
            response = requests.post(url, files=files, data=data, timeout=30)
            if response.status_code == 200:
                print("✅ Картинку успішно відправлено в канал!")
            else:
                print(f"❌ Помилка відправки в Telegram: {response.text}")
                return

        if rest:
            msg_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
            for chunk in _chunk_text(rest):
                r = requests.post(
                    msg_url,
                    data={"chat_id": CHANNEL_ID, "text": chunk, "parse_mode": "HTML"},
                    timeout=30,
                )
                if r.status_code != 200:
                    print(f"❌ Помилка відправки продовження: {r.text}")
    except Exception as e:
        print(f"Помилка відправки: {e}")


def parse_cli_args():
    parser = argparse.ArgumentParser(description="Моніторинг графіків вимкнень + дебаг черг")
    parser.add_argument("--once", action="store_true", help="Виконати одну перевірку та завершитися")
    parser.add_argument("--debug", action="store_true", help="Тестовий режим на основі DEBUG_QUEUES та --set")
    parser.add_argument("--live-override", action="store_true", help="Взяти графік з API та накласти --set")
    parser.add_argument("--with-prev", action="store_true", help="Порівняти зі збереженим станом")
    parser.add_argument("--tomorrow", action="store_true", help="Обрати графік на завтра (якщо є)")
    parser.add_argument(
        "--set",
        nargs=2,
        metavar=("ЧЕРГА", "ІНТЕРВАЛИ"),
        action="append",
        default=[],
        help='Задати інтервали для черги, наприклад: --set 1.1 "08:00-11:00, 18:00-21:00"',
    )
    parser.add_argument(
        "--no-outages",
        action="store_true",
        help="Режим БЕЗ ВІДКЛЮЧЕНЬ! (малює графік із написом БЕЗ ВІДКЛЮЧЕНЬ!)",
    )
    parser.add_argument("--send", action="store_true", help="Відправити згенеровану картинку в Telegram")
    parser.add_argument("--save-source-gpv", action="store_true", help="Зберегти вхідну картинку _GPV.png як source_gpv.png")
    return parser.parse_args()


def _process_slot_update(slot_name, entry, state_path, save_state_file=True):
    if not entry or not entry.get("ok"):
        print(f"⚠️ [{slot_name}] Помилка отримання даних — пропускаємо.")
        return None

    sched_date = entry.get("date") or get_now().date()
    site_update_dt = entry.get("update_dt")
    found_schedule = entry.get("found", False)
    current_data = entry.get("data") or {}

    if not found_schedule or len(current_data) == 0:
        current_data = {}

    last_data = load_state(state_path, schedule_date=sched_date)

    # Початок нового дня: графік, який уже відправляли як «завтра», є базою порівняння
    if slot_name == "today" and last_data is None:
        seed = load_state(TOMORROW_STATE_FILE, schedule_date=sched_date)
        if seed is not None:
            prev_date, prev_raw = load_state_raw(state_path)
            if (
                prev_raw is not None
                and prev_date != sched_date.isoformat()
                and current_data == prev_raw
                and current_data != seed
            ):
                print(f"⏳ [{slot_name}] API ще віддає вчорашній графік — чекаємо новий.")
                return None
            last_data = seed
            print(f"🌅 [{slot_name}] Новий день: за основу взято графік, відправлений як «завтра».")

    if current_data != last_data:
        is_empty = len(current_data) == 0
        print(f"🔄 [{slot_name}] Виявлено зміни в графіку ({sched_date})! Малюємо та відправляємо...")
        img_file = create_schedule_image(
            current_data,
            prev_data=last_data,
            site_update_dt=site_update_dt,
            schedule_date=sched_date,
            no_outages=is_empty,
        )
        caption = generate_caption(current_data, last_data, is_empty, schedule_date=sched_date)
        append_change_log(caption)
        send_to_telegram(img_file, caption=caption)
        if save_state_file:
            save_state(current_data, state_path, schedule_date=sched_date)
        return current_data

    print(f"[{slot_name}] Змін немає ({sched_date}).")
    if save_state_file:
        save_state(current_data, state_path, schedule_date=sched_date)
    return current_data


def process_all_slots(schedules):
    _process_slot_update("today", schedules.get("today"), STATE_FILE, save_state_file=True)
    if schedules.get("tomorrow"):
        _process_slot_update("tomorrow", schedules.get("tomorrow"), TOMORROW_STATE_FILE, save_state_file=True)
    persist_state_to_git([STATE_FILE, TOMORROW_STATE_FILE])


def run_single_check(save_source_gpv=False):
    print(f"\n[{get_now().strftime('%H:%M:%S')}] Перевіряємо оновлення (режим --once)...")
    schedules = fetch_schedules_from_site(save_source_gpv=save_source_gpv)
    process_all_slots(schedules)


if __name__ == "__main__":
    args = parse_cli_args()

    if args.debug:
        print("🛠️ Режим DEBUG...")
        if args.no_outages:
            img_file = create_schedule_image({}, prev_data=None, no_outages=True)
            if args.send:
                caption = generate_caption({}, None, True)
                append_change_log(caption)
                send_to_telegram(img_file, caption=caption)
            sys.exit(0)

        base_debug = build_debug_schedule(DEBUG_QUEUES)
        updated_debug = apply_queue_overrides(base_debug, args.set)
        prev_for_debug = base_debug if args.set else None
        is_empty = len(updated_debug) == 0
        img_file = create_schedule_image(
            updated_debug,
            prev_data=prev_for_debug,
            no_outages=is_empty,
        )
        if args.send:
            caption = generate_caption(updated_debug, prev_for_debug, is_empty)
            append_change_log(caption)
            send_to_telegram(img_file, caption=caption)
        sys.exit(0)

    if args.live_override:
        print("🧪 Режим LIVE-OVERRIDE: беремо дані з API та застосовуємо --set...")
        schedules = fetch_schedules_from_site(save_source_gpv=args.save_source_gpv, prefer_tomorrow=args.tomorrow)
        chosen = "tomorrow" if (args.tomorrow and schedules.get("tomorrow")) else "today"
        entry = schedules.get(chosen) or {}
        if not entry.get("ok"):
            print("⚠️ Не вдалося отримати дані з API.")
            sys.exit(1)

        site_data = entry.get("data") or {}
        site_update_dt = entry.get("update_dt")
        sched_date = entry.get("date") or get_now().date()
        override_data = {} if args.no_outages else apply_queue_overrides(site_data, args.set)

        if args.with_prev:
            st_file = "state_tomorrow.json" if chosen == "tomorrow" else STATE_FILE
            prev_for_live = load_state(st_file, schedule_date=sched_date)
        else:
            prev_for_live = site_data if (args.set or args.no_outages) else None

        is_empty = len(override_data) == 0
        img_file = create_schedule_image(
            override_data,
            prev_data=prev_for_live,
            site_update_dt=site_update_dt,
            schedule_date=sched_date,
            no_outages=is_empty,
        )
        if args.send:
            caption = generate_caption(override_data, prev_for_live, is_empty, schedule_date=sched_date)
            append_change_log(caption)
            send_to_telegram(img_file, caption=caption)
        sys.exit(0)

    if args.once:
        run_single_check(save_source_gpv=args.save_source_gpv)
        sys.exit(0)

    print("Бот запущений. Починаємо моніторинг у циклі...")
    while True:
        try:
            print(f"\n[{get_now().strftime('%H:%M:%S')}] Перевіряємо оновлення...")
            schedules = fetch_schedules_from_site(save_source_gpv=args.save_source_gpv)
            process_all_slots(schedules)
        except Exception as e:
            print(f"Сталася помилка під час циклу: {e}")

        print("Наступна перевірка через 1 хвилину...")
        time.sleep(60)
