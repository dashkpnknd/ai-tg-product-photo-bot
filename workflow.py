"""Image validation and editable instructions for one photo job."""

from dataclasses import dataclass
from pathlib import Path


PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_NOTE_LENGTH = 1000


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
            raise ValueError("Пришли JPG, PNG или WebP.")
        return cls(name, content, mime_type)


def build_prompt(rules: str = "", note: str = "", correction: str = "", extra: bool = False) -> str:
    filename = "correction.txt" if correction else "base.txt"
    prompt = (PROMPTS_DIR / filename).read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError("Инструкция для обработки не найдена. Напиши администратору.")
    parts = [prompt]
    if rules:
        parts.append("Пожелания для этой серии:\n" + rules)
    if note:
        parts.append("Пожелание для этой фотографии:\n" + note)
    if correction:
        parts.append("Последнее исправление (оно важнее прежних пожеланий при противоречии):\n" + correction)
    if extra:
        number = 4 if correction else 3
        parts.append(f"Изображение №{number} — дополнительный образец. Используй его только для явно запрошенного предмета.")
    return "\n\n".join(parts)
