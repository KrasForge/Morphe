"""Reads a page that is only an image: OCR gives the words, line detection the cells."""

import cv2
import numpy as np


def image(page, dpi=200) -> np.ndarray:
    import pymupdf

    pixels = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    return np.frombuffer(pixels.samples, np.uint8).reshape(pixels.height, pixels.stride)[
        :, : pixels.width
    ]


def worn(gray: np.ndarray, seed=35) -> np.ndarray:
    """A clean page as an office scanner might return it: tilted, soft, noisy, compressed."""
    height, width = gray.shape
    turn = cv2.getRotationMatrix2D((width / 2, height / 2), 0.4, 1)
    gray = cv2.warpAffine(gray, turn, (width, height), borderValue=255)
    gray = cv2.GaussianBlur(gray, (0, 0), 0.8).astype(float)
    gray = 20 + gray * 0.85 + np.random.default_rng(seed).normal(0, 9, gray.shape)
    _, data = cv2.imencode(
        ".jpg", np.clip(gray, 0, 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 55]
    )
    return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)


def straight(gray: np.ndarray) -> np.ndarray:
    """Turns the page so that its long lines are level."""
    dark = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    found = cv2.HoughLinesP(
        dark, 1, np.pi / 3600, 300, minLineLength=gray.shape[1] // 3, maxLineGap=8
    )
    if found is None:
        return gray
    angles = [np.degrees(np.arctan2(y1 - y0, x1 - x0)) for x0, y0, x1, y1 in found.reshape(-1, 4)]
    angles = [a for a in angles if abs(a) < 5]
    if not angles:
        return gray
    height, width = gray.shape
    turn = cv2.getRotationMatrix2D((width / 2, height / 2), float(np.median(angles)), 1)
    return cv2.warpAffine(gray, turn, (width, height), borderValue=255)


def lines(gray: np.ndarray, dpi=200) -> list[tuple]:
    dark = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    scale, result = 72 / dpi, []
    # A ruled line is much longer than a letter is high.
    for shape in ((dpi // 5, 1), (1, dpi // 7)):
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, shape)
        only = cv2.morphologyEx(dark, cv2.MORPH_OPEN, kernel)
        only = cv2.dilate(only, np.ones((3, 3), np.uint8))
        for x, y, w, h, _ in cv2.connectedComponentsWithStats(only)[2][1:]:
            if min(w, h) < dpi // 12:
                result.append((x * scale, y * scale, (x + w) * scale, (y + h) * scale))
            else:  # lines that touch: take them apart again
                result += _apart(only[y : y + h, x : x + w], x, y, scale, shape[1] == 1)
    return result


def _apart(piece, x, y, scale, flat):
    along = piece if flat else piece.T
    full = (along > 0).sum(axis=1) > 0.3 * along.shape[1]
    result, start = [], None
    for i, on in enumerate([*full, False]):
        if on and start is None:
            start = i
        elif not on and start is not None:
            box = (x, y + start, x + piece.shape[1], y + i)
            if not flat:
                box = (x + start, y, x + i, y + piece.shape[0])
            result.append(tuple(v * scale for v in box))
            start = None
    return result


_READER = None


def words(gray: np.ndarray, dpi=200) -> list[tuple]:
    """OCR pieces as words like those of PyMuPDF. A piece can hold several words."""
    global _READER
    if _READER is None:
        from rapidocr_onnxruntime import RapidOCR

        _READER = RapidOCR(intra_op_num_threads=4, det_limit_side_len=2400, det_limit_type="max")
    found, _ = _READER(gray, text_score=0.0)
    scale, result = 72 / dpi, []
    for corners, text, sure in found or []:
        xs, ys = [c[0] * scale for c in corners], [c[1] * scale for c in corners]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        step, at = (x1 - x0) / max(len(text), 1), 0
        for part in text.split():
            at = text.index(part, at)
            box = (x0 + at * step, y0, x0 + (at + len(part)) * step, y1)
            result.append((*box, part, float(sure)))
            at += len(part)
    return result


def read(gray: np.ndarray, dpi=200) -> tuple[list, list]:
    level = straight(gray)
    return words(level, dpi), lines(level, dpi)
