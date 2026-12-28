"""
modules/auto_thumb.py - Standalone 3D Neon-Glow + Liquid Glass Corners Thumbnail Generator
Generates dynamic 1280x720 (and <=320x320 Telegram video thumb) cards matching each
topic/subject name with V1-E pure liquid glass corner waves (bilinear refraction +
RGB prism edge dispersion), smart multi-line font scaling, subject-specific neon vector
icons, 14 distinct themes (History & Polity separate), and the admin-configured watermark.
"""
import colorsys
import hashlib
import math
import os
import re
import sys
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from logger import LOGGER

W, H = 1280, 720
AUTO_THUMB_MODES = {"auto", "__auto__", "autogen"}

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FONT_CANDIDATES_TITLE = (
    os.path.join(_REPO_ROOT, "assets", "fonts", "title_bold.ttf"),
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    r"C:\Windows\Fonts\verdanab.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
)
_FONT_CANDIDATES_SYM = (
    os.path.join(_REPO_ROOT, "assets", "fonts", "symbol_bold.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
)


def is_auto_thumb_mode(value) -> bool:
    return str(value or "").strip().lower() in AUTO_THUMB_MODES


def get_admin_watermark() -> str:
    """Read live admin-configured watermark from modules.thumbnails (updated dynamically by /ui)."""
    tmod = sys.modules.get("modules.thumbnails")
    if tmod is None:
        try:
            import modules.thumbnails as tmod  # noqa: F401
        except Exception:
            return "LEO MEDIA DOWNLOADER"
    return str(getattr(tmod, "THUMB_WATERMARK", "") or "").strip()


def _find_font(candidates: tuple[str, ...]) -> str:
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return ""


@lru_cache(maxsize=64)
def _load_font(font_path: str, size: int):
    if font_path:
        try:
            return ImageFont.truetype(font_path, int(size))
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=int(size))
    except TypeError:
        return ImageFont.load_default()


# 14 Separate Subject Themes (4-corner mesh gradient + neon bloom + 3D extrusion ramp)
THEMES: dict[str, dict] = {
    "biology": {
        "tl": (42, 46, 128), "tr": (18, 178, 108), "bl": (18, 152, 114), "br": (28, 52, 122),
        "mid_glow": (42, 212, 140), "icon_glow": (70, 255, 165),
        "ext_front": (58, 54, 138), "ext_back": (22, 18, 66), "icon": "biology",
    },
    "physics": {
        "tl": (28, 34, 118), "tr": (32, 112, 232), "bl": (18, 132, 212), "br": (68, 30, 140),
        "mid_glow": (68, 162, 255), "icon_glow": (110, 200, 255),
        "ext_front": (52, 58, 152), "ext_back": (18, 20, 72), "icon": "physics",
    },
    "chemistry": {
        "tl": (32, 38, 126), "tr": (18, 188, 198), "bl": (16, 136, 168), "br": (52, 36, 124),
        "mid_glow": (42, 218, 218), "icon_glow": (95, 255, 245),
        "ext_front": (46, 56, 138), "ext_back": (16, 22, 68), "icon": "chemistry",
    },
    "maths": {
        "tl": (82, 28, 148), "tr": (32, 122, 242), "bl": (38, 72, 198), "br": (108, 32, 162),
        "mid_glow": (128, 92, 255), "icon_glow": (176, 132, 255),
        "ext_front": (68, 42, 138), "ext_back": (24, 12, 64), "icon": "maths",
    },
    "english": {
        "tl": (36, 28, 118), "tr": (74, 88, 224), "bl": (24, 92, 186), "br": (128, 44, 148),
        "mid_glow": (112, 126, 255), "icon_glow": (152, 188, 255),
        "ext_front": (56, 44, 134), "ext_back": (20, 14, 62), "icon": "english",
    },
    "hindi": {
        "tl": (96, 22, 54), "tr": (224, 108, 36), "bl": (168, 52, 42), "br": (78, 18, 62),
        "mid_glow": (248, 146, 62), "icon_glow": (255, 212, 122),
        "ext_front": (108, 36, 58), "ext_back": (44, 10, 26), "icon": "hindi",
    },
    "history": {
        "tl": (74, 22, 34), "tr": (176, 86, 38), "bl": (122, 42, 34), "br": (52, 16, 42),
        "mid_glow": (224, 128, 58), "icon_glow": (255, 198, 104),
        "ext_front": (92, 34, 48), "ext_back": (36, 10, 22), "icon": "history",
    },
    "polity": {
        "tl": (14, 26, 82), "tr": (32, 74, 178), "bl": (22, 44, 116), "br": (62, 42, 122),
        "mid_glow": (242, 194, 72), "icon_glow": (255, 216, 106),
        "ext_front": (42, 48, 124), "ext_back": (14, 18, 54), "icon": "polity",
    },
    "geography": {
        "tl": (14, 52, 86), "tr": (26, 168, 142), "bl": (20, 126, 152), "br": (18, 58, 92),
        "mid_glow": (48, 212, 188), "icon_glow": (102, 250, 214),
        "ext_front": (34, 78, 112), "ext_back": (12, 28, 52), "icon": "geography",
    },
    "economy": {
        "tl": (16, 56, 46), "tr": (38, 158, 92), "bl": (22, 112, 78), "br": (68, 76, 26),
        "mid_glow": (232, 196, 68), "icon_glow": (255, 224, 110),
        "ext_front": (36, 82, 58), "ext_back": (12, 32, 24), "icon": "economy",
    },
    "reasoning": {
        "tl": (68, 18, 96), "tr": (208, 54, 146), "bl": (98, 28, 152), "br": (42, 22, 98),
        "mid_glow": (242, 92, 194), "icon_glow": (255, 146, 224),
        "ext_front": (86, 36, 118), "ext_back": (32, 10, 52), "icon": "reasoning",
    },
    "computer": {
        "tl": (12, 24, 48), "tr": (18, 158, 178), "bl": (22, 92, 148), "br": (44, 24, 92),
        "mid_glow": (42, 224, 218), "icon_glow": (98, 255, 238),
        "ext_front": (32, 62, 104), "ext_back": (10, 20, 46), "icon": "computer",
    },
    "gk": {
        "tl": (36, 24, 108), "tr": (188, 98, 42), "bl": (28, 78, 152), "br": (82, 24, 112),
        "mid_glow": (246, 172, 74), "icon_glow": (255, 214, 118),
        "ext_front": (62, 42, 118), "ext_back": (24, 14, 56), "icon": "gk",
    },
    "general": {
        "tl": (54, 30, 128), "tr": (24, 152, 202), "bl": (28, 118, 178), "br": (72, 28, 138),
        "mid_glow": (72, 168, 232), "icon_glow": (120, 226, 255),
        "ext_front": (54, 48, 134), "ext_back": (18, 14, 64), "icon": "general",
    },
}


def detect_theme(topic_name: str, subject_name: str = "") -> dict:
    """Match a topic/subject to its dedicated color & vector-icon theme (History & Polity checked separately)."""
    primary = f"{topic_name}".lower()
    combined = f"{topic_name} {subject_name}".lower()
    rules = (
        ("polity", ("polity", "constitution", "parliament", "civics", "governance", "fundamental right", "directive principle", "judiciary", "amendment", "article")),
        ("history", ("history", "ancient", "medieval", "modern india", "freedom struggle", "mughal", "maurya", "empire", "revolt", "heritage", "chronology")),
        ("geography", ("geography", "river", "mountain", "climate", "monsoon", "soil", "map", "ocean", "atlas", "world geo", "indian geo", "biosphere")),
        ("economy", ("economy", "economics", "gdp", "budget", "banking", "monetary", "fiscal", "inflation", "rbi", "market", "finance", "commerce", "account")),
        ("physics", ("physics", "electrostat", "magnet", "optic", "kinematic", "newton", "current", "induction", "thermo", "quantum", "wave", "ray", "gravitation", "semiconductor", "mechanics")),
        ("chemistry", ("chem", "organic", "inorganic", "solution", "mole", "atomic", "periodic", "bond", "acid", "alkane", "electrochem", "polymer", "equilibrium", "kinetics")),
        ("biology", ("bio", "botany", "zoology", "cell", "dna", "genetics", "anatomy", "physiology", "plant", "human", "ecology", "reproduction", "evolution", "microbe")),
        ("maths", ("math", "calculus", "algebra", "trigo", "matrix", "determinant", "vector", "integral", "probability", "geometry", "arithmetic", "quant", "mensuration", "number system")),
        ("english", ("english", "grammar", "vocab", "comprehension", "prose", "poetry", "flamingo", "vistas", "literature", "editorial", "tense", "synonym", "antonym")),
        ("hindi", ("hindi", "vyakaran", "sahitya", "sandhi", "samas", "alankar", "ras", "muhavare")),
        ("reasoning", ("reasoning", "puzzle", "syllogism", "coding", "analogy", "blood relation", "seating", "dice", "logical")),
        ("computer", ("computer", "python", "coding", "programming", "software", "database", "sql", "network", "cyber", "operating system", "ms office", "html", "java")),
        ("gk", ("current affair", "static gk", "general knowledge", "general awareness", "gk", "gs", "samvaad", "vaartalaap", "award", "sports")),
    )
    # Check primary topic text first, then combined (topic + subject)
    for txt in (primary, combined):
        for key, words in rules:
            if any(w in txt for w in words):
                return THEMES[key]
    return THEMES["general"]


