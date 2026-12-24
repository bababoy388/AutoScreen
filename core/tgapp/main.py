# core/tgapp/main.py
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Dict, Optional
import configparser
import os
import sys
import io
import zipfile
import asyncio
import time
import hashlib
import hmac
import json
from urllib.parse import parse_qsl
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.types import FSInputFile, BufferedInputFile

# Добавляем корень проекта в sys.path, чтобы импортировать core.*
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from core.parser import Parser              # noqa: E402
from core.builder_graph import PlotConfig   # noqa: E402
from core.raw_plotter import RawPlotConfig  # noqa: E402
from core.tools import log_debug, log_exception  # noqa: E402

app = FastAPI()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_PROJECT_ROOT, 'config.ini')

app.mount("/static", StaticFiles(directory=BASE_DIR), name="static")


# ---------- Config ----------

def read_config() -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read(CONFIG_PATH, encoding='utf-8')
    return config


def is_user_allowed(user_id: int) -> bool:
    cfg = read_config()
    ids_str = cfg.get('AllowedUsers', 'user_ids', fallback='')
    if not ids_str.strip():
        return False
    allowed = [int(x.strip()) for x in ids_str.split(',') if x.strip().isdigit()]
    return user_id in allowed


def get_target_chat_id() -> int:
    """Читает chat_id из [Telegram]."""
    cfg = read_config()
    val = cfg.get('Telegram', 'chat_id', fallback='').strip()
    if not val:
        raise HTTPException(
            status_code=500,
            detail="Не задан chat_id в секции [Telegram] файла config.ini",
        )
    try:
        return int(val)
    except ValueError:
        raise HTTPException(
            status_code=500,
            detail=f"chat_id должен быть числом, получено: {val!r}",
        )


