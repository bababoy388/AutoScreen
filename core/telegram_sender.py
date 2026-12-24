import time
import requests
from core.tools import log_debug, log_error, log_exception, retry_request


class TelegramSender:
    def __init__(self, token, chat_id, proxy=None):
        self.token = token
        self.chat_id = chat_id
        self.base_url = f"https://api.telegram.org/bot{token}"

    def send_message(self, text):
        url = f"{self.base_url}/sendMessage"
        data = {'chat_id': self.chat_id, 'text': text}
        started = time.perf_counter()
        log_debug(f'Telegram sendMessage start chat_id={self.chat_id} chars={len(text)}')
        try:
            resp = retry_request(lambda: requests.post(url, data=data, timeout=15))
            resp.raise_for_status()
            log_debug(
                f'Telegram sendMessage done status={resp.status_code} '
                f'elapsed={time.perf_counter() - started:.2f}s'
            )
        except Exception as e:
            log_exception(f'Telegram sendMessage failed chat_id={self.chat_id}: {e}')
            raise

    def send_photo(self, photo_path, caption=""):
        url = f"{self.base_url}/sendPhoto"
        file_size = __import__('os').path.getsize(photo_path)
        started = time.perf_counter()
        log_debug(
            f'Telegram sendPhoto start chat_id={self.chat_id} '
            f'file={photo_path} bytes={file_size}'
        )
        with open(photo_path, 'rb') as photo_file:
            data = {'chat_id': self.chat_id, 'caption': caption}
            files = {'photo': photo_file}
            try:
                resp = retry_request(lambda: requests.post(url, data=data, files=files, timeout=15))
                resp.raise_for_status()
                log_debug(
                    f'Telegram sendPhoto done status={resp.status_code} '
                    f'elapsed={time.perf_counter() - started:.2f}s'
                )
            except Exception as e:
                log_exception(f'Telegram sendPhoto failed chat_id={self.chat_id}: {e}')
                raise

    def send_document_bytes(self, content: bytes, filename: str, caption: str = None):
        url = f"https://api.telegram.org/bot{self.token}/sendDocument"
        files = {'document': (filename, content)}
        data = {'chat_id': self.chat_id}
        if caption:
            data['caption'] = caption
        started = time.perf_counter()
        log_debug(
            f'Telegram sendDocument start chat_id={self.chat_id} '
            f'file={filename} bytes={len(content)}'
        )
        try:
            resp = requests.post(url, data=data, files=files, timeout=600)
            log_debug(
                f'Telegram sendDocument response status={resp.status_code} '
                f'bytes={len(resp.content)} elapsed={time.perf_counter() - started:.2f}s '
                f'body={resp.text[:500]!r}'
            )
            resp.raise_for_status()
        except Exception as e:
            log_exception(f'Telegram sendDocument failed chat_id={self.chat_id} file={filename}: {e}')
            raise