_MIX_PALETTES: tuple[dict, ...] = (
    # 1. Electric Cobalt × Magenta × Cyan
    {"tl": (18, 36, 128), "tr": (214, 52, 168), "bl": (14, 134, 198), "br": (68, 22, 126),
     "mid_glow": (118, 196, 255), "icon_glow": (122, 232, 255), "ext_front": (46, 42, 138), "ext_back": (16, 12, 58)},
    # 2. Emerald Teal × Royal Indigo × Lime Mint
    {"tl": (12, 58, 86), "tr": (24, 186, 134), "bl": (56, 36, 132), "br": (10, 96, 118),
     "mid_glow": (86, 232, 178), "icon_glow": (132, 255, 204), "ext_front": (26, 78, 108), "ext_back": (10, 28, 52)},
    # 3. Sunset Coral × Deep Plum × Amber Gold
    {"tl": (74, 20, 68), "tr": (236, 108, 62), "bl": (134, 34, 88), "br": (48, 18, 64),
     "mid_glow": (252, 182, 86), "icon_glow": (255, 212, 124), "ext_front": (98, 34, 72), "ext_back": (34, 10, 32)},
    # 4. Royal Sapphire × Violet × Ice Aqua
    {"tl": (18, 28, 108), "tr": (136, 62, 228), "bl": (20, 126, 188), "br": (48, 24, 118),
     "mid_glow": (120, 168, 255), "icon_glow": (154, 218, 255), "ext_front": (44, 42, 132), "ext_back": (14, 12, 54)},
    # 5. Crimson Ruby × Tangerine × Rose Pink
    {"tl": (82, 16, 46), "tr": (228, 74, 108), "bl": (196, 98, 36), "br": (58, 16, 68),
     "mid_glow": (255, 138, 118), "icon_glow": (255, 194, 152), "ext_front": (104, 30, 62), "ext_back": (38, 8, 28)},
    # 6. Turquoise × Deep Navy × Electric Purple
    {"tl": (14, 34, 88), "tr": (16, 194, 198), "bl": (118, 42, 182), "br": (16, 78, 128),
     "mid_glow": (96, 228, 238), "icon_glow": (138, 248, 255), "ext_front": (36, 56, 124), "ext_back": (12, 20, 56)},
    # 7. Golden Amber × Forest Teal × Copper
    {"tl": (18, 62, 62), "tr": (218, 154, 42), "bl": (24, 112, 118), "br": (84, 36, 26),
     "mid_glow": (248, 202, 86), "icon_glow": (255, 226, 126), "ext_front": (46, 76, 74), "ext_back": (16, 28, 30)},
    # 8. Neon Fuchsia × Midnight Blue × Sky Cyan
    {"tl": (26, 20, 92), "tr": (218, 44, 158), "bl": (32, 92, 192), "br": (92, 20, 112),
     "mid_glow": (248, 118, 204), "icon_glow": (168, 232, 255), "ext_front": (66, 32, 116), "ext_back": (22, 10, 48)},
    # 9. Berry Purple × Coral Peach × Indigo
    {"tl": (52, 20, 108), "tr": (238, 116, 98), "bl": (106, 32, 148), "br": (28, 36, 106),
     "mid_glow": (252, 156, 134), "icon_glow": (255, 202, 172), "ext_front": (76, 38, 122), "ext_back": (26, 12, 52)},
    # 10. Cyber Mint × Ocean Blue × Soft Gold
    {"tl": (14, 48, 96), "tr": (42, 202, 162), "bl": (20, 102, 176), "br": (68, 86, 44),
     "mid_glow": (122, 240, 198), "icon_glow": (255, 228, 136), "ext_front": (28, 72, 116), "ext_back": (10, 26, 52)},
    # 11. Deep Burgundy × Warm Gold × Violet Dusk
    {"tl": (68, 18, 46), "tr": (212, 148, 48), "bl": (96, 32, 92), "br": (42, 16, 62),
     "mid_glow": (248, 188, 84), "icon_glow": (255, 218, 122), "ext_front": (88, 34, 62), "ext_back": (32, 10, 26)},
    # 12. Bright Cyan × Orchid Pink × Cobalt Night
    {"tl": (16, 32, 98), "tr": (22, 188, 226), "bl": (182, 56, 164), "br": (26, 56, 136),
     "mid_glow": (108, 216, 255), "icon_glow": (255, 168, 232), "ext_front": (40, 48, 128), "ext_back": (14, 16, 56)},
)


def _shift_rgb_hue(rgb: tuple[int, int, int], deg: float) -> tuple[int, int, int]:
    r, g, b = rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    h = (h + deg / 360.0) % 1.0
    nr, ng, nb = colorsys.hsv_to_rgb(h, s, v)
    return int(round(nr * 255)), int(round(ng * 255)), int(round(nb * 255))


def _mix_theme_colors(theme: dict, title: str, badge: str = "") -> dict:
    """
    Pick a distinct curated multi-color mix deterministically per title/video while keeping
    the subject-matched vector icon intact. Consecutive numbered lectures share the same
    anchor hash and jump by a coprime step so 12 back-to-back lectures never share a palette.
    """
    t_norm = " ".join(str(title or "").lower().split()).strip()
    b_norm = " ".join(str(badge or "").lower().split()).strip()
    num_match = re.search(r"(\d+)\s*$", t_norm)
    seq_num = int(num_match.group(1)) if num_match else 0
    stem = re.sub(r"[\s\-_#.:]*\d+\s*$", "", t_norm).strip() if num_match else t_norm
    base_digest = hashlib.md5(f"{stem}|{b_norm}".encode("utf-8")).digest()
    full_digest = hashlib.md5(f"{t_norm}|{b_norm}".encode("utf-8")).digest()
    base_idx = int.from_bytes(base_digest[:2], "big")
    # 5 is coprime to 12 -> 12 consecutive lectures never share a palette!
    pal_idx = (base_idx + seq_num * 5) % len(_MIX_PALETTES)
    pal = _MIX_PALETTES[pal_idx]
    micro_deg = ((full_digest[2] / 255.0) - 0.5) * 20.0  # tasteful ±10° uniqueness
    mixed = {"icon": theme["icon"]}
    for k in ("tl", "tr", "bl", "br", "mid_glow", "icon_glow", "ext_front", "ext_back"):
        mixed[k] = _shift_rgb_hue(pal[k], micro_deg)
    return mixed


# ---- PURE PILLOW VECTOR ICON LIBRARY (2x coords) ----
def _ic_grad_cap(d, cx, cy, s, c, w):
    pts = [(cx, cy - s * 0.56), (cx + s * 0.92, cy - s * 0.14), (cx, cy + s * 0.28), (cx - s * 0.92, cy - s * 0.14)]
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")
    d.arc((cx - s * 0.52, cy + s * 0.05, cx + s * 0.52, cy + s * 0.62), 0, 180, fill=c, width=w)
    d.line([(cx - s * 0.52, cy + s * 0.08), (cx - s * 0.52, cy + s * 0.34)], fill=c, width=w)
    d.line([(cx + s * 0.52, cy + s * 0.08), (cx + s * 0.52, cy + s * 0.34)], fill=c, width=w)
    d.line([(cx, cy - s * 0.14), (cx + s * 0.72, cy + s * 0.05), (cx + s * 0.72, cy + s * 0.52)], fill=c, width=max(3, w - 1))
    d.polygon([(cx + s * 0.64, cy + s * 0.72), (cx + s * 0.72, cy + s * 0.48), (cx + s * 0.80, cy + s * 0.72)], outline=c, width=max(3, w - 1))


