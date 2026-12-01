"""Salt-okuma hafiza dogruluk denetimi: kirik baglantilar ve ayni is/PR kimligi icin tamamlanma kaniti."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import posixpath
import re

from . import config, store
from .frontmatter import parse_markdown_with_offset
from .lock import PathTraversalError, _fs_path, resolve_in_vault
from .turkish import fold_tr

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
_MDLINK_RE = re.compile(r"!?\[[^\]\n]*\]\(([^()\n]+)\)")
_THREAD_LINE_RE = re.compile(r"^\s*-\s+\[\s*\]\s+(.*)$")
_THREAD_TAG_RE = re.compile(r"\s*<!--\s*t:([a-z0-9_-]+)\s+h:([a-z0-9_-]+)\s*-->\s*$")
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)\b")

# Kesin is / PR / ticket kimlikleri (anlam benzerligi yerine deterministik kimlik eslestirmesi)
_PR_ID_RE = re.compile(r"(?i)\b(?:pr|pull\s+request)\s*(?:#|-|\s)?\s*(\d{1,6})\b")
_TICKET_ID_RE = re.compile(r"\b([A-Z]{2,10}-\d{1,6})\b")
_THREAD_REF_RE = re.compile(r"(?i)\bt:([a-z0-9_-]{4,16})\b")
_HASH_ISSUE_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d{1,6})\b")
# Bir PR/is kimligi acik konuda yalniz kaynak/referans olarak aniliyorsa (is o PR'in kendisi degilse)
_SOURCE_REF_BEFORE_RE = re.compile(
    r"(?i)(?:kaynak|referans|ref|bkz|from|after|based\s+on|since)\s*[:\-]?\s*$"
)
_SOURCE_REF_AFTER_RE = re.compile(
    r"(?i)^(?:'?(?:den|dan|ten|tan|deki|daki|teki|taki)\b|\s+(?:sonrasi|sonra|uzerine|dayanan|kaynakli|dogan|referans|sonucunda|baglaminda)\b)"
)
# Acik konuda kimlikle ayni yan-cumlede bekleme/is eylemi (Opus'un simetrik beyaz listesi)
_OPEN_WAITING_RE = re.compile(
    r"\b("
    r"bekliyor|bekleniyor|inceleme|incelemede|birlestirme|birlestirilecek|"
    r"onay|onayi|acik|kapatilacak|canliya|yayinlanacak|"
    r"review|merge|pending|waiting|open|ci"
    r")\b"
)

# Acik tamamlanma kaniti sozcukleri (fold_tr sonrasi ASCII kucuk harf)
_STRONG_CLOSE_RE = re.compile(
    r"\b("
    r"birlestirildi|birlesti|merged|kapatildi|kapandi|closed|"
    r"yayinlandi|canliya\s+alindi|shipped|deployed|"
    r"squash\s+ile\s+birlestirildi|squash\s+olarak\s+birlestirildi"
    r")\b"
)
_GENERAL_DONE_RE = re.compile(
    r"\b(tamamlandi|cozuldu|bitti|done|fixed|resolved|completed)\b"
)
_SUBPART_NOUN_RE = re.compile(
    r"\b("
    r"test|testi|testler|testleri|taslak|taslagi|inceleme|incelemesi|"
    r"analiz|analizi|hazirlik|hazirligi|plan|plani|kurulum|kurulumu|"
    r"kod|kodu|yazim|yazimi|dokuman|dokumani|belge|belgesi|"
    r"review|tests|draft|checks|ci"
    r")\b"
)
_QUESTION_RE = re.compile(r"\?|\b(?:mi|mu)\b")
# Olumsuzlama veya hala bekliyor ifadeleri ayni cumlede/satirda geciyorsa tamamlanma kaniti sayilmaz
_NEGATION_RE = re.compile(
    r"\b("
    r"bekliyor|bekleniyor|birlestirilmedi|birlestirilmemis|tamamlanmadi|tamamlanmamis|"
    r"kapatilmadi|kapatilmamis|yapilmadi|yapilmamis|cozulmedi|bitmedi|acik\s+kaldi|"
    r"incelemede|pending|waiting|not\s+merged|unmerged|not\s+done|not\s+closed|still\s+open|wip|taslak"
    r")\b"
)
_PCT_RE = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def _percent_decode(text: str) -> str:
    def _repl(m: re.Match) -> str:
        raw = bytes.fromhex(m.group(0).replace("%", ""))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return m.group(0)
    return _PCT_RE.sub(_repl, text)


def _strip_code_spans(line: str) -> str:
    return _INLINE_CODE_RE.sub("", line)


def _iter_non_code_lines(body: str, start_line: int = 1):
    """Kod citleri (``` / ~~~) disindaki (1-tabanli dosya satir_no, temiz_satir) ciftlerini uretir."""
    fence_char: str | None = None
    fence_len = 0
    for idx, raw in enumerate(body.split("\n"), start_line):
        fm = _FENCE_RE.match(raw)
        if fm:
            marker = fm.group(1)
            if fence_char is None:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char, fence_len = None, 0
            continue
        if fence_char is not None:
            continue
        yield idx, _strip_code_spans(raw)


def _parse_dt(raw: str | None, fallback_mtime: float = 0.0) -> datetime:
    if raw and isinstance(raw, str):
        s = raw.strip()
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    if fallback_mtime > 0:
        return datetime.fromtimestamp(fallback_mtime)
    return datetime.min


def _extract_work_ids(text: str, exclude_source_refs: bool = False, require_waiting_cue: bool = False) -> set[str]:
    """Metinden kesin is / PR / ticket / thread kimliklerini cikarir."""
    ids: set[str] = set()
    clean = _strip_code_spans(text or "")

    def _allowed(start: int, end: int) -> bool:
        if exclude_source_refs:
            before = fold_tr(clean[max(0, start - 28) : start])
            after = fold_tr(clean[end : min(len(clean), end + 32)])
            if _SOURCE_REF_BEFORE_RE.search(before) or _SOURCE_REF_AFTER_RE.search(after):
                return False
        if require_waiting_cue:
            # Kimligin gectigi yan-cumlede bekleme/is ifadesi olmali (yalniz kaynak anilan PR elenir)
            left = max(clean.rfind(",", 0, start), clean.rfind(";", 0, start), clean.rfind("—", 0, start), clean.rfind("(", 0, start))
            clause = clean[left + 1 :]
            for sep in (",", ";", "—", ")"):
                p = clause.find(sep, end - (left + 1))
                if p != -1:
                    clause = clause[:p]
            if not _OPEN_WAITING_RE.search(fold_tr(clause)):
                return False
        return True

    for m in _PR_ID_RE.finditer(clean):
        if _allowed(m.start(), m.end()):
            ids.add(f"pr:{int(m.group(1))}")
    for m in _HASH_ISSUE_RE.finditer(clean):
        if _allowed(m.start(), m.end()):
            ids.add(f"pr:{int(m.group(1))}")
    for m in _TICKET_ID_RE.finditer(clean):
        tok = m.group(1).upper()
        if not tok.startswith("PR-") and _allowed(m.start(), m.end()):
            ids.add(f"ticket:{tok.lower()}")
    for m in _THREAD_REF_RE.finditer(clean):
        ids.add(f"thread:{m.group(1).lower()}")
    return ids


def _sentence_has_completion_for_id(text: str, target_ids: set[str]) -> str | None:
    """Hedef kimliklerden biriyle ayni yan-cumlede (kod bloklari haric) tamamlanma kaniti arar."""
    for _line_no, raw_line in _iter_non_code_lines((text or "").replace("\r\n", "\n")):
        s = raw_line.strip()
        if not s:
            continue
        if s.startswith("- [ ]") or s.startswith("**Açık konular:**"):
            continue
        # Once cumlelere bol, sonra birden fazla kimlik tasiyan cumleleri yan-cumlelere ayir
        sentences = re.split(r"(?<=[.!?;])\s+", s)
        clauses: list[str] = []
        for sent in sentences:
            if len(_extract_work_ids(sent)) > 1:
                clauses.extend(re.split(r"\s*(?:,|—|\||;|\bama\b|\bancak\b)\s*", sent))
            else:
                clauses.append(sent)
        for seg in clauses:
            seg = seg.strip()
            if not seg:
                continue
            seg_ids = _extract_work_ids(seg)
            if not (seg_ids & target_ids):
                continue
            folded = fold_tr(seg)
            # Soru cumleleri ("PR #7201 tamamlandi mi?") veya olumsuzlamalar kanit degildir
            if "?" in seg or _QUESTION_RE.search(folded) or _NEGATION_RE.search(folded):
                continue
            if _STRONG_CLOSE_RE.search(folded):
                return seg[:220]
            if _GENERAL_DONE_RE.search(folded):
                # "PR #7203 testleri tamamlandi" gibi alt-parca tamamlamasi PR'in kendisini kapatmaz
                if any(wid.startswith("pr:") for wid in (seg_ids & target_ids)) and _SUBPART_NOUN_RE.search(folded):
                    continue
                return seg[:220]
    return None


def _build_vault_file_index(root: Path) -> tuple[set[str], dict[str, list[str]]]:
    """Kasa icindeki tum dosyalarin kucuk-harf POSIX yollarini ve kisa ad haritasini cikarir."""
    exact_lower: set[str] = set()
    by_stem_lower: dict[str, list[str]] = {}
    for rel, _full, _st in store.iter_markdown(root):
        low = rel.lower()
        exact_lower.add(low)
        stem = Path(rel).stem.lower()
        by_stem_lower.setdefault(stem, []).append(rel)
    return exact_lower, by_stem_lower


def _resolve_link_target(
    root: Path,
    src_doc_id: str,
    raw_target: str,
    is_wikilink: bool,
    exact_lower: set[str],
    by_stem_lower: dict[str, list[str]],
) -> tuple[bool, str]:
    """Baglantinin varligini ve kasaya gore cozumlenmis kanonik hedef yolunu dondurur."""
    t = raw_target.strip()
    if is_wikilink:
        t = t.split("|", 1)[0].strip()
    else:
        if " " in t and (t.endswith('"') or t.endswith("'")):
            t = t.split(" ", 1)[0].strip()
        if t.startswith("<") and t.endswith(">"):
            t = t[1:-1].strip()
        t = _percent_decode(t)
    t = t.split("#", 1)[0].strip()
    if not t:
        return True, src_doc_id
    lower_t = t.lower()
    if lower_t.startswith(("http://", "https://", "mailto:", "file:", "obsidian:")):
        return True, t
    if "\\" in t:
        t = t.replace("\\", "/")

    src_dir = posixpath.dirname(src_doc_id)
    candidates: list[str] = []
    if t.startswith("/"):
        candidates.append(t.lstrip("/"))
    elif not is_wikilink:
        candidates.append(posixpath.normpath(posixpath.join(src_dir, t)) if src_dir else posixpath.normpath(t))
    else:
        if "/" in t:
            candidates.append(posixpath.normpath(t))
            if src_dir:
                candidates.append(posixpath.normpath(posixpath.join(src_dir, t)))
        else:
            if src_dir:
                candidates.append(posixpath.normpath(posixpath.join(src_dir, t)))
            candidates.append(posixpath.normpath(t))

    for cand in candidates:
        if cand.startswith("..") or cand == "..":
            continue
        c_low = cand.lower()
        if c_low in exact_lower or (not c_low.endswith(".md") and (c_low + ".md") in exact_lower):
            return True, cand
        try:
            full = resolve_in_vault(root, cand)
            if os.path.exists(_fs_path(full)):
                return True, cand
        except (PathTraversalError, OSError):
            pass

    if is_wikilink and "/" not in t:
        stem = Path(t).stem.lower() if t.lower().endswith(".md") else t.lower()
        if stem in by_stem_lower:
            return True, by_stem_lower[stem][0]

    # Kirik baglanti icin kanonik hedef anahtari:
    # - Markdown goreli yolu -> kaynak klasorune gore cozumlenmis yol
    # - WikiLink -> alias/anchor ayrilmis kasa goreli hedef ('.md' uzantisi normalize)
    if not is_wikilink:
        canon = candidates[0] if candidates else t
    else:
        canon = posixpath.normpath(t.lstrip("/"))
        if canon.lower().endswith(".md"):
            canon = canon[:-3]
    return False, canon


def _in_audit_scope(doc_id: str, doc_project: str | None, scope_project: str | None) -> bool:
    if doc_id.startswith("archive/"):
        return False
    if scope_project is None:
        return True
    if doc_id.startswith(f"projects/{scope_project}/"):
        return True
    if doc_id.startswith("knowledge/") or doc_id in ("Core.md", "Kurallar.md"):
        return True
    if doc_id.startswith("receipts/"):
        return doc_project == scope_project
    return False


def _parse_open_threads(body: str, start_line: int = 1) -> list[dict]:
    items: list[dict] = []
    for line_no, raw in _iter_non_code_lines(body, start_line=start_line):
        m = _THREAD_LINE_RE.match(raw)
        if not m:
            continue
        inner = m.group(1).strip()
        tm = _THREAD_TAG_RE.search(inner)
        if tm:
            text = inner[: tm.start()].strip()
            tid = tm.group(1).lower()
            owner = tm.group(2).lower()
        else:
            text = inner
            tid = None
            owner = "legacy"
        if not text:
            continue
        dm = _ISO_DATE_RE.search(text)
        explicit_raw = dm.group(1) if dm else None
        explicit_date = _parse_dt(explicit_raw) if explicit_raw else None
        explicit_date_only = bool(explicit_raw and len(explicit_raw) == 10)
        items.append({
            "line": line_no,
            "id": tid,
            "owner": owner,
            "text": text,
            "work_ids": (
                _extract_work_ids(text, exclude_source_refs=True, require_waiting_cue=True)
                | ({f"thread:{tid}"} if tid else set())
            ),
            "explicit_date": explicit_date,
            "explicit_date_only": explicit_date_only,
        })
    return items


_SCOPE_POINTER_RE = re.compile(r"^\s*-\s*\[kapsam:\s*([a-z0-9_-]+)\s*\]", re.I)
_CARD_HEAD_DT_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?)")


def _split_session_cards_with_dates(body: str, fallback_dt: datetime) -> list[tuple[datetime, str]]:
    cards: list[tuple[datetime, str]] = []
    cur_dt: datetime | None = None
    cur_lines: list[str] = []
    for ln in body.split("\n"):
        if ln.startswith("## "):
            if cur_lines and cur_dt is not None:
                cards.append((cur_dt, "\n".join(cur_lines)))
            m = _CARD_HEAD_DT_RE.match(ln)
            cur_dt = _parse_dt(m.group(1)) if m else fallback_dt
            cur_lines = [ln]
        elif cur_dt is not None:
            cur_lines.append(ln)
    if cur_lines and cur_dt is not None:
        cards.append((cur_dt, "\n".join(cur_lines)))
    return cards


def _strip_open_threads_block(text: str) -> str:
    out: list[str] = []
    in_open = False
    for ln in text.split("\n"):
        s = ln.strip()
        if s.startswith("**Açık konular:**"):
            in_open = True
            continue
        if in_open:
            if not s or s.startswith("**") or s.startswith("#"):
                in_open = False
            else:
                continue
        out.append(ln)
    return "\n".join(out)


def audit_memory(vault_root, project: str | None = None, state_dir=None) -> dict:
    """Hafizayi salt-okuma denetler: kirik baglantilar + ayni is/PR kimligi icin tamamlanma kaniti.

    Hicbir dosyaya, indekse, makbuza veya yazim gunlugune yazmaz.
    """
    root = Path(os.path.abspath(str(vault_root)))
    if project is not None and config.get_project(root, project) is None:
        raise ValueError(f"Bilinmeyen proje: {project!r}")

    exact_lower, by_stem_lower = _build_vault_file_index(root)
    broken_links: list[dict] = []
    evidence_docs: list[dict] = []
    thread_files: list[tuple[str, str | None, str, float]] = []
    scanned_docs = 0

    for rel, full, st in store.iter_markdown(root):
        try:
            raw_text = Path(_fs_path(full)).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            continue
        meta, body, body_start_line = parse_markdown_with_offset(raw_text)
        kind, doc_proj, status, trust = store.classify(rel, meta)
        if trust != "trusted" or status in ("archived", "superseded"):
            continue
        if not _in_audit_scope(rel, doc_proj, project):
            continue
        scanned_docs += 1

        # 1. Kirik baglanti denetimi (kod bloklari ve satir ici kod haric; 1-tabanli dosya satir numarasiyla)
        for line_no, line in _iter_non_code_lines(body, start_line=body_start_line):
            if project is not None and rel == "Kurallar.md":
                sm = _SCOPE_POINTER_RE.match(line)
                if sm and sm.group(1).lower() != project.lower():
                    continue
            for wm in _WIKILINK_RE.finditer(line):
                raw_target = wm.group(1).strip()
                ok, resolved = _resolve_link_target(root, rel, raw_target, True, exact_lower, by_stem_lower)
                if not ok:
                    broken_links.append({
                        "classification": "kırık bağlantı",
                        "signal": "broken_link",
                        "doc_id": rel,
                        "line": line_no,
                        "target": raw_target,
                        "resolved_target": resolved,
                        "link_type": "wikilink",
                        "project": doc_proj,
                    })
            # WikiLink'leri cikarip yalniz Markdown [metin](hedef) baglantilarini kontrol et
            no_wiki = _WIKILINK_RE.sub("", line)
            for mm in _MDLINK_RE.finditer(no_wiki):
                raw_target = mm.group(1).strip()
                ok, resolved = _resolve_link_target(root, rel, raw_target, False, exact_lower, by_stem_lower)
                if not ok:
                    broken_links.append({
                        "classification": "kırık bağlantı",
                        "signal": "broken_link",
                        "doc_id": rel,
                        "line": line_no,
                        "target": raw_target,
                        "resolved_target": resolved,
                        "link_type": "markdown",
                        "project": doc_proj,
                    })

        # 2. Acik konular ve kanit havuzunu topla
        if kind == "threads" and rel.startswith("projects/"):
            thread_files.append((rel, doc_proj, body, body_start_line, st.st_mtime))
        elif kind == "session":
            base_dt = _parse_dt(
                str(meta.get("updated_at") or meta.get("created_at") or meta.get("date") or ""),
                fallback_mtime=st.st_mtime,
            )
            for c_dt, c_body in _split_session_cards_with_dates(body, base_dt):
                evidence_docs.append({
                    "doc_id": rel,
                    "kind": kind,
                    "project": doc_proj,
                    "title": c_body.split("\n", 1)[0].lstrip("# ").strip(),
                    "dt": c_dt,
                    "dt_iso": c_dt.isoformat(timespec="seconds") if c_dt != datetime.min else None,
                    "body": _strip_open_threads_block(c_body),
                })
        elif kind in ("receipt", "decision"):
            dt = _parse_dt(
                str(meta.get("updated_at") or meta.get("created_at") or meta.get("date") or ""),
                fallback_mtime=st.st_mtime,
            )
            evidence_docs.append({
                "doc_id": rel,
                "kind": kind,
                "project": doc_proj,
                "title": str(meta.get("title") or Path(rel).stem),
                "dt": dt,
                "dt_iso": dt.isoformat(timespec="seconds") if dt != datetime.min else None,
                "body": _strip_open_threads_block(body) if kind == "receipt" else body,
                "raw_body": body,
            })

    # Kanitlari en yeniden en eskiye sirala
    evidence_docs.sort(key=lambda d: (d["dt"], d["doc_id"]), reverse=True)

    stale_completed: list[dict] = []
    unverified: list[dict] = []

    for t_doc_id, t_proj, t_body, t_start_line, t_mtime in sorted(thread_files, key=lambda x: x[0]):
        items = _parse_open_threads(t_body, start_line=t_start_line)
        # Ayni projenin (veya ortak kararlarin) kanitlarini sec
        proj_evidence = [
            e for e in evidence_docs
            if e["project"] == t_proj or (e["project"] is None and e["kind"] == "decision")
        ]
        for it in items:
            work_ids = it["work_ids"]
            # Bu acik konuyu acan makbuz varsa kesin saatini bul; yalniz gun bazli acik tarih varsa
            # ayni gun icindeki (muhtemelen daha onceki saatteki) makbuzlar sonradan gelmis sayilmaz.
            # Acilis zamani hic bilinmiyorsa (ne acik tarih ne acan makbuz) kanit dogrulanamadi kalir.
            opened_dt = it["explicit_date"]
            opened_date_only = bool(it["explicit_date_only"])
            opened_receipt_ids: set[str] = set()
            norm_thread_text = fold_tr(it["text"])
            for ev in proj_evidence:
                if ev["kind"] != "receipt":
                    continue
                raw_ev_body = ev.get("raw_body") or ev["body"]
                if "**Açık konular:**" in raw_ev_body:
                    after_open = raw_ev_body.split("**Açık konular:**", 1)[1]
                    if norm_thread_text and norm_thread_text in fold_tr(after_open):
                        opened_receipt_ids.add(ev["doc_id"])
                        if opened_dt is None or opened_date_only or ev["dt"] < opened_dt:
                            opened_dt = ev["dt"]
                            opened_date_only = False

            # Yalniz kesin is/PR/ticket kimligi VE bilinen acilis zamani varsa tamamlanma kaniti ara
            matchable_ids = {wid for wid in work_ids if not wid.startswith("thread:")}
            found_ev = None
            if matchable_ids and opened_dt is not None:
                for ev in proj_evidence:
                    if ev["doc_id"] in opened_receipt_ids:
                        continue
                    if opened_date_only:
                        if ev["dt"].date() <= opened_dt.date():
                            continue
                    elif ev["dt"] < opened_dt:
                        continue
                    excerpt = _sentence_has_completion_for_id(ev["body"], matchable_ids)
                    if excerpt is not None:
                        matched = sorted(_extract_work_ids(excerpt) & matchable_ids)
                        found_ev = {
                            "evidence_path": ev["doc_id"],
                            "evidence_kind": ev["kind"],
                            "evidence_date": ev["dt_iso"],
                            "evidence_excerpt": excerpt,
                            "matched_ids": matched,
                        }
                        break

            if found_ev is not None:
                stale_completed.append({
                    "classification": "eskimiş adayı",
                    "signal": "completion_evidence",
                    "doc_id": t_doc_id,
                    "project": t_proj,
                    "line": it["line"],
                    "thread_id": it["id"],
                    "owner": it["owner"],
                    "text": it["text"],
                    **found_ev,
                })
            else:
                if not matchable_ids:
                    u_reason = "Açık konuda kesin iş/PR kimliği yok; yerel kanıtla otomatik doğrulanamadı."
                elif opened_dt is None:
                    u_reason = "Açık konunun açılış zamanı bilinmediği için kanıtın sonradan geldiği doğrulanamadı."
                else:
                    u_reason = "Bu iş/PR kimliği için açılıştan sonra gelmiş tamamlanma kanıtı bulunamadı."
                unverified.append({
                    "classification": "doğrulanamadı",
                    "signal": "unverified",
                    "doc_id": t_doc_id,
                    "project": t_proj,
                    "line": it["line"],
                    "thread_id": it["id"],
                    "owner": it["owner"],
                    "text": it["text"],
                    "work_ids": sorted(matchable_ids),
                    "reason": u_reason,
                })

    grouped: dict[str, list[dict]] = {}
    for b in broken_links:
        key = b["resolved_target"]
        grouped.setdefault(key, []).append({
            "doc_id": b["doc_id"],
            "line": b["line"],
            "target": b["target"],
            "link_type": b["link_type"],
        })
    broken_link_groups = [
        {"target": tgt, "count": len(srcs), "sources": srcs}
        for tgt, srcs in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    return {
        "status": "ok",
        "read_only": True,
        "project": project,
        "scanned_docs": scanned_docs,
        "broken_links": broken_links,
        "broken_link_groups": broken_link_groups,
        "stale_completed": stale_completed,
        "unverified": unverified,
        "summary": {
            "broken_links": len(broken_links),
            "broken_link_targets": len(broken_link_groups),
            "stale_completed": len(stale_completed),
            "unverified": len(unverified),
        },
    }
