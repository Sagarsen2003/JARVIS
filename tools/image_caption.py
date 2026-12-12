"""On-demand local captions for one picture or the visible screen."""
from functools import lru_cache
from pathlib import Path
import os
import re
import tempfile

from PIL import Image, ImageOps
from command_runtime import CommandCancelled, CommandTimeout, checkpoint
from tools.desktop_automation import take_screenshot

MODEL = Path(__file__).resolve().parents[1] / "cache" / "vision" / "vit-gpt2"


@lru_cache(maxsize=1)
def _load_model():
    import onnxruntime as ort
    from tokenizers import Tokenizer
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    options.inter_op_num_threads = 1
    def session(name):
        return ort.InferenceSession(str(MODEL / "onnx" / name), options, providers=["CPUExecutionProvider"])
    return (session("encoder_model_quantized.onnx"), session("decoder_model_quantized.onnx"),
            Tokenizer.from_file(str(MODEL / "tokenizer.json")))


def _caption(path):
    import numpy as np
    with Image.open(path) as image:
        if image.width * image.height > 50_000_000:
            return {"ok": False, "error": "Resize the image below 50 megapixels and try again."}
        image = ImageOps.exif_transpose(image).convert("RGB").resize((224, 224), Image.Resampling.BILINEAR)
    pixels = (np.asarray(image, dtype=np.float32) / 127.5 - 1).transpose(2, 0, 1)[None, ...]
    checkpoint()
    encoder, decoder, tokenizer = _load_model()
    memory = encoder.run(None, {"pixel_values": pixels})[0]
    ids = [50256]
    for _ in range(32):
        checkpoint()
        logits = decoder.run(["logits"], {"input_ids": np.array([ids], dtype=np.int64),
                                          "encoder_hidden_states": memory})[0][0, -1]
        token = int(np.argmax(logits))
        if token == 50256:
            break
        ids.append(token)
    caption = tokenizer.decode(ids[1:], skip_special_tokens=True).strip()
    if not caption:
        return {"ok": False, "error": "I could not describe this image."}
    return {"ok": True, "caption": caption}


def describe_image(path: str = "") -> dict:
    """Caption a local image or visible screen."""
    try:
        if path:
            if path.startswith(("\\\\", "//")):
                return {"ok": False, "error": "Choose a local image file."}
            file = Path(path).expanduser()
            if not file.is_file():
                return {"ok": False, "error": "I could not find that image file."}
            return _caption(file)
        with tempfile.TemporaryDirectory(prefix="jarvis-picture-") as folder:
            file = Path(folder) / "screen.png"
            shot = take_screenshot(str(file))
            return _caption(file) if shot.get("ok") else shot
    except (CommandCancelled, CommandTimeout):
        raise
    except (Image.UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return {"ok": False, "error": "I could not read that image. Try a PNG or JPEG."}
    except Exception:
        return {"ok": False, "error": "The local image caption model could not run. Check its installation."}


def _primary_window_title():
    import win32api
    import win32gui
    hwnd = win32gui.GetForegroundWindow()
    if hwnd and win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Flags"] & 1:
        return " ".join(win32gui.GetWindowText(hwnd).split())[:150]
    return ""


def describe_screen() -> dict:
    """Describe the current desktop and readable content."""
    from tools.desktop_automation import _read_capture_text
    with tempfile.TemporaryDirectory(prefix="jarvis-overview-") as folder:
        file = Path(folder) / "screen.png"
        try:
            title = _primary_window_title()
        except Exception:
            title = ""
        shot = take_screenshot(str(file))
        if not shot.get("ok"):
            return shot
        text = _read_capture_text(file).get("visible_text", "")
        lines = list(dict.fromkeys(line.strip() for line in text.splitlines() if len(line.strip()) >= 3))
        # Prioritize an error over window chrome when reading a busy editor.
        errors = [line for line in lines if re.search(r"\b(?:\w*error|exception|traceback|failed)\b", line, re.I)]
        excerpts = list(dict.fromkeys(errors + lines))
        parts = [f"The active window is {title}."] if title else []
        if excerpts:
            excerpt = " / ".join(excerpts[:5])
            parts.append("Visible text includes: " + excerpt[:260] + ".")
        if len(text.strip()) < 100:
            visual = describe_image(str(file))
            if visual.get("caption"):
                parts.append("The scene looks like " + visual["caption"].rstrip(".") + ".")
        if not parts:
            return {"ok": False, "error": "I couldn't identify the visible screen content."}
        return {"ok": True, "description": " ".join(parts)}