def _ic_dna(d, cx, cy, s, c, w):
    p1, p2 = [], []
    steps = 44
    for i in range(steps + 1):
        u = i / steps
        y = cy - s + u * (2 * s)
        ang = u * math.pi * 2.6
        x1 = cx + s * 0.36 * math.sin(ang)
        x2 = cx - s * 0.36 * math.sin(ang)
        p1.append((x1, y))
        p2.append((x2, y))
        if i % 4 == 0 and 0 < i < steps:
            d.line([(x1, y), (x2, y)], fill=c, width=max(3, w - 1))
    d.line(p1, fill=c, width=w + 1)
    d.line(p2, fill=c, width=w + 1)


def _ic_cell(d, cx, cy, s, c, w):
    d.ellipse((cx - s * 0.88, cy - s * 0.62, cx + s * 0.88, cy + s * 0.62), outline=c, width=w + 1)
    d.ellipse((cx - s * 0.76, cy - s * 0.50, cx + s * 0.76, cy + s * 0.50), outline=c, width=max(3, w - 2))
    d.ellipse((cx - s * 0.54, cy - s * 0.28, cx - s * 0.08, cy + s * 0.18), outline=c, width=w)
    d.ellipse((cx - s * 0.40, cy - s * 0.14, cx - s * 0.22, cy + s * 0.04), fill=c)
    d.ellipse((cx + s * 0.10, cy - s * 0.34, cx + s * 0.44, cy - s * 0.08), outline=c, width=max(3, w - 1))
    d.ellipse((cx + s * 0.16, cy + s * 0.06, cx + s * 0.56, cy + s * 0.34), outline=c, width=max(3, w - 1))
    d.ellipse((cx - s * 0.18, cy + s * 0.22, cx + s * 0.02, cy + s * 0.38), outline=c, width=max(3, w - 2))


def _ic_plant(d, cx, cy, s, c, w):
    d.line([(cx - s * 0.58, cy + s * 0.76), (cx + s * 0.58, cy + s * 0.76)], fill=c, width=w)
    d.line([(cx, cy + s * 0.76), (cx, cy - s * 0.52)], fill=c, width=w)
    for side, ly, ls in [(-1, 0.28, 0.52), (1, 0.18, 0.48), (-1, -0.18, 0.42), (1, -0.26, 0.38)]:
        pts = [(cx + side * ((i / 16.0) * ls * s), cy + ly * s - (i / 16.0) * ls * 0.65 * s - math.sin((i / 16.0) * math.pi) * ls * 0.28 * s) for i in range(17)]
        pts += [(cx + side * ((i / 16.0) * ls * s), cy + ly * s - (i / 16.0) * ls * 0.65 * s + math.sin((i / 16.0) * math.pi) * ls * 0.28 * s) for i in range(16, -1, -1)]
        d.line(pts + [pts[0]], fill=c, width=max(3, w - 1), joint="curve")


def _ic_flask(d, cx, cy, s, c, w):
    pts = [
        (cx - s * 0.22, cy - s * 0.78), (cx - s * 0.22, cy - s * 0.22),
        (cx - s * 0.78, cy + s * 0.74), (cx + s * 0.78, cy + s * 0.74),
        (cx + s * 0.22, cy - s * 0.22), (cx + s * 0.22, cy - s * 0.78),
    ]
    d.line(pts, fill=c, width=w, joint="curve")
    d.line([(cx - s * 0.35, cy - s * 0.78), (cx + s * 0.35, cy - s * 0.78)], fill=c, width=w)
    wave = [(cx - s * 0.56 + (i / 12) * s * 1.12, cy + s * 0.30 + math.sin(i * 1.1) * s * 0.05) for i in range(13)]
    d.line(wave, fill=c, width=max(3, w - 1))
    d.ellipse((cx - s * 0.16, cy + s * 0.42, cx + s * 0.02, cy + s * 0.60), outline=c, width=max(3, w - 2))
    d.ellipse((cx + s * 0.16, cy + s * 0.48, cx + s * 0.30, cy + s * 0.62), outline=c, width=max(3, w - 2))
    d.ellipse((cx - s * 0.06, cy - s * 0.02, cx + s * 0.08, cy + s * 0.12), outline=c, width=max(3, w - 2))


def _ic_atom(d, cx, cy, s, c, w):
    for deg in (0, 60, -60):
        rad = math.radians(deg)
        pts = [(cx + (s * 0.92 * math.cos((k / 64) * 2 * math.pi)) * math.cos(rad) - (s * 0.34 * math.sin((k / 64) * 2 * math.pi)) * math.sin(rad),
                cy + (s * 0.92 * math.cos((k / 64) * 2 * math.pi)) * math.sin(rad) + (s * 0.34 * math.sin((k / 64) * 2 * math.pi)) * math.cos(rad))
               for k in range(65)]
        d.line(pts, fill=c, width=w)
    d.ellipse((cx - s * 0.14, cy - s * 0.14, cx + s * 0.14, cy + s * 0.14), fill=c)


def _ic_bolt(d, cx, cy, s, c, w):
    pts = [
        (cx + s * 0.16, cy - s * 0.86), (cx - s * 0.56, cy + s * 0.08), (cx - s * 0.02, cy + s * 0.08),
        (cx - s * 0.22, cy + s * 0.86), (cx + s * 0.56, cy - s * 0.08), (cx + s * 0.02, cy - s * 0.08),
    ]
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")


def _ic_magnet(d, cx, cy, s, c, w):
    d.arc((cx - s * 0.56, cy - s * 0.62, cx + s * 0.56, cy + s * 0.50), 180, 360, fill=c, width=w)
    d.arc((cx - s * 0.28, cy - s * 0.34, cx + s * 0.28, cy + s * 0.22), 180, 360, fill=c, width=w)
    d.line([(cx - s * 0.56, cy - s * 0.06), (cx - s * 0.56, cy + s * 0.56), (cx - s * 0.28, cy + s * 0.56), (cx - s * 0.28, cy - s * 0.06)], fill=c, width=w)
    d.line([(cx + s * 0.56, cy - s * 0.06), (cx + s * 0.56, cy + s * 0.56), (cx + s * 0.28, cy + s * 0.56), (cx + s * 0.28, cy - s * 0.06)], fill=c, width=w)
    d.line([(cx - s * 0.56, cy + s * 0.32), (cx - s * 0.28, cy + s * 0.32)], fill=c, width=max(3, w - 1))
    d.line([(cx + s * 0.28, cy + s * 0.32), (cx + s * 0.56, cy + s * 0.32)], fill=c, width=max(3, w - 1))


def _ic_benzene(d, cx, cy, s, c, w):
    pts = [(cx + s * 0.66 * math.cos(math.radians(60 * i - 30)), cy + s * 0.66 * math.sin(math.radians(60 * i - 30))) for i in range(6)]
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")
    d.ellipse((cx - s * 0.38, cy - s * 0.38, cx + s * 0.38, cy + s * 0.38), outline=c, width=max(3, w - 1))


def _ic_open_book(d, cx, cy, s, c, w):
    d.arc((cx - s * 0.88, cy - s * 0.44, cx, cy + s * 0.42), 185, 355, fill=c, width=w)
    d.arc((cx, cy - s * 0.44, cx + s * 0.88, cy + s * 0.42), 185, 355, fill=c, width=w)
    d.arc((cx - s * 0.88, cy - s * 0.02, cx, cy + s * 0.82), 185, 355, fill=c, width=w)
    d.arc((cx, cy - s * 0.02, cx + s * 0.88, cy + s * 0.82), 185, 355, fill=c, width=w)
    for x in (cx - s * 0.88, cx + s * 0.88, cx):
        d.line([(x, cy - s * 0.02), (x, cy + s * 0.40)], fill=c, width=w)


def _ic_wave(d, cx, cy, s, c, w):
    pts = [(cx - s * 0.9 + (i / 40) * s * 1.8, cy + math.sin((i / 40) * math.pi * 3.0) * s * 0.42) for i in range(41)]
    d.line(pts, fill=c, width=w)
    d.line([(cx - s * 0.95, cy), (cx + s * 0.95, cy)], fill=c, width=max(2, w - 3))


def _ic_triangle(d, cx, cy, s, c, w):
    pts = [(cx - s * 0.65, cy + s * 0.65), (cx + s * 0.72, cy + s * 0.65), (cx - s * 0.65, cy - s * 0.72)]
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")
    d.rectangle((cx - s * 0.65, cy + s * 0.36, cx - s * 0.36, cy + s * 0.65), outline=c, width=max(3, w - 1))


