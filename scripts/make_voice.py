"""Make the recorded clips of the voice call, once, on a developer machine.

The texts are fixed and hold no name, number or address. Run: python -m scripts.make_voice
Needs SARVAM_API_KEY in the local .env. Delete a clip to have it made again.
"""

from __future__ import annotations

import base64
from pathlib import Path

import httpx

from app.agent.replies import load_messages
from app.config import get_settings

VOICE_DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "voice"
MAX_TOTAL_BYTES = 3_000_000

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat")  # a Sunday is never offered
SLOTS = ("morning", "afternoon", "evening")
# The day names here are the ones people say; the chat uses short ones.
TEXTS = {
    "en": {
        "greeting": "Hello, this is Dellivery about your order that we could not deliver. "
        "To change the address, hang up and type it in this chat. For anything else, press a key.",
        "confirm": "Shall we deliver on {day} {slot}? Press 1 for yes, 2 for no.",
        "days": "Monday Tuesday Wednesday Thursday Friday Saturday",
    },
    "hi": {
        "greeting": "नमस्ते, यह Dellivery है। आपका ऑर्डर डिलीवर नहीं हो पाया। "
        "पता बदलना हो तो कॉल काटकर इसी चैट में लिखें। बाकी कामों के लिए कोई बटन दबाएँ।",
        "confirm": "क्या हम {day} {slot} डिलीवरी करें? हाँ के लिए 1 दबाएँ, नहीं के लिए 2 दबाएँ।",
        "days": "सोमवार मंगलवार बुधवार गुरुवार शुक्रवार शनिवार",
    },
    "ta": {
        "greeting": "வணக்கம், இது Dellivery. உங்கள் ஆர்டரை டெலிவரி செய்ய முடியவில்லை. "
        "முகவரியை மாற்ற, அழைப்பை முடித்து இந்த சாட்டில் எழுதவும். மற்றவற்றுக்கு ஒரு பட்டனை அழுத்தவும்.",
        "confirm": "{day} {slot} டெலிவரி செய்யலாமா? ஆம் என்றால் 1, இல்லை என்றால் 2 அழுத்தவும்.",
        "days": "திங்கட்கிழமை செவ்வாய்க்கிழமை புதன்கிழமை வியாழக்கிழமை வெள்ளிக்கிழமை சனிக்கிழமை",
    },
}


def clip_texts(lang: str) -> dict[str, str]:
    """File name (without .mp3) to spoken text. The key labels are the ones on the screen."""
    ui, own = load_messages(lang), TEXTS[lang]

    def menu(text: str, keys: dict[str, str]) -> str:
        return " ".join([text, *(f"{key}, {ui[label]}." for key, label in keys.items())])

    main = {
        "1": "call_time",
        "2": "call_pay",
        "3": "call_return",
        "9": "call_stop",
        "0": "call_person",
    }
    clips = {
        "greeting": menu(own["greeting"], main),
        "day": menu(
            ui["call_ask_day"], {"1": "call_today", "2": "call_tomorrow", "3": "call_day_after"}
        ),
        "slot": menu(
            ui["call_ask_slot"], {"1": "slot_morning", "2": "slot_afternoon", "3": "slot_evening"}
        ),
        "ended": ui["call_ended"],
        "retry": menu(ui["call_failed"], main),
    }
    for day, day_name in zip(DAYS, own["days"].split(), strict=True):
        for slot in SLOTS:
            clips[f"confirm_{day}_{slot}"] = own["confirm"].format(
                day=day_name, slot=ui[f"slot_{slot}"]
            )
    return clips


def main() -> None:
    todo = [
        (lang, name, text)
        for lang in TEXTS
        for name, text in clip_texts(lang).items()
        if not (VOICE_DIR / lang / f"{name}.mp3").exists()
    ]
    if not todo:
        print("All clips exist.")
        return
    key = get_settings().SARVAM_API_KEY
    if not key:
        raise SystemExit("SARVAM_API_KEY is not set in .env")
    print(f"{len(todo)} clips, {sum(len(text) for *_, text in todo)} characters")
    if input("This uses Sarvam credit. Type yes to continue: ").strip().lower() != "yes":
        raise SystemExit("Stopped. Nothing was sent.")

    with httpx.Client(timeout=60, headers={"api-subscription-key": key}) as client:
        for lang, name, text in todo:
            answer = client.post(
                "https://api.sarvam.ai/text-to-speech",
                json={
                    "text": text,
                    "language_code": f"{lang}-IN",
                    "model": "bulbul:v3",
                    "speech_sample_rate": 16000,
                    "output_audio_codec": "mp3",
                },
            )
            if answer.is_error:
                raise SystemExit(f"{lang}/{name}: HTTP {answer.status_code} {answer.text[:300]}")
            path = VOICE_DIR / lang / f"{name}.mp3"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(answer.json()["audios"][0]))
            print(f"{lang}/{name}")

    size = sum(p.stat().st_size for p in VOICE_DIR.rglob("*.mp3"))
    print(f"Done, {size:,} bytes in total")
    if size > MAX_TOTAL_BYTES:
        print(f"Over the limit of {MAX_TOTAL_BYTES:,} bytes: use a lower speech_sample_rate")


if __name__ == "__main__":
    main()
