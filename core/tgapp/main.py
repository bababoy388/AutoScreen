# core/tgapp/main.py
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Dict, Optional
import configparser
import os
import sys
import io
import uuid
import shutil
import zipfile
import asyncio
from datetime import datetime, timedelta, timezone

# Добавляем корень проекта в sys.path, чтобы импортировать core.*
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from core.parser import Parser              # noqa: E402
from core.builder_graph import PlotConfig   # noqa: E402
from core.raw_plotter import RawPlotConfig  # noqa: E402

app = FastAPI()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_PROJECT_ROOT, 'config.ini')
TEMP_DIR = os.path.join(BASE_DIR, 'temp')
os.makedirs(TEMP_DIR, exist_ok=True)

app.mount("/static", StaticFiles(directory=BASE_DIR), name="static")
app.mount("/temp", StaticFiles(directory=TEMP_DIR), name="temp")


# ---------- Вспомогательное ----------

def read_config() -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read(CONFIG_PATH, encoding='utf-8')
    return config


def _cleanup_temp(max_age_sec: int = 3600) -> None:
    cutoff = datetime.now().timestamp() - max_age_sec
    try:
        for f in os.listdir(TEMP_DIR):
            fp = os.path.join(TEMP_DIR, f)
            try:
                if os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
            except Exception:
                pass
    except Exception:
        pass


def _parse_right_dt(s: Optional[str]) -> datetime:
    """ISO строка → aware datetime. Пусто → 'сейчас'."""
    if not s:
        return datetime.now().astimezone()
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


def _save_temp(data: bytes, suggested_name: str) -> str:
    """Сохраняет байты во временный файл, возвращает URL."""
    uid = uuid.uuid4().hex[:8]
    safe = f"{uid}__{os.path.basename(suggested_name)}"
    with open(os.path.join(TEMP_DIR, safe), 'wb') as f:
        f.write(data)
    return f"/temp/{safe}"


def _copy_to_temp(src_path: str) -> Optional[str]:
    if not src_path or not os.path.exists(src_path):
        return None
    ext = os.path.splitext(src_path)[1] or '.png'
    uid = uuid.uuid4().hex[:8]
    name = f"{uid}{ext}"
    shutil.copy2(src_path, os.path.join(TEMP_DIR, name))
    return f"/temp/{name}"


# ---------- Статика ----------

@app.get("/")
async def get_index():
    index_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="index.html not found")


# ---------- Конфиг ----------

@app.get("/api/config")
async def get_config():
    if not os.path.exists(CONFIG_PATH):
        raise HTTPException(status_code=404, detail="config.ini not found")
    config = read_config()
    return {s: dict(config.items(s)) for s in config.sections()}


@app.post("/api/config")
async def save_config(payload: Dict[str, Dict[str, str]]):
    config = read_config()
    for section, options in payload.items():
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
async def list_factories():
    config = read_config()
    result = []
    for section in config.sections():
        if section.startswith('Factory_'):
            result.append({
                "key": section,
                "name": config.get(section, 'msg', fallback=section),
            })
    return result


# ---------- Расписание (глобальное) ----------

class SchedulePayload(BaseModel):
    mode: Optional[str] = None
    time: Optional[str] = None
    interval_minutes: Optional[str] = None


@app.post("/api/schedule/{section_name}")
async def update_schedule(section_name: str, payload: SchedulePayload):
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


# ---------- Лимиты ----------

class LimitsPayload(BaseModel):
    max_graph_minutes: Optional[int] = None
    max_raw_minutes: Optional[int] = None


@app.post("/api/limits")
async def update_limits(payload: LimitsPayload):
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


# ---------- Инфо (аналог /info) ----------

@app.get("/api/info")
async def get_info():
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

    limits_max_graph = config.get('Limits', 'max_graph_minutes', fallback='—')
    limits_max_raw = config.get('Limits', 'max_raw_minutes', fallback='—')
    lines.append(f"📏 Лимиты: графики={limits_max_graph} мин, raw={limits_max_raw} мин")
    lines.append("")

    factories = [s for s in config.sections() if s.startswith('Factory_')]
    if factories:
        lines.append("🏭 Настройки заводов:")
        for sub in factories:
            params = dict(config.items(sub))
            name = params.get('msg', sub)
            mode = params.get('mode', '(глобально)')
            raw_enabled = params.get('raw_enabled', 'false')
            raw_mode = params.get('raw_mode', '(глобально)')
            lines.append(f"  {sub} — {name}")
            lines.append(f"    ▸ Графики: mode={mode}, time={params.get('time', '—')}, interval={params.get('interval_minutes', '—')}")
            lines.append(f"    ▸ Raw: enabled={raw_enabled}, mode={raw_mode}, time={params.get('raw_time', '—')}, interval={params.get('raw_interval_minutes', '—')}")
    else:
        lines.append("❌ Секции Factory_ не найдены.")

    return {"text": "\n".join(lines)}


# ---------- Графики / Сырые данные ----------

class GraphRequest(BaseModel):
    factory: Optional[str] = None  # None = все
    minutes: int
    right_dt: Optional[str] = None  # ISO UTC, None = now