def _ic_pillar(d, cx, cy, s, c, w):
    d.line([(cx - s * 0.82, cy - s * 0.36), (cx, cy - s * 0.82), (cx + s * 0.82, cy - s * 0.36), (cx - s * 0.82, cy - s * 0.36)], fill=c, width=w)
    for ox in (-0.52, 0.0, 0.52):
        d.line([(cx + ox * s, cy - s * 0.28), (cx + ox * s, cy + s * 0.52)], fill=c, width=w)
    d.line([(cx - s * 0.86, cy + s * 0.56), (cx + s * 0.86, cy + s * 0.56)], fill=c, width=w)
    d.line([(cx - s * 0.96, cy + s * 0.74), (cx + s * 0.96, cy + s * 0.74)], fill=c, width=w)


def _ic_scroll(d, cx, cy, s, c, w):
    d.rounded_rectangle((cx - s * 0.58, cy - s * 0.72, cx + s * 0.58, cy + s * 0.72), radius=max(4, int(s * 0.12)), outline=c, width=w)
    for ry in (-0.36, -0.10, 0.16, 0.42):
        d.line([(cx - s * 0.34, cy + s * ry), (cx + s * 0.34, cy + s * ry)], fill=c, width=max(3, w - 2))


def _ic_globe(d, cx, cy, s, c, w):
    r = s * 0.72
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=c, width=w)
    d.ellipse((cx - r * 0.48, cy - r, cx + r * 0.48, cy + r), outline=c, width=max(3, w - 1))
    d.line([(cx - r, cy), (cx + r, cy)], fill=c, width=max(3, w - 1))
    d.line([(cx - r * 0.86, cy - r * 0.46), (cx + r * 0.86, cy - r * 0.46)], fill=c, width=max(2, w - 2))
    d.line([(cx - r * 0.86, cy + r * 0.46), (cx + r * 0.86, cy + r * 0.46)], fill=c, width=max(2, w - 2))


def _ic_scales(d, cx, cy, s, c, w):
    d.line([(cx, cy - s * 0.72), (cx, cy + s * 0.72)], fill=c, width=w)
    d.line([(cx - s * 0.42, cy + s * 0.72), (cx + s * 0.42, cy + s * 0.72)], fill=c, width=w)
    d.line([(cx - s * 0.72, cy - s * 0.46), (cx + s * 0.72, cy - s * 0.46)], fill=c, width=w)
    d.ellipse((cx - s * 0.09, cy - s * 0.82, cx + s * 0.09, cy - s * 0.64), outline=c, width=w)
    for ox in (-0.64, 0.64):
        px = cx + ox * s
        d.line([(px, cy - s * 0.46), (px - s * 0.24, cy + s * 0.08)], fill=c, width=max(3, w - 1))
        d.line([(px, cy - s * 0.46), (px + s * 0.24, cy + s * 0.08)], fill=c, width=max(3, w - 1))
        d.arc((px - s * 0.26, cy - s * 0.04, px + s * 0.26, cy + s * 0.28), 0, 180, fill=c, width=w)


def _ic_compass(d, cx, cy, s, c, w):
    r = s * 0.72
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=c, width=w)
    d.polygon([(cx, cy - r * 0.68), (cx + r * 0.18, cy), (cx, cy + r * 0.68), (cx - r * 0.18, cy)], outline=c, width=max(3, w - 1))
    d.line([(cx - r, cy), (cx - r * 0.76, cy)], fill=c, width=w)
    d.line([(cx + r * 0.76, cy), (cx + r, cy)], fill=c, width=w)


def _ic_mountain(d, cx, cy, s, c, w):
    d.line([(cx - s * 0.90, cy + s * 0.56), (cx - s * 0.22, cy - s * 0.56), (cx + s * 0.26, cy + s * 0.18),
            (cx + s * 0.50, cy - s * 0.22), (cx + s * 0.92, cy + s * 0.56), (cx - s * 0.90, cy + s * 0.56)], fill=c, width=w, joint="curve")


def _ic_chart(d, cx, cy, s, c, w):
    d.line([(cx - s * 0.76, cy - s * 0.68), (cx - s * 0.76, cy + s * 0.68), (cx + s * 0.80, cy + s * 0.68)], fill=c, width=w)
    for ox, bh in [(-0.46, 0.36), (-0.08, 0.62), (0.30, 0.90)]:
        d.rectangle((cx + (ox - 0.12) * s, cy + (0.68 - bh) * s, cx + (ox + 0.12) * s, cy + 0.68 * s), outline=c, width=max(3, w - 1))
    d.line([(cx - s * 0.52, cy + s * 0.12), (cx - s * 0.08, cy - s * 0.18), (cx + s * 0.58, cy - s * 0.58)], fill=c, width=w)


def _ic_monitor(d, cx, cy, s, c, w):
    d.rounded_rectangle((cx - s * 0.78, cy - s * 0.58, cx + s * 0.78, cy + s * 0.38), radius=max(4, int(s * 0.09)), outline=c, width=w)
    d.line([(cx, cy + s * 0.38), (cx, cy + s * 0.68)], fill=c, width=w)
    d.line([(cx - s * 0.36, cy + s * 0.68), (cx + s * 0.36, cy + s * 0.68)], fill=c, width=w)


def _ic_star(d, cx, cy, s, c, w):
    pts = []
    for i in range(10):
        ang = math.radians(-90 + i * 36)
        rr = s * (0.78 if i % 2 == 0 else 0.34)
        pts.append((cx + rr * math.cos(ang), cy + rr * math.sin(ang)))
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")


def _ic_bulb(d, cx, cy, s, c, w):
    d.arc((cx - s * 0.48, cy - s * 0.76, cx + s * 0.48, cy + s * 0.20), 140, 400, fill=c, width=w)
    d.line([(cx - s * 0.26, cy + s * 0.12), (cx - s * 0.22, cy + s * 0.50), (cx + s * 0.22, cy + s * 0.50), (cx + s * 0.26, cy + s * 0.12)], fill=c, width=w)
    d.line([(cx - s * 0.18, cy + s * 0.66), (cx + s * 0.18, cy + s * 0.66)], fill=c, width=w)


def _ic_gear(d, cx, cy, s, c, w):
    r_out, r_in = s * 0.68, s * 0.50
    pts = []
    for i in range(16):
        ang = math.radians(i * 22.5)
        r = r_out if (i % 2 == 0) else r_in
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    d.line(pts + [pts[0]], fill=c, width=w, joint="curve")
    d.ellipse((cx - s * 0.24, cy - s * 0.24, cx + s * 0.24, cy + s * 0.24), outline=c, width=w)


def _make_sym_icon(txt: str):
    sym_font_path = _find_font(_FONT_CANDIDATES_SYM)

    def _draw(d, cx, cy, s, c, w):
        f = _load_font(sym_font_path, max(16, int(s * 1.12)))
        d.text((cx, cy), txt, font=f, fill=c, anchor="mm")

    return _draw


def _make_sub_icon(prefix: str, sub: str, suffix: str = ""):
    sym_font_path = _find_font(_FONT_CANDIDATES_SYM)

    def _draw(d, cx, cy, s, c, w):
        fm = _load_font(sym_font_path, max(14, int(s * 0.85)))
        fs = _load_font(sym_font_path, max(10, int(s * 0.54)))
        wp = d.textbbox((0, 0), prefix, font=fm)[2]
        ws = d.textbbox((0, 0), sub, font=fs)[2]
        wx = d.textbbox((0, 0), suffix, font=fm)[2] if suffix else 0
        x = cx - (wp + ws + wx) / 2
        d.text((x, cy), prefix, font=fm, fill=c, anchor="lm")
        d.text((x + wp, cy + s * 0.22), sub, font=fs, fill=c, anchor="lm")
        if suffix:
            d.text((x + wp + ws, cy), suffix, font=fm, fill=c, anchor="lm")

    return _draw