def require_telegram_user(
    init_data: Optional[str] = Header(None, alias="X-Telegram-Init-Data"),
) -> int:
    """Validate Telegram WebApp init data and return the signed user ID."""
    if not init_data:
        raise HTTPException(status_code=401, detail="Telegram init data is required")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Invalid Telegram init data")

    token = read_config().get('Telegram', 'token', fallback='')
    if not token:
        raise HTTPException(status_code=500, detail="Telegram token is not configured")

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(pairs.items())
    )
    secret_key = hmac.new(
        b"WebAppData", token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram init data")

    try:
        user = json.loads(pairs["user"])
        user_id = int(user["id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Invalid Telegram user data")

    if not is_user_allowed(user_id):
        raise HTTPException(status_code=403, detail="user not allowed")
    return user_id


def public_config(config: configparser.ConfigParser) -> dict:
    """Return editable configuration without exposing Telegram credentials."""
    result = {}
    for section in config.sections():
        if section == 'Telegram':
            continue
        result[section] = dict(config.items(section))
    return result


# ---------- Bot instance (только для отправки, без polling) ----------

_bot: Optional[Bot] = None


def get_bot() -> Bot:
    """Тот же токен, что у бота → сообщения придут от @smartmill_bot."""
    global _bot
    if _bot is None:
        token = read_config().get('Telegram', 'token')
        _bot = Bot(token=token)
    return _bot


@app.on_event("shutdown")
async def _shutdown():
    global _bot
    if _bot is not None:
        try:
            await _bot.session.close()
        except Exception:
            pass
        _bot = None


# ---------- Утилиты ----------

def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid datetime: {s}")


def _fmt_utc(dt: datetime) -> str:
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.strftime('%Y-%m-%dT%H:%M:%S.') + f"{dt_utc.microsecond // 1000:03d}Z"


async def _tg_send_message(chat_id: int, text: str) -> None:
    started = time.perf_counter()
    log_debug(f'Telegram async sendMessage start chat_id={chat_id} chars={len(text)}')
    try:
        await get_bot().send_message(chat_id, text, parse_mode=None)
        log_debug(
            f'Telegram async sendMessage done chat_id={chat_id} '
            f'elapsed={time.perf_counter() - started:.2f}s'
        )
    except Exception as e:
        log_exception(f'Telegram async sendMessage failed chat_id={chat_id}: {e}')
        raise


async def _tg_send_photo(chat_id: int, path: str, caption: str) -> None:
    file_size = os.path.getsize(path)
    started = time.perf_counter()
    log_debug(
        f'Telegram async sendPhoto start chat_id={chat_id} '
        f'file={path} bytes={file_size}'
    )
    try:
        await get_bot().send_photo(chat_id, FSInputFile(path), caption=caption)
        log_debug(
            f'Telegram async sendPhoto done chat_id={chat_id} '
            f'elapsed={time.perf_counter() - started:.2f}s'
        )
    except Exception as e:
        log_exception(f'Telegram async sendPhoto failed chat_id={chat_id}: {e}')
        raise


async def _tg_send_document(chat_id: int, data: bytes, filename: str, caption: str) -> None:
    started = time.perf_counter()
    log_debug(
        f'Telegram async sendDocument start chat_id={chat_id} '
        f'file={filename} bytes={len(data)}'
    )
    try:
        await get_bot().send_document(
            chat_id, BufferedInputFile(data, filename=filename), caption=caption
        )
        log_debug(
            f'Telegram async sendDocument done chat_id={chat_id} '
            f'elapsed={time.perf_counter() - started:.2f}s'
        )
    except Exception as e:
        log_exception(
            f'Telegram async sendDocument failed chat_id={chat_id} '
            f'file={filename}: {e}'
        )
        raise


# ---------- Модели ----------

class GraphRequest(BaseModel):
    user_id: int                      # только для проверки прав
    factory: Optional[str] = None     # None = все
    minutes: int
    right_dt: Optional[str] = None   # ISO UTC, None = (now - minutes)


class SchedulePayload(BaseModel):
    mode: Optional[str] = None
    time: Optional[str] = None
    interval_minutes: Optional[str] = None


class LimitsPayload(BaseModel):
    max_graph_minutes: Optional[int] = None
    max_raw_minutes: Optional[int] = None


# ---------- Статика ----------

@app.get("/")
async def get_index():
    index_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="index.html not found")


# ---------- Конфиг ----------

@app.get("/api/config")
async def get_config(_: int = Depends(require_telegram_user)):
    if not os.path.exists(CONFIG_PATH):
        raise HTTPException(status_code=404, detail="config.ini not found")
    config = read_config()
    return public_config(config)


@app.post("/api/config")
async def save_config(
    payload: Dict[str, Dict[str, str]],
    _: int = Depends(require_telegram_user),
):
    config = read_config()
    for section, options in payload.items():
        if section == 'Telegram':
            continue
        if not config.has_section(section):
            config.add_section(section)
        for key, value in options.items():
            config.set(section, key, str(value))
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            config.write(f)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/factories")
async def list_factories(_: int = Depends(require_telegram_user)):
    config = read_config()
    result = []
    for section in config.sections():
        if section.startswith('Factory_'):
            result.append({
                "key": section,
                "name": config.get(section, 'msg', fallback=section),
            })
    return result


@app.get("/api/target")
async def get_target(_: int = Depends(require_telegram_user)):
    """Возвращает информацию о целевой группе (для UI)."""
    cfg = read_config()
    val = cfg.get('Telegram', 'chat_id', fallback='').strip()
    if not val:
        return {"configured": False}
    try:
        cid = int(val)
    except ValueError:
        return {"configured": False, "error": f"invalid chat_id: {val!r}"}

    title = str(cid)
    try:
        chat = await get_bot().get_chat(cid)
        title = chat.title or chat.username or str(cid)
    except Exception:
        pass  # бот не в чате / нет доступа — покажем ID

    return {"configured": True, "chat_id": cid, "title": title}


# ---------- Расписание / лимиты ----------

@app.post("/api/schedule/{section_name}")
async def update_schedule(
    section_name: str,
    payload: SchedulePayload,
    _: int = Depends(require_telegram_user),
):
    if section_name not in ('Schedule', 'Schedule_Raw'):
        raise HTTPException(status_code=400, detail="Only Schedule / Schedule_Raw")
    config = read_config()
    if not config.has_section(section_name):
        config.add_section(section_name)
    for field, value in payload.dict(exclude_none=True).items():
        if value is not None:
            config.set(section_name, field, str(value))
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            config.write(f)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/limits")
async def update_limits(
    payload: LimitsPayload,
    _: int = Depends(require_telegram_user),
):
    config = read_config()
    if 'Limits' not in config:
        config['Limits'] = {}
    for field, value in payload.dict(exclude_none=True).items():
        config['Limits'][field] = str(value)
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            config.write(f)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------- Инфо ----------

@app.get("/api/info")
async def get_info(_: int = Depends(require_telegram_user)):
    config = read_config()
    lines = []

    lines.append("📋 Глобальные настройки графиков [Schedule]:")
    for k in ('mode', 'time', 'interval_minutes'):
        lines.append(f"  {k}: {config.get('Schedule', k, fallback='—')}")
    lines.append("")

    lines.append("📋 Глобальные настройки сырых данных [Schedule_Raw]:")
    for k in ('mode', 'time', 'interval_minutes'):
        lines.append(f"  {k}: {config.get('Schedule_Raw', k, fallback='—')}")
    lines.append("")

    lines.append(
        f"📏 Лимиты: графики={config.get('Limits', 'max_graph_minutes', fallback='—')} мин, "
        f"raw={config.get('Limits', 'max_raw_minutes', fallback='—')} мин"
    )
    lines.append("")

    factories = [s for s in config.sections() if s.startswith('Factory_')]
    if factories:
        lines.append("🏭 Настройки заводов:")
        for sub in factories:
            params = dict(config.items(sub))
            lines.append(f"  {sub} — {params.get('msg', sub)}")
            lines.append(f"    ▸ Графики: mode={params.get('mode', '(глобально)')}, "
                         f"time={params.get('time', '—')}, interval={params.get('interval_minutes', '—')}")
            lines.append(f"    ▸ Raw: enabled={params.get('raw_enabled', 'false')}, "
                         f"mode={params.get('raw_mode', '(глобально)')}, "
                         f"time={params.get('raw_time', '—')}, interval={params.get('raw_interval_minutes', '—')}")
    else:
        lines.append("❌ Секции Factory_ не найдены.")

    return {"text": "\n".join(lines)}


# ---------- Валидация общая ----------

def _validate_graph_request(
    req: GraphRequest,
    config_key: str,
    default_limit: int,
    authenticated_user_id: int,
):
    if req.user_id != authenticated_user_id:
        raise HTTPException(status_code=403, detail="user not allowed")
    config = read_config()
    try:
        max_minutes = int(config.get('Limits', config_key, fallback=str(default_limit)))
    except ValueError:
        max_minutes = default_limit
    if req.minutes <= 0:
        raise HTTPException(status_code=400, detail="minutes must be > 0")
    if req.minutes > max_minutes:
        raise HTTPException(status_code=400, detail=f"max_period={max_minutes} min")

    now = datetime.now().astimezone()
    user_right = _parse_dt(req.right_dt)

    if user_right is None:
        # Пусто = последние N минут
        right_dt = now
        from_dt = right_dt - timedelta(minutes=req.minutes)
    else:
        # Задано «От» → период идёт вперёд на minutes
        right_dt = user_right
        from_dt = right_dt - timedelta(minutes=req.minutes)
        if right_dt > now + timedelta(minutes=1):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Период залезает в будущее: "
                    f"{from_dt:%Y-%m-%d %H:%M} + {req.minutes} мин > сейчас. "
                    "Уменьшите период или сдвиньте дату назад."
                ),
            )

    all_sections = [s for s in config.sections() if s.startswith('Factory_')]
    if req.factory:
        if req.factory not in all_sections:
            raise HTTPException(status_code=404, detail=f"factory {req.factory} not found")
        sections = [req.factory]
    else:
        sections = all_sections
    if not sections:
        raise HTTPException(status_code=404, detail="no factories")
    return config, from_dt, right_dt, sections


