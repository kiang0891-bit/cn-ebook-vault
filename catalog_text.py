"""Shared, offline matching for search, tag rules and edition fingerprints."""

import ctypes
import re
import sys
import threading
import unicodedata
from functools import lru_cache


_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
_UTF16 = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
_ICU_LOCK = threading.Lock()
# Bibliographic variants that Apple's Traditional-Simplified transform leaves as-is.
_VARIANTS = str.maketrans(dict(
    "峯峰 羣群 巖岩 畧略 擧举 劄札 埜野 疎疏 驩欢 舘馆 旣既".split()
))
# Keep basic matching usable on systems without the macOS ICU library.
_FALLBACK = str.maketrans(dict((
    "滿满 問问 題题 國国 學学 術术 歷历 臺台 灣湾 圖图 內内 傳传 統统 異异 體体 廣广 東东 遼辽 "
    "長长 關关 與与 縣县 鄉乡 權权 會会 區区 經经 濟济 濤涛 報报 雜杂 誌志 輯辑 冊册 編编 類类 "
    "檔档 書书 聲声 話话 語语 說说 記记 錄录 録录 註注 釋释 討讨 論论 藝艺 衛卫 邊边 戰战 黨党 "
    "軍军 雲云 衆众 眾众 裏里 裡里 線线 綫线 專专 叢丛 館馆 譯译 華华 環环 災灾 應应 廳厅 濕湿 "
    "頁页 嶺岭 峽峡 優优 為为 爲为 兩两 馬马 龍龙 計计 據据 舊旧 製制 顧顾 點点 鐵铁 鐘钟 觀观 "
    "見见 項项 識识 覺觉 鄧邓 張张 連连 陳陈 謝谢 錢钱 劉刘 蘇苏 黃黄 楊杨 趙赵 孫孙 風风 飛飞 "
    "價价 樂乐 劃划 簡简 綜综 蘭兰 標标 數数 碼码 讀读 審审 種种 發发 髮发 現现 "
).split()))
_DOWNLOAD_MARKER = re.compile(
    r"\s*(?:\((?:z-library|1lib|z-lib)[^)]*\)|\[(?:z-library|1lib|z-lib)[^\]]*\]"
    r"|【(?:豆瓣评分|公众号|mebook|微信)[^】]*】)", re.IGNORECASE,
)
_KEY_SEPARATORS = re.compile(r"[\s_\-—–·・•:：,，。()\[\]{}【】《》〈〉“”\"'、=]+")
_NUMBER = r"[0-9一二两三四五六七八九十百千零〇壹贰叁肆伍陆柒捌玖拾佰仟]+"
_VOLUME = re.compile(rf"第\s*({_NUMBER})\s*([卷册辑期编])|([卷册辑期编])\s*({_NUMBER})")
_DIGITS = {char: value for value, chars in enumerate((
    "零〇", "一壹", "二两贰", "三叁", "四肆", "五伍", "六陆", "七柒", "八捌", "九玖",
)) for char in chars}
_UNITS = dict(zip("十拾百佰千仟", (10, 10, 100, 100, 1000, 1000)))


@lru_cache(maxsize=1)
def _icu_transform():
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libicucore.dylib")
        char_pointer = ctypes.POINTER(ctypes.c_uint16)
        int_pointer = ctypes.POINTER(ctypes.c_int32)
        open_transform = lib.utrans_openU
        open_transform.argtypes = [char_pointer, ctypes.c_int32, ctypes.c_int, char_pointer,
                                   ctypes.c_int32, ctypes.c_void_p, int_pointer]
        open_transform.restype = ctypes.c_void_p
        transform = lib.utrans_transUChars
        transform.argtypes = [ctypes.c_void_p, char_pointer, int_pointer, ctypes.c_int32,
                              ctypes.c_int32, int_pointer, int_pointer]
        transform.restype = None
        name = "Traditional-Simplified"
        identifier = (ctypes.c_uint16 * len(name)).from_buffer_copy(name.encode(_UTF16))
        error = ctypes.c_int32()
        converter = open_transform(identifier, len(name), 0, None, 0, None, ctypes.byref(error))
        if converter and error.value <= 0:
            return converter, transform
    except (OSError, AttributeError):
        pass
    return None


