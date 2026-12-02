"""Unified font resolution, system fallback chain, and ASS text measurement."""

from __future__ import annotations

import logging
import os
import threading
from contextvars import ContextVar
from functools import lru_cache
from typing import Any
import unicodedata

from PIL import ImageFont, features

from .log import format_hms, note_issue

log = logging.getLogger("dmr.render.font")

CALIB = 0.747
DEFAULT_LAYOUT_ENGINE = "auto"
RUN_CACHE_LIMIT = 8192
CP_CACHE_LIMIT = 8192

_DRAW_CONTEXT: ContextVar[dict | None] = ContextVar("dmr_draw_context", default=None)
_WARNED_MISSING: set[tuple[str, int]] = set()
_WARNED_FONTS: set[str] = set()
_WARN_LOCK = threading.Lock()
_SYSTEM_SCAN_LOCK = threading.Lock()
_ALL_SYSTEM_FONTS: tuple[str, ...] | None = None

_EMOJI_STRIP = {0x200D: None, 0x20E3: None}
_EMOJI_STRIP.update({codepoint: None for codepoint in range(0xFE00, 0xFE10)})
_EMOJI_STRIP.update({codepoint: None for codepoint in range(0x1F3FB, 0x1F400)})

_WIN_CURATED_FALLBACKS = (
    "seguihis.ttf",   # Segoe UI Historic (cuneiform, ancient scripts)
    "seguisym.ttf",   # Segoe UI Symbol
    "seguiemj.ttf",   # Segoe UI Emoji
    "malgun.ttf",     # Malgun Gothic (Korean)
    "YuGothR.ttc",    # Yu Gothic (Japanese)
    "YuGothB.ttc",
    "leelawui.ttf",   # Leelawadee UI (Thai, Lao, Khmer, Buginese)
    "Nirmala.ttf",    # Nirmala UI (Indic scripts)
    "cambria.ttc",    # Cambria Math
    "gadugi.ttf",     # Gadugi (Cherokee, Canadian Syllabics)
    "simsunb.ttf",    # SimSun-ExtB (CJK Extension B/C/D/E/F)
    "simsun.ttc",     # SimSun
    "msjh.ttc",       # Microsoft JhengHei
    "meiryo.ttc",     # Meiryo
    "mingliub.ttc",   # MingLiU-ExtB
    "segoeui.ttf",    # Segoe UI
    "ebrima.ttf",     # Ebrima (African scripts)
    "sylfaen.ttf",    # Sylfaen (Armenian, Georgian)
    "mvboli.ttf",     # MV Boli (Thaana)
    "phagspa.ttf",    # Microsoft PhagsPa
    "monbaiti.ttf",   # Mongolian Baiti
    "taile.ttf",      # Microsoft Tai Le
    "ntailu.ttf",     # Microsoft New Tai Lue
    "himalaya.ttf",   # Microsoft Himalaya (Tibetan)
    "javatext.ttf",   # Javanese Text
    "mmrtext.ttf",    # Myanmar Text
    "arial.ttf",
    "times.ttf",
)