# ---------- Background-задачи ----------

async def _process_graph_task(req: GraphRequest, from_dt: datetime, right_dt: datetime,
                              sections: list, chat_id: int):
    config = read_config()
    plotter = PlotConfig(CONFIG_PATH)
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"

    for section in sections:
        params = dict(config.items(section))
        name = params.get('msg', section)
        try:
            parser = Parser(
                mill_uuid=params.get('milluuid'),
                host=params.get('host'),
                port=params.get('port'),
                from_minutes=0, to_minutes=0,
            )
            if not await asyncio.to_thread(parser.ping):
                await _tg_send_message(chat_id, f"⚠️ Мельница {name} сейчас недоступна.")
                continue

            parser.set_custom_time_range(from_dt, right_dt)

            df = await asyncio.to_thread(parser.get_dataframe)
            if df is None or df.empty:
                await _tg_send_message(chat_id, f"⚠️ Нет данных для {name} за период {time_range_str}.")
                continue

            saved_path = await asyncio.to_thread(plotter.build_subplot, section, df)
            if saved_path and os.path.exists(saved_path):
                await _tg_send_photo(chat_id, saved_path, caption=f"[{time_range_str}] {name}")

            csv_bytes = parser.get_raw_csv_bytes()
            csv_name = parser.get_raw_csv_filename()
            if len(csv_bytes) > 40 * 1024 * 1024:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                    zf.writestr(csv_name, csv_bytes)
                csv_bytes = buf.getvalue()
                csv_name = csv_name + '.zip'
            await _tg_send_document(
                chat_id, csv_bytes,
                f"{section}__{csv_name}",
                f"CSV для {name} за период {time_range_str}",
            )
        except Exception as e:
            await _tg_send_message(chat_id, f"❌ Ошибка {section}: {e}")


