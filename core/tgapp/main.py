# core/tgapp/main.py
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import RootModel
from typing import Dict, Any
import configparser
import os

app = FastAPI()

# Определяем пути
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.abspath(os.path.join(BASE_DIR, '..', '..', 'config.ini'))

# Раздаем статические файлы (если понадобятся картинки/css)
app.mount("/static", StaticFiles(directory=BASE_DIR), name="static")

@app.get("/")
async def get_index():
    """Отдает главную страницу TMA"""
    index_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="index.html not found")

@app.get("/api/config")
async def get_config():
    """Читает config.ini и возвращает JSON"""
    if not os.path.exists(CONFIG_PATH):
        raise HTTPException(status_code=404, detail="config.ini not found")
    
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str  # Сохраняем регистр ключей (важно для milluuid)
    config.read(CONFIG_PATH, encoding='utf-8')
    
    data = {}
    for section in config.sections():
        data[section] = dict(config.items(section))
    return data

@app.post("/api/config")
async def save_config(payload: Dict[str, Dict[str, str]]):
    """Принимает JSON и сохраняет его в config.ini"""
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    config.read(CONFIG_PATH, encoding='utf-8')
    
    for section, options in payload.items():
        if not config.has_section(section):
            config.add_section(section)
        for key, value in options.items():
            config.set(section, key, str(value))
            
    try:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            config.write(f)
        return {"status": "success", "message": "Конфиг успешно сохранен!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)