@lru_cache(maxsize=1)
def _opencc_converter():
    try:
        from opencc import OpenCC  # type: ignore
        return OpenCC("t2s")
    except Exception:
        return None


def _simplify(value: str) -> str:
    cc = _opencc_converter()
    if cc is not None:
        return cc.convert(value)
    with _ICU_LOCK:
        icu = _icu_transform()
        if icu is None:
            return value.translate(_FALLBACK)
        converter, transform = icu
        data = value.encode(_UTF16, errors="surrogatepass")
        length = ctypes.c_int32(len(data) // 2)
        limit = ctypes.c_int32(length.value)
        capacity = length.value * 2 + 16
        buffer = (ctypes.c_uint16 * capacity)()
        ctypes.memmove(buffer, data, len(data))
        error = ctypes.c_int32()
        transform(converter, buffer, ctypes.byref(length), capacity, 0,
                  ctypes.byref(limit), ctypes.byref(error))
        if error.value <= 0 and length.value <= capacity:
            return bytes(buffer)[:length.value * 2].decode(_UTF16, errors="surrogatepass")
    return value.translate(_FALLBACK)


@lru_cache(maxsize=32768)
def fold_text(value: str) -> str:
    """Canonical form for matching only. Store and display the original text."""
    value = unicodedata.normalize("NFKC", value or "").casefold()
    if not _HAN.search(value):
        return value
    value = _simplify(value).translate(_VARIANTS)
    return value.replace("名着", "名著").replace("着作", "著作").replace("着述", "著述")


def _number(value: str) -> str:
    if not any(char in _UNITS for char in value):
        digits = "".join(str(_DIGITS.get(char, char)) for char in value)
        return digits.lstrip("0") or "0"
    total = current = 0
    for char in value:
        if char in _UNITS:
            total += (current or 1) * _UNITS[char]
            current = 0
        else:
            current = current * 10 + int(_DIGITS.get(char, char))
    return str(total + current)


def _volume_key(match: re.Match) -> str:
    leading_number, trailing_unit, leading_unit, trailing_number = match.groups()
    return (trailing_unit or leading_unit) + _number(leading_number or trailing_number)


@lru_cache(maxsize=16384)
def norm_key(title: str) -> str:
    """Keep authors, editions and volume markers. Ignore known download watermarks."""
    normalized = _DOWNLOAD_MARKER.sub("", fold_text(title)).lstrip().removeprefix("【地图】")
    normalized = _VOLUME.sub(_volume_key, normalized)
    return _KEY_SEPARATORS.sub("", normalized)


def duplicate_key(title: str, author: str = "") -> tuple[str, str]:
    return norm_key(title), norm_key(author)


def topic_tags(rules: dict) -> set[str]:
    return {name for name, cfg in rules.items() if cfg.get("dimension") == "核心研究专题"} or {
        "东北", "环境史", "西藏", "企业文化",
    }


@lru_cache(maxsize=2048)
def _keyword_matcher(word: str):
    key = fold_text(word).strip()
    if re.fullmatch(r"[a-z][a-z0-9 ._-]*", key):
        pattern = r"\s+".join(re.escape(part) for part in key.split())
        return re.compile(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])")
    return key


def _has_keyword(word: str, text: str) -> bool:
    matcher = _keyword_matcher(word)
    if isinstance(matcher, str):
        return bool(matcher) and matcher in text
    return bool(matcher.search(text))


def compute_tags(name: str, rel_path: str, rules: dict, ann: dict | None = None) -> list[str]:
    """Compute rule tags and apply persisted manual exclusions and additions."""
    title = fold_text(name)
    path = fold_text(rel_path)
    combined = f"{title} {path}"
    tags = []
    for tag, config in rules.items():
        if any(_has_keyword(word, combined) for word in config.get("exclude_keywords", []) if word):
            continue
        if (any(_has_keyword(word, title) for word in config.get("keywords", []) if word)
                or any(_has_keyword(word, path) for word in config.get("path_keywords", []) if word)):
            tags.append(tag)
    if ann:
        excluded = ann.get("excluded_tags", set())
        tags = [tag for tag in tags if tag not in excluded]
        tags.extend(dict.fromkeys(tag for tag in ann.get("custom_tags", []) if tag and tag not in tags))
    return tags
