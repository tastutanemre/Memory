"""Cift katmanli Turkce kok/ek + teknik terim koruyucu tokenizasyon."""

from __future__ import annotations

import re

_FOLD_TABLE = str.maketrans(
    {
        "ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g",
        "ü": "u", "Ü": "u", "ö": "o", "Ö": "o", "ç": "c", "Ç": "c",
    }
)
_WORD_RE = re.compile(r"[^\W_]+(?:[._\-][^\W_]+)*", re.UNICODE)
_TECH_FRAGMENTS = (
    "q", "w", "x", "th", "sh", "tion",
    "claude", "docker", "token", "server", "config", "schema", "query",
)
_STOPWORDS = {
    "ve", "ile", "bir", "bu", "su", "de", "da", "mi", "ne", "icin", "gibi", "ama", "veya",
    "neden", "nasil", "niye", "hangi", "nedir", "neye",
    "the", "an", "of", "to", "in", "and", "or", "for", "is", "on", "at", "it",
}
# Katlanmis (ASCII) sonek listesi; uzundan kisaya denenir.
_SUFFIXES = sorted(
    {
        "lar", "ler", "dan", "den", "tan", "ten", "nda", "nde", "ndan", "nden",
        "da", "de", "ta", "te", "in", "un", "ki", "yi", "ya", "ye",
        "la", "le", "sin", "sun",
        "a", "e", "i", "u",
        "si", "su", "imiz", "iniz", "lari", "leri", "umuz", "unuz",
        "lik", "luk", "siz", "ci", "cu",
    },
    key=len,
    reverse=True,
)
_UNSOFTEN = {"kayd": "kayit"}
_SOFT_BACK = {"b": "p", "d": "t", "g": "k"}
_MAX_ITER = 7


def fold_tr(text: str) -> str:
    """Turkce karakterleri ASCII'ye katlar ve kucuk harfe cevirir."""
    return text.translate(_FOLD_TABLE).lower()


def tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text)


def is_technical_token(token: str) -> bool:
    """CamelCase, rakam/altcizgi/nokta/tire iceren veya Ingilizce teknik harf dizili kelimeler."""
    if any(ch.isdigit() for ch in token) or any(ch in token for ch in "_.-"):
        return True
    if re.search(r"[a-z][A-Z]", token) or re.fullmatch(r"[A-Z]{2,}s?", token):
        return True
    low = token.replace("İ", "i").lower()
    return any(frag in low for frag in _TECH_FRAGMENTS)


def _soften_back(w: str) -> str:
    """Son unsuz yumusamasini geri al: kitab->kitap, onbelleg->onbellek, kanad->kanat."""
    if w in _UNSOFTEN:
        return _UNSOFTEN[w]
    if len(w) >= 4 and w[-1] in _SOFT_BACK:
        return w[:-1] + _SOFT_BACK[w[-1]]
    return w


def stem_tr(word: str) -> str:
    """Guvenli sonek soyucu (katlanmis uzayda); min kok 3 (tek harfli ek icin 4).

    Yumusama geri alma her adimda uygulanir; boylece `guvenligi` ve `guvenlikte` ayni koke iner.
    """
    w = fold_tr(word)
    if not w.isalpha():
        return w
    for _ in range(_MAX_ITER):
        w = _soften_back(w)
        for suf in _SUFFIXES:
            minimum = 3 if len(suf) > 1 else 4
            if w.endswith(suf) and len(w) - len(suf) >= minimum:
                w = w[: -len(suf)]
                break
        else:
            break
    return _soften_back(w)


def _terms(token: str) -> tuple[str, str | None]:
    exact = fold_tr(token)
    if is_technical_token(token):
        return exact, None
    stem = stem_tr(token)
    return exact, (stem if stem != exact else None)


def index_tokens(text: str) -> str:
    """FTS5 shadow_terms icin: her kelime icin exact_folded (+ stem_folded)."""
    out: list[str] = []
    for tok in tokenize(text):
        if len(tok) < 2:
            continue
        exact, stem = _terms(tok)
        out.append(exact)
        if stem:
            out.append(stem)
    return " ".join(out)