_POSIX_CURATED_FALLBACKS = (
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/Apple Symbols.ttf",
    "/System/Library/Fonts/LastResort.otf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansSymbols-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def is_emoji_codepoint(codepoint: int) -> bool:
    """Return whether a code point is an Emoji block character."""
    return (
        0x1F300 <= codepoint <= 0x1FAFF
        or 0x1F000 <= codepoint <= 0x1F0FF
        or 0x2600 <= codepoint <= 0x27BF
        or 0x2300 <= codepoint <= 0x23FF
        or 0x2B00 <= codepoint <= 0x2BFF
        or 0x1F1E6 <= codepoint <= 0x1F1FF
        or 0xFE00 <= codepoint <= 0xFE0F
        or 0x1F3FB <= codepoint <= 0x1F3FF
        or codepoint in (0x200D, 0x20E3)
    )


def _warn_missing_glyph(codepoint: int, text: str) -> None:
    context = _DRAW_CONTEXT.get()
    if context is None:
        log.debug("字体回退链没有覆盖 U+%04X：%s", codepoint, text)
        return
    key = (context["source"], codepoint)
    with _WARN_LOCK:
        if key in _WARNED_MISSING:
            return
        _WARNED_MISSING.add(key)
    note_issue("缺字")
    log.warning(
        "字体回退链没有覆盖 U+%04X（%s），使用主字体。文件 %s，%s 处的弹幕：%s",
        codepoint,
        chr(codepoint),
        context["source"],
        format_hms(context["start"]),
        text,
    )


def default_emoji_font() -> str:
    """Return a usable color emoji font without requiring project assets."""
    if os.name == "nt":
        return r"C:\Windows\Fonts\seguiemj.ttf"
    for path in (
        "/System/Library/Fonts/Apple Color Emoji.ttc",
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/noto-cjk/NotoColorEmoji.ttf",
        "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",
    ):
        if os.path.isfile(path):
            return path
    return "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"


DEFAULT_EMOJI_FONT = default_emoji_font()


@lru_cache(maxsize=128)
def find_font(family: str, bold: bool) -> str | None:
    """Return the installed font file for a family, or None. Never warns."""
    try:
        import matplotlib.font_manager as font_manager

        properties = font_manager.FontProperties(
            family=family, weight="bold" if bold else "normal"
        )
        logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
        return font_manager.findfont(properties, fallback_to_default=False)
    except (ImportError, ValueError, OSError):
        return None


def missing_fonts(values) -> list[str]:
    """Fallback-chain entries that are neither a file nor an installed family."""
    if isinstance(values, str):
        values = [item.strip() for item in values.split(",")]
    return [
        str(value)
        for value in values or ()
        if not os.path.isfile(str(value)) and not find_font(str(value), True)
    ]


def resolve_font(family: str, bold: bool) -> str:
    """Resolve an ASS font family to a local font file."""
    if family and os.path.isfile(str(family)):
        return os.path.abspath(str(family))
    found = find_font(family, bold)
    if found:
        return found
    if family not in _WARNED_FONTS:
        _WARNED_FONTS.add(family)
        log.warning("找不到字体 '%s'，改用支持中文的系统字体。", family)
    if os.name == "nt":
        candidates = [
            r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc"
        ]
    else:
        candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            (
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
                if bold
                else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
            ),
        ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(
        f"字体 {family!r} 不存在，也找不到支持中文的系统字体；请配置已安装字体"
    )


@lru_cache(maxsize=16)
def _bitmap_strikes(path: str) -> tuple[int, ...]:
    """Pixel sizes of the embedded bitmap strikes of a CBDT/sbix font."""
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(path, fontNumber=0, lazy=True)
        sizes = set()
        if "CBLC" in font:
            sizes.update(
                strike.bitmapSizeTable.ppemY for strike in font["CBLC"].strikes
            )
        if "sbix" in font:
            sizes.update(int(ppem) for ppem in font["sbix"].strikes)
        font.close()
        return tuple(sorted(sizes))
    except Exception as error:
        log.debug("读取 emoji 位图尺寸失败 '%s': %s", path, error)
        return ()


def _drawable_emoji_font(path: str, value: str) -> str:
    """Pillow (FreeType) draws CBDT/sbix bitmaps and COLR v0 layers, but not COLR v1."""
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(path, fontNumber=0, lazy=True)
        tables = set(font.keys())
        drawable = bool(tables & {"CBDT", "sbix"})
        if not drawable and "COLR" in tables:
            colr = font["COLR"]
            drawable = colr.version == 0 or bool(
                getattr(colr.table, "BaseGlyphRecordCount", 0)
            )
        font.close()
    except Exception as error:
        log.debug("检查 emoji 字体格式失败 '%s': %s", path, error)
        return path
    if drawable:
        return path
    log.warning(
        "emoji 字体 '%s' 是 COLRv1 格式，Pillow 画不出来（emoji 会全部空白），"
        "改用系统 Segoe UI Emoji；Noto 请用 GitHub googlefonts/noto-emoji 里 fonts/NotoColorEmoji.ttf",
        value,
    )
    return DEFAULT_EMOJI_FONT


@lru_cache(maxsize=32)
def resolve_emoji_font(value: str | None) -> str:
    """Resolve an emoji font path or family, with a system fallback."""
    if not value:
        return DEFAULT_EMOJI_FONT
    render_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    extensions = ("", ".ttf", ".ttc", ".otf")
    directories = (
        "",
        os.getcwd(),
        render_dir,
        os.path.join(render_dir, "test"),
        r"C:\Windows\Fonts",
    )
    for directory in directories:
        for extension in extensions:
            candidate = (
                os.path.join(directory, value + extension)
                if directory
                else value + extension
            )
            if os.path.isfile(candidate):
                return _drawable_emoji_font(os.path.abspath(candidate), value)
    try:
        import matplotlib.font_manager as font_manager

        candidate = font_manager.findfont(
            font_manager.FontProperties(family=value),
            fallback_to_default=False,
        )
        if candidate and os.path.isfile(candidate):
            return _drawable_emoji_font(os.path.abspath(candidate), value)
    except Exception as error:
        log.debug("按字体名查找 Emoji 字体失败: %s", error)
    log.warning("找不到 emoji 字体 '%s', 回退到系统 Segoe UI Emoji。", value)
    return DEFAULT_EMOJI_FONT


def resolve_layout_engine(value: str | None) -> str:
    """Select RAQM when explicitly/automatically available, otherwise BASIC."""
    requested = str(value or DEFAULT_LAYOUT_ENGINE).upper()
    if requested not in {"AUTO", "RAQM", "BASIC"}:
        raise ValueError(f"未知 layout_engine: {value}")
    if requested == "BASIC":
        return "BASIC"
    if features.check("raqm"):
        return "RAQM"
    if requested == "RAQM":
        log.warning("Pillow raqm 不可用，回退到 BASIC 排版。")
    return "BASIC"


@lru_cache(maxsize=512)
def font_coverage(path: str) -> frozenset[int] | None:
    """Cache cmap coverage so fallback lookup never parses a font per glyph."""
    try:
        from fontTools.ttLib import TTFont

        font = TTFont(path, fontNumber=0, lazy=True)
        coverage = set()
        for table in font["cmap"].tables:
            coverage.update(table.cmap)
        font.close()
        return frozenset(coverage)
    except Exception as error:
        log.debug("读取字体 cmap 失败 '%s': %s", path, error)
        return None


def _load_truetype(path: str, size: int, layout_engine: str = "BASIC"):
    layout = getattr(ImageFont, "Layout", None)
    engine = getattr(layout, layout_engine, None) if layout else None
    if engine is None:
        return ImageFont.truetype(path, size)
    return ImageFont.truetype(path, size, layout_engine=engine)


@lru_cache(maxsize=32)
def _windows_fontlink_paths(primary_path: str) -> tuple[str, ...]:
    """Read Windows FontLink registry entries for the primary font if present."""
    if os.name != "nt":
        return ()
    results: list[str] = []
    try:
        import winreg

        base = os.path.basename(primary_path).lower()
        key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\FontLink\SystemLink"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as reg_key:
            index = 0
            entries: list[tuple[str, list[str]]] = []
            while True:
                try:
                    name, value, _ = winreg.EnumValue(reg_key, index)
                    index += 1
                    lines = value if isinstance(value, (list, tuple)) else [value]
                    entries.append((str(name), [str(line) for line in lines]))
                except OSError:
                    break

        matched_lines: list[str] = []
        # Prefer exact match on YaHei if primary is msyh*, then generic Chinese links.
        for name, lines in entries:
            lname = name.lower()
            if (
                ("msyh" in base and "yahei" in lname)
                or ("simsun" in base and "simsun" in lname)
                or ("simhei" in base and "simhei" in lname)
            ):
                matched_lines.extend(lines)
        win_fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        for line in matched_lines:
            font_ref = line.split(",", 1)[0].strip()
            if not font_ref:
                continue
            candidate = (
                font_ref
                if os.path.isabs(font_ref)
                else os.path.join(win_fonts, font_ref)
            )
            if os.path.isfile(candidate):
                ap = os.path.abspath(candidate)
                if ap not in results:
                    results.append(ap)
    except OSError:
        return ()
    return tuple(results)


@lru_cache(maxsize=1)
def _curated_system_fallbacks() -> tuple[str, ...]:
    """Ordered common OS fallback fonts (checked lazily on missing glyphs)."""
    paths: list[str] = []
    if os.name == "nt":
        font_dirs = [
            os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
            os.path.join(
                os.environ.get("LOCALAPPDATA", ""),
                "Microsoft",
                "Windows",
                "Fonts",
            ),
        ]
        for filename in _WIN_CURATED_FALLBACKS:
            for directory in font_dirs:
                if not directory:
                    continue
                candidate = os.path.join(directory, filename)
                if os.path.isfile(candidate):
                    paths.append(os.path.abspath(candidate))
                    break
    else:
        for candidate in _POSIX_CURATED_FALLBACKS:
            if os.path.isfile(candidate):
                paths.append(os.path.abspath(candidate))
    return tuple(dict.fromkeys(paths))


def _scan_all_system_fonts() -> tuple[str, ...]:
    """Lazily list all installed font files across OS font directories."""
    global _ALL_SYSTEM_FONTS
    if _ALL_SYSTEM_FONTS is not None:
        return _ALL_SYSTEM_FONTS
    with _SYSTEM_SCAN_LOCK:
        if _ALL_SYSTEM_FONTS is not None:
            return _ALL_SYSTEM_FONTS
        dirs: list[str] = []
        if os.name == "nt":
            dirs.extend(
                [
                    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
                    os.path.join(
                        os.environ.get("LOCALAPPDATA", ""),
                        "Microsoft",
                        "Windows",
                        "Fonts",
                    ),
                ]
            )
        else:
            dirs.extend(
                [
                    "/System/Library/Fonts",
                    "/Library/Fonts",
                    os.path.expanduser("~/Library/Fonts"),
                    "/usr/share/fonts",
                    "/usr/local/share/fonts",
                    os.path.expanduser("~/.fonts"),
                    os.path.expanduser("~/.local/share/fonts"),
                ]
            )
        found: list[str] = []
        seen: set[str] = set()
        for root_dir in dirs:
            if not root_dir or not os.path.isdir(root_dir):
                continue
            for current_root, _, files in os.walk(root_dir):
                for filename in sorted(files):
                    if not filename.lower().endswith((".ttf", ".ttc", ".otf")):
                        continue
                    ap = os.path.abspath(os.path.join(current_root, filename))
                    key = ap.lower()
                    if key not in seen:
                        seen.add(key)
                        found.append(ap)
        _ALL_SYSTEM_FONTS = tuple(found)
        return _ALL_SYSTEM_FONTS


class FontChain:
    """Shared font fallback chain with lazy OS-level auto-fallback."""

    def __init__(
        self,
        primary_path: str,
        pixel_size: int,
        fallback_fonts=None,
        layout_engine: str = "BASIC",
        emoji_prefer_font_basename: str | None = None,
    ):
        self.primary_path = os.path.abspath(primary_path)
        self.pixel_size = max(1, int(pixel_size))
        self.layout_engine = layout_engine
        self.emoji_prefer_font_basename = (
            emoji_prefer_font_basename.lower()
            if emoji_prefer_font_basename
            else None
        )

        self.primary_font = _load_truetype(
            self.primary_path, self.pixel_size, layout_engine
        )
        self.fonts: list[tuple[Any, frozenset[int] | None]] = [
            (self.primary_font, font_coverage(self.primary_path))
        ]
        self._loaded_paths: set[str] = {self.primary_path.lower()}
        self._exhausted_paths: set[str] = set()
        self._cp_cache: dict[int, Any] = {}
        self._run_cache: dict[str, list[tuple[Any, str]]] = {}
        self._preferred_emoji_font = None

        fallback_values: list[str] = []
        if isinstance(fallback_fonts, str):
            fallback_values = [
                item.strip() for item in fallback_fonts.split(",") if item.strip()
            ]
        elif fallback_fonts:
            fallback_values = [str(item).strip() for item in fallback_fonts if str(item).strip()]

        for value in fallback_values:
            try:
                path = value
                if not os.path.isfile(path):
                    path = find_font(path, True)
                    if not path:
                        continue
                self._append_font_path(path)
            except (OSError, ValueError, TypeError) as error:
                log.warning("字体回退不可用 '%s': %s", value, error)

        if self.emoji_prefer_font_basename:
            self._ensure_preferred_emoji_font()

    def _append_font_path(self, path: str):
        ap = os.path.abspath(path)
        key = ap.lower()
        if key in self._loaded_paths or not os.path.isfile(ap):
            return None
        font = _load_truetype(ap, self.pixel_size, self.layout_engine)
        cov = font_coverage(ap)
        self._loaded_paths.add(key)
        self.fonts.append((font, cov))
        if (
            self.emoji_prefer_font_basename
            and os.path.basename(ap).lower() == self.emoji_prefer_font_basename
        ):
            self._preferred_emoji_font = font
        return font

    def _ensure_preferred_emoji_font(self):
        if self._preferred_emoji_font is not None:
            return
        for font, _ in self.fonts:
            path = getattr(font, "path", "") or ""
            if os.path.basename(path).lower() == self.emoji_prefer_font_basename:
                self._preferred_emoji_font = font
                return
        for path in _curated_system_fallbacks():
            if os.path.basename(path).lower() == self.emoji_prefer_font_basename:
                try:
                    self._append_font_path(path)
                except (OSError, ValueError, TypeError):
                    pass
                return

    def _try_candidates(self, paths, codepoint: int):
        for path in paths:
            key = os.path.abspath(path).lower()
            if key in self._loaded_paths or key in self._exhausted_paths:
                continue
            cov = font_coverage(path)
            if cov is None:
                self._exhausted_paths.add(key)
                continue
            if codepoint in cov:
                try:
                    font = self._append_font_path(path)
                    if font is not None:
                        return font
                except (OSError, ValueError, TypeError):
                    self._exhausted_paths.add(key)
        return None

    def _auto_fallback(self, codepoint: int):
        # 1. Windows FontLink registry + curated OS fallback fonts
        font = self._try_candidates(
            _windows_fontlink_paths(self.primary_path) + _curated_system_fallbacks(),
            codepoint,
        )
        if font is not None:
            return font
        # 2. Full lazy scan across installed OS font directories
        return self._try_candidates(_scan_all_system_fonts(), codepoint)

    def font_for(self, codepoint: int, text: str = ""):
        cached = self._cp_cache.get(codepoint)
        if cached is not None:
            return cached

        if (
            self._preferred_emoji_font is not None
            and is_emoji_codepoint(codepoint)
        ):
            font = self._preferred_emoji_font
        else:
            font = None
            for candidate, coverage in self.fonts:
                if coverage is None or codepoint in coverage:
                    font = candidate
                    break
            if font is None:
                font = self._auto_fallback(codepoint)
            if font is None:
                _warn_missing_glyph(codepoint, text)
                font = self.primary_font

        if len(self._cp_cache) >= CP_CACHE_LIMIT:
            self._cp_cache.clear()
        self._cp_cache[codepoint] = font
        return font

    def font_for_cluster(self, cluster: str, text: str = ""):
        codepoints = [ord(char) for char in cluster]
        for candidate, coverage in self.fonts:
            if coverage is None or all(cp in coverage for cp in codepoints):
                return candidate
        return self.font_for(codepoints[0], text)

    def split_runs(self, text: str) -> list[tuple[Any, str]]:
        """Split by grapheme-like clusters so marks never detach from bases."""
        cached = self._run_cache.get(text)
        if cached is not None:
            return cached
        clusters: list[str] = []
        current = ""
        for char in text:
            category = unicodedata.category(char)
            follows = (
                category in {"Mn", "Mc", "Me"}
                or char in {"\u200c", "\u200d"}
                or 0xFE00 <= ord(char) <= 0xFE0F
            )
            if current and follows:
                current += char
            else:
                if current:
                    clusters.append(current)
                current = char
        if current:
            clusters.append(current)
        runs: list[tuple[Any, str]] = []
        current_font = None
        current_text: list[str] = []
        for cluster in clusters:
            font = self.font_for_cluster(cluster, text)
            if current_text and font is not current_font:
                runs.append((current_font, "".join(current_text)))
                current_text = []
            current_font = font
            current_text.append(cluster)
        if current_text:
            runs.append((current_font, "".join(current_text)))
        if len(self._run_cache) >= RUN_CACHE_LIMIT:
            self._run_cache.clear()
        self._run_cache[text] = runs
        return runs


class AssTextMeasurer:
    """Predict libass rendered pixel widths using the shared FontChain."""

    def __init__(
        self,
        font_family: str,
        fontsize: float,
        bold: bool = True,
        calib: float = CALIB,
        fallback_fonts=None,
        cache_limit: int = 50000,
    ):
        self.fontsize = int(fontsize)
        self.calib = calib
        self.cache_limit = int(cache_limit)
        self._cache: dict[str, int] = {}
        px = max(1, round(self.fontsize * calib))
        primary_path = resolve_font(font_family, bold)
        self.chain = FontChain(
            primary_path,
            px,
            fallback_fonts=fallback_fonts,
            layout_engine="BASIC",
            emoji_prefer_font_basename="seguiemj.ttf" if os.name == "nt" else None,
        )

    def measure(self, text: str) -> int:
        if not text:
            return 0
        text = text.translate(_EMOJI_STRIP)
        if not text:
            return 0
        cached = self._cache.get(text)
        if cached is not None:
            return cached
        total = 0.0
        for font, run in self.chain.split_runs(text):
            total += font.getlength(run)
        width = int(round(total))
        if len(self._cache) >= self.cache_limit:
            self._cache.clear()
        self._cache[text] = width
        return width

    def _char_w(self, ch: str) -> float:
        return self.chain.font_for(ord(ch)).getlength(ch)

    def wrap(self, text: str, budget_px: float) -> list[str]:
        if not text:
            return []
        text = text.translate(_EMOJI_STRIP)
        lines: list[str] = []
        cur = ""
        cur_w = 0.0
        for ch in text:
            w = self._char_w(ch)
            if cur and cur_w + w > budget_px:
                lines.append(cur)
                cur, cur_w = ch, w
            else:
                cur += ch
                cur_w += w
        if cur:
            lines.append(cur)
        return lines

    def truncate(self, text: str, budget_px: float, ellipsis: str = "...") -> str:
        if not text:
            return text
        text = text.translate(_EMOJI_STRIP)
        if self.measure(text) <= budget_px:
            return text
        budget = budget_px - self.measure(ellipsis)
        out = ""
        cur_w = 0.0
        for ch in text:
            w = self._char_w(ch)
            if cur_w + w > budget:
                break
            out += ch
            cur_w += w
        return out + ellipsis