_ICON_LAYOUTS: dict[str, list] = {
    "biology": [
        (_ic_dna, 95, 250, 165, -28), (_ic_grad_cap, 495, 95, 118, 6),
        (_ic_cell, 940, 120, 145, -18), (_ic_plant, 1235, 130, 118, 0),
        (_ic_cell, 60, 595, 145, 22), (_ic_flask, 455, 605, 118, 0),
        (_ic_plant, 800, 610, 118, 0), (_ic_dna, 1155, 585, 135, 26),
    ],
    "physics": [
        (_ic_atom, 115, 145, 145, -12), (_ic_grad_cap, 480, 95, 115, 5),
        (_ic_bolt, 935, 115, 118, 12), (_ic_wave, 1215, 165, 115, -10),
        (_ic_magnet, 105, 590, 120, -24), (_ic_wave, 455, 605, 120, 0),
        (_make_sym_icon("E=mc²"), 815, 605, 72, -6), (_ic_atom, 1155, 575, 140, 18),
    ],
    "chemistry": [
        (_ic_flask, 110, 145, 135, -16), (_ic_grad_cap, 495, 95, 115, 5),
        (_ic_benzene, 945, 120, 135, 10), (_make_sub_icon("H", "2", "O"), 1190, 140, 88, -12),
        (_ic_benzene, 95, 585, 135, -18), (_make_sub_icon("CO", "2", ""), 455, 605, 92, 6),
        (_ic_flask, 815, 605, 125, 12), (_ic_atom, 1155, 580, 135, -20),
    ],
    "maths": [
        (_ic_triangle, 115, 145, 125, -8), (_ic_grad_cap, 495, 95, 115, 6),
        (_make_sym_icon("π"), 930, 120, 120, -10), (_make_sym_icon("√x"), 1185, 135, 95, 10),
        (_make_sym_icon("∑"), 105, 580, 125, -6), (_ic_wave, 455, 605, 120, 0),
        (_make_sym_icon("∞"), 815, 605, 118, -8), (_make_sym_icon("∆"), 1160, 585, 115, 14),
    ],
    "english": [
        (_ic_open_book, 115, 145, 135, -14), (_ic_grad_cap, 495, 95, 115, 6),
        (_make_sym_icon("A"), 935, 115, 120, 12), (_make_sym_icon("Z"), 1190, 145, 108, -18),
        (_make_sym_icon("E"), 105, 585, 118, -10), (_make_sym_icon("Aa"), 460, 605, 95, 6),
        (_ic_open_book, 825, 605, 125, 10), (_make_sym_icon("G"), 1165, 585, 115, -14),
    ],
    "hindi": [
        (_ic_open_book, 115, 145, 132, -12), (_ic_grad_cap, 495, 95, 115, 6),
        (_ic_star, 935, 120, 110, 8), (_ic_scroll, 1190, 145, 112, -10),
        (_ic_scroll, 105, 585, 118, 12), (_ic_bulb, 455, 605, 110, 0),
        (_ic_open_book, 825, 605, 125, -8), (_ic_star, 1165, 585, 112, -10),
    ],
    "history": [
        (_ic_pillar, 115, 150, 128, -10), (_ic_scroll, 495, 95, 112, 8),
        (_ic_globe, 935, 125, 125, 0), (_ic_star, 1195, 140, 105, 12),
        (_ic_scroll, 115, 585, 120, -10), (_ic_pillar, 465, 605, 114, 0),
        (_ic_globe, 835, 605, 118, 0), (_ic_pillar, 1165, 585, 120, 10),
    ],
    "polity": [
        (_ic_scales, 115, 150, 128, -8), (_ic_grad_cap, 495, 95, 115, 6),
        (_ic_pillar, 935, 125, 122, 6), (_make_sym_icon("§"), 1195, 140, 110, 12),
        (_ic_pillar, 115, 585, 120, -8), (_ic_scroll, 465, 605, 114, 6),
        (_make_sym_icon("§"), 835, 605, 104, -10), (_ic_scales, 1165, 585, 122, 10),
    ],
    "geography": [
        (_ic_globe, 115, 148, 130, 0), (_ic_compass, 495, 95, 115, 10),
        (_ic_mountain, 945, 125, 126, 0), (_ic_globe, 1195, 145, 110, 0),
        (_ic_mountain, 115, 585, 126, 0), (_ic_wave, 455, 605, 118, 0),
        (_ic_compass, 835, 605, 118, -12), (_ic_globe, 1165, 585, 122, 0),
    ],
    "economy": [
        (_ic_chart, 115, 148, 126, -6), (_ic_grad_cap, 495, 95, 115, 6),
        (_make_sym_icon("%"), 935, 120, 114, 10), (_ic_globe, 1195, 145, 110, 0),
        (_make_sym_icon("₹"), 115, 585, 118, -10), (_ic_chart, 465, 605, 116, 0),
        (_ic_scales, 835, 605, 114, 0), (_ic_chart, 1165, 585, 122, 8),
    ],
    "reasoning": [
        (_ic_gear, 115, 148, 128, 10), (_ic_bulb, 495, 95, 115, -6),
        (_ic_benzene, 935, 120, 122, 15), (_make_sym_icon("?"), 1195, 145, 118, 12),
        (_make_sym_icon("?"), 115, 585, 118, -12), (_ic_gear, 465, 605, 116, -15),
        (_ic_triangle, 835, 605, 114, 14), (_ic_gear, 1165, 585, 122, 22),
    ],
    "computer": [
        (_ic_monitor, 115, 148, 128, -8), (_make_sym_icon("</>"), 495, 95, 76, 4),
        (_ic_gear, 935, 120, 118, 12), (_make_sym_icon("01"), 1195, 145, 96, -10),
        (_make_sym_icon("{ }"), 115, 585, 96, -8), (_ic_monitor, 465, 605, 118, 4),
        (_make_sym_icon("</>"), 835, 605, 74, -6), (_ic_globe, 1165, 585, 120, 0),
    ],
    "gk": [
        (_ic_globe, 115, 148, 128, 0), (_ic_bulb, 495, 95, 114, -8),
        (_ic_star, 935, 120, 115, 12), (_ic_compass, 1195, 145, 114, -10),
        (_ic_open_book, 115, 585, 124, -10), (_ic_star, 465, 605, 112, -14),
        (_ic_pillar, 835, 605, 116, 6), (_ic_globe, 1165, 585, 122, 0),
    ],
    "general": [
        (_ic_grad_cap, 120, 145, 132, -14), (_ic_open_book, 495, 95, 118, 6),
        (_ic_atom, 935, 120, 125, 10), (_ic_bolt, 1195, 145, 110, -10),
        (_ic_flask, 110, 585, 125, 12), (_ic_wave, 460, 605, 118, 0),
        (_ic_globe, 825, 605, 118, 0), (_ic_grad_cap, 1165, 585, 125, 16),
    ],
}


def _make_mesh_gradient(theme: dict) -> Image.Image:
    sw, sh = 160, 90
    g = Image.new("RGB", (sw, sh))
    px = g.load()
    tl, tr, bl, br = theme["tl"], theme["tr"], theme["bl"], theme["br"]
    for y in range(sh):
        v = y / (sh - 1)
        for x in range(sw):
            u = x / (sw - 1)
            px[x, y] = (
                int((1 - u) * (1 - v) * tl[0] + u * (1 - v) * tr[0] + (1 - u) * v * bl[0] + u * v * br[0]),
                int((1 - u) * (1 - v) * tl[1] + u * (1 - v) * tr[1] + (1 - u) * v * bl[1] + u * v * br[1]),
                int((1 - u) * (1 - v) * tl[2] + u * (1 - v) * tr[2] + (1 - u) * v * bl[2] + u * v * br[2]),
            )
    img = g.resize((W, H), Image.Resampling.BICUBIC).convert("RGBA")
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    mg = theme["mid_glow"]
    gd.ellipse((780, -160, 1420, 480), fill=(*mg, 120))
    gd.ellipse((-180, 300, 460, 920), fill=(*mg, 100))
    return Image.alpha_composite(img, glow.filter(ImageFilter.GaussianBlur(120)))


