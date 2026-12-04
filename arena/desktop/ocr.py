"""Desktop OCR parsing and text-target detection helpers."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from arena.desktop.availability import MissingTool, unavailable_result
from arena.desktop.tesseract import find_tesseract, tesseract_command
from arena.desktop.text_matching import build_ocr_text, find_text_matches, line_groups


def parse_tesseract_tsv(tsv: str, *, min_confidence: int = 40, max_words: int = 500) -> list[dict[str, Any]]:
    lines = [line for line in (tsv or "").splitlines() if line.strip()]
    if len(lines) <= 1:
        return []
    words: list[dict[str, Any]] = []
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) < 12:
            continue
        try:
            conf = float(parts[10])
            left, top, width, height = map(int, parts[6:10])
            line_num = int(parts[4])
            block_num = int(parts[2])
            par_num = int(parts[3])
        except (ValueError, TypeError):
            continue
        text = parts[11].strip()
        if not text or conf < min_confidence or width <= 0 or height <= 0:
            continue
        words.append(
            {
                "text": text,
                "confidence": conf,
                "bbox": {"x": left, "y": top, "width": width, "height": height},
                "center": {"x": left + width // 2, "y": top + height // 2},
                "line_num": line_num,
                "block_num": block_num,
                "par_num": par_num,
            }
        )
        if len(words) >= max_words:
            break
    return words


# Marked, not just worded: the handler turns this into a 503 rather than a
# 500, because no amount of retrying installs tesseract (#260).
_NO_TESSERACT = MissingTool("tesseract is not installed", ("tesseract",))


def _floor(min_confidence: int | float | str | None) -> int:
    """The least confidence a word is kept at: 40 when none was asked for, and 0 when 0 was."""
    # `min_confidence or 40` read an explicit 0 as "not given" and filtered at 40.
    return 40 if min_confidence is None else max(0, int(min_confidence))


def _move_to_desktop(words: list[dict[str, Any]], region_x: int | float | str | None, region_y: int | float | str | None) -> None:
    """Word boxes are read in the picture; a capture of a region starts at the region's corner."""
    if None in (region_x, region_y):
        return
    dx = int(region_x or 0)
    dy = int(region_y or 0)
    for word in words:
        word["bbox"]["x"] += dx
        word["bbox"]["y"] += dy
        word["center"]["x"] += dx
        word["center"]["y"] += dy


async def ocr_desktop(
    *,
    query: str = "",
    scale: float | None = None,
    max_width: int | None = None,
    quality: int = 80,
    min_confidence: int = 40,
    psm: int = 11,
    max_results: int = 20,
    prefer_active_window: object = False,
    within_active_window: object = False,
    active_window: dict[str, Any] | None = None,
    region_x: int | None = None,
    region_y: int | None = None,
    region_width: int | None = None,
    region_height: int | None = None,
    capture_screenshot,
    desktop_exec,
    detect_env,
    audit_fn=None,
) -> dict[str, Any]:
    binary = find_tesseract()
    if binary is None:
        return unavailable_result(_NO_TESSERACT)
    shot = await capture_screenshot(
        fmt="png",
        scale=scale,
        max_width=max_width,
        quality=quality,
        region_x=region_x,
        region_y=region_y,
        region_width=region_width,
        region_height=region_height,
        desktop_exec=desktop_exec,
        detect_env=detect_env,
        audit_fn=audit_fn,
    )
    if not shot.get("ok"):
        return shot
    # v4.42.0: tempfile.mktemp() is TOCTOU-racy -- an attacker
    # with local access can predict the name and pre-create a
    # symlink at that path, redirecting our write to an arbitrary
    # file the bridge user can touch. NamedTemporaryFile(delete=False)
    # opens+creates atomically with O_EXCL, and we clean up in
    # the finally block below.
    tf = tempfile.NamedTemporaryFile(
        suffix=".png", prefix="arena_ocr_", delete=False)
    tf.close()
    tmp = Path(tf.name)
    try:
        tmp.write_bytes(shot["bytes"])
        result = await desktop_exec(tesseract_command(binary, str(tmp), psm), timeout=20)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("stderr") or result.get("error") or "OCR failed"}
        words = parse_tesseract_tsv(result.get("stdout", ""), min_confidence=_floor(min_confidence))
        _move_to_desktop(words, region_x, region_y)
        matches = []
        if query:
            matches = find_text_matches(
                words,
                query,
                max_results=max_results,
                prefer_active_window=prefer_active_window,
                within_active_window=within_active_window,
                active_window_geometry=(active_window or {}).get("geometry"),
            )
        return {
            "ok": True,
            "query": query,
            "word_count": len(words),
            "words": words,
            "matches": matches,
            "best_match": matches[0] if matches else None,
            "text": build_ocr_text(words),
            "tool": shot.get("tool"),
            "transformed": shot.get("transformed", False),
            "active_window": active_window,
            "prefer_active_window": bool(prefer_active_window),
            "within_active_window": bool(within_active_window),
            "crop_region": shot.get("crop_region"),
            # What the picture really shows: a wait on a region refuses a capture that was not cut to it (#621).
            "captured_region": shot.get("captured_region"),
            "region_off_desktop": bool(shot.get("region_off_desktop")),
        }
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


__all__ = [
    "build_ocr_text",
    "find_text_matches",
    "line_groups",
    "ocr_desktop",
    "parse_tesseract_tsv",
]