async def _process_raw_task(req: GraphRequest, from_dt: datetime, right_dt: datetime,
                            sections: list, chat_id: int):
    config = read_config()
    raw_plotter = RawPlotConfig(CONFIG_PATH)
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"

    for section in sections:
        params = dict(config.items(section))
        name = params.get('msg', section)
        try:
            log_debug(
                f'MiniApp /api/raw start section={section} chat_id={chat_id} '
                f'range={from_dt.isoformat()}..{right_dt.isoformat()}'
            )
            parser = Parser(
                mill_uuid=params.get('milluuid'),
                host=params.get('host'),
                port=params.get('port'),
                from_minutes=0, to_minutes=0,
                raw_fields=raw_plotter.get_download_fields(section),
            )
            parser.set_custom_time_range(from_dt, right_dt)

            if not await asyncio.to_thread(parser.ping):
                await _tg_send_message(chat_id, f"⚠️ Мельница {name} сейчас недоступна.")
                continue

            df = await asyncio.to_thread(parser.fetch_raw_data)
            log_debug(f'MiniApp /api/raw data ready section={section} rows={len(df)}')
            if df is None or df.empty:
                await _tg_send_message(chat_id, f"⚠️ Сырые данные для {name} за {time_range_str} пусты.")
                continue

            try:
                saved_path = await asyncio.to_thread(raw_plotter.build_raw_plot, df, section)
                log_debug(f'MiniApp /api/raw plot ready section={section} path={saved_path}')
                if saved_path and os.path.exists(saved_path):
                    await _tg_send_photo(chat_id, saved_path, caption=f"RAW [{time_range_str}] {name}")
            except Exception as e:
                await _tg_send_message(chat_id, f"⚠️ График raw для {name} не построен: {e}")

            csv_bytes = parser.get_raw_data_csv_bytes()
            csv_name = parser.get_raw_data_csv_filename()
            if len(csv_bytes) > 40 * 1024 * 1024:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                    zf.writestr(csv_name, csv_bytes)
                csv_bytes = buf.getvalue()
                csv_name = csv_name + '.zip'
            await _tg_send_document(
                chat_id, csv_bytes,
                f"{section}__{csv_name}",
                f"CSV RAW [{time_range_str}] {name}",
            )
            log_debug(f'MiniApp /api/raw done section={section}')
        except Exception as e:
            log_exception(f'MiniApp /api/raw failed section={section}: {e}')
            await _tg_send_message(chat_id, f"❌ Ошибка raw {section}: {e}")



# ---------- Endpoints: графики / сырые ----------

@app.post("/api/graph")
async def get_graph(
    req: GraphRequest,
    background_tasks: BackgroundTasks,
    authenticated_user_id: int = Depends(require_telegram_user),
):
    config, from_dt, right_dt, sections = _validate_graph_request(
        req, 'max_graph_minutes', 2880, authenticated_user_id
    )
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"
    chat_id = get_target_chat_id()

    # Синхронно — если не получилось, фронт покажет ошибку и НЕ закроет WebApp
    try:
        await get_bot().send_message(
            chat_id, f"⏳ Строю графики за {time_range_str}..."
        )
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Не могу отправить сообщение в чат {chat_id}: {e}. "
                f"Проверьте, что бот в этой группе и имеет право писать."
            ),
        )

    background_tasks.add_task(_process_graph_task, req, from_dt, right_dt, sections, chat_id)
    return {"status": "started", "time_range": time_range_str, "chat_id": chat_id}


@app.post("/api/raw")
async def get_raw(
    req: GraphRequest,
    background_tasks: BackgroundTasks,
    authenticated_user_id: int = Depends(require_telegram_user),
):
    config, from_dt, right_dt, sections = _validate_graph_request(
        req, 'max_raw_minutes', 30, authenticated_user_id
    )
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"
    chat_id = get_target_chat_id()

    try:
        await get_bot().send_message(
            chat_id, f"⏳ Загружаю сырые данные за {time_range_str}..."
        )
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Не могу отправить сообщение в чат {chat_id}: {e}. "
                f"Проверьте, что бот в этой группе и имеет право писать."
            ),
        )

    background_tasks.add_task(_process_raw_task, req, from_dt, right_dt, sections, chat_id)
    return {"status": "started", "time_range": time_range_str, "chat_id": chat_id}


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)