def _stamp_icon(g_canvas, c_canvas, icon_fn, cx: int, cy: int, size: int, angle: float, glow_col):
    pad = int(size * 4.2)
    tmp = Image.new("RGBA", (pad, pad), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    icon_fn(td, pad / 2, pad / 2, size * 0.85, (255, 255, 255, 240), max(4, int(size * 0.048)))
    if angle:
        tmp = tmp.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    alpha = tmp.split()[3]
    glow_tile = Image.new("RGBA", tmp.size, (*glow_col, 255))
    glow_tile.putalpha(alpha)
    px = int(cx - tmp.size[0] / 2)
    py = int(cy - tmp.size[1] / 2)
    g_canvas.alpha_composite(glow_tile, (px, py))
    c_canvas.alpha_composite(tmp, (px, py))


def _wrap_title_smart(draw, text: str, max_w: int, font_path: str, max_size: int = 210, min_size: int = 44):
    """Fit short titles on 1 huge line, medium on 2 balanced lines, very long up to 3 balanced lines."""
    clean = " ".join(str(text or "TOPIC").upper().split()).strip()
    words = clean.split() or ["TOPIC"]

    def _w(s, f):
        bb = draw.textbbox((0, 0), s, font=f)
        return bb[2] - bb[0]

    def _best_k_lines(k: int, font):
        if k == 1:
            ln = " ".join(words)
            return [ln] if _w(ln, font) <= max_w else None
        if len(words) < k:
            return None
        if k == 2:
            best = None
            for i in range(1, len(words)):
                a = " ".join(words[:i])
                b = " ".join(words[i:])
                wa, wb = _w(a, font), _w(b, font)
                if max(wa, wb) <= max_w and (best is None or abs(wa - wb) < best[0]):
                    best = (abs(wa - wb), [a, b])
            return best[1] if best else None
        best = None
        for i in range(1, len(words) - 1):
            a = " ".join(words[:i])
            wa = _w(a, font)
            if wa > max_w:
                break
            for j in range(i + 1, len(words)):
                b = " ".join(words[i:j])
                c = " ".join(words[j:])
                wb, wc = _w(b, font), _w(c, font)
                if max(wb, wc) <= max_w:
                    spread = max(wa, wb, wc) - min(wa, wb, wc)
                    if best is None or spread < best[0]:
                        best = (spread, [a, b, c])
        return best[1] if best else None

    clen = len(clean)
    if clen <= 8:
        start_sz = min(max_size, 210)
    elif clen <= 13:
        start_sz = min(max_size, 158)
    elif clen <= 24:
        start_sz = min(max_size, 128)
    elif clen <= 42:
        start_sz = min(max_size, 96)
    else:
        start_sz = min(max_size, 76)

    orders = (1, 2, 3) if clen <= 18 else ((2, 3, 1) if clen <= 45 else (3, 2, 1))
    for k in orders:
        for sz in range(start_sz, min_size - 1, -4):
            f = _load_font(font_path, sz)
            res = _best_k_lines(k, f)
            if res:
                return res, f

    f = _load_font(font_path, min_size)
    ln = clean
    while len(ln) > 10 and _w(ln + "...", f) > max_w:
        ln = ln[:-1].rstrip()
    return [ln + "..."], f


def _draw_admin_watermark(img: Image.Image, watermark_text: str, sym_font_path: str) -> Image.Image:
    wm = " ".join(str(watermark_text or "").split()).strip()
    if not wm:
        return img
    wm_font = _load_font(sym_font_path, 26)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    bb = od.textbbox((0, 0), wm, font=wm_font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    pad_x, pad_y = 18, 8
    x1, y1 = 24, H - th - pad_y * 2 - 22
    od.rounded_rectangle(
        (x1, y1, x1 + tw + pad_x * 2, y1 + th + pad_y * 2),
        radius=16,
        fill=(8, 12, 32, 148),
        outline=(255, 255, 255, 78),
        width=2,
    )
    od.text((x1 + pad_x + tw / 2, y1 + pad_y + th / 2 - 1), wm, font=wm_font, fill=(255, 255, 255, 240), anchor="mm")
    return Image.alpha_composite(img, ov)


_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|mkv|webm|avi|mov|m3u8|mpd|flv|ts|m4v|pdf)\b", re.IGNORECASE)
_HTML_LINK_RE = re.compile(r"<[^>]+>")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|t\.me/|www\.)[^)]+\)", re.IGNORECASE)
_URL_RE = re.compile(r"(?:https?://[^\s\]\)\}]+|t\.me/[^\s\]\)\}]+|www\.[^\s\]\)\}]+)", re.IGNORECASE)
_HANDLE_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{2,}\b")
_MONTH_NAMES = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE_PATTERNS = (
    re.compile(r"(?<!\d)(?:19|20)\d{2}[-/._](?:0?[1-9]|1[0-2])[-/._](?:0?[1-9]|[12]\d|3[01])(?!\d)"),
    re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[-/._](?:0?[1-9]|1[0-2])[-/._](?:19|20)\d{2}(?!\d)"),
    re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[-/._](?:0?[1-9]|1[0-2])[-/._]\d{2}(?!\d)"),
    re.compile(rf"\b(?:0?[1-9]|[12]\d|3[01])[\s,.\-_]+{_MONTH_NAMES}[\s,.\-_]+(?:\d{{4}}|\d{{2}})\b", re.IGNORECASE),
    re.compile(rf"\b{_MONTH_NAMES}[\s,.\-_]+(?:0?[1-9]|[12]\d|3[01])[\s,.\-_]+(?:\d{{4}}|\d{{2}})\b", re.IGNORECASE),
    re.compile(rf"\b(?:0?[1-9]|[12]\d|3[01])[\s\-_]+{_MONTH_NAMES}\b", re.IGNORECASE),
    re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?\b", re.IGNORECASE),
)
_DEFAULT_CREDIT_WORDS = ("leo media downloader", "leo uploader")


def _extract_credit_tokens(credit: str) -> list[str]:
    raw = str(credit or "").strip()
    tokens: list[str] = []
    if raw:
        # Unwrap markdown links [Label](url) -> Label and strip HTML tags
        plain = _MD_LINK_RE.sub(r"\1", raw)
        plain = _HTML_LINK_RE.sub(" ", plain)
        plain = _URL_RE.sub(" ", plain)
        plain = " ".join(plain.split()).strip()
        if len(plain) >= 2:
            tokens.append(plain)
        # Also collect any @handles inside raw credit
        for h in _HANDLE_RE.findall(raw):
            tokens.append(h)
    for d in _DEFAULT_CREDIT_WORDS:
        tokens.append(d)
    # Remove duplicates, longest first so full phrase strips before substrings
    seen: set[str] = set()
    uniq: list[str] = []
    for tok in sorted(tokens, key=len, reverse=True):
        cf = tok.casefold()
        if cf and cf not in seen:
            seen.add(cf)
            uniq.append(tok)
    return uniq


def clean_video_thumb_title(title: str, credit: str = "") -> str:
    """
    Strip media extensions (.mp4/.mkv/.pdf/etc.), dates/times, URLs/@handles,
    and uploader credit names so only the clean video title renders on the thumbnail.
    Preserves legitimate lecture numbers & parentheses like 'Lec 04' or '(Part - 2)'.
    """
    raw_orig = " ".join(str(title or "").split()).strip()
    if not raw_orig:
        return ""
    s = raw_orig
    # Unwrap markdown links & drop raw URLs/@handles
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _HTML_LINK_RE.sub(" ", s)
    s = _URL_RE.sub(" ", s)
    s = _HANDLE_RE.sub(" ", s)
    # Strip media file extensions anywhere as a suffix token
    s = _MEDIA_EXT_RE.sub("", s)
    # Strip date/time patterns
    for pat in _DATE_PATTERNS:
        s = pat.sub(" ", s)
    # Strip credit labels (e.g. '[Credit]', '[Uploaded by Credit]', '(Credit)', 'by Credit', '| Credit')
    for tok in _extract_credit_tokens(credit):
        esc = re.escape(tok)
        prefix = r"(?:(?:uploaded|downloaded|credit)\s*)?(?:(?:by|:)\s*)?"
        s = re.sub(rf"\[\s*{prefix}{esc}\s*\]|\(\s*{prefix}{esc}\s*\)", " ", s, flags=re.IGNORECASE)
        s = re.sub(rf"(?:^|[\s\-_|•·~:]+){prefix}{esc}(?=$|[\s\-_|•·~:\[\]()]+)", " ", s, flags=re.IGNORECASE)
    # Remove empty brackets/parens left behind after stripping dates/credits/URLs
    for _ in range(3):
        s = re.sub(r"\[\s*[-_|•·~,:/]*\s*\]|\(\s*[-_|•·~,:/]*\s*\)|\{\s*[-_|•·~,:/]*\s*\}", " ", s)
    # Strip orphan separator clusters and leading/trailing punctuation
    s = s.replace("_", " ")
    s = re.sub(r"\s*[|•·~]+\s*", " ", s)
    s = re.sub(r"(?:\s*[-:]\s*){2,}", " - ", s)
    s = " ".join(s.split()).strip(" -_|•·~:,./")
    return s if s else raw_orig


def split_topic_title_and_badge(forum_title: str, subject_name: str = "") -> tuple[str, str]:
    """Turn 'Assignment Of All Chapters ▸ ENGLISH' -> ('ENGLISH', 'Assignment Of All Chapters')."""
    clean_t = " ".join(str(forum_title or "General").split()).strip()
    clean_s = " ".join(str(subject_name or "").split()).strip()
    if "▸" in clean_t:
        parts = [p.strip() for p in clean_t.split("▸") if p.strip()]
        if len(parts) >= 2:
            return parts[-1], parts[0][:28]
    if clean_s and clean_s.casefold() not in ("general", clean_t.casefold()):
        return clean_t, clean_s[:28]
    return clean_t, ""


