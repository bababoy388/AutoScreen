from datetime import datetime
import time
import requests
from typing import Callable
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import traceback


logger = logging.getLogger('mill_monitor')
logger.setLevel(logging.DEBUG)
logger.propagate = False

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(PROJECT_ROOT, 'log_errors.txt')
formatter = logging.Formatter(
    '[%(asctime)s] [%(processName)s:%(threadName)s] %(levelname)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)

handler = RotatingFileHandler(
    LOG_PATH,
    maxBytes=1_000_000,
    backupCount=5,
    encoding='utf-8',
)
handler.setFormatter(formatter)
logger.addHandler(handler)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

def log_error(error_message):
    logger.error(error_message)


def log_debug(message):
    logger.debug(message)


def log_exception(message):
    logger.error('%s\n%s', message, traceback.format_exc())

def retry_request(
    request_func: Callable[[], requests.Response],
    max_retries=3,
    backoff_factor=1.0):

    last_exception = None
    for attempt in range(1, max_retries + 1):
        try:
            log_debug(f'HTTP request attempt {attempt}/{max_retries}')
            response = request_func()
            log_debug(
                f'HTTP response status={response.status_code} '
                f'bytes={len(response.content)}'
            )
            if response.ok:
                return response
            if response.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"Сервер недоступен {response.status_code}", response=response)
            response.raise_for_status()
        except requests.RequestException as e:
            last_exception = e
            log_error(f'HTTP request attempt {attempt}/{max_retries} failed: {e}')
            if attempt == max_retries:
                break
            delay = backoff_factor * (2 ** (attempt - 1))
            time.sleep(delay)
    raise last_exception