def expand_synonyms(query: str, synonym_groups: list[list[str]] | None, max_extra: int = 24) -> list[str]:
    """Sorgu terimlerini kasa esanlamli gruplariyla (tek kelime + cok kelimeli deyim) genisletir."""
    if not synonym_groups:
        return []
    q_toks = [t for t in tokenize(query) if len(t) >= 2]
    if not q_toks:
        return []
    q_keys: set[str] = set()
    q_folded_parts: list[str] = []
    q_stemmed_parts: list[str] = []
    for t in q_toks:
        ex, st = _terms(t)
        q_keys.add(ex)
        if st:
            q_keys.add(st)
        q_folded_parts.append(ex)
        q_stemmed_parts.append(st or ex)
    q_folded_norm = " " + " ".join(q_folded_parts) + " "
    q_stemmed_norm = " " + " ".join(q_stemmed_parts) + " "

    extras: list[str] = []
    seen_extra: set[str] = set()
    for group in synonym_groups:
        if not group or len(group) < 2:
            continue
        matched = False
        for term in group:
            ttoks = [t for t in tokenize(term) if len(t) >= 2]
            if not ttoks:
                continue
            if len(ttoks) == 1:
                ex, st = _terms(ttoks[0])
                if ex in q_keys or (st and st in q_keys):
                    matched = True
                    break
            else:
                tf = " " + " ".join(fold_tr(x) for x in ttoks) + " "
                ts = " " + " ".join((_terms(x)[1] or _terms(x)[0]) for x in ttoks) + " "
                if tf in q_folded_norm or ts in q_stemmed_norm:
                    matched = True
                    break
        if not matched:
            continue
        for term in group:
            norm = " ".join(fold_tr(x) for x in tokenize(term) if len(x) >= 2)
            if not norm or norm in seen_extra:
                continue
            seen_extra.add(norm)
            extras.append(term)
            if len(extras) >= max_extra:
                return extras
    return extras


def query_fts_expression(query: str, synonym_groups: list[list[str]] | None = None) -> str:
    """Kullanici sorgusunu guvenli FTS5 ifadesine cevirir (OR'lu; bos ise '')."""
    toks = [t for t in tokenize(query) if len(t) >= 2]
    meaningful = [t for t in toks if fold_tr(t) not in _STOPWORDS] or toks
    groups: list[str] = []
    seen: set[str] = set()
    for tok in meaningful:
        exact, stem = _terms(tok)
        key = exact + "|" + (stem or "")
        if key in seen:
            continue
        seen.add(key)
        if stem:
            groups.append(f'("{exact}" OR "{stem}")')
        else:
            groups.append(f'"{exact}"')
    for extra in expand_synonyms(query, synonym_groups):
        etoks = [t for t in tokenize(extra) if len(t) >= 2]
        if not etoks:
            continue
        if len(etoks) == 1:
            exact, stem = _terms(etoks[0])
            key = exact + "|" + (stem or "")
            if key in seen:
                continue
            seen.add(key)
            if stem:
                groups.append(f'("{exact}" OR "{stem}")')
            else:
                groups.append(f'"{exact}"')
        else:
            phrase = " ".join(fold_tr(x) for x in etoks)
            key = "phrase|" + phrase
            if key in seen:
                continue
            seen.add(key)
            groups.append(f'"{phrase}"')
    return " OR ".join(groups)


def missing_query_terms(query: str, doc_text: str) -> list[str]:
    """Sorguda gecip hedef belgede (katlanmis veya kok olarak) hic bulunmayan anlamli terimleri dondurur."""
    q_toks = [t for t in tokenize(query) if len(t) >= 2]
    meaningful = [t for t in q_toks if fold_tr(t) not in _STOPWORDS]
    if not meaningful:
        return []
    doc_keys: set[str] = set()
    for t in tokenize(doc_text):
        if len(t) < 2:
            continue
        ex, st = _terms(t)
        doc_keys.add(ex)
        if st:
            doc_keys.add(st)
    missing: list[str] = []
    seen: set[str] = set()
    for t in meaningful:
        ex, st = _terms(t)
        if ex in doc_keys or (st and st in doc_keys):
            continue
        if ex not in seen:
            seen.add(ex)
            missing.append(t)
    return missing