def _fit_jpeg(image: Image.Image, dest_path: str, max_dim: tuple[int, int] | None = None, max_bytes: int = 190 * 1024):
    rgb = image.convert("RGB")
    if max_dim is not None:
        rgb.thumbnail(max_dim, Image.Resampling.LANCZOS)
        for q in (90, 82, 74, 64, 54, 44):
            rgb.save(dest_path, format="JPEG", quality=q, optimize=True)
            if os.path.getsize(dest_path) <= max_bytes:
                return
    else:
        rgb.save(dest_path, format="JPEG", quality=92, optimize=True)


def _sample_bilinear(px, w_lim: int, h_lim: int, sx: float, sy: float):
    """Smooth bilinear texture sample for stair-step-free optical glass refraction."""
    if sx < 0.0:
        sx = 0.0
    elif sx > w_lim:
        sx = float(w_lim)
    if sy < 0.0:
        sy = 0.0
    elif sy > h_lim:
        sy = float(h_lim)
    x0 = int(sx)
    y0 = int(sy)
    x1 = x0 + 1 if x0 < w_lim else x0
    y1 = y0 + 1 if y0 < h_lim else y0
    fx = sx - x0
    fy = sy - y0
    p00 = px[x0, y0]
    p10 = px[x1, y0]
    p01 = px[x0, y1]
    p11 = px[x1, y1]
    ifx = 1.0 - fx
    ify = 1.0 - fy
    w00 = ifx * ify
    w10 = fx * ify
    w01 = ifx * fy
    w11 = fx * fy
    return (
        p00[0] * w00 + p10[0] * w10 + p01[0] * w01 + p11[0] * w11,
        p00[1] * w00 + p10[1] * w10 + p01[1] * w01 + p11[1] * w11,
        p00[2] * w00 + p10[2] * w10 + p01[2] * w01 + p11[2] * w11,
    )


def _wave_tr_y(x: float) -> float:
    """Top-right curved corner wave boundary y(x) for x in [600, W]."""
    if x <= 600.0:
        return -10.0
    t = min(1.0, (x - 600.0) / (W - 600.0))
    return 268.0 * math.sin(t * math.pi * 0.82) + 38.0 * math.sin(t * math.pi * 2.05)


def _wave_bl_y(x: float) -> float:
    """Bottom-left curved corner wave boundary y(x) for x in [0, 770]."""
    if x >= 770.0:
        return float(H + 10)
    t = max(0.0, x / 770.0)
    return 415.0 + (H - 415.0) * (t ** 1.15) - 54.0 * math.sin(t * math.pi)


def _draw_bokeh_circles(img: Image.Image) -> Image.Image:
    """Soft floating bokeh orbs positioned both cleanly in center and under the corner glass waves."""
    bokeh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bokeh)
    for bx, by, br, ba in (
        (300, 180, 46, 48),
        (960, 125, 68, 52),
        (1105, 200, 40, 62),
        (225, 490, 48, 58),
        (115, 580, 56, 48),
        (1040, 500, 52, 44),
        (640, 118, 30, 42),
        (740, 595, 38, 40),
    ):
        bd.ellipse((bx - br, by - br, bx + br, by + br), fill=(255, 255, 255, ba))
    return Image.alpha_composite(img, bokeh.filter(ImageFilter.GaussianBlur(1)))


def _apply_glass_wave_corners(canvas: Image.Image, glow_col: tuple[int, int, int]) -> Image.Image:
    """
    Pure Liquid Glass optical refraction (bilinear + RGB chromatic prism dispersion +
    glossy specular lip) applied ONLY on the two V1-E corner waves.
    """
    src_rgb = canvas.convert("RGB")
    src_px = src_rgb.load()
    out = canvas.copy()
    w_lim = W - 1
    h_lim = H - 1

    # Soft grounded shadow just outside the two curved liquid-glass wave lips
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.line([(x, _wave_tr_y(x)) for x in range(600, W + 2, 8)], fill=(4, 10, 32, 95), width=22)
    sd.line([(x, _wave_bl_y(x)) for x in range(0, 778, 8)], fill=(4, 10, 32, 105), width=22)
    out = Image.alpha_composite(out, sh.filter(ImageFilter.GaussianBlur(14)))

    tr_y = [_wave_tr_y(x) for x in range(W)]
    bl_y = [_wave_bl_y(x) for x in range(W)]

    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    opx = overlay.load()
    bezel = 44.0
    refract = 34.0
    disp = 8.0

    # Top-right corner wave
    max_tr_y = int(max(tr_y)) + 4
    for y in range(0, min(H, max_tr_y)):
        for x in range(598, W):
            cy = tr_y[x]
            if y > cy + 1.5:
                continue
            xm = x - 3 if x >= 3 else 0
            xp = x + 3 if x < W - 3 else w_lim
            slope_x = (tr_y[xp] - tr_y[xm]) / float(max(1, xp - xm))
            inv_len = 1.0 / math.sqrt(slope_x * slope_x + 1.0)
            nx = -slope_x * inv_len
            ny = inv_len
            d_in = (cy - y) * inv_len
            if d_in < -1.0:
                continue
            cov = 1.0 if d_in >= 0.8 else max(0.0, min(1.0, (d_in + 0.8) / 1.6))

            if d_in < bezel:
                u = 1.0 - (d_in / bezel)
                bend = u * u * (0.45 + 0.55 * u)
                dmag = bend * refract
                bx = x - nx * dmag
                by = y - ny * dmag
                cd = bend * disp
                rr = _sample_bilinear(src_px, w_lim, h_lim, bx - nx * cd, by - ny * cd)[0]
                gg = _sample_bilinear(src_px, w_lim, h_lim, bx, by)[1]
                bb = _sample_bilinear(src_px, w_lim, h_lim, bx + nx * cd, by + ny * cd)[2]
                spec = (u ** 2.5) * 0.72 + ((5.5 - d_in) / 5.5 * 0.58 if d_in < 5.5 else 0.0)
                dark_lip = (1.0 - abs(d_in - 7.5) / 4.5) * 0.14 if 3.0 <= d_in <= 12.0 else 0.0
                mul_d = 1.0 - dark_lip
                add_w = spec * 255.0
                opx[x, y] = (
                    int(max(0, min(255, rr * 1.08 * mul_d + add_w + u * glow_col[0] * 0.16))),
                    int(max(0, min(255, gg * 1.08 * mul_d + add_w + u * glow_col[1] * 0.16))),
                    int(max(0, min(255, bb * 1.08 * mul_d + add_w + u * glow_col[2] * 0.16))),
                    int(cov * 255),
                )
            else:
                cx_ref, cy_ref = W * 0.85, 90.0
                rr, gg, bb = _sample_bilinear(
                    src_px, w_lim, h_lim, cx_ref + (x - cx_ref) * 0.96, cy_ref + (y - cy_ref) * 0.96
                )
                opx[x, y] = (
                    int(min(255, rr * 1.05 + (255 - rr) * 0.07 + glow_col[0] * 0.09)),
                    int(min(255, gg * 1.05 + (255 - gg) * 0.07 + glow_col[1] * 0.09)),
                    int(min(255, bb * 1.05 + (255 - bb) * 0.07 + glow_col[2] * 0.09)),
                    int(cov * 255),
                )

    # Bottom-left corner wave
    min_bl_y = int(min(bl_y)) - 4
    for y in range(max(0, min_bl_y), H):
        for x in range(0, 772):
            cy = bl_y[x]
            if y < cy - 1.5:
                continue
            xm = x - 3 if x >= 3 else 0
            xp = x + 3 if x < W - 3 else w_lim
            slope_x = (bl_y[xp] - bl_y[xm]) / float(max(1, xp - xm))
            inv_len = 1.0 / math.sqrt(slope_x * slope_x + 1.0)
            nx = slope_x * inv_len
            ny = -inv_len
            d_in = (y - cy) * inv_len
            if d_in < -1.0:
                continue
            cov = 1.0 if d_in >= 0.8 else max(0.0, min(1.0, (d_in + 0.8) / 1.6))

            if d_in < bezel:
                u = 1.0 - (d_in / bezel)
                bend = u * u * (0.45 + 0.55 * u)
                dmag = bend * refract
                bx = x - nx * dmag
                by = y - ny * dmag
                cd = bend * disp
                rr = _sample_bilinear(src_px, w_lim, h_lim, bx - nx * cd, by - ny * cd)[0]
                gg = _sample_bilinear(src_px, w_lim, h_lim, bx, by)[1]
                bb = _sample_bilinear(src_px, w_lim, h_lim, bx + nx * cd, by + ny * cd)[2]
                spec = (u ** 2.4) * 0.78 + ((5.5 - d_in) / 5.5 * 0.65 if d_in < 5.5 else 0.0)
                dark_lip = (1.0 - abs(d_in - 7.5) / 4.5) * 0.16 if 3.0 <= d_in <= 12.0 else 0.0
                mul_d = 1.0 - dark_lip
                add_w = spec * 255.0
                opx[x, y] = (
                    int(max(0, min(255, rr * 1.06 * mul_d + add_w + u * glow_col[0] * 0.14))),
                    int(max(0, min(255, gg * 1.06 * mul_d + add_w + u * glow_col[1] * 0.14))),
                    int(max(0, min(255, bb * 1.06 * mul_d + add_w + u * glow_col[2] * 0.14))),
                    int(cov * 255),
                )
            else:
                cx_ref, cy_ref = 160.0, H - 90.0
                rr, gg, bb = _sample_bilinear(
                    src_px, w_lim, h_lim, cx_ref + (x - cx_ref) * 0.96, cy_ref + (y - cy_ref) * 0.96
                )
                opx[x, y] = (
                    int(min(255, rr * 1.03 + (255 - rr) * 0.05 + glow_col[0] * 0.07)),
                    int(min(255, gg * 1.03 + (255 - gg) * 0.05 + glow_col[1] * 0.07)),
                    int(min(255, bb * 1.03 + (255 - bb) * 0.05 + glow_col[2] * 0.07)),
                    int(cov * 255),
                )

    out.alpha_composite(overlay)

    # Crisp 2x-supersampled specular lip line along both glass waves
    rim = Image.new("RGBA", (W * 2, H * 2), (0, 0, 0, 0))
    rmd = ImageDraw.Draw(rim)
    rmd.line([(x * 2, _wave_tr_y(x) * 2) for x in range(600, W + 2, 4)], fill=(255, 255, 255, 225), width=5)
    rmd.line([(x * 2, _wave_bl_y(x) * 2) for x in range(0, 778, 4)], fill=(255, 255, 255, 235), width=6)
    rim_small = rim.resize((W, H), Image.Resampling.LANCZOS)
    out = Image.alpha_composite(out, rim_small.filter(ImageFilter.GaussianBlur(4)))
    return Image.alpha_composite(out, rim_small)


