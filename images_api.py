import base64
import binascii
import logging

import httpx

from workflow import Image


logger = logging.getLogger(__name__)


class ImageEditError(Exception):
    pass


class ImageEditor:
    def __init__(self, api_key: str, model: str, quality: str) -> None:
        self.api_key = api_key
        self.model = model
        self.quality = quality

    async def edit(self, images: list[Image], prompt: str) -> bytes:
        files = [("image[]", (image.name, image.content, image.mime_type)) for image in images]
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(240, connect=10)) as client:
                response = await client.post(
                    "https://api.openai.com/v1/images/edits",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    files=files,
                    data={
                        "model": self.model,
                        "prompt": prompt,
                        "quality": self.quality,
                        "size": "auto",
                        "output_format": "png",
                    },
                )
        except httpx.TimeoutException as error:
            raise ImageEditError("OpenAI не ответил вовремя. Проверь расход перед повторной попыткой.") from error
        except httpx.RequestError as error:
            raise ImageEditError("Связь с OpenAI прервалась. Проверь расход перед повторной попыткой.") from error

        if response.is_error:
            try:
                code = response.json().get("error", {}).get("code")
            except (ValueError, AttributeError):
                code = None
            logger.warning("Image API returned %s, request_id=%s", response.status_code, response.headers.get("x-request-id"))
            if response.status_code in {401, 403, 404}:
                message = "Проверь API-ключ и доступ проекта к модели OpenAI."
            elif code in {"insufficient_quota", "billing_hard_limit_reached", "credit_balance_exhausted"}:
                message = "Проверь баланс и лимит расходов OpenAI API."
            elif response.status_code == 429:
                message = "Временно достигнут лимит OpenAI API. Попробуй позже."
            elif response.status_code in {400, 413, 422}:
                message = "OpenAI не принял запрос. Проверь файлы или обратись к администратору."
            else:
                message = "OpenAI не смог обработать запрос. Проверь расход перед повторной попыткой."
            raise ImageEditError(message)

        try:
            data = response.json()
            result = base64.b64decode(data["data"][0]["b64_json"], validate=True)
        except (ValueError, KeyError, IndexError, TypeError, binascii.Error) as error:
            raise ImageEditError("OpenAI вернул ответ без файла. Проверь расход перед повторной попыткой.") from error
        usage = data.get("usage", {})
        if isinstance(usage, dict):
            details = usage.get("input_tokens_details") or {}
            logger.info("Image edit usage: request_id=%s image_input=%s text_input=%s output=%s total=%s",
                        response.headers.get("x-request-id"), details.get("image_tokens"),
                        details.get("text_tokens"), usage.get("output_tokens"), usage.get("total_tokens"))
        if not result.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ImageEditError("OpenAI вернул файл в неожиданном формате.")
        return result
