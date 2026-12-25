import re
import unicodedata


_TT56_ALIASES = {
    'tt56/2026',
    '56/2026',
    '56/2026/ttbgddt',
    'tt56/2026/ttbgddt',
    'thongtu56/2026',
    'thongtu56/2026/ttbgddt',
    'thongtuso56/2026/ttbgddt',
}


def normalize_regulation_code(value):
    """Canonicalize common TT56 spellings while preserving other local codes."""
    raw = str(value or '').strip()
    decomposed = unicodedata.normalize('NFKD', raw.casefold().replace('đ', 'd'))
    ascii_like = ''.join(char for char in decomposed if not unicodedata.combining(char))
    compact = re.sub(r'[\s._-]+', '', ascii_like)
    if compact in _TT56_ALIASES or re.fullmatch(r'(?:tt|thongtu(?:so)?)?56/2026(?:/?ttbgddt)?', compact):
        return 'TT56/2026'
    return ' '.join(raw.split())