@app.post("/api/graph")
async def get_graph(req: GraphRequest):
    _cleanup_temp()
    config = read_config()
    try:
        max_minutes = int(config.get('Limits', 'max_graph_minutes', fallback='2880'))
    except ValueError:
        max_minutes = 2880

    if req.minutes <= 0:
        raise HTTPException(status_code=400, detail="minutes must be > 0")
    if req.minutes > max_minutes:
        raise HTTPException(status_code=400, detail=f"max_period={max_minutes} min")

    right_dt = _parse_right_dt(req.right_dt)
    if right_dt > datetime.now().astimezone() + timedelta(minutes=1):
        raise HTTPException(status_code=400, detail="date in the future")

    from_dt = right_dt - timedelta(minutes=req.minutes)
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"

    all_sections = [s for s in config.sections() if s.startswith('Factory_')]
    if req.factory:
        if req.factory not in all_sections:
            raise HTTPException(status_code=404, detail=f"factory {req.factory} not found")
        sections = [req.factory]
    else:
        sections = all_sections
    if not sections:
        raise HTTPException(status_code=404, detail="no factories")

    plotter = PlotConfig(CONFIG_PATH)
    results = []

    for section in sections:
        params = dict(config.items(section))
        name = params.get('msg', section)
        r = {
            "factory": section, "name": name,
            "status": "ok", "image_url": None,
            "csv_url": None, "csv_filename": None, "error": None,
        }
        try:
            parser = Parser(
                mill_uuid=params.get('milluuid'),
                host=params.get('host'),
                port=params.get('port'),
                from_minutes=0, to_minutes=0,
            )
            if not await asyncio.to_thread(parser.ping):
                r["status"] = "unavailable"
                results.append(r)
                continue

            parser.from_time = _fmt_utc(from_dt)
            parser.to_time = _fmt_utc(right_dt)
            parser.from_local = from_dt
            parser.to_local = right_dt

            df = await asyncio.to_thread(parser.get_dataframe)
            if df is None or df.empty:
                r["status"] = "empty"
                results.append(r)
                continue

            saved_path = await asyncio.to_thread(plotter.build_subplot, section, df)
            r["image_url"] = _copy_to_temp(saved_path)

            csv_bytes = parser.get_raw_csv_bytes()
            csv_name = parser.get_raw_csv_filename()
            if len(csv_bytes) > 40 * 1024 * 1024:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                    zf.writestr(csv_name, csv_bytes)
                csv_bytes = buf.getvalue()
                csv_name = csv_name + '.zip'
            safe_csv_name = f"{section}__{csv_name}"
            r["csv_url"] = _save_temp(csv_bytes, safe_csv_name)
            r["csv_filename"] = safe_csv_name

        except Exception as e:
            r["status"] = "error"
            r["error"] = str(e)
        results.append(r)

    return {"time_range": time_range_str, "results": results}


@app.post("/api/raw")
async def get_raw(req: GraphRequest):
    _cleanup_temp()
    config = read_config()
    try:
        max_minutes = int(config.get('Limits', 'max_raw_minutes', fallback='30'))
    except ValueError:
        max_minutes = 30

    if req.minutes <= 0:
        raise HTTPException(status_code=400, detail="minutes must be > 0")
    if req.minutes > max_minutes:
        raise HTTPException(status_code=400, detail=f"max_period={max_minutes} min")

    right_dt = _parse_right_dt(req.right_dt)
    if right_dt > datetime.now().astimezone() + timedelta(minutes=1):
        raise HTTPException(status_code=400, detail="date in the future")

    from_dt = right_dt - timedelta(minutes=req.minutes)
    time_range_str = f"{from_dt:%Y-%m-%d %H:%M} – {right_dt:%Y-%m-%d %H:%M}"

    all_sections = [s for s in config.sections() if s.startswith('Factory_')]
    if req.factory:
        if req.factory not in all_sections:
            raise HTTPException(status_code=404, detail=f"factory {req.factory} not found")
        sections = [req.factory]
    else:
        sections = all_sections
    if not sections:
        raise HTTPException(status_code=404, detail="no factories")

    raw_plotter = RawPlotConfig(CONFIG_PATH)
    results = []

    for section in sections:
        params = dict(config.items(section))
        name = params.get('msg', section)
        r = {
            "factory": section, "name": name,
            "status": "ok", "image_url": None,
            "csv_url": None, "csv_filename": None, "error": None,
        }
        try:
            parser = Parser(
                mill_uuid=params.get('milluuid'),
                host=params.get('host'),
                port=params.get('port'),
                from_minutes=0, to_minutes=0,
            )
            parser.set_custom_time_range(from_dt, right_dt)

            if not await asyncio.to_thread(parser.ping):
                r["status"] = "unavailable"
                results.append(r)
                continue

            df = await asyncio.to_thread(parser.fetch_raw_data)
            if df is None or df.empty:
                r["status"] = "empty"
                results.append(r)
                continue

            try:
                saved_path = await asyncio.to_thread(raw_plotter.build_raw_plot, df, section)
                r["image_url"] = _copy_to_temp(saved_path)
            except Exception as e:
                r["error"] = f"plot error: {e}"

            csv_bytes = parser.get_raw_data_csv_bytes()
            csv_name = parser.get_raw_data_csv_filename()
            if len(csv_bytes) > 40 * 1024 * 1024:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                    zf.writestr(csv_name, csv_bytes)
                csv_bytes = buf.getvalue()
                csv_name = csv_name + '.zip'
            safe_csv_name = f"{section}__{csv_name}"
            r["csv_url"] = _save_temp(csv_bytes, safe_csv_name)
            r["csv_filename"] = safe_csv_name

        except Exception as e:
            r["status"] = "error"
            r["error"] = str(e)
        results.append(r)

    return {"time_range": time_range_str, "results": results}


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)