"""Optional inexpensive vision check before an image edit."""

import base64
import json
import logging

import httpx

from workflow import Image


logger = logging.getLogger(__name__)


class VisionPlanner:
    def __init__(self, api_key: str, model: str = "gpt-6-luna") -> None:
        self.api_key = api_key
        self.model = model
        self.available = bool(api_key)

    async def choice(self, source: Image, donor: Image, note: str) -> tuple[str, list[str]] | None:
        if not self.available:
            return None
        schema = {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "choices": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["question", "choices"],
            "additionalProperties": False,
        }
        images = [source, donor]
        content = [{"type": "input_text", "text": (
            "Фото 1 — исходник; фото 2 — источник коробки телефона. "
            "Нужно заменить только коробку телефона, если пользователь не уточнил другое. "
            "Проверь, есть ли неоднозначность: несколько разных коробок телефонов на фото 1 или 2. "
            "Упаковки чехлов и адаптеров не считай коробками телефонов. "
            "Если пользователь просит поменять цвет или модель чехла/адаптера, а такого предмета нет на фото 1, "
            "спроси, нужно ли добавить его. Варианты: добавить или оставить как есть. "
            "Если выбор очевиден или пользователь уже точно указал коробку, верни пустой question и choices. "
            "Иначе задай один очень короткий вопрос по-русски и 2–3 коротких варианта ответа. "
            "Не предлагай менять аксессуары по своей инициативе. "
            "Указание пользователя: " + (note or "нет")
        )}]
        for image in images:
            encoded = base64.b64encode(image.content).decode("ascii")
            content.append({"type": "input_image", "image_url": f"data:{image.mime_type};base64,{encoded}",
                            "detail": "low"})
        payload = {
            "model": self.model,
            "reasoning": {"effort": "none"},
            "input": [{"role": "user", "content": content}],
            "text": {"format": {"type": "json_schema", "name": "photo_box_choice",
                                "schema": schema, "strict": True}},
            "max_output_tokens": 200,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=10)) as client:
                response = await client.post("https://api.openai.com/v1/responses",
                                             headers={"Authorization": f"Bearer {self.api_key}"}, json=payload)
            if response.status_code in {400, 401, 403, 404}:
                self.available = False
                logger.warning("Vision check unavailable (HTTP %s); continuing with image editing", response.status_code)
                return None
            response.raise_for_status()
            data = response.json()
            text = next(item["text"] for output in data.get("output", [])
                        if output.get("type") == "message"
                        for item in output.get("content", []) if item.get("type") == "output_text")
            plan = json.loads(text)
            question = plan.get("question", "").strip()[:180]
            choices = [value.strip()[:55] for value in plan.get("choices", [])
                       if isinstance(value, str) and value.strip()][:3]
            return (question, choices) if question and len(choices) >= 2 else None
        except (httpx.HTTPError, ValueError, KeyError, StopIteration, TypeError):
            logger.exception("Vision check failed; continuing with image editing")
            return None