def generate_topic_thumbnail(
    title: str,
    subject_name: str = "",
    out_dir: str = os.path.join("downloads", "auto_thumbs"),
    badge: str = "",
    watermark: str | None = None,
    for_video_thumb: bool = False,
    cache: bool = True,
) -> str | None:
    """
    Generate (or reuse cached) 3D Neon-Glow thumbnail for `title` + `subject_name`.
    - Reads admin's live THUMB_WATERMARK when `watermark` is None.
    - When `for_video_thumb=True`, saves a <=320x320 (<200KB) Telegram video-thumb JPEG.
    """
    try:
        clean_title = " ".join(str(title or "General").split()).strip() or "General"
        clean_sub = " ".join(str(subject_name or "").split()).strip()
        clean_badge = " ".join(str(badge or "").split()).strip()
        wm_text = get_admin_watermark() if watermark is None else str(watermark or "").strip()

        os.makedirs(out_dir, exist_ok=True)
        sig = hashlib.md5(f"v1em|{clean_title}|{clean_sub}|{clean_badge}|{wm_text}".encode("utf-8")).hexdigest()[:12]
        full_path = os.path.join(out_dir, f"auto_{sig}.jpg")
        tg_path = os.path.join(out_dir, f"auto_{sig}_tg.jpg")

        target_path = tg_path if for_video_thumb else full_path
        if cache and os.path.exists(target_path) and os.path.getsize(target_path) > 0:
            return target_path

        base_theme = detect_theme(clean_title, clean_sub)
        # Mix vibrant multi-color palettes deterministically so every card looks distinct
        theme = _mix_theme_colors(base_theme, title=clean_title, badge=clean_badge)
        img = _draw_bokeh_circles(_make_mesh_gradient(theme))
        title_font_path = _find_font(_FONT_CANDIDATES_TITLE)
        sym_font_path = _find_font(_FONT_CANDIDATES_SYM)

        is_long = len(clean_title) >= 24
        S = 2
        g_layer = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
        c_layer = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
        for fn, x, y, sz, ang in _ICON_LAYOUTS[theme["icon"]]:
            if is_long:
                x = int(x + (x - W / 2) * 0.08)
                y = int(y + (y - H / 2) * 0.14)
                sz = int(sz * 0.86)
            _stamp_icon(g_layer, c_layer, fn, x * S, y * S, sz * S, ang, theme["icon_glow"])

        g_small = g_layer.resize((W, H), Image.Resampling.LANCZOS)
        c_small = c_layer.resize((W, H), Image.Resampling.LANCZOS)
        img = Image.alpha_composite(img, g_small.filter(ImageFilter.GaussianBlur(14)))
        img = Image.alpha_composite(img, g_small.filter(ImageFilter.GaussianBlur(5)))
        img = Image.alpha_composite(img, c_small)

        # V1-E Pure Liquid Glass optical refraction on the two corner waves only
        img = _apply_glass_wave_corners(img, theme["icon_glow"])

        tmp_draw = ImageDraw.Draw(img)
        lines, font = _wrap_title_smart(tmp_draw, clean_title, max_w=1080, font_path=title_font_path)
        fsize = getattr(font, "size", 100)
        lh_list = [tmp_draw.textbbox((0, 0), ln, font=font)[3] - tmp_draw.textbbox((0, 0), ln, font=font)[1] for ln in lines]
        gap = max(18, int(fsize * 0.34))
        total_h = sum(lh_list) + gap * (len(lines) - 1)
        y_start = (H - total_h) / 2 - int(fsize * 0.12) + (18 if clean_badge else 0)

        if clean_badge:
            bf = _load_font(sym_font_path, 28)
            b_txt = clean_badge.upper()
            bw = tmp_draw.textbbox((0, 0), b_txt, font=bf)[2] + 50
            bh = 46
            bx1 = (W - bw) / 2
            by1 = max(42, y_start - 78)
            pl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            pd = ImageDraw.Draw(pl)
            pd.rounded_rectangle((bx1, by1, bx1 + bw, by1 + bh), radius=23, fill=(18, 22, 58, 138), outline=(*theme["icon_glow"], 220), width=3)
            pd.text((W / 2, by1 + bh / 2), b_txt, font=bf, fill=(255, 255, 255, 245), anchor="mm")
            img = Image.alpha_composite(img, pl)

        # Shaded 3D extruded block text
        depth = max(10, min(42, int(fsize * 0.24)))
        ext_dx, ext_dy = 0.62, 0.96
        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        cy = y_start
        for ln, lh in zip(lines, lh_list):
            sd.text((W / 2 + depth * ext_dx + 4, cy + lh / 2 + depth * ext_dy + 8), ln, font=font, fill=(10, 8, 32, 135), anchor="mm")
            cy += lh + gap
        img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(14)))

        block = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        bd = ImageDraw.Draw(block)
        ef, eb = theme["ext_front"], theme["ext_back"]
        for step in range(depth, 0, -1):
            t = step / depth
            col = (
                int(ef[0] + (eb[0] - ef[0]) * t),
                int(ef[1] + (eb[1] - ef[1]) * t),
                int(ef[2] + (eb[2] - ef[2]) * t),
                255,
            )
            cy = y_start
            for ln, lh in zip(lines, lh_list):
                bd.text((W / 2 + step * ext_dx, cy + lh / 2 + step * ext_dy), ln, font=font, fill=col, anchor="mm")
                cy += lh + gap
        img.alpha_composite(block)

        fd = ImageDraw.Draw(img)
        cy = y_start
        for ln, lh in zip(lines, lh_list):
            fd.text((W / 2, cy + lh / 2), ln, font=font, fill=(255, 255, 255, 255), anchor="mm")
            cy += lh + gap

        img = _draw_admin_watermark(img, wm_text, sym_font_path)

        _fit_jpeg(img, full_path, max_dim=None)
        if for_video_thumb:
            _fit_jpeg(img, tg_path, max_dim=(320, 320))
            return tg_path
        return full_path
    except Exception as e:
        LOGGER.warning(f"[AutoThumb] Failed generating thumbnail for '{title}': {e}")
        return None
