import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class Mode:
    title: str
    fields: tuple[str, ...] = ()


MODES = {
    "box": Mode("Только коробка"),
    "box_case": Mode("Коробка + чехол", ("phone_model", "case_color")),
    "box_adapter": Mode("Коробка + адаптер", ("adapter",)),
    "box_both": Mode("Коробка + чехол + адаптер", ("phone_model", "case_color", "adapter")),
}
FIELD_LABELS = {
    "phone_model": "Модель телефона",
    "case_color": "Цвет чехла",
    "adapter": "Адаптер",
}
FIELD_QUESTIONS = {
    "phone_model": "Напиши точную модель телефона для чехла. Например, iPhone 16 Pro.",
    "case_color": "Напиши новый цвет чехла или сохрани исходный.",
    "adapter": "Напиши название адаптера или модель телефона для подбора. Можно оставить исходный адаптер.",
}
FIELD_DEFAULTS = {
    "case_color": ("Сохранить исходный цвет", "сохранить исходный"),
    "adapter": ("Оставить адаптер без изменений", ""),
}
PROMPT_FIELD = re.compile(r"\{\{\s*(\w+)\s*\}\}")
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
MAX_FILE_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class Image:
    name: str
    content: bytes
    mime_type: str

    @classmethod
    def from_bytes(cls, content: bytes, name: str) -> "Image":
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            mime_type = "image/png"
        elif content.startswith(b"\xff\xd8\xff"):
            mime_type = "image/jpeg"
        elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            mime_type = "image/webp"
        else:
            raise ValueError("Пришли изображение в формате JPG, PNG или WebP.")
        return cls(name, content, mime_type)


@dataclass
class Draft:
    mode: str = ""
    step: str = "menu"
    source: Optional[Image] = None
    reference: Optional[Image] = None
    values: dict[str, str] = field(default_factory=dict)
    message_id: Optional[int] = None
    revision: str = ""
    result: Optional[bytes] = None
    reuse_settings: bool = False
    adapter_from_phone: bool = False

    @property
    def steps(self) -> tuple[str, ...]:
        return ("source", "reference", *MODES[self.mode].fields, "review")

    def advance(self) -> None:
        self.step = self.steps[self.steps.index(self.step) + 1]

    def set_field(self, value: str) -> None:
        if self.step == "adapter":
            self.adapter_from_phone = False
            if value.casefold() == "оставить без изменений":
                value = ""
        self.values[self.step] = value
        self.advance()

    def render_prompt(self, directory: Path = PROMPTS_DIR) -> str:
        path = directory / f"{self.mode}.txt"
        prompt = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not prompt:
            raise ValueError("Промпт для этого сценария ещё не добавлен. Обратись к администратору бота.")

        placeholders = set(PROMPT_FIELD.findall(prompt))
        fields = MODES[self.mode].fields
        if placeholders != set(fields):
            raise ValueError("Поля промпта не совпадают с настройками сценария. Обратись к администратору бота.")
        values = self.values
        if self.adapter_from_phone:
            values = {**values, "adapter": values["phone_model"]}
        return PROMPT_FIELD.sub(lambda match: values[match[1]], prompt)
