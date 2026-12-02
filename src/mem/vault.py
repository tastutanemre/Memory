"""Kasa operasyonlari: init, proje kaydi, bootstrap, decide (ADR), rule, patch, finish, okuma/arama."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import posixpath
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import config, dlp, harness as harness_mod, store
from .config import VAULT_SCOPE
from .frontmatter import dump_markdown, parse_markdown
from .lock import (
    ConcurrencyConflictError,
    PathTraversalError,
    VaultLock,
    _fs_path,
    atomic_write_bytes,
    atomic_write_text,
    resolve_in_vault,
    sha256_bytes,
)
from .search import search_vault, searchable_doc_where
from .turkish import fold_tr, missing_query_terms
from .audit import audit_memory
from . import writelog

__all__ = [
    "DecisionAdvisor",
    "VaultError",
    "ConcurrencyConflictError",
    "PathTraversalError",
    "init_vault",
    "register_project",
    "refresh_project_links",
    "resolve_scope",
    "bootstrap_context",
    "record_decision",
    "add_rule",
    "patch_note",
    "finish_session",
    "compact_receipts",
    "read_note",
    "search_memory",
    "sync_index",
    "usage_health_summary",
    "record_search_miss",
    "list_search_misses",
    "eval_search_misses",
    "session_writes",
    "session_undo_preview",
    "audit_memory",
    "slugify",
]

UNREGISTERED_MESSAGE = "Bu çalışma alanı hafıza beyaz listesinde değil."
SESSION_LIMIT = 6000
SESSION_MAX_CARDS = 5
SESSION_MIN_CARDS = 3
MIN_HANDOFF_CHARS = 1200
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
LINKS_START = "<!-- mem-links -->"
LINKS_END = "<!-- /mem-links -->"


class VaultError(ValueError):
    """Kasa islemi gecersiz."""


@runtime_checkable
class DecisionAdvisor(Protocol):
    """Opsiyonel harici karar danismani kancasi (yalniz personal/non-block profillerde baglanir).

    `warnings` dolu bir sozluk donerse karar yazilmaz (advisor_warning); `None` her zaman guvenlidir.
    """

    def assess_decision(self, proposal: dict, priors: list[dict]) -> dict | None: ...


ADVISOR_PRIOR_LIMIT = 8


def _gate_external(ctx: "_Ctx", reranker):
    """Savunma derinligi: work/block kasada harici (is_external) reranker asla kullanilmaz."""
    if reranker is not None and getattr(reranker, "is_external", False) \
            and not config.can_use_advisor(ctx.profile, ctx.dlp_mode):
        return None
    return reranker


def _now() -> datetime:
    """Testlerde monkeypatch ile sabitlenebilir."""
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def slugify(text: str, maxlen: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", fold_tr(text)).strip("-")
    return s[:maxlen].strip("-") or "kayit"


# ---------------------------------------------------------------- baglam / oturum


@dataclass
class _Ctx:
    vault_root: Path
    state_dir: Path
    dlp_mode: str
    profile: str


def _ctx(vault_root, state_dir=None) -> _Ctx:
    root = Path(os.path.abspath(str(vault_root)))
    meta = config.read_vault_meta(root)
    sdir = config.resolve_state_dir(root, state_dir)
    mode = meta.get("dlp_mode") or config.default_dlp_mode(meta.get("profile", ""))
    if mode not in config.DLP_MODES:
        raise VaultError(f"Gecersiz dlp_mode: {mode!r}")
    return _Ctx(root, sdir, mode, meta.get("profile") or "default")


def _backup_dir_for_doc(state_dir: Path, doc_id: str) -> Path:
    """MAX_PATH sinirini asmamak icin yedek klasor adini <= 39 karakterde sabitler."""
    digest = hashlib.sha256(doc_id.encode("utf-8")).hexdigest()[:10]
    stem = doc_id[:-3] if doc_id.lower().endswith(".md") else doc_id
    return state_dir / "backups" / f"{slugify(stem, 28)}-{digest}"


def _normalize_session_tag(session_id: str | None, harness: str) -> str | None:
    """Yazim gunlugu icin tam oturum kimligi (24 kr kirpmasi yok; ortak onekli uzun oturumlar ayrilir)."""
    if not session_id or not str(session_id).strip():
        return None
    h = slugify(harness or "mcp", 20)
    raw = str(session_id).strip()
    sid_full = slugify(raw, max(len(raw) + 16, 128))
    while sid_full.startswith(f"{h}-"):
        sid_full = sid_full[len(h) + 1 :]
    if not sid_full or sid_full == h:
        return h
    return f"{h}-{sid_full}"


class _Session:
    """Kilit + veritabani baglantisi; yazma yardimcilari. Ic ice kullanilmaz."""

    def __init__(self, ctx: _Ctx, actor: str = "mem", session_id: str | None = None,
                 harness: str | None = None, project: str | None = None):
        self.ctx = ctx
        self.actor = actor
        self.harness = slugify(harness or actor or "mem", 20)
        self.session_tag = _normalize_session_tag(session_id, self.harness)
        self.project = project
        self._lock = VaultLock(ctx.state_dir / "writer.lock")
        self.conn = None
        self._tx_snapshots: dict[str, bytes | None] | None = None
        self._tx_dirty: list[str] | None = None
        self._tx_events: list[tuple] | None = None
        self._tx_writelog: list[dict] | None = None
        self.writelog_error: str | None = None

    def __enter__(self):
        self._lock.acquire()
        try:
            self.conn = store.connect(self.ctx.state_dir)
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.conn is not None:
                self.conn.close()
        finally:
            self._lock.release()
        return False

    @contextmanager
    def transaction(self):
        """Cok dosyali yazmalarda hata halinde degisen dosyalari, olaylari ve indeksi geri alir."""
        if self._tx_snapshots is not None:
            yield
            return
        self._tx_snapshots = {}
        self._tx_dirty = []
        self._tx_events = []
        self._tx_writelog = []
        try:
            yield
            if self._tx_events:
                self.conn.execute("SAVEPOINT mem_tx_events")
                try:
                    for action, doc_id, sha, actor, detail in self._tx_events:
                        store.log_event(self.conn, action, doc_id, sha, actor, detail)
                except BaseException:
                    self.conn.execute("ROLLBACK TO mem_tx_events")
                    self.conn.execute("RELEASE mem_tx_events")
                    raise
                else:
                    self.conn.execute("RELEASE mem_tx_events")
            if self._tx_writelog:
                try:
                    writelog.append_writelog(self.ctx.state_dir, self._tx_writelog, now=_now())
                except OSError as w_exc:
                    self.writelog_error = str(w_exc)
        except BaseException as exc:
            rb_errors: list[str] = []
            try:
                for doc_id in reversed(self._tx_dirty):
                    orig = self._tx_snapshots.get(doc_id)
                    full = self.path(doc_id)
                    try:
                        if orig is None:
                            try:
                                os.unlink(_fs_path(full))
                            except FileNotFoundError:
                                pass
                        else:
                            atomic_write_bytes(full, orig, backup_dir=None)
                    except OSError as rb_exc:
                        rb_errors.append(f"{doc_id}: {type(rb_exc).__name__}: {rb_exc}")
                try:
                    store.sync_vault(self.conn, self.ctx.vault_root)
                except Exception:  # noqa: BLE001
                    pass
            finally:
                self._tx_snapshots = None
                self._tx_dirty = None
                self._tx_events = None
                self._tx_writelog = None
            if rb_errors:
                exc.add_note("Rollback kismi hatasi: " + "; ".join(rb_errors))
            raise
        else:
            self._tx_snapshots = None
            self._tx_dirty = None
            self._tx_events = None
            self._tx_writelog = None

    def path(self, doc_id: str) -> Path:
        return resolve_in_vault(self.ctx.vault_root, doc_id)

    def exists(self, doc_id: str) -> bool:
        return os.path.exists(_fs_path(self.path(doc_id)))

    def read(self, doc_id: str) -> str:
        return Path(_fs_path(self.path(doc_id))).read_text(encoding="utf-8").replace("\r\n", "\n")

    def read_bytes(self, doc_id: str) -> bytes:
        return Path(_fs_path(self.path(doc_id))).read_bytes()

    def snapshot(self, doc_id: str) -> None:
        """Aktif transaction icinde dosyanin yazma oncesi ham baytlarini saklar."""
        if self._tx_snapshots is not None and doc_id not in self._tx_snapshots:
            fs_full = _fs_path(self.path(doc_id))
            self._tx_snapshots[doc_id] = Path(fs_full).read_bytes() if os.path.exists(fs_full) else None

    def mark_dirty(self, doc_id: str) -> None:
        if self._tx_dirty is not None and doc_id not in self._tx_dirty:
            self._tx_dirty.append(doc_id)

    def record_event(self, action: str, doc_id: str, sha: str | None = None, detail: dict | None = None) -> None:
        if self._tx_events is not None:
            self._tx_events.append((action, doc_id, sha, self.actor, detail))
        else:
            store.log_event(self.conn, action, doc_id, sha, self.actor, detail)

    def write(self, doc_id: str, text: str, action: str, detail: dict | None = None) -> str:
        self.snapshot(doc_id)
        full = self.path(doc_id)
        fs_full = _fs_path(full)
        before_sha = sha256_bytes(Path(fs_full).read_bytes()) if os.path.exists(fs_full) else None
        backup = _backup_dir_for_doc(self.ctx.state_dir, doc_id)
        sha = atomic_write_text(full, text, backup_dir=backup)
        self.mark_dirty(doc_id)
        self.record_event(action, doc_id, sha, detail)
        w_meta = parse_markdown(text)[0] if text.startswith("---") else {}
        wrec = {
            "ts": _iso(_now()),
            "session": self.session_tag,
            "harness": self.harness,
            "actor": self.actor,
            "project": _doc_project(doc_id, w_meta) or self.project,
            "action": action,
            "doc_id": doc_id,
            "before_sha256": before_sha,
            "after_sha256": sha,
        }
        if self._tx_writelog is not None:
            self._tx_writelog.append(wrec)
        else:
            try:
                writelog.append_writelog(self.ctx.state_dir, [wrec], now=_now())
            except OSError as w_exc:
                self.writelog_error = str(w_exc)
        return sha

    def sync(self) -> dict:
        return store.sync_vault(self.conn, self.ctx.vault_root)

    def shield(self, text: str) -> tuple[str, list[str]]:
        cleaned, findings = dlp.inspect_and_apply(text, self.ctx.dlp_mode, self.ctx.vault_root)
        return cleaned, sorted({f["category"] for f in findings})


def _shield_all(sess: _Session, values: list[str]) -> tuple[list[str], list[str]]:
    cats: set[str] = set()
    out = []
    for v in values:
        cleaned, c = sess.shield(v)
        cats.update(c)
        out.append(cleaned)
    return out, sorted(cats)


def _meta_doc(meta: dict, body: str) -> str:
    return dump_markdown(meta, body)


def _touch(meta: dict, now: datetime) -> dict:
    meta["updated_at"] = _iso(now)
    return meta


# ---------------------------------------------------------------- init


_CORE_BODY = """# Core — Mühendislik Hafızası Çekirdeği

Bu kasa `mem` motoru tarafından yönetilen ikinci beyindir. Oturum başında ajanlar
`memory_bootstrap` ile bu dosyayı ve kuralları okur.

## Çalışma ilkeleri

- Kararlar `projects/<proje>/kararlar/` altında ADR olarak tutulur.
- Hassas veri (sır, anahtar, kişisel veri) hafızaya yazılmaz; DLP kalkanı bunu zorlar.
- Hafıza beyaz listesinde olmayan çalışma alanlarına hiçbir şey yazılmaz/okunmaz.

Bağlantılar: [[Kurallar|Genel kurallar]]
"""

_OBSIDIAN_GRAPH = {
    "collapse-filter": False,
    "search": "-path:receipts -path:archive",
    "showTags": False,
    "showAttachments": False,
    "hideUnresolved": True,
    "showOrphans": True,
    "collapse-color-groups": False,
    "colorGroups": [
        {"query": "file:Core OR path:Kurallar.md", "color": {"a": 1, "rgb": 15381256}},
        {"query": "path:projects -path:kararlar -file:Kurallar -file:Acik-Konular -file:Son-Oturum -file:Karar-Dizini",
         "color": {"a": 1, "rgb": 3899638}},
        {"query": "path:kararlar", "color": {"a": 1, "rgb": 1096065}},
        {"query": "file:Kurallar path:projects", "color": {"a": 1, "rgb": 16347926}},
        {"query": "path:knowledge", "color": {"a": 1, "rgb": 11032055}},
    ],
}

_DLP_PATTERNS = """# Şirkete özel DLP desenleri (her satır bir desen; # yorum satırıdır)
# Düz metin: büyük/küçük harf duyarsız eşleşir. Örnekler:
#   .corp.sirket.com
#   10.42.
# Regex için `regex:` öneki kullanın (en çok 200 karakter, iç içe nicelik yok):
#   regex:PRJ-\\d{4,}
"""


def init_vault(vault_root, profile_name: str, dlp_mode: str | None = None, state_dir=None,
               advisor: str | None = None) -> dict:
    if not config.PROFILE_NAME_RE.match(profile_name or ""):
        raise VaultError(f"Gecersiz profil adi: {profile_name!r}")
    root = Path(os.path.abspath(str(vault_root)))
    mode = dlp_mode or config.default_dlp_mode(profile_name)
    if mode not in config.DLP_MODES:
        raise VaultError(f"Gecersiz dlp_mode: {mode!r}")
    adv = config.validate_advisor_mode(advisor, profile_name, mode)
    created: list[str] = []
    root.mkdir(parents=True, exist_ok=True)
    meta_path = config.vault_meta_path(root)
    if not meta_path.exists():
        sdir_check = Path(state_dir) if state_dir else config.default_state_dir(profile_name)
        config.ensure_state_outside(root, sdir_check)
        atomic_write_text(meta_path, json.dumps(config.new_vault_meta(profile_name, mode, adv), indent=2) + "\n")
        created.append(".mem-vault.json")
    ctx = _ctx(root, state_dir)
    if not config.projects_file(root).exists():
        config.save_projects(root, [])
        created.append("projects.json")
    now = _iso(_now())
    pats = root / "dlp-patterns.txt"
    if not pats.exists():
        atomic_write_text(pats, _DLP_PATTERNS)
        created.append("dlp-patterns.txt")
    for d in ("projects", "knowledge", "receipts", "archive"):
        (root / d).mkdir(exist_ok=True)
    obs_graph = root / ".obsidian" / "graph.json"
    if not obs_graph.exists():
        obs_graph.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(obs_graph, json.dumps(_OBSIDIAN_GRAPH, ensure_ascii=False, indent=2) + "\n")
    templates = {
        "Core.md": ({"title": "Core", "kind": "knowledge", "status": "active", "created_at": now}, _CORE_BODY),
        "Kurallar.md": (
            {"title": "Genel Kurallar", "kind": "rule", "status": "active", "created_at": now},
            "# Genel Kurallar\n\n",
        ),
    }
    with _Session(ctx) as sess:
        for name, (meta, body) in templates.items():
            if not sess.exists(name):
                sess.write(name, _meta_doc(meta, body), "init")
                created.append(name)
        sess.sync()
        store.log_event(sess.conn, "init_vault", ".mem-vault.json", None, sess.actor, {"profile": profile_name})
    return {
        "vault_root": str(root),
        "state_dir": str(ctx.state_dir),
        "profile": profile_name,
        "dlp_mode": ctx.dlp_mode,
        "created": created,
    }


# ---------------------------------------------------------------- proje kaydi


def hub_filename(name: str, slug: str = "") -> str:
    """Obsidian grafik dugumunde proje adinin gorunmesi icin merkez dosyasi `<ProjeAdi>.md` olarak adlandirilir."""
    raw = (name or slug or "Genel-Bakis").strip()
    cleaned = re.sub(r'[<>:"/\\|?*#\^\[\]\x00-\x1f]+', "-", raw).strip(". ")
    if not cleaned or cleaned.lower() in ("kurallar", "acik-konular", "son-oturum", "kararlar"):
        cleaned = f"{slug or 'proje'}-genel"
    return f"{cleaned}.md"


def project_hub_doc_id(vault_root, slug: str, name: str | None = None) -> str:
    if name is None:
        proj = config.get_project(vault_root, slug) or {}
        name = proj.get("name") or slug
    preferred = f"projects/{slug}/{hub_filename(name, slug)}"
    legacy = f"projects/{slug}/Genel-Bakis.md"
    vroot = Path(vault_root)
    if not (vroot / preferred).exists() and (vroot / legacy).exists():
        return legacy
    return preferred


def _project_files(slug: str, name: str, description: str, now: str) -> dict[str, str]:
    base = f"projects/{slug}"
    hub_file = hub_filename(name, slug)
    desc = description.strip() or "(açıklama yok)"
    return {
        f"{base}/{hub_file}": _meta_doc(
            {"title": f"{name} genel bakış", "kind": "overview", "project": slug, "status": "active",
             "created_at": now},
            f"# {name} — Genel Bakış\n\n{desc}\n\n## Bağlantılar\n\n{LINKS_START}\n{LINKS_END}\n",
        ),
        f"{base}/Kurallar.md": _meta_doc(
            {"title": f"{name} kuralları", "kind": "rule", "project": slug, "status": "active",
             "created_at": now},
            f"# {name} — Kurallar\n\nProje: [[{base}/{hub_file[:-3]}|{name} genel bakış]]\n",
        ),
        f"{base}/Acik-Konular.md": _meta_doc(
            {"title": f"{name} açık konular", "kind": "threads", "project": slug, "status": "active",
             "created_at": now},
            f"# {name} — Açık Konular\n\n(açık konu yok)\n",
        ),
        f"{base}/Son-Oturum.md": _meta_doc(
            {"title": f"{name} son oturum", "kind": "session", "project": slug, "status": "active",
             "created_at": now},
            f"# {name} — Son Oturum\n\n",
        ),
    }


def _norm_root(root) -> str:
    p = os.path.abspath(str(root)).replace("\\", "/")
    if re.match(r"^([A-Za-z]:)?/?$", p):
        raise VaultError(f"Disk kökü proje kökü olamaz: {root}")
    return p.rstrip("/")


def _normalize_tags(tags: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in tags or []:
        s = (t or "").strip()
        if not s:
            continue
        norm = slugify(s, 63)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def register_project(vault_root, slug: str, repo_roots, name: str | None = None,
                     description: str = "", state_dir=None, tags: list[str] | None = None,
                     budget_chars: int | None = None, bootstrap_mode: str | None = None) -> dict:
    if not SLUG_RE.match(slug or ""):
        raise VaultError("Proje slug'i yalnız küçük harf, rakam ve tire içerebilir (örn. order-service).")
    if isinstance(repo_roots, (str, Path)):
        repo_roots = [repo_roots]
    roots = [_norm_root(r) for r in repo_roots]
    if not roots:
        raise VaultError("En az bir repo kökü gerekli.")
    norm_tags = _normalize_tags(tags) if tags is not None else None
    valid_budget = config.validate_budget_chars(budget_chars) if budget_chars is not None else None
    valid_mode = config.validate_bootstrap_mode(bootstrap_mode) if bootstrap_mode is not None else None
    ctx = _ctx(vault_root, state_dir)
    now = _now()
    with _Session(ctx) as sess:
        desc, _ = _shield_all(sess, [description])
        desc = desc[0]
        with sess.transaction():
            projects = config.load_projects(ctx.vault_root)
            existing = next((p for p in projects if p["slug"] == slug), None)
            if existing is None:
                entry = {"slug": slug, "name": name or slug, "roots": roots, "description": desc}
                if norm_tags is not None:
                    entry["tags"] = norm_tags
                if valid_budget is not None:
                    entry["bootstrap_budget_chars"] = valid_budget
                if valid_mode is not None:
                    entry["bootstrap_mode"] = valid_mode
                projects.append(entry)
                action = "created"
            else:
                entry = existing
                for r in roots:
                    if r.lower() not in [x.lower() for x in entry.get("roots", [])]:
                        entry.setdefault("roots", []).append(r)
                if name:
                    entry["name"] = name
                if desc:
                    entry["description"] = desc
                if norm_tags is not None:
                    entry["tags"] = norm_tags
                if valid_budget is not None:
                    entry["bootstrap_budget_chars"] = valid_budget
                if valid_mode is not None:
                    entry["bootstrap_mode"] = valid_mode
                action = "updated"
            sess.snapshot("projects.json")
            config.save_projects(ctx.vault_root, projects)
            sess.mark_dirty("projects.json")
            sess.record_event("project_add", "projects.json", detail={"slug": slug, "roots": entry["roots"]})
            pname = entry["name"]
            for doc_id, text in _project_files(slug, pname, entry.get("description", ""), _iso(now)).items():
                if not sess.exists(doc_id):
                    sess.write(doc_id, text, "project_init")
            Path(_fs_path(ctx.vault_root / "projects" / slug / "kararlar")).mkdir(parents=True, exist_ok=True)
            pointer = f"- [kapsam: {slug}] [[projects/{slug}/Kurallar|{pname} kuralları]]"
            rules = sess.read("Kurallar.md")
            if f"[[projects/{slug}/Kurallar|" not in rules:
                sess.write("Kurallar.md", rules.rstrip("\n") + "\n" + pointer + "\n", "rule_pointer")
            sess.sync()
            _refresh_hub(sess, slug)
            sess.sync()
    out = {"status": action, "slug": slug, "name": pname, "roots": entry["roots"], "tags": entry.get("tags", [])}
    if "bootstrap_budget_chars" in entry:
        out["bootstrap_budget_chars"] = entry["bootstrap_budget_chars"]
    if "bootstrap_mode" in entry:
        out["bootstrap_mode"] = entry["bootstrap_mode"]
    return out


# ---------------------------------------------------------------- hub


def _decision_entries(sess: _Session, slug: str) -> list[dict]:
    d = Path(_fs_path(sess.path(f"projects/{slug}/kararlar")))
    out = []
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.md"), reverse=True):
        meta, _ = parse_markdown(Path(_fs_path(f)).read_text(encoding="utf-8", errors="replace"))
        out.append(
            {
                "doc_id": f"projects/{slug}/kararlar/{f.name}",
                "title": str(meta.get("title") or f.stem),
                "status": str(meta.get("status") or "active"),
                "date": str(meta.get("date") or f.name[:10]),
            }
        )
    return out


def _hub_block(sess: _Session, slug: str) -> str:
    lines = [
        LINKS_START,
        f"- [[projects/{slug}/Kurallar|Kurallar]]",
        f"- [[projects/{slug}/Acik-Konular|Açık konular]]",
        f"- [[projects/{slug}/Son-Oturum|Son oturum]]",
    ]
    entries = _decision_entries(sess, slug)
    if entries:
        lines.append("- Kararlar:")
        for e in entries:
            mark = " · yerine geçildi" if e["status"] == "superseded" else ""
            title = e["title"].replace("|", "/").replace("]", ")").replace("[", "(")
            lines.append(f"  - [[{e['doc_id'][:-3]}|{title}]] — {e['date']}{mark}")
    lines.append(LINKS_END)
    return "\n".join(lines)


def _refresh_hub(sess: _Session, slug: str) -> bool:
    doc_id = project_hub_doc_id(sess.ctx.vault_root, slug)
    if not sess.exists(doc_id):
        return False
    text = sess.read(doc_id)
    block = _hub_block(sess, slug)
    if LINKS_START in text and LINKS_END in text:
        pre, rest = text.split(LINKS_START, 1)
        _, post = rest.split(LINKS_END, 1)
        new = pre + block + post
    else:
        new = text.rstrip("\n") + "\n\n## Bağlantılar\n\n" + block + "\n"
    if new == text:
        return False
    sess.write(doc_id, new, "hub_refresh", {"project": slug})
    return True


def refresh_project_links(vault_root, slug: str, state_dir=None) -> bool:
    ctx = _ctx(vault_root, state_dir)
    if config.get_project(ctx.vault_root, slug) is None:
        raise VaultError(f"Kayıtsız proje: {slug}")
    with _Session(ctx) as sess:
        changed = _refresh_hub(sess, slug)
        sess.sync()
    return changed


# ---------------------------------------------------------------- kapsam


def resolve_scope(vault_root, cwd=None, project: str | None = None) -> dict:
    """Kapsam cozumu.

    * `cwd` verilmisse kasa icinde ya da kayitli bir projenin `roots` icinde olmak ZORUNDA; aksi halde
      `project` ne olursa olsun `unregistered_workspace` doner (atlanamaz).
    * `project` yalniz kayitli slug olabilir; `global`/`_vault` ile kapsam genisletilemez.
    * cwd bir projeye aitse baska projenin slug'i istenemez (capraz proje reddedilir).
    * cwd yok + project yok -> kasa kapsami (yalniz yerel CLI/kutuphane kullanimi).
    """
    root = Path(os.path.abspath(str(vault_root)))
    if project in ("global", VAULT_SCOPE, "shared"):
        raise VaultError(
            f"'{project}' proje olarak verilemez; kapsam genişletilemez. "
            "Genel kural için scope='global', paylaşılan karar için shared=true kullan."
        )
    cwd_proj = None
    if cwd:
        cwd_proj = config.resolve_project(root, cwd)
        if cwd_proj is None:
            return {"status": "unregistered_workspace", "cwd": str(cwd), "message": UNREGISTERED_MESSAGE}
    if project:
        proj = config.get_project(root, project)
        if proj is None:
            raise VaultError(f"Bilinmeyen proje: {project!r}. Önce `mem project add` ile kaydet.")
        if cwd_proj is not None and cwd_proj["slug"] not in (project, VAULT_SCOPE):
            raise VaultError(
                f"cwd '{cwd_proj['slug']}' projesine ait; istenen proje '{project}'. Çapraz proje erişimi reddedildi."
            )
        return {"status": "ok", "project": project, "name": proj.get("name", project), "scope": "project"}
    if cwd_proj is None or cwd_proj["slug"] == VAULT_SCOPE:
        return {"status": "ok", "project": None, "name": None, "scope": "vault"}
    return {"status": "ok", "project": cwd_proj["slug"], "name": cwd_proj.get("name", cwd_proj["slug"]),
            "scope": "project"}


# ---------------------------------------------------------------- okuma / arama


def sync_index(vault_root, state_dir=None) -> dict:
    ctx = _ctx(vault_root, state_dir)
    conn = store.connect(ctx.state_dir)
    try:
        return store.sync_vault(conn, ctx.vault_root)
    finally:
        conn.close()


def search_memory(vault_root, query: str = "", project: str | None = None, limit: int = 8,
                  include_superseded: bool = False, include_archived: bool = False,
                  kind: str | None = None, kinds: list[str] | None = None,
                  state_dir=None, reranker=None, tags: list[str] | None = None) -> list[dict]:
    ctx = _ctx(vault_root, state_dir)
    klist = list(kinds) if kinds else ([kind] if kind else None)
    conn = store.connect(ctx.state_dir)
    try:
        store.sync_vault(conn, ctx.vault_root)
        syn_groups = config.load_synonyms(ctx.vault_root)
        results = search_vault(conn, query, project=project, limit=limit,
                               include_superseded=include_superseded,
                               include_archived=include_archived, kinds=klist,
                               reranker=_gate_external(ctx, reranker),
                               synonym_groups=syn_groups, tags=tags)
        if results:
            try:
                store.record_usage(conn, [r["doc_id"] for r in results], "search")
            except sqlite3.Error:
                pass
        return results
    finally:
        conn.close()


def _check_note_path(path: str) -> str:
    p = str(path).replace("\\", "/").lstrip("/")
    if not p.lower().endswith(".md"):
        p += ".md"
    parts = p.split("/")
    if any(x.startswith(".") for x in parts):
        raise PathTraversalError("Gizli/dahili yollara erişim yok.")
    return p


def _doc_project(doc_id: str, meta: dict) -> str | None:
    parts = doc_id.split("/")
    if len(parts) >= 3 and parts[0] == "projects":
        return parts[1]
    p = meta.get("project")
    return p if isinstance(p, str) and p else None


def _assert_access(doc_id: str, meta: dict, project: str | None) -> None:
    """Proje kapsaminda baska projenin notuna ve (tum projelerin kartlarini tasiyan) arsive erisim yok."""
    if not project:
        return
    if doc_id.startswith("archive/"):
        raise VaultError("Arşiv notları proje kapsamında okunamaz/değiştirilemez (kasa kapsamı gerekir).")
    owner = _doc_project(doc_id, meta)
    if owner and owner != project:
        raise VaultError(f"Bu not başka bir projeye ait ({owner}); erişim reddedildi.")


def _match_sections(sections: list[dict], heading: str) -> list[dict]:
    """heading_path eslesmesi: ham tam eslesme -> bosluk normal -> Turkce katlanmis -> tekil yaprak."""
    raw_q = heading.strip()
    if not raw_q:
        return []
    exact_raw = [s for s in sections if s["heading"] == raw_q]
    if exact_raw:
        return exact_raw
    norm_q = " ".join(raw_q.split())
    exact_norm = [s for s in sections if " ".join(s["heading"].split()) == norm_q]
    if exact_norm:
        return exact_norm
    fq = fold_tr(norm_q)
    folded = [s for s in sections if fold_tr(" ".join(s["heading"].split())) == fq]
    if folded:
        return folded
    leaf_hits = [s for s in sections if fold_tr(" ".join(s["heading"].split(" > ")[-1].split())) == fq]
    unique_paths = {" ".join(s["heading"].split()) for s in leaf_hits}
    if len(unique_paths) == 1:
        return leaf_hits
    return []


def _format_section_result(
    doc_id: str,
    full_sha: str,
    meta: dict,
    matched: list[dict],
    include_frontmatter: bool = True,
) -> dict:
    ranges = [[s["start_line"], s["end_line"]] for s in matched]
    out: dict = {
        "path": doc_id,
        "sha256": full_sha,
        "partial": True,
        "heading": matched[0]["heading"],
        "ranges": ranges,
        "section": "\n\n".join(s["text"] for s in matched if s["text"]),
    }
    if include_frontmatter:
        out["frontmatter"] = meta
    if len(matched) == 1:
        out["start_line"] = matched[0]["start_line"]
        out["end_line"] = matched[0]["end_line"]
    else:
        out["sections"] = [
            {"start_line": s["start_line"], "end_line": s["end_line"], "text": s["text"]}
            for s in matched
        ]
    return out


def _record_read_hit(root: Path, state_dir, doc_id: str) -> None:
    """Basarili memory_read cagrisini kasa disindaki state_dir/index.sqlite3 doc_usage tablosuna isler."""
    try:
        ctx = _ctx(root, state_dir)
        conn = store.connect(ctx.state_dir)
        try:
            store.record_usage(conn, [doc_id], "read")
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, OSError):
        pass


def read_note(
    vault_root,
    path: str,
    project: str | None = None,
    state_dir=None,
    heading: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict:
    """Not okur; heading (heading_path) veya satir araligi ile kismi okuma destekler.

    Proje kapsaminda arsiv notu yalniz heading ile ve yalniz o projeye ait bolumler icin okunabilir;
    tam okuma ve satir araligi reddedilir. Kismi okumada tam dosyanin sha256'si doner, tam content/body donmez.
    """
    has_heading = heading is not None and bool(str(heading).strip())
    has_lines = start_line is not None or end_line is not None
    if has_heading and has_lines:
        raise VaultError("heading ile satır aralığı birlikte verilemez.")
    if start_line is not None and (isinstance(start_line, bool) or int(start_line) < 1):
        raise VaultError("start_line >= 1 tamsayı olmalı.")
    if end_line is not None and (isinstance(end_line, bool) or int(end_line) < 1):
        raise VaultError("end_line >= 1 tamsayı olmalı.")
    if start_line is not None and end_line is not None and int(end_line) < int(start_line):
        raise VaultError("end_line, start_line değerinden küçük olamaz.")

    root = Path(os.path.abspath(str(vault_root)))
    doc_id = _check_note_path(path)
    full = Path(_fs_path(resolve_in_vault(root, doc_id)))
    if not full.is_file():
        raise VaultError(f"Not bulunamadı: {doc_id}")
    raw = full.read_bytes()
    full_sha = sha256_bytes(raw)
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    meta, body = parse_markdown(text)
    first_h1 = next((ln.lstrip("#").strip() for ln in body.splitlines() if ln.startswith("# ")), "")
    title = str(meta.get("title") or first_h1 or full.stem)
    is_archive = doc_id.startswith("archive/")

    if is_archive and project:
        if not has_heading:
            raise VaultError(
                "Proje kapsamında arşiv notu yalnız heading (bölüm) ile okunabilir; "
                "tam okuma ve satır aralığı reddedilir."
            )
        all_secs = store.extract_sections(text, is_archive=True, title=title)
        allowed = [s for s in all_secs if s["project"] == project]
        matched = _match_sections(allowed, str(heading))
        if not matched:
            avail = list(dict.fromkeys(s["heading"] for s in allowed))
            hint = (", erişilebilir başlıklar: " + ", ".join(avail[:12])) if avail else " (bu projeye ait bölüm yok)"
            raise VaultError(f"Arşiv bölümü bulunamadı veya erişim yok: {heading!r}{hint}")
        _record_read_hit(root, state_dir, doc_id)
        return _format_section_result(doc_id, full_sha, meta, matched, include_frontmatter=False)

    _assert_access(doc_id, meta, project)
    if not has_heading and not has_lines:
        _record_read_hit(root, state_dir, doc_id)
        return {"path": doc_id, "sha256": full_sha, "frontmatter": meta, "body": body, "content": text}

    if has_heading:
        all_secs = store.extract_sections(text, is_archive=is_archive, title=title)
        matched = _match_sections(all_secs, str(heading))
        if (
            not matched
            and not is_archive
            and len(all_secs) == 1
            and title
            and fold_tr(" ".join(str(heading).split())) == fold_tr(" ".join(title.split()))
        ):
            matched = all_secs
        if not matched:
            avail = list(dict.fromkeys(s["heading"] for s in all_secs))
            hint = (", mevcut başlıklar: " + ", ".join(avail[:12])) if avail else ""
            raise VaultError(f"Bölüm bulunamadı: {heading!r}{hint}")
        _record_read_hit(root, state_dir, doc_id)
        return _format_section_result(doc_id, full_sha, meta, matched)

    all_lines = text.splitlines()
    total = len(all_lines)
    if total == 0:
        raise VaultError("Dosya boş; satır aralığı okunamaz.")
    s_ln = int(start_line) if start_line is not None else 1
    e_ln = min(total, int(end_line)) if end_line is not None else total
    if s_ln > total:
        raise VaultError(f"start_line ({s_ln}) dosya satır sayısını ({total}) aşıyor.")
    _record_read_hit(root, state_dir, doc_id)
    return {
        "path": doc_id,
        "sha256": full_sha,
        "frontmatter": meta,
        "partial": True,
        "start_line": s_ln,
        "end_line": e_ln,
        "ranges": [[s_ln, e_ln]],
        "total_lines": total,
        "section": "\n".join(all_lines[s_ln - 1 : e_ln]),
    }


# ---------------------------------------------------------------- bootstrap

_POINTER_RE = re.compile(r"^\s*- \[kapsam: ([^\]]+)\]")
_RULE_LINE_RE = re.compile(
    r"^\s*-\s+\*\*\[[^\]]*\]\*\*\s+(?:\{tags:\s*([^}]*)\}\s+)?(.*?)(?:\s+\*\(Gerekçe:.*\)\*)?\s*$"
)


def _build_legacy_tag_map(all_projects: list[dict], rule_tags_list: list[set[str]]) -> tuple[dict[str, str | None], set[str]]:
    """32 karakter sinirinda kesilmis eski etiketleri yalniz tekil bir 33-63 kr hedef varsa eslestirir."""
    exact_slugs = {p["slug"] for p in all_projects if p.get("slug")}
    long_tags: set[str] = {s for s in exact_slugs if len(s) > 32}
    for p in all_projects:
        for t in p.get("tags") or ():
            if t:
                nt = slugify(t, 63)
                if len(nt) > 32:
                    long_tags.add(nt)
    for rset in rule_tags_list:
        for nt in rset:
            if len(nt) > 32:
                long_tags.add(nt)
    legacy_map: dict[str, str | None] = {}
    for full in long_tags:
        trunc = slugify(full, 32)
        if trunc in legacy_map and legacy_map[trunc] != full:
            legacy_map[trunc] = None
        else:
            legacy_map[trunc] = full
    return legacy_map, exact_slugs


def _expand_tag_set(tags: set[str], legacy_map: dict[str, str | None], exact_slugs: set[str]) -> set[str]:
    expanded = set(tags)
    for t in tags:
        if t not in exact_slugs:
            full = legacy_map.get(t)
            if full:
                expanded.add(full)
    return expanded


def _split_harness_tags(tags: set[str]) -> tuple[set[str], set[str]]:
    """Etiket kumesini harness-* (rol/istemci) ve diger konu/proje etiketleri olarak ayirir."""
    harness_tags = {t for t in tags if t.startswith("harness-") and len(t) > len("harness-")}
    topic_tags = tags - harness_tags
    return harness_tags, topic_tags


def _caller_harness_tags(harness: str | None) -> set[str] | None:
    """Cagiranin harness adini {harness-<tam-ad>, harness-<aile>} kumesine cevirir (yoksa/mcp ise None)."""
    if not harness or not str(harness).strip():
        return None
    h = slugify(str(harness).strip(), 55)
    if not h or h == "mcp":
        return None
    fam = slugify(harness_mod.harness_family(h), 55)
    return {f"harness-{h}", f"harness-{fam}"}


def _filter_global_rules(grules: str, root: Path, slug: str | None,
                         harness: str | None = None, tags: list[str] | None = None) -> str:
    if slug is None and not harness and tags is None:
        return grules
    all_projects = config.load_projects(root)
    proj_info = next((p for p in all_projects if p.get("slug") == slug), None) or {} if slug else {}
    raw_proj_tags = ({slugify(t, 63) for t in (proj_info.get("tags") or []) if t} | {slug}) if slug else set()
    caller_tags = set(_normalize_tags(tags)) if tags is not None else set()
    caller_h_tags = _caller_harness_tags(harness)
    lines = grules.split("\n")
    parsed_rule_tags: list[set[str] | None] = []
    for ln in lines:
        rm = _RULE_LINE_RE.match(ln)
        if rm and rm.group(1):
            parsed_rule_tags.append({slugify(x.strip(), 63) for x in rm.group(1).split(",") if x.strip()})
        else:
            parsed_rule_tags.append(None)
    legacy_map, exact_slugs = _build_legacy_tag_map(
        all_projects, [rt for rt in parsed_rule_tags if rt]
    )
    proj_tags = _expand_tag_set(raw_proj_tags | caller_tags, legacy_map, exact_slugs)
    kept: list[str] = []
    hidden_rules = 0
    for ln, rtags_raw in zip(lines, parsed_rule_tags):
        pm = _POINTER_RE.match(ln)
        if pm:
            if slug is None or pm.group(1).strip() == slug:
                kept.append(ln)
            continue
        if rtags_raw is not None:
            rtags = _expand_tag_set(rtags_raw, legacy_map, exact_slugs)
            htags, ttags = _split_harness_tags(rtags)
            if htags and caller_h_tags is not None and not (htags & caller_h_tags):
                hidden_rules += 1
                continue
            if slug is not None and ttags and not (ttags & proj_tags):
                hidden_rules += 1
                continue
        kept.append(ln)
    out = "\n".join(kept).strip()
    if hidden_rules > 0:
        notice = (
            f'- _({hidden_rules} etiketli genel kural bu projeyle eşleşmediği için gizlendi; '
            f'tamamı için `memory_read("Kurallar.md")`)_'
        )
        out = (out + "\n" + notice).strip() if out else notice
    return out


def _filter_project_rules(prules: str, slug: str,
                          harness: str | None = None, tags: list[str] | None = None) -> str:
    """Proje kurallarini harness:* etiketi ve (acikca verilmisse) oturum tags listesiyle filtreler.

    tags=None iken konu etiketleri (or. {tags: docker, qa}) sessizce gizlenmez; yalniz
    harness:<ad> etiketli kurallar baska bir istemci/aileye gizlenir.
    """
    caller_h_tags = _caller_harness_tags(harness)
    if caller_h_tags is None and tags is None:
        return prules
    caller_tags = set(_normalize_tags(tags)) if tags is not None else None
    lines = prules.split("\n")
    kept: list[str] = []
    hidden_rules = 0
    for ln in lines:
        rm = _RULE_LINE_RE.match(ln)
        if rm and rm.group(1):
            rtags = {slugify(x.strip(), 63) for x in rm.group(1).split(",") if x.strip()}
            htags, ttags = _split_harness_tags(rtags)
            if htags and caller_h_tags is not None and not (htags & caller_h_tags):
                hidden_rules += 1
                continue
            if caller_tags is not None and ttags and not (ttags & caller_tags):
                hidden_rules += 1
                continue
        kept.append(ln)
    out = "\n".join(kept).strip()
    if hidden_rules > 0:
        notice = (
            f'- _({hidden_rules} etiketli proje kuralı bu bağlamla eşleşmediği için gizlendi; '
            f'tamamı için `memory_read("projects/{slug}/Kurallar.md")`)_'
        )
        out = (out + "\n" + notice).strip() if out else notice
    return out


def _strip_session_open_threads(last: str) -> str:
    """Bootstrap'ta ustte Acik-Konular bolumu zaten varken Son-Oturum kartlarindaki tekrarlanan
    '**Açık konular:**' bloklarini yalniz cikti icin cikarir (diskteki dosyaya dokunmaz).
    """
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    skipping_bullets = False
    for ln in last.split("\n"):
        stripped = ln.strip()
        fm = re.match(r"^(`{3,}|~{3,})", stripped)
        if fm:
            ch = fm.group(1)[0]
            flen = len(fm.group(1))
            if not in_fence:
                in_fence, fence_char, fence_len = True, ch, flen
                skipping_bullets = False
            elif ch == fence_char and flen >= fence_len and stripped == ch * len(stripped):
                in_fence = False
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue
        if stripped.startswith("**Açık konular:**"):
            skipping_bullets = True
            # onceki bos satiri cift bosluk birakmamak icin koru/temizle
            continue
        if skipping_bullets:
            if stripped.startswith("- ") or stripped.startswith("* "):
                continue
            skipping_bullets = False
            if not stripped and out and not out[-1].strip():
                continue
        out.append(ln)
    return "\n".join(out).strip()


def _read_if_exists(root: Path, doc_id: str) -> str | None:
    try:
        full = Path(_fs_path(resolve_in_vault(root, doc_id)))
        if full.is_file():
            return parse_markdown(full.read_text(encoding="utf-8", errors="replace"))[1].strip()
    except (OSError, PathTraversalError):
        pass
    return None


def _trim_tail(text: str, limit: int, min_keep: int | None = None, hint: str | None = None) -> str:
    if len(text) <= limit:
        return text
    cap = max(0, limit)
    cut = text[:cap]
    floor = min(len(text), min_keep) if min_keep is not None else (cap // 2)
    nl = cut.rfind("\n")
    if nl >= floor and nl > 0:
        cut = cut[:nl]
    trimmed = cut.rstrip()
    if min_keep is not None and len(trimmed) < floor:
        # rstrip veya erken kesme tabanin altina indirdiyse tam min_keep/cap koru
        later_nl = text.find("\n", floor, cap)
        cut = text[:later_nl] if later_nl != -1 else text[: max(cap, floor)]
        trimmed = cut.rstrip("\n")
        if len(trimmed) < floor:
            trimmed = text[:floor]
    suffix = hint or "…(kısaltıldı; tamamı için memory_read kullan)"
    return trimmed + "\n" + suffix


_KIND_LABELS = {
    "decision": "karar",
    "rule": "kural",
    "knowledge": "bilgi",
    "note": "not",
    "overview": "genel bakış",
}
MAP_HINT_LIMIT = 8
MAP_TOPIC_GROUPS = 10


def _doc_tags_from_frontmatter(raw_json: str | None) -> list[str]:
    if not raw_json:
        return []
    try:
        fm = json.loads(raw_json)
    except ValueError:
        return []
    raw = fm.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for t in raw:
        if not isinstance(t, str):
            continue
        s = t.strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _format_memory_read(doc_id: str, heading: str | None = None) -> str:
    q_doc = json.dumps(doc_id, ensure_ascii=False)
    if heading:
        q_head = json.dumps(heading, ensure_ascii=False)
        return f"memory_read({q_doc}, heading={q_head})"
    return f"memory_read({q_doc})"


def _compact_threads_for_map(threads_body: str, slug: str) -> str:
    """Harita modunda tum acik konu basliklarini korur; uzun serbest metni isaretciye indirger."""
    _h1, free_text, items = _split_threads_body(threads_body, f"# {slug} — Açık Konular")
    parts: list[str] = []
    if items:
        parts.append("\n".join(f"- [ ] {it.text} <!-- t:{it.id} h:{it.owner} -->" for it in items))
    ft = free_text.strip()
    if ft:
        doc_call = _format_memory_read(f"projects/{slug}/Acik-Konular.md")
        if len(ft) <= 220:
            parts.append(ft)
        else:
            sub_heads = [ln.lstrip("# ").strip() for ln in ft.split("\n") if ln.lstrip().startswith("##")]
            if sub_heads:
                parts.append(f"Serbest not başlıkları: {', '.join(sub_heads[:6])} (`{doc_call}` ile aç)")
            else:
                parts.append(f"Serbest notlar mevcut (`{doc_call}` ile aç)")
    return "\n\n".join(parts) if parts else "(açık konu yok)"


def _compact_session_for_map(last_display: str, slug: str) -> tuple[str, str | None]:
    """Harita modunda en son oturum kartini tam tutar, onceki kartlari tek satirlik dizine indirir."""
    _header, cards = _split_cards(last_display)
    if not cards:
        return last_display.strip(), None
    latest_head = cards[0].split("\n", 1)[0].lstrip("# ").strip() or None
    out = [cards[0].strip()]
    if len(cards) > 1:
        older_heads = [c.split("\n", 1)[0].lstrip("# ").strip() for c in cards[1:]]
        q_doc = json.dumps(f"projects/{slug}/Son-Oturum.md", ensure_ascii=False)
        out.append(
            f"Önceki oturumlar (`memory_read({q_doc}, heading=...)` ile aç): "
            + "; ".join(older_heads)
        )
    return "\n\n".join(out), latest_head


def _build_map_hint_entries(
    conn,
    slug: str | None,
    task_hint: str,
    skip: set[str],
    ctx: _Ctx,
    reranker,
    syn_groups,
) -> list[dict]:
    """Gorev ipucu varken: ilgili en fazla 8 kaynak (baslik + etiketler + memory_read hedefi)."""
    entries: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for r in search_vault(
        conn, task_hint, project=slug, limit=14,
        kinds=["decision", "rule", "knowledge", "note", "overview"],
        reranker=_gate_external(ctx, reranker),
        synonym_groups=syn_groups,
    ):
        doc_id = r["doc_id"]
        if doc_id in skip:
            continue
        hp = (r.get("heading_path") or "").strip()
        key = (doc_id, hp)
        if key in seen:
            continue
        seen.add(key)
        row = conn.execute("SELECT frontmatter_json FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        tags = _doc_tags_from_frontmatter(row["frontmatter_json"] if row else None)
        entries.append({
            "doc_id": doc_id,
            "title": r["title"],
            "kind": r["kind"],
            "heading_path": hp,
            "tags": tags,
            "score": r.get("score"),
            "shared": bool(slug and doc_id.startswith("knowledge/")),
        })
        if len(entries) >= MAP_HINT_LIMIT:
            break
    return entries


def _build_topic_index(conn, slug: str | None, skip: set[str]) -> dict:
    """Gorev ipucu yokken: memory_search(tags=[...]) ile birebir ayni belge secimini kullanan konu dizini."""
    doc_where, doc_params = searchable_doc_where(project=slug)
    rows = conn.execute(
        "SELECT d.doc_id, d.title, d.kind, d.project, d.frontmatter_json FROM documents d "
        "WHERE " + (" AND ".join(doc_where) or "1=1") + " "
        "ORDER BY COALESCE(d.updated_at, d.created_at, '') DESC, d.doc_id ASC",
        doc_params,
    ).fetchall()

    total_docs = 0
    proj_docs = 0
    shared_docs = 0
    tag_counts: dict[str, int] = {}
    untagged = 0
    untagged_samples: list[dict] = []
    for row in rows:
        doc_id = row["doc_id"]
        tags = _doc_tags_from_frontmatter(row["frontmatter_json"])
        if tags:
            # Etiketli her aranabilir belge sayilir -> memory_search(tags=[t]) ile birebir esitlik
            for t in tags:
                tag_counts[t] = tag_counts.get(t, 0) + 1
            total_docs += 1
            if slug and row["project"] is None:
                shared_docs += 1
            else:
                proj_docs += 1
        elif doc_id not in skip and row["kind"] not in ("receipt", "threads", "session"):
            total_docs += 1
            if slug and row["project"] is None:
                shared_docs += 1
            else:
                proj_docs += 1
            untagged += 1
            if len(untagged_samples) < 2:
                untagged_samples.append({"doc_id": doc_id, "title": row["title"]})

    ranked = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = ranked[:MAP_TOPIC_GROUPS]
    extra_tags = len(ranked) - len(top)
    return {
        "total_docs": total_docs,
        "project_docs": proj_docs,
        "shared_docs": shared_docs,
        "groups": [{"tag": t, "count": c} for t, c in top],
        "untagged": untagged,
        "untagged_samples": untagged_samples,
        "extra_tags": extra_tags,
    }


def _render_map_hint_fit(entries: list[dict], remaining: int) -> tuple[str, list[str]]:
    """Harita satirlarini butun olarak remaining butceye sigdirir; yalniz tam gosterilen doc_id'leri dondurur."""
    if not entries:
        return "(bu kapsamda haritalanacak ek not yok; gerekirse memory_search kullan)", []
    footer = (
        "\n> Not: Harita satırları yalnız işaretçidir; ayrıntı gerektiğinde ilgili bölümü "
        "`memory_read` ile, diğer konular için `memory_search` ile aç."
    )
    lines: list[str] = []
    shown_ids: list[str] = []
    used = 0
    for e in entries:
        label = _KIND_LABELS.get(e["kind"], e["kind"])
        if e.get("shared"):
            label += ", ortak"
        tags = e.get("tags") or []
        tag_part = f" [{', '.join(tags[:5])}]" if tags else ""
        target = _format_memory_read(e["doc_id"], e.get("heading_path") or None)
        line = f"- **{e['title']}** ({label}){tag_part} → `{target}`"
        add_len = len(line) + (1 if lines else 0)
        if used + add_len + len(footer) > remaining:
            continue
        lines.append(line)
        used += add_len
        if e["doc_id"] not in shown_ids:
            shown_ids.append(e["doc_id"])
    if not lines:
        return "(bütçe nedeniyle harita atlandı; memory_search ile ara)", []
    return "\n".join(lines) + footer, shown_ids


def _render_topic_index_fit(topic_index: dict, remaining: int, slug: str | None) -> str:
    """Etiket gruplu konu dizinini butun satirlar halinde remaining butceye sigdirir."""
    total = topic_index["total_docs"]
    if total == 0:
        return "(bu kapsamda haritalanacak ek not yok; gerekirse memory_search kullan)"
    if slug:
        summary = (
            f"Kapsamda toplam **{total}** aranabilir not "
            f"({topic_index['project_docs']} proje, {topic_index['shared_docs']} ortak)."
        )
    else:
        summary = f"Kasada toplam **{total}** aranabilir not."
    footer_extra = (
        f" (+{topic_index['extra_tags']} diğer etiket)" if topic_index["extra_tags"] > 0 else ""
    )
    footer = f"\n> İlgili konuyu açmak için `memory_search` kullan{footer_extra}."
    if len(summary) + len(footer) > remaining:
        return "(bütçe nedeniyle harita atlandı; memory_search ile ara)"
    lines = [summary]
    used = len(summary)
    for g in topic_index["groups"]:
        q_tag = json.dumps(g["tag"], ensure_ascii=False)
        line = f"- **{g['tag']}** ({g['count']} not) → `memory_search(tags=[{q_tag}])`"
        if used + 1 + len(line) + len(footer) > remaining:
            break
        lines.append(line)
        used += 1 + len(line)
    if topic_index["untagged"] > 0:
        samples = topic_index.get("untagged_samples") or []
        calls = ", ".join(f"`{_format_memory_read(u['doc_id'])}`" for u in samples)
        rem_untagged = topic_index["untagged"] - len(samples)
        more = f" (+{rem_untagged} not)" if rem_untagged > 0 else ""
        line = f"- **etiketsiz** ({topic_index['untagged']} not) → {calls}{more}"
        if used + 1 + len(line) + len(footer) <= remaining:
            lines.append(line)
    return "\n".join(lines) + footer


def bootstrap_context(vault_root, state_dir=None, cwd=None, project: str | None = None,
                      task_hint: str | None = None, budget_chars: int | None = None, reranker=None,
                      harness: str | None = None, tags: list[str] | None = None,
                      mode: str | None = None) -> dict:
    root = Path(os.path.abspath(str(vault_root)))
    scope = resolve_scope(root, cwd=cwd, project=project)
    if scope["status"] != "ok":
        return scope
    slug = scope["project"]
    budget_chars = config.resolve_bootstrap_budget(root, project=slug, override=budget_chars)
    mode = config.resolve_bootstrap_mode(root, project=slug, override=mode)
    ctx = _ctx(root, state_dir)
    conn = store.connect(ctx.state_dir)
    try:
        store.sync_vault(conn, ctx.vault_root)
        core = _read_if_exists(root, "Core.md") or ""
        grules = _filter_global_rules(_read_if_exists(root, "Kurallar.md") or "", root, slug,
                                      harness=harness, tags=tags)
        raw_prules = _read_if_exists(root, f"projects/{slug}/Kurallar.md") if slug else None
        prules = (
            _filter_project_rules(raw_prules, slug, harness=harness, tags=tags)
            if (slug and raw_prules is not None)
            else raw_prules
        )
        threads = _read_if_exists(root, f"projects/{slug}/Acik-Konular.md") if slug else None
        last = _read_if_exists(root, f"projects/{slug}/Son-Oturum.md") if slug else None
        sources = ["Core.md", "Kurallar.md"]
        skip = {"Core.md", "Kurallar.md"}
        if slug:
            skip |= {f"projects/{slug}/{n}" for n in ("Kurallar.md", "Acik-Konular.md", "Son-Oturum.md")}
        syn_groups = config.load_synonyms(ctx.vault_root)
        relevant: list[dict] = []
        map_entries: list[dict] = []
        topic_index: dict | None = None
        has_hint = bool(task_hint and task_hint.strip())
        if mode == "map":
            if has_hint:
                map_entries = _build_map_hint_entries(conn, slug, task_hint, skip, ctx, reranker, syn_groups)
                relevant = [
                    {
                        "doc_id": e["doc_id"],
                        "title": e["title"],
                        "kind": e["kind"],
                        "heading_path": e["heading_path"],
                        "tags": e["tags"],
                        "score": e["score"],
                    }
                    for e in map_entries
                ]
            else:
                topic_index = _build_topic_index(conn, slug, skip)
        elif has_hint:
            for r in search_vault(conn, task_hint, project=slug, limit=10,
                                  kinds=["decision", "rule", "knowledge", "note", "overview"],
                                  reranker=_gate_external(ctx, reranker),
                                  synonym_groups=syn_groups):
                if r["doc_id"] in skip:
                    continue
                relevant.append({k: r[k] for k in ("doc_id", "title", "kind", "heading_path", "snippet", "score")})
                if len(relevant) >= 4:
                    break

        mandatory = ["# Hafıza bağlamı" + (f" — {scope['name']} ({slug})" if slug else " — genel")]
        if core:
            mandatory.append("## Core\n\n" + core)
        if grules:
            mandatory.append("## Genel kurallar\n\n" + grules)
        if prules is not None:
            mandatory.append(f"## Proje kuralları ({slug})\n\n" + (prules or "(kural yok)"))
            sources.append(f"projects/{slug}/Kurallar.md")
        text = "\n\n".join(mandatory)
        if len(text) > budget_chars:
            text += (
                f"\n\n> Not: Zorunlu kurallar ({len(text)} karakter) {budget_chars} karakterlik bütçeyi aştı; "
                "açık konular ve son oturum taban payla eklendi."
            )
        handoff: list[tuple[str, str, str | None]] = []
        if threads is not None:
            if mode == "map":
                threads_out = _compact_threads_for_map(threads, slug)
                t_hint = f"…(kısaltıldı; tamamı için {_format_memory_read(f'projects/{slug}/Acik-Konular.md')} kullan)"
            else:
                threads_out = threads
                t_hint = None
            handoff.append((f"## Açık konular ({slug})", threads_out, t_hint))
            sources.append(f"projects/{slug}/Acik-Konular.md")
        last_display = _strip_session_open_threads(last) if (last is not None and threads is not None) else last
        if last_display is not None and last_display.strip():
            if mode == "map":
                last_out, latest_head = _compact_session_for_map(last_display, slug)
                l_hint = (
                    f"…(kısaltıldı; tamamı için "
                    f"{_format_memory_read(f'projects/{slug}/Son-Oturum.md', latest_head)} kullan)"
                )
            else:
                last_out = last_display
                l_hint = None
            handoff.append((f"## Son oturum ({slug})", last_out, l_hint))
            sources.append(f"projects/{slug}/Son-Oturum.md")
        for idx, (heading, content, trim_hint) in enumerate(handoff):
            remaining = budget_chars - len(text) - len(heading) - 4
            handoff_left = len(handoff) - idx
            share = max(MIN_HANDOFF_CHARS, remaining // handoff_left)
            limit = max(MIN_HANDOFF_CHARS, min(remaining, share))
            text += f"\n\n{heading}\n\n" + _trim_tail(content, limit, min_keep=MIN_HANDOFF_CHARS, hint=trim_hint)

        shown_relevant_ids: list[str] = []
        if mode == "map":
            heading = (
                "## Bilgi haritası (görev ipucu — ne zaman aç → hangi bölüm)"
                if has_hint
                else "## Bilgi haritası (konu dizini)"
            )
            remaining = budget_chars - len(text) - len(heading) - 4
            if remaining < 120:
                text += f"\n\n{heading}\n\n(bütçe nedeniyle harita atlandı; memory_search ile ara)"
            elif has_hint:
                shown_map, shown_relevant_ids = _render_map_hint_fit(map_entries, remaining)
                sources.extend(doc_id for doc_id in shown_relevant_ids if doc_id not in sources)
                text += f"\n\n{heading}\n\n" + shown_map
            else:
                text += f"\n\n{heading}\n\n" + _render_topic_index_fit(topic_index, remaining, slug)
        elif relevant:
            rel = "\n\n".join(f"- **{r['title']}** (`{r['doc_id']}`)\n  {r['snippet']}" for r in relevant)
            heading = "## İlgili notlar (görev ipucu)"
            sources.extend(r["doc_id"] for r in relevant)
            remaining = budget_chars - len(text) - len(heading) - 4
            if remaining < 120:
                text += f"\n\n{heading}\n\n(bütçe nedeniyle atlandı; memory_search ile ara)"
            else:
                shown_rel = _trim_tail(rel, remaining)
                text += f"\n\n{heading}\n\n" + shown_rel
                shown_relevant_ids = [r["doc_id"] for r in relevant if f"`{r['doc_id']}`" in shown_rel]

        hit_ids: list[str] = []
        if core:
            hit_ids.append("Core.md")
        if grules:
            hit_ids.append("Kurallar.md")
        if slug:
            if prules is not None:
                hit_ids.append(f"projects/{slug}/Kurallar.md")
            if threads is not None:
                hit_ids.append(f"projects/{slug}/Acik-Konular.md")
            if last_display is not None and last_display.strip():
                hit_ids.append(f"projects/{slug}/Son-Oturum.md")
        hit_ids.extend(shown_relevant_ids)
        if hit_ids:
            try:
                store.record_usage(conn, hit_ids, "bootstrap")
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    out = {
        "status": "ok",
        "project": slug,
        "project_name": scope["name"],
        "mode": mode,
        "core": core,
        "global_rules": grules,
        "project_rules": prules,
        "open_threads": threads,
        "last_session": last_display,
        "relevant": relevant,
        "sources": sources,
        "budget_chars": budget_chars,
        "text": text,
    }
    if mode == "map":
        out["map_items"] = map_entries
        if topic_index is not None:
            out["topic_index"] = topic_index
    return out


# ---------------------------------------------------------------- karar (ADR)


def _field(body: str, label: str) -> str:
    m = re.search(rf"^\*\*{re.escape(label)}:\*\*[ \t]*(.*)$", body, re.M)
    return m.group(1).strip() if m else ""


def _resolve_ref(sess: _Session, ref: str, folder: str) -> str:
    """supersedes hedefi YALNIZ aktif kapsamin karar klasorundeki bir ADR olabilir."""
    r = ref.strip()
    m = re.match(r"^\[\[([^\]|#]+)", r)
    if m:
        r = m.group(1)
    r = r.replace("\\", "/").strip()
    if not r.lower().endswith(".md"):
        r += ".md"
    if "/" not in r:
        r = f"{folder}/{r}"
    r = posixpath.normpath(r)
    if not r.startswith(folder + "/") or r.count("/") != folder.count("/") + 1:
        raise VaultError(f"supersedes hedefi '{folder}/' altındaki bir karar notu olmalı: {ref}")
    if not sess.exists(r):
        raise VaultError(f"supersedes hedefi bulunamadı: {ref}")
    return r


def _find_duplicate_decision(sess: _Session, slug: str | None, title: str, decision: str) -> dict | None:
    rows = sess.conn.execute(
        "SELECT doc_id, title FROM documents WHERE kind='decision' AND status='active' AND project IS ? "
        "AND doc_id NOT IN (SELECT older_doc_id FROM supersedes)",
        (slug,),
    ).fetchall()
    ft = fold_tr(title)
    fd = fold_tr(decision)[:300]
    for r in rows:
        same_title = difflib.SequenceMatcher(None, ft, fold_tr(r["title"])).ratio() >= 0.9
        other = ""
        try:
            other = _field(sess.read(r["doc_id"]), "Karar")
        except OSError:
            pass
        same_dec = bool(other) and difflib.SequenceMatcher(None, fd, fold_tr(other)[:300]).ratio() >= 0.9
        if same_title or same_dec:
            return {
                "status": "duplicate_warning",
                "existing": r["doc_id"],
                "message": "Benzer aktif karar zaten var. Yerine geçiyorsa supersedes ver; "
                           "yine de yazmak için force=true kullan.",
            }
    return None


def _collect_advisor_inputs(sess: _Session, slug: str | None, title: str, decision: str,
                            context: str, alternatives: str, rationale: str,
                            skip_ids: set[str]) -> tuple[dict, list[dict]] | None:
    vault_root = sess.ctx.vault_root
    proposal = {"project": slug, "title": title, "decision": decision, "context": context,
                "alternatives": alternatives, "rationale": rationale}
    if any(dlp.scan(v, vault_root) for v in proposal.values() if isinstance(v, str) and v):
        return None
    rows = sess.conn.execute(
        "SELECT doc_id, title FROM documents WHERE kind='decision' AND status='active' AND project IS ? "
        "AND doc_id NOT IN (SELECT older_doc_id FROM supersedes) ORDER BY updated_at DESC LIMIT ?",
        (slug, ADVISOR_PRIOR_LIMIT),
    ).fetchall()
    priors: list[dict] = []
    for r in rows:
        if r["doc_id"] in skip_ids:
            continue
        try:
            body = sess.read(r["doc_id"])
        except OSError:
            continue
        prior = {"doc_id": r["doc_id"], "title": r["title"], "decision": _field(body, "Karar"),
                 "rationale": _field(body, "Gerekçe")}
        if any(dlp.scan(v, vault_root) for v in (prior["title"], prior["decision"], prior["rationale"]) if v):
            continue
        priors.append(prior)
    return proposal, priors


def _run_advisor(advisor: DecisionAdvisor, proposal: dict, priors: list[dict]) -> dict | None:
    try:
        adv = advisor.assess_decision(proposal, priors)
    except Exception:  # noqa: BLE001 - harici danisman hatasi karar kaydini asla engellememeli
        return None
    if isinstance(adv, dict) and isinstance(adv.get("warnings"), list) and adv["warnings"]:
        return {
            "status": "advisor_warning",
            "warnings": adv["warnings"],
            "existing": adv.get("existing"),
            "message": adv.get("message") or (
                "Danışman uyarısı: Karar taslağı mevcut bir kararla çelişiyor/örtüşüyor veya henüz "
                "kesinleşmemiş görünüyor. Eski kararın yerine geçiyorsa supersedes ver; "
                "yine de yazmak için force=true kullan."
            ),
        }
    return None


def _write_decision(sess: _Session, ctx: _Ctx, slug: str | None, folder: str, now: datetime,
                    title: str, decision: str, context: str, alternatives: str, rationale: str,
                    old_ids: list[str], sources_c: list[str], tags_c: list[str], cats: list[str]) -> dict:
    date = now.strftime("%Y-%m-%d")
    base = f"{folder}/{date}-{slugify(title)}"
    doc_id = base + ".md"
    n = 2
    while sess.exists(doc_id):
        doc_id = f"{base}-{n}.md"
        n += 1
    meta = {
        "title": title,
        "kind": "decision",
        "project": slug,
        "status": "active",
        "date": date,
        "created_at": _iso(now),
        "updated_at": _iso(now),
        "tags": tags_c,
        "supersedes": old_ids,
        "sources": sources_c,
    }
    lines = [f"# {title}", "", f"**Karar:** {decision}"]
    if context:
        lines.append(f"**Bağlam:** {context}")
    if alternatives:
        lines.append(f"**Alternatifler:** {alternatives}")
    if rationale:
        lines.append(f"**Gerekçe:** {rationale}")
    lines.append("**Durum:** geçerli")
    if sources_c:
        lines.append("**Kaynak:** " + ", ".join(sources_c))
    if slug:
        pname = (config.get_project(ctx.vault_root, slug) or {}).get("name", slug)
        hub_link = project_hub_doc_id(ctx.vault_root, slug, pname)[:-3]
        lines += ["", f"Proje: [[{hub_link}|{pname} genel bakış]]"]

    old_docs = [(old, *parse_markdown(sess.read(old))) for old in old_ids]
    with sess.transaction():
        sha = sess.write(doc_id, _meta_doc(meta, "\n".join(lines) + "\n"), "decide", {"supersedes": old_ids})

        for old, ometa, obody in old_docs:
            ometa = dict(ometa)
            ometa["status"] = "superseded"
            ometa["superseded_by"] = doc_id
            _touch(ometa, now)
            status_line = f"**Durum:** Yerine geçen: [[{doc_id[:-3]}|{title.replace('|', '/')}]]"
            if re.search(r"^\*\*Durum:\*\*.*$", obody, re.M):
                obody = re.sub(r"^\*\*Durum:\*\*.*$", lambda _m: status_line, obody, count=1, flags=re.M)
            else:
                obody = obody.rstrip("\n") + "\n\n" + status_line + "\n"
            sess.write(old, _meta_doc(ometa, obody), "supersede", {"by": doc_id})
        sess.sync()
        if slug:
            _refresh_hub(sess, slug)
            sess.sync()
    return _attach_session_meta(
        {"status": "created", "path": doc_id, "sha256": sha, "superseded": old_ids, "dlp_categories": cats},
        sess,
    )


def _check_not_already_superseded(sess: _Session, old_ids: list[str]) -> None:
    for old in old_ids:
        ometa, _ = parse_markdown(sess.read(old))
        if ometa.get("status") == "superseded":
            by = ometa.get("superseded_by") or "başka bir karar"
            raise VaultError(
                f"{old} zaten geçersiz kılınmış (yerine geçen: {by}). "
                "Güncel kararı supersedes olarak verin veya force=true kullanın."
            )


def record_decision(vault_root, project: str | None, title: str, decision: str, context: str = "",
                    alternatives: str = "", rationale: str = "", supersedes: list[str] | None = None,
                    sources: list[str] | None = None, tags: list[str] | None = None,
                    force: bool = False, state_dir=None, actor: str = "mem",
                    advisor: DecisionAdvisor | None = None,
                    session_id: str | None = None, harness: str | None = None) -> dict:
    if not (title or "").strip() or not (decision or "").strip():
        raise VaultError("title ve decision zorunlu.")
    raw_inputs = [title, decision, context, alternatives, rationale] + list(sources or []) + list(tags or [])
    n_src = len(sources or [])
    ctx = _ctx(vault_root, state_dir)
    slug = None if project in (None, "", "shared") else project
    if slug is not None and config.get_project(ctx.vault_root, slug) is None:
        raise VaultError(f"Bilinmeyen proje: {slug!r}")
    folder = f"projects/{slug}/kararlar" if slug else "knowledge/kararlar"
    now = _now()
    use_advisor = not force and advisor is not None and config.can_use_advisor(ctx.profile, ctx.dlp_mode)
    advisor_payload: tuple[dict, list[dict]] | None = None
    with _Session(ctx, actor, session_id=session_id, harness=harness, project=slug) as sess:
        values, cats = _shield_all(sess, raw_inputs)
        title_c, decision_c, context_c, alternatives_c, rationale_c = [v.strip() for v in values[:5]]
        sources_c = values[5 : 5 + n_src]
        tags_c = values[5 + n_src :]
        sess.sync()
        old_ids = [_resolve_ref(sess, s, folder) for s in (supersedes or [])]
        if not force:
            _check_not_already_superseded(sess, old_ids)
        if not force and not old_ids:
            dup = _find_duplicate_decision(sess, slug, title_c, decision_c)
            if dup is not None:
                return dup
        if use_advisor:
            advisor_payload = _collect_advisor_inputs(
                sess, slug, title_c, decision_c, context_c, alternatives_c, rationale_c, set(old_ids)
            )
        if not use_advisor or advisor_payload is None:
            return _write_decision(
                sess, ctx, slug, folder, now, title_c, decision_c, context_c, alternatives_c, rationale_c,
                old_ids, sources_c, tags_c, cats,
            )

    # Harici danisman cagrisi VaultLock disinda yapilir; ag gecikmesi diger ajanlari bloklamaz.
    warned = _run_advisor(advisor, advisor_payload[0], advisor_payload[1])  # type: ignore[arg-type]
    if warned is not None:
        return warned

    ctx = _ctx(vault_root, state_dir)
    with _Session(ctx, actor) as sess:
        values, cats = _shield_all(sess, raw_inputs)
        title_c, decision_c, context_c, alternatives_c, rationale_c = [v.strip() for v in values[:5]]
        sources_c = values[5 : 5 + n_src]
        tags_c = values[5 + n_src :]
        sess.sync()
        old_ids = [_resolve_ref(sess, s, folder) for s in (supersedes or [])]
        if not force:
            _check_not_already_superseded(sess, old_ids)
        if not force and not old_ids:
            dup = _find_duplicate_decision(sess, slug, title_c, decision_c)
            if dup is not None:
                return dup
        return _write_decision(
            sess, ctx, slug, folder, now, title_c, decision_c, context_c, alternatives_c, rationale_c,
            old_ids, sources_c, tags_c, cats,
        )


# ---------------------------------------------------------------- kural


def _rule_text(line: str) -> str:
    m = _RULE_LINE_RE.match(line)
    return fold_tr(m.group(2)) if m else ""


_ARCHIVED_REMOVED_RE = re.compile(r"^- ~~(.+)~~ \*\(kaldırıldı:.*\)\*$")


def _find_rule_line_opt(lines: list[str], query_text: str) -> int | None:
    q = fold_tr(" ".join((query_text or "").split()))
    if not q:
        raise VaultError("Eşleştirilecek kural metni boş olamaz.")
    exact = [i for i, ln in enumerate(lines) if _rule_text(ln) == q]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise VaultError(f"Birden fazla kural eşleşti ({len(exact)}); daha belirgin metin verin.")
    if len(q) >= 10:
        sub = [i for i, ln in enumerate(lines) if _rule_text(ln) and q in _rule_text(ln)]
        if len(sub) == 1:
            return sub[0]
        if len(sub) > 1:
            raise VaultError(f"Birden fazla kural eşleşti ({len(sub)}); daha belirgin metin verin.")
    return None


def _find_rule_line(lines: list[str], query_text: str) -> int:
    idx = _find_rule_line_opt(lines, query_text)
    if idx is None:
        raise VaultError(f"Eşleşen kural bulunamadı: {query_text!r}")
    return idx


def _iter_archive_ids(sess: _Session, current_month: str) -> list[str]:
    found: list[str] = []
    adir = sess.ctx.vault_root / "archive"
    if adir.is_dir():
        for p in sorted(adir.glob("*.md"), reverse=True):
            rel = f"archive/{p.name}"
            if sess.exists(rel):
                found.append(rel)
    cur = f"archive/{current_month}.md"
    if cur not in found and sess.exists(cur):
        found.insert(0, cur)
    return found


def _find_archived_removed_rule(sess: _Session, doc_id: str, query_text: str, now: datetime) -> tuple[str, str] | None:
    q = fold_tr(" ".join((query_text or "").split()))
    if not q:
        return None
    marker = f"<!-- kurallar: {doc_id} -->"
    for arch_id in _iter_archive_ids(sess, now.strftime("%Y-%m")):
        alines = sess.read(arch_id).split("\n")
        matches: list[str] = []
        for i, ln in enumerate(alines):
            if ln.strip() == marker and i + 1 < len(alines):
                m = _ARCHIVED_REMOVED_RE.match(alines[i + 1].strip())
                if not m:
                    continue
                rule_line = m.group(1)
                rt = _rule_text(rule_line)
                if rt == q or (len(q) >= 10 and rt and q in rt):
                    matches.append(rule_line)
        if matches:
            return arch_id, matches[-1]
    return None


def _archive_rule(sess: _Session, doc_id: str, old_line: str, note: str, now: datetime) -> str:
    month = now.strftime("%Y-%m")
    entry_block = f"<!-- kurallar: {doc_id} -->\n- ~~{old_line.strip()}~~ *({note})*"
    for prev_arch in _iter_archive_ids(sess, month):
        if entry_block in sess.read(prev_arch):
            return prev_arch
    arch_id = f"archive/{month}.md"
    if sess.exists(arch_id):
        existing = sess.read(arch_id)
    else:
        existing = _meta_doc(
            {"title": f"Arşiv {month}", "kind": "note", "status": "archived", "created_at": _iso(now)},
            f"# Arşiv {month}\n",
        )
    sess.write(arch_id, existing.rstrip("\n") + "\n\n" + entry_block + "\n", "archive_rule")
    return arch_id


def add_rule(vault_root, scope: str, rule_text: str = "", reason: str = "", state_dir=None,
             actor: str = "mem", tags: list[str] | None = None,
             supersedes: str | None = None, remove: bool | str = False,
             session_id: str | None = None, harness: str | None = None) -> dict:
    is_remove = bool(remove.strip()) if isinstance(remove, str) else bool(remove)
    if is_remove:
        if isinstance(remove, str) and (rule_text or "").strip():
            raise VaultError("remove ile yeni kural metni birlikte verilemez; yerine koymak için supersedes kullanın.")
        remove_query = remove.strip() if isinstance(remove, str) else (rule_text or "").strip()
        if not remove_query:
            raise VaultError("Kaldırılacak kural metni boş olamaz.")
    elif not (rule_text or "").strip():
        raise VaultError("Kural metni boş olamaz.")
    ctx = _ctx(vault_root, state_dir)
    if scope in (None, "", "global", VAULT_SCOPE):
        doc_id = "Kurallar.md"
        rule_proj = None
    else:
        if config.get_project(ctx.vault_root, scope) is None:
            raise VaultError(f"Bilinmeyen proje: {scope!r}")
        doc_id = f"projects/{scope}/Kurallar.md"
        rule_proj = scope
    now = _now()
    with _Session(ctx, actor, session_id=session_id, harness=harness, project=rule_proj) as sess:
        if is_remove:
            (rq, rsn), cats = _shield_all(sess, [remove_query, reason])
            rsn = " ".join(rsn.split())
            current = sess.read(doc_id)
            lines = current.split("\n")
            idx = _find_rule_line_opt(lines, rq)
            if idx is None:
                archived_hit = _find_archived_removed_rule(sess, doc_id, rq, now)
                if archived_hit is not None:
                    arch_id, old_line = archived_hit
                    cur_sha = sha256_bytes(sess.path(doc_id).read_bytes())
                    return {"status": "removed", "path": doc_id, "removed_line": old_line,
                            "archived": [arch_id], "sha256": cur_sha, "dlp_categories": cats}
                raise VaultError(f"Eşleşen kural bulunamadı: {rq!r}")
            old_line = lines[idx]
            new_lines = lines[:idx] + lines[idx + 1 :]
            new_text = "\n".join(new_lines).rstrip("\n") + "\n"
            with sess.transaction():
                arch_id = _archive_rule(sess, doc_id, old_line, f"kaldırıldı: {rsn or 'remove'}", now)
                sha = sess.write(doc_id, new_text, "rule_remove")
                sess.sync()
            return _attach_session_meta(
                {"status": "removed", "path": doc_id, "removed_line": old_line, "archived": [arch_id],
                 "sha256": sha, "dlp_categories": cats},
                sess,
            )

        raw_tags = list(tags or [])
        vals, cats = _shield_all(sess, [rule_text, reason] + raw_tags)
        text = " ".join(vals[0].split())
        rsn = " ".join(vals[1].split())
        norm_tags = _normalize_tags(vals[2:])
        tag_part = f"{{tags: {', '.join(norm_tags)}}} " if norm_tags else ""
        line = f"- **[{now.strftime('%Y-%m-%d')}]** {tag_part}{text}" + (f" *(Gerekçe: {rsn})*" if rsn else "")
        current = sess.read(doc_id)
        lines = current.split("\n")
        superseded_line = None
        arch_ids: list[str] = []
        if supersedes and supersedes.strip():
            sup_q, _ = _shield_all(sess, [supersedes])
            idx = _find_rule_line(lines, sup_q[0])
            superseded_line = lines[idx]
            rem_lines = lines[:idx] + lines[idx + 1 :]
        else:
            rem_lines = lines
        key = fold_tr(text)
        if any(_rule_text(ln) == key for ln in rem_lines):
            return {"status": "duplicate", "path": doc_id, "line": line}
        with sess.transaction():
            if superseded_line is not None:
                arch_ids.append(_archive_rule(sess, doc_id, superseded_line, f"yerine: {text}", now))
            updated = "\n".join(rem_lines).rstrip("\n") + "\n" + line + "\n"
            sha = sess.write(doc_id, updated, "rule")
            sess.sync()
    out = {"status": "added", "path": doc_id, "line": line, "sha256": sha, "dlp_categories": cats}
    if superseded_line is not None:
        out["superseded_line"] = superseded_line
        out["archived"] = arch_ids
    return _attach_session_meta(out, sess)


# ---------------------------------------------------------------- yama


def patch_note(vault_root, path: str, expected_sha256: str, edits: list[dict], state_dir=None,
               project: str | None = None, actor: str = "mem",
               session_id: str | None = None, harness: str | None = None) -> dict:
    if not edits:
        raise VaultError("edits boş olamaz.")
    ctx = _ctx(vault_root, state_dir)
    doc_id = _check_note_path(path)
    with _Session(ctx, actor, session_id=session_id, harness=harness, project=project) as sess:
        full = sess.path(doc_id)
        if not full.is_file():
            raise VaultError(f"Not bulunamadı: {doc_id}")
        raw = full.read_bytes()
        current = sha256_bytes(raw)
        if (expected_sha256 or "").lower() != current:
            raise ConcurrencyConflictError(
                f"{doc_id} beklenen sha256 ile eşleşmiyor (başka bir ajan değiştirmiş olabilir). "
                "memory_read ile güncel içeriği ve sha256'yı alıp yeniden dene.",
                current_sha256=current,
            )
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if project:
            _assert_access(doc_id, parse_markdown(text)[0], project)
        cats: set[str] = set()
        for i, e in enumerate(edits):
            old, new = e.get("old"), e.get("new", "")
            if not isinstance(old, str) or old == "" or not isinstance(new, str):
                raise VaultError(f"edits[{i}]: 'old' (boş olmayan) ve 'new' string olmalı.")
            new, c = sess.shield(new)
            cats.update(c)
            count = text.count(old)
            if count != 1:
                raise VaultError(f"edits[{i}]: 'old' metni dosyada tam 1 kez geçmeli (bulunan: {count}).")
            text = text.replace(old, new, 1)
        sha = sess.write(doc_id, text, "patch", {"edits": len(edits), "previous_sha256": current})
        sess.sync()
        slug = _doc_project(doc_id, {})
        if slug and "/kararlar/" in doc_id and config.get_project(ctx.vault_root, slug):
            if _refresh_hub(sess, slug):
                sess.sync()
    return _attach_session_meta(
        {"status": "patched", "path": doc_id, "sha256": sha, "previous_sha256": current,
         "dlp_categories": sorted(cats)},
        sess,
    )


# ---------------------------------------------------------------- oturum bitirme


def _split_cards(body: str) -> tuple[str, list[str]]:
    header: list[str] = []
    cards: list[str] = []
    cur: list[str] | None = None
    for ln in body.split("\n"):
        if ln.startswith("## "):
            if cur is not None:
                cards.append("\n".join(cur).rstrip("\n"))
            cur = [ln]
        elif cur is None:
            header.append(ln)
        else:
            cur.append(ln)
    if cur is not None:
        cards.append("\n".join(cur).rstrip("\n"))
    return "\n".join(header).rstrip("\n"), cards


def _escape_heads(text: str) -> str:
    return "\n".join(("\\" + ln) if ln.lstrip().startswith("#") else ln for ln in text.split("\n"))


def _compose_session(meta: dict, header: str, cards: list[str]) -> str:
    body = header + "\n\n" + "\n\n".join(cards) + "\n" if cards else header + "\n"
    return _meta_doc(meta, body)


def _archive_card(sess: _Session, slug: str, card: str, now: datetime) -> str:
    m = re.match(r"^## (\d{4}-\d{2})-\d{2}", card)
    month = m.group(1) if m else now.strftime("%Y-%m")
    doc_id = f"archive/{month}.md"
    if sess.exists(doc_id):
        existing = sess.read(doc_id)
    else:
        existing = _meta_doc(
            {"title": f"Arşiv {month}", "kind": "note", "status": "archived", "created_at": _iso(now)},
            f"# Arşiv {month}\n",
        )
    if card in existing:
        return doc_id
    entry = f"\n<!-- proje: {slug} -->\n{card}\n"
    sess.write(doc_id, existing.rstrip("\n") + "\n" + entry, "archive")
    return doc_id


@dataclass
class _ThreadItem:
    id: str
    owner: str
    text: str


_THREAD_LINE_RE = re.compile(r"^\s*-\s+\[\s*\]\s+(.*)$")
_THREAD_TAG_RE = re.compile(r"\s*<!--\s*t:([a-z0-9_-]+)\s+h:([a-z0-9_-]+)\s*-->\s*$")
_MD_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
MANAGED_THREADS_HEADING = "## Ajan Açık Konuları"


def _make_thread_id(owner: str, text: str, used_ids: set[str]) -> str:
    base = sha256_bytes(f"{owner}|{fold_tr(text)}".encode("utf-8"))
    cand = base[:6]
    if cand not in used_ids:
        return cand
    for length in range(7, len(base) + 1):
        c = base[:length]
        if c not in used_ids:
            return c
    n = 2
    while f"{cand}-{n}" in used_ids:
        n += 1
    return f"{cand}-{n}"


def _split_threads_body(tb: str, default_title: str) -> tuple[str, str, list[_ThreadItem]]:
    items: list[_ThreadItem] = []
    used_ids: set[str] = set()
    other_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for ln in tb.split("\n"):
        fm = _MD_FENCE_RE.match(ln)
        if fm:
            marker = fm.group(1)
            if fence_char is None:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char, fence_len = None, 0
            other_lines.append(ln)
            continue
        if fence_char is not None:
            other_lines.append(ln)
            continue
        s = ln.strip()
        m = _THREAD_LINE_RE.match(ln)
        if m:
            raw = m.group(1).strip()
            tm = _THREAD_TAG_RE.search(raw)
            if tm:
                text = raw[: tm.start()].strip()
                tid = tm.group(1).lower()
                owner = tm.group(2).lower()
                if tid in used_ids:
                    tid = _make_thread_id(owner, text, used_ids)
            else:
                text = raw
                owner = "legacy"
                tid = _make_thread_id(owner, text, used_ids)
            if text:
                used_ids.add(tid)
                items.append(_ThreadItem(id=tid, owner=owner, text=text))
            continue
        if s == "(açık konu yok)" or s == MANAGED_THREADS_HEADING:
            continue
        other_lines.append(ln)

    while other_lines and not other_lines[0].strip():
        other_lines.pop(0)
    if other_lines and other_lines[0].startswith("# ") and not other_lines[0].startswith("## "):
        h1 = other_lines[0].rstrip()
        rest = "\n".join(other_lines[1:]).strip()
    else:
        h1 = f"# {default_title} — Açık Konular"
        rest = "\n".join(other_lines).strip()
    return h1, rest, items


def _compose_threads_body(h1: str, freeform_rest: str, final_items: list[_ThreadItem]) -> str:
    items_str = (
        "\n".join(f"- [ ] {it.text} <!-- t:{it.id} h:{it.owner} -->" for it in final_items)
        if final_items
        else "(açık konu yok)"
    )
    if freeform_rest:
        return f"{h1}\n\n{freeform_rest}\n\n{MANAGED_THREADS_HEADING}\n\n{items_str}\n"
    return f"{h1}\n\n{items_str}\n"


def _parse_threads(body: str) -> list[_ThreadItem]:
    return _split_threads_body(body, "")[2]


def _archive_closed_threads(sess: _Session, slug: str, items: list[_ThreadItem],
                            tag: str, harness: str, now: datetime) -> str:
    month = now.strftime("%Y-%m")
    doc_id = f"archive/{month}.md"
    proj_marker = f"<!-- proje: {slug} · kapanan-konular -->"
    prior_texts = [sess.read(aid) for aid in _iter_archive_ids(sess, month)]
    pending: list[str] = []
    found_arch = doc_id
    for it in items:
        entry_line = f"- [x] {it.text} *(açan: {it.owner}, kapatan: {harness}, t:{it.id})*"
        already_in = next((aid for aid, atxt in zip(_iter_archive_ids(sess, month), prior_texts)
                           if proj_marker in atxt and entry_line in atxt), None)
        if already_in is not None:
            found_arch = already_in
        else:
            pending.append(entry_line)
    if not pending:
        return found_arch
    if sess.exists(doc_id):
        existing = sess.read(doc_id)
    else:
        existing = _meta_doc(
            {"title": f"Arşiv {month}", "kind": "note", "status": "archived", "created_at": _iso(now)},
            f"# Arşiv {month}\n",
        )
    lines = [
        proj_marker,
        f"## {now.strftime('%Y-%m-%d %H:%M')} · Kapanan Konular · {tag}",
        "",
        *pending,
    ]
    block = "\n".join(lines)
    sess.write(doc_id, existing.rstrip("\n") + "\n\n" + block + "\n", "archive_threads",
               {"project": slug, "count": len(pending)})
    return doc_id


def _match_close_selector(items: list[_ThreadItem], sel: str) -> list[_ThreadItem]:
    s = sel.strip()
    if s.lower().startswith("t:"):
        id_probe = s[2:].strip().lower()
        if not id_probe:
            return []
        return [it for it in items if it.id.lower() == id_probe]
    txt_probe = fold_tr(" ".join(s.split()))
    if not txt_probe:
        return []
    return [it for it in items if fold_tr(" ".join(it.text.split())) == txt_probe]


def _plan_project_threads(sess: _Session, slug: str, proj_name: str, harness: str,
                          now: datetime, open_threads: list[str] | None, threads_c: list[str],
                          close_c: list[str], mode: str,
                          add_c: list[str] | None = None,
                          ) -> tuple[str, str, list[_ThreadItem], list[str], list[_ThreadItem]]:
    tid = f"projects/{slug}/Acik-Konular.md"
    old_ttext = sess.read(tid)
    tmeta, tb = parse_markdown(old_ttext)
    h1, freeform_rest, current_items = _split_threads_body(tb, proj_name)

    dedup_threads_c: list[str] = []
    seen_new: set[str] = set()
    for t in threads_c:
        if not t:
            continue
        ft = fold_tr(t)
        if ft not in seen_new:
            seen_new.add(ft)
            dedup_threads_c.append(t)

    closed_items: list[_ThreadItem] = []
    unmatched_close: list[str] = []

    if mode == "replace":
        explicit_closed: list[_ThreadItem] = []
        for sel in close_c:
            if not sel:
                continue
            matches = _match_close_selector(current_items, sel)
            if len(matches) > 1:
                raise VaultError(
                    f"close_threads belirsiz ({len(matches)} eşleşme): {sel!r}; tam madde kimliği (t:...) kullanın."
                )
            if len(matches) == 1:
                if matches[0] not in explicit_closed:
                    explicit_closed.append(matches[0])
            else:
                unmatched_close.append(sel)
        if open_threads is None:
            final_items = [it for it in current_items if it not in explicit_closed]
            closed_items = list(explicit_closed)
        else:
            new_keys = {fold_tr(t) for t in dedup_threads_c}
            final_items = []
            new_used: set[str] = set()
            for t in dedup_threads_c:
                nid = _make_thread_id(harness, t, new_used)
                new_used.add(nid.lower())
                final_items.append(_ThreadItem(id=nid, owner=harness, text=t))
            for it in current_items:
                if fold_tr(it.text) not in new_keys or it in explicit_closed:
                    closed_items.append(it)
    else:
        remaining = list(current_items)
        for sel in close_c:
            if not sel:
                continue
            matches = _match_close_selector(remaining, sel)
            if len(matches) > 1:
                raise VaultError(
                    f"close_threads belirsiz ({len(matches)} eşleşme): {sel!r}; tam madde kimliği (t:...) kullanın."
                )
            if len(matches) == 1:
                m = matches[0]
                remaining = [it for it in remaining if it is not m]
                closed_items.append(m)
            else:
                unmatched_close.append(sel)
        if open_threads is not None:
            others = [it for it in remaining if it.owner != harness]
            mine = [it for it in remaining if it.owner == harness]
            new_keys = {fold_tr(t) for t in dedup_threads_c}
            mine_by_key: dict[str, _ThreadItem] = {}
            for it in mine:
                fk = fold_tr(it.text)
                if fk not in new_keys:
                    closed_items.append(it)
                elif fk not in mine_by_key:
                    mine_by_key[fk] = it
            others_keys = {fold_tr(it.text) for it in others}
            used_ids = {it.id.lower() for it in others} | {it.id.lower() for it in mine_by_key.values()}
            updated_mine: list[_ThreadItem] = []
            for t in dedup_threads_c:
                ft = fold_tr(t)
                if ft in others_keys:
                    continue
                if ft in mine_by_key:
                    old_it = mine_by_key[ft]
                    updated_mine.append(_ThreadItem(id=old_it.id, owner=harness, text=t))
                else:
                    nid = _make_thread_id(harness, t, used_ids)
                    used_ids.add(nid.lower())
                    updated_mine.append(_ThreadItem(id=nid, owner=harness, text=t))
            final_items = others + updated_mine
        else:
            final_items = remaining

    # add_threads: yalniz ekler; hicbir mevcut maddeyi (ayni harness'in paralel oturumlarininkiler dahil)
    # kapatmaz. Ayni metin zaten aciksa (sahibi kim olursa olsun) tekrar eklenmez.
    added_items: list[_ThreadItem] = []
    if add_c:
        open_keys = {fold_tr(it.text) for it in final_items}
        used_ids = {it.id.lower() for it in final_items} | {it.id.lower() for it in closed_items}
        for t in add_c:
            if not t:
                continue
            ft = fold_tr(t)
            if ft in open_keys:
                continue
            nid = _make_thread_id(harness, t, used_ids)
            used_ids.add(nid.lower())
            open_keys.add(ft)
            item = _ThreadItem(id=nid, owner=harness, text=t)
            final_items.append(item)
            added_items.append(item)

    composed_body = _compose_threads_body(h1, freeform_rest, final_items)
    if composed_body.rstrip("\n") == tb.rstrip("\n"):
        return old_ttext, old_ttext, closed_items, unmatched_close, added_items
    _touch(tmeta, now)
    new_ttext = _meta_doc(tmeta, composed_body)
    return old_ttext, new_ttext, closed_items, unmatched_close, added_items


def finish_session(vault_root, cwd_or_project, summary: str, open_threads: list[str] | None = None,
                   refs: list[str] | None = None, session_id: str | None = None,
                   harness: str = "mcp", state_dir=None,
                   close_threads: list[str] | None = None,
                   threads_mode: str = "merge",
                   add_threads: list[str] | None = None) -> dict:
    if not (summary or "").strip():
        raise VaultError("summary boş olamaz.")
    mode = "merge" if threads_mode is None else threads_mode
    if mode not in ("merge", "replace"):
        raise VaultError(f"Geçersiz threads_mode: {threads_mode!r}")
    if add_threads is not None and open_threads is not None:
        raise VaultError("add_threads ile open_threads birlikte verilemez; yalnız eklemek için add_threads, "
                         "kendi listesini baştan yazmak için open_threads kullanın.")
    if add_threads is not None and mode == "replace":
        raise VaultError("add_threads, threads_mode='replace' ile kullanılamaz.")
    root = Path(os.path.abspath(str(vault_root)))
    if cwd_or_project and config.get_project(root, str(cwd_or_project)) is not None:
        scope = resolve_scope(root, project=str(cwd_or_project))
    else:
        scope = resolve_scope(root, cwd=cwd_or_project)
    if scope["status"] != "ok":
        return scope
    slug = scope["project"]
    ctx = _ctx(root, state_dir)
    now = _now()
    harness = slugify(harness or "mcp", 20)
    with _Session(ctx, f"{harness}", project=slug) as sess:
        raw_open = list(open_threads or [])
        raw_refs = list(refs or [])
        raw_close = list(close_threads or [])
        raw_add = list(add_threads or [])
        vals, cats = _shield_all(sess, [summary] + raw_open + raw_refs + raw_close + raw_add)
        summary_c = vals[0].strip()
        n_thr = len(raw_open)
        n_ref = len(raw_refs)
        threads_c = [" ".join(t.split()) for t in vals[1 : 1 + n_thr] if " ".join(t.split())]
        refs_c = [" ".join(r.split()) for r in vals[1 + n_thr : 1 + n_thr + n_ref]]
        n_close = len(raw_close)
        close_c = [" ".join(c.split()) for c in vals[1 + n_thr + n_ref : 1 + n_thr + n_ref + n_close]]
        add_c: list[str] = []
        seen_add: set[str] = set()
        for a_raw in vals[1 + n_thr + n_ref + n_close :]:
            a_txt = " ".join(a_raw.split())
            if a_txt and fold_tr(a_txt) not in seen_add:
                seen_add.add(fold_tr(a_txt))
                add_c.append(a_txt)
        # Makbuz ve oturum kartinda listelenen acik konular: tam liste (open_threads) ya da eklenenler.
        listed_c = threads_c if open_threads is not None else add_c
        if session_id and str(session_id).strip():
            tag = _normalize_session_tag(session_id, harness) or harness
            key_sid = tag[len(harness) + 1 :] if tag.startswith(f"{harness}-") else tag
            key = f"{slug}|{harness}|{key_sid}"
        else:
            key = f"{slug}|{harness}|{summary_c}"
            tag = None
        event_hash = sha256_bytes(key.encode("utf-8"))
        tag = tag or f"{harness}-{event_hash[:8]}"
        sess.session_tag = tag

        # Tum yazmalardan ONCE acik konu guncellemesini ve close_threads secicilerini dogrula.
        thread_plan = None
        if slug and (open_threads is not None or close_threads is not None or add_threads is not None):
            thread_plan = _plan_project_threads(
                sess, slug, scope["name"] or slug, harness, now,
                open_threads, threads_c, close_c, mode, add_c,
            )

        month_dir = f"receipts/{now.strftime('%Y-%m')}"
        receipt_id = f"{month_dir}/{event_hash[:16]}.md"
        rdir = ctx.vault_root / "receipts"
        if rdir.is_dir():
            for found in rdir.glob(f"*/{event_hash[:16]}.md"):
                receipt_id = found.relative_to(ctx.vault_root).as_posix()
        created = _iso(now)
        if sess.exists(receipt_id):
            created = str(parse_markdown(sess.read(receipt_id))[0].get("created_at") or created)
        if slug:
            hub_link = project_hub_doc_id(ctx.vault_root, slug)[:-3]
            proj_ref = f"[[{hub_link}|{slug}]]"
        else:
            proj_ref = "[[Core|genel]]"
        rbody = [f"# Makbuz — {tag}", "",
                 f"**Proje:** {proj_ref} · **Harness:** {harness} · **Oturum:** {tag}", "", summary_c]
        if listed_c:
            rbody += ["", "**Açık konular:**"] + [f"- {t}" for t in listed_c]
        if refs_c:
            rbody += ["", "**Kaynaklar:** " + ", ".join(refs_c)]
        rmeta = {"title": f"Makbuz {tag}", "kind": "receipt", "project": slug, "status": "active",
                 "harness": harness, "session": tag, "event_hash": event_hash,
                 "created_at": created, "updated_at": _iso(now), "refs": refs_c}
        new_receipt = _meta_doc(rmeta, "\n".join(rbody) + "\n")
        with sess.transaction():
            if not (sess.exists(receipt_id) and sess.read(receipt_id) == new_receipt):
                sess.write(receipt_id, new_receipt, "finish", {"session": tag})
            result = {"status": "recorded", "project": slug, "receipt": receipt_id, "session_tag": tag,
                      "archived": [], "closed_threads": [], "dlp_categories": cats}

            if slug:
                son_id = f"projects/{slug}/Son-Oturum.md"
                smeta, sbody = parse_markdown(sess.read(son_id))
                header, cards = _split_cards(sbody)
                card_lines = [f"## {now.strftime('%Y-%m-%d %H:%M')} · {tag}", "", _escape_heads(summary_c)]
                if listed_c:
                    card_lines += ["", "**Açık konular:**"] + [f"- {_escape_heads(t)}" for t in listed_c]
                if refs_c:
                    card_lines += ["", "**Kaynaklar:** " + ", ".join(refs_c)]
                card = "\n".join(card_lines)
                idx = next((i for i, c in enumerate(cards) if c.split("\n", 1)[0].endswith(f" · {tag}")), None)
                if idx is None:
                    cards.insert(0, card)
                else:
                    old_body = cards[idx].split("\n", 1)[1] if "\n" in cards[idx] else ""
                    if old_body != card.split("\n", 1)[1]:
                        cards[idx] = card
                _touch(smeta, now)
                text = _compose_session(smeta, header, cards)
                archived: list[str] = []
                while (
                    len(cards) > SESSION_MAX_CARDS
                    or (len(text) > SESSION_LIMIT and len(cards) > SESSION_MIN_CARDS)
                    or (len(text) > 12000 and len(cards) > SESSION_MIN_CARDS)
                ):
                    oldest = cards.pop()
                    archived.append(_archive_card(sess, slug, oldest, now))
                    text = _compose_session(smeta, header, cards)
                old_text = sess.read(son_id)
                if text != old_text:
                    sess.write(son_id, text, "session_card", {"session": tag, "archived": len(archived)})

                if thread_plan is not None:
                    old_ttext, new_ttext, closed_items, unmatched_close, added_items = thread_plan
                    if closed_items:
                        archived.append(_archive_closed_threads(sess, slug, closed_items, tag, harness, now))
                    if new_ttext != old_ttext:
                        sess.write(f"projects/{slug}/Acik-Konular.md", new_ttext, "threads")
                    result["closed_threads"] = [it.id for it in closed_items]
                    if add_threads is not None:
                        result["added_threads"] = [it.id for it in added_items]
                    if unmatched_close:
                        result["unmatched_close"] = unmatched_close
                result["archived"] = sorted(set(archived))
            sess.sync()
    return _attach_session_meta(result, sess)


def _parse_receipt_dt(meta: dict, st_mtime: float) -> datetime:
    for k in ("created_at", "updated_at"):
        raw = meta.get(k)
        if raw:
            try:
                dt = datetime.fromisoformat(str(raw))
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt
            except ValueError:
                pass
    return datetime.fromtimestamp(st_mtime)


def _receipt_short_summary(body: str) -> str:
    lines: list[str] = []
    in_threads = False
    for ln in body.split("\n"):
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("**Proje:**"):
            continue
        if s.startswith("**Açık konular:**"):
            in_threads = True
            continue
        if s.startswith("**Kaynaklar:**"):
            in_threads = False
            continue
        if in_threads and s.startswith("- "):
            continue
        if s.startswith("- "):
            s = s[2:].strip()
        if s:
            lines.append(s)
            break
    flat = " ".join(" ".join(lines).split())
    if len(flat) > 140:
        return flat[:137].rstrip() + "..."
    return flat or "(özet yok)"


def _collect_compact_groups(
    vault_root: Path,
    older_than_days: int,
    project: str | None,
    now: datetime,
) -> dict[tuple[str, str | None], list[dict]]:
    """compact_receipts ve doctor'un birebir ayni makbuz adaylarini bulmasi icin ortak salt-okuma tarayici."""
    cutoff = now - timedelta(days=max(0, int(older_than_days)))
    rdir = vault_root / "receipts"
    if not rdir.is_dir():
        return {}
    groups: dict[tuple[str, str | None], list[dict]] = {}
    for rel, full, st in store.iter_markdown(rdir):
        doc_id = f"receipts/{rel}"
        if doc_id.endswith("-ozet.md"):
            continue
        text = full.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        meta, body = parse_markdown(text)
        if meta.get("compacted_summary"):
            continue
        if str(meta.get("trust") or "trusted") != "trusted":
            continue
        if str(meta.get("kind") or "receipt") != "receipt" or str(meta.get("status") or "active") != "active":
            continue
        p = meta.get("project")
        proj_slug = p.strip() if isinstance(p, str) and p.strip() else None
        if project is not None and proj_slug != project:
            continue
        dt = _parse_receipt_dt(meta, st.st_mtime)
        if dt >= cutoff:
            continue
        parts = doc_id.split("/")
        ym = parts[1] if len(parts) >= 3 and re.match(r"^\d{4}-\d{2}$", parts[1]) else dt.strftime("%Y-%m")
        groups.setdefault((ym, proj_slug), []).append({
            "doc_id": doc_id,
            "meta": dict(meta),
            "body": body,
            "dt": dt,
            "proj_slug": proj_slug,
        })
    return groups


def compact_receipts(vault_root, older_than_days: int = 14, project: str | None = None,
                     dry_run: bool = False, state_dir=None) -> dict:
    days = int(older_than_days)
    if days < 0:
        raise VaultError("older_than_days negatif olamaz.")
    ctx = _ctx(vault_root, state_dir)
    if project is not None and config.get_project(ctx.vault_root, project) is None:
        raise VaultError(f"Bilinmeyen proje: {project!r}")
    now = _now()
    rdir = ctx.vault_root / "receipts"
    if not rdir.is_dir():
        return {"status": "ok", "dry_run": dry_run, "compacted": 0, "summaries": []}

    with _Session(ctx, "compact") as sess:
        groups = _collect_compact_groups(ctx.vault_root, days, project, now)

        compacted = 0
        summary_ids: set[str] = set()
        with sess.transaction():
            for (ym, proj_slug), items in sorted(groups.items(), key=lambda kv: (kv[0][0], "" if kv[0][1] is None else kv[0][1])):
                if proj_slug is None:
                    summary_id = f"receipts/{ym}/_vault-ozet.md"
                    label = "genel (kasa)"
                else:
                    summary_id = f"receipts/{ym}/{proj_slug}-ozet.md"
                    label = proj_slug
                summary_exists = sess.exists(summary_id)
                if len(items) < 2 and not summary_exists:
                    continue
                items.sort(key=lambda x: (x["dt"], x["doc_id"]))
                if summary_exists:
                    smeta, sbody = parse_markdown(sess.read(summary_id))
                    existing_proj = smeta.get("project")
                    existing_proj = existing_proj.strip() if isinstance(existing_proj, str) and existing_proj.strip() else None
                    if existing_proj != proj_slug:
                        raise VaultError(
                            f"Özet dosyası proje sahibi uyuşmuyor ({summary_id}): beklenen={proj_slug!r}, mevcut={existing_proj!r}"
                        )
                    if str(smeta.get("trust") or "trusted") != "trusted":
                        raise VaultError(f"Güvenilmeyen özet dosyası güncellenemez: {summary_id}")
                    if str(smeta.get("kind") or "receipt") != "receipt" or str(smeta.get("status") or "active") != "active":
                        raise VaultError(f"Arşivlenmiş veya makbuz olmayan özet dosyası güncellenemez: {summary_id}")
                    smeta = dict(smeta)
                    _touch(smeta, now)
                else:
                    smeta = {
                        "title": f"Makbuz Özeti {ym} ({label})",
                        "kind": "receipt",
                        "project": proj_slug,
                        "status": "active",
                        "trust": "trusted",
                        "compacted_summary": True,
                        "created_at": _iso(now),
                        "updated_at": _iso(now),
                    }
                    sbody = f"# Makbuz Özeti {ym} ({label})\n"

                header_re = re.compile(r"^- \*\*[^*]+\*\* \(\[\[([^\]]+)\]\]\):")
                lines = sbody.split("\n")
                body_changed = False
                new_bullets: list[str] = []
                for it in items:
                    doc_id = it["doc_id"]
                    target_stem = doc_id[:-3]
                    link_ref = f"[[{target_stem}]]"
                    created_date = str(it["meta"].get("created_at") or "")[:10] or it["dt"].strftime("%Y-%m-%d")
                    session = str(it["meta"].get("session") or Path(doc_id).stem)
                    short_sum = _receipt_short_summary(it["body"])
                    bullet = f"- **{created_date} · {session}** ({link_ref}): {short_sum}"
                    matched_idx = next(
                        (i for i, ln in enumerate(lines) if (m := header_re.match(ln)) and m.group(1) == target_stem),
                        None,
                    )
                    if matched_idx is not None:
                        if lines[matched_idx] != bullet:
                            lines[matched_idx] = bullet
                            body_changed = True
                    else:
                        new_bullets.append(bullet)

                if not dry_run:
                    if body_changed or new_bullets:
                        merged_body = "\n".join(lines).rstrip("\n")
                        if new_bullets:
                            merged_body = merged_body + "\n\n" + "\n".join(new_bullets)
                        merged_body += "\n"
                        sess.write(summary_id, _meta_doc(smeta, merged_body), "compact_summary",
                                   {"count": len(new_bullets), "updated": body_changed})
                    for it in items:
                        imeta = it["meta"]
                        imeta["status"] = "archived"
                        imeta["compacted_into"] = summary_id
                        _touch(imeta, now)
                        sess.write(it["doc_id"], _meta_doc(imeta, it["body"]), "compact_receipt",
                                   {"summary": summary_id})
                compacted += len(items)
                summary_ids.add(summary_id)
            if not dry_run and compacted > 0:
                sess.sync()
    return {"status": "ok", "dry_run": dry_run, "compacted": compacted, "summaries": sorted(summary_ids)}


# ---------------------------------------------------------------- kullanim ve saglik ozeti


def _parse_updated_dt(meta: dict, st_mtime: float) -> datetime:
    for k in ("updated_at", "created_at"):
        raw = meta.get(k)
        if raw:
            try:
                dt = datetime.fromisoformat(str(raw))
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt
            except ValueError:
                pass
    return datetime.fromtimestamp(st_mtime)


def usage_health_summary(
    vault_root,
    state_dir=None,
    stale_thread_days: int = 14,
    unused_days: int = 30,
    compact_days: int = 14,
    now: datetime | None = None,
) -> dict:
    """Kasa sagligi ve kullanim sayaci ozeti (salt okuma; doctor tarafindan kullanilir).

    Dusuk okunma tek basina silme gerekcesi degildir; yalnizca yuk gorunurlugu saglar.
    """
    ctx = _ctx(vault_root, state_dir)
    ref_now = now or _now()
    stale_cutoff = ref_now - timedelta(days=max(0, int(stale_thread_days)))
    unused_cutoff_iso = (ref_now - timedelta(days=max(0, int(unused_days)))).isoformat(timespec="seconds")

    # 1) Bayat acik konular (Acik-Konular.md icinde acik madde olup stale_thread_days'dir guncellenmeyen projeler)
    total_open_threads = 0
    stale_projects: list[dict] = []
    for proj in config.load_projects(ctx.vault_root):
        slug = proj["slug"]
        tpath = ctx.vault_root / "projects" / slug / "Acik-Konular.md"
        if not tpath.is_file():
            continue
        try:
            st = tpath.stat()
            raw = tpath.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            continue
        tmeta, tbody = parse_markdown(raw)
        _, _, items = _split_threads_body(tbody, proj.get("name") or slug)
        open_count = len(items)
        total_open_threads += open_count
        if open_count <= 0:
            continue
        dt = _parse_updated_dt(tmeta, st.st_mtime)
        if dt <= stale_cutoff:
            age_days = max(0, int((ref_now - dt).total_seconds() // 86400))
            stale_projects.append({"project": slug, "open_count": open_count, "age_days": age_days})
    stale_projects.sort(key=lambda x: (-x["age_days"], x["project"]))

    # 2) Makbuz yuku (compact_receipts ile birebir ayni gruplama/tarih kurallari)
    compact_groups = _collect_compact_groups(ctx.vault_root, compact_days, None, ref_now)
    compactable_receipts = 0
    for (ym, proj_slug), items in compact_groups.items():
        summary_id = f"receipts/{ym}/{'_vault' if proj_slug is None else proj_slug}-ozet.md"
        if len(items) >= 2 or (ctx.vault_root / summary_id).is_file():
            compactable_receipts += len(items)

    # 3) Son N gunde hic donmemis notlar (state_dir/index.sqlite3)
    conn = store.connect(ctx.state_dir)
    try:
        active_receipts = conn.execute(
            "SELECT COUNT(*) FROM documents WHERE kind='receipt' AND status='active' "
            "AND doc_id NOT LIKE 'receipts/%-ozet.md'"
        ).fetchone()[0]
        archived_receipts = conn.execute(
            "SELECT COUNT(*) FROM documents WHERE kind='receipt' AND status='archived'"
        ).fetchone()[0]

        tracked_usage_rows = conn.execute("SELECT COUNT(*) FROM doc_usage").fetchone()[0]
        rows = conn.execute(
            "SELECT d.doc_id, d.kind, u.last_hit_at "
            "FROM documents d LEFT JOIN doc_usage u ON u.doc_id = d.doc_id "
            "WHERE d.status = 'active' AND d.kind != 'receipt' "
            "AND d.doc_id NOT LIKE 'archive/%' "
            "AND d.doc_id NOT IN (SELECT older_doc_id FROM supersedes)"
        ).fetchall()
    finally:
        conn.close()

    total_active_notes = len(rows)
    hit_within_window = 0
    unhit_within_window = 0
    unhit_decisions = 0
    for r in rows:
        lh = r["last_hit_at"] or ""
        if lh and lh >= unused_cutoff_iso:
            hit_within_window += 1
        else:
            unhit_within_window += 1
            if r["kind"] == "decision":
                unhit_decisions += 1

    return {
        "stale_thread_days": int(stale_thread_days),
        "total_open_threads": total_open_threads,
        "stale_projects": stale_projects,
        "compact_days": int(compact_days),
        "active_receipts": active_receipts,
        "archived_receipts": archived_receipts,
        "compactable_receipts": compactable_receipts,
        "unused_days": int(unused_days),
        "tracked_usage_rows": tracked_usage_rows,
        "total_active_notes": total_active_notes,
        "hit_within_window": hit_within_window,
        "unhit_within_window": unhit_within_window,
        "unhit_decisions": unhit_decisions,
    }


# ---------------------------------------------------------------- kacan arama kaydi ve degerlendirme


def _miss_file_rel(slug: str | None) -> str:
    return f"projects/{slug}/olcum/kacan-aramalar.jsonl" if slug else "olcum/kacan-aramalar.jsonl"


def _read_jsonl_records(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("query") and rec.get("expected"):
            out.append(rec)
    return out


def record_search_miss(
    vault_root,
    cwd_or_project,
    query: str,
    expected: str,
    note: str = "",
    state_dir=None,
    actor: str = "mem",
    reranker=None,
) -> dict:
    """Kacan bir aramayi beklenen not kimligiyle kasada olcum/kacan-aramalar.jsonl dosyasina kaydeder."""
    if not (query or "").strip():
        raise VaultError("query boş olamaz.")
    if not (expected or "").strip():
        raise VaultError("expected not yolu boş olamaz.")
    root = Path(os.path.abspath(str(vault_root)))
    if cwd_or_project and config.get_project(root, str(cwd_or_project)) is not None:
        scope = resolve_scope(root, project=str(cwd_or_project))
    else:
        scope = resolve_scope(root, cwd=cwd_or_project)
    if scope["status"] != "ok":
        return scope
    slug = scope["project"]

    expected_id = _check_note_path(expected)
    exp_full = Path(_fs_path(resolve_in_vault(root, expected_id)))
    if not exp_full.is_file():
        raise VaultError(f"Beklenen not bulunamadı: {expected_id}")
    exp_text = exp_full.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    exp_meta, exp_body = parse_markdown(exp_text)
    _assert_access(expected_id, exp_meta, slug)

    ctx = _ctx(root, state_dir)
    now = _now()
    rel = _miss_file_rel(slug)
    with _Session(ctx, actor) as sess:
        vals, cats = _shield_all(sess, [query, note or ""])
        q_clean = " ".join(vals[0].split())
        n_clean = " ".join(vals[1].split())
        if not q_clean:
            raise VaultError("query boş olamaz.")

        target_path = Path(_fs_path(resolve_in_vault(ctx.vault_root, rel)))
        existing = _read_jsonl_records(target_path)
        key_q = fold_tr(q_clean)
        for rec in existing:
            if fold_tr(str(rec.get("query", ""))) == key_q and str(rec.get("expected", "")) == expected_id:
                return {
                    "status": "duplicate",
                    "path": rel,
                    "record": rec,
                    "synonym_candidates": missing_query_terms(q_clean, str(exp_meta.get("title") or "") + "\n" + exp_body),
                    "dlp_categories": cats,
                }

        sess.sync()
        syn_groups = config.load_synonyms(ctx.vault_root)
        hits = search_vault(
            sess.conn, q_clean, project=slug, limit=10,
            reranker=_gate_external(ctx, reranker),
            synonym_groups=syn_groups,
        )
        hit_ids = [r["doc_id"] for r in hits]
        initial_rank = (hit_ids.index(expected_id) + 1) if expected_id in hit_ids else None
        candidates = missing_query_terms(q_clean, str(exp_meta.get("title") or "") + "\n" + exp_body)

        record = {
            "ts": now.isoformat(timespec="seconds"),
            "project": slug,
            "query": q_clean,
            "expected": expected_id,
            "initial_rank": initial_rank,
            "note": n_clean,
            "actor": actor,
        }
        prev_bytes = target_path.read_bytes() if target_path.is_file() else b""
        sep = b"\n" if prev_bytes and not prev_bytes.endswith(b"\n") else b""
        atomic_write_bytes(
            target_path,
            prev_bytes + sep + (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        return {
            "status": "recorded",
            "path": rel,
            "record": record,
            "synonym_candidates": candidates,
            "dlp_categories": cats,
        }


def list_search_misses(vault_root, project: str | None = None) -> list[dict]:
    """Kasada kayitli kacan aramalari salt-okuma olarak listeler."""
    root = Path(os.path.abspath(str(vault_root)))
    paths: list[tuple[str | None, Path]] = []
    if project:
        paths.append((project, Path(_fs_path(resolve_in_vault(root, _miss_file_rel(project))))))
    else:
        paths.append((None, Path(_fs_path(resolve_in_vault(root, _miss_file_rel(None))))))
        for p in config.load_projects(root):
            slug = p["slug"]
            paths.append((slug, Path(_fs_path(resolve_in_vault(root, _miss_file_rel(slug))))))
    out: list[dict] = []
    for fallback_proj, p in paths:
        for rec in _read_jsonl_records(p):
            item = dict(rec)
            if "project" not in item:
                item["project"] = fallback_proj
            out.append(item)
    return out


def _parse_str_list(val, field_name: str) -> tuple[list[str], str | None]:
    if val is None:
        return [], None
    if isinstance(val, str):
        s = val.strip()
        return ([s] if s else []), None
    if isinstance(val, list):
        out: list[str] = []
        for item in val:
            if not isinstance(item, str):
                return [], f"alan türü geçersiz: {field_name}"
            s = item.strip()
            if s:
                out.append(s)
        return out, None
    return [], f"alan türü geçersiz: {field_name}"


_KNOWN_HOLDOUT_KEYS = frozenset({
    "project", "proje", "query", "expected", "hedef", "kind",
    "forbidden", "yasak", "canary", "kanarya",
    "expect_empty", "bos_bekle", "tags", "etiketler",
    "yakin", "serbest", "note", "not", "id", "comment", "aciklama",
})


def _load_holdout_cases(path: Path, project: str | None = None) -> tuple[list[dict], list[dict]]:
    """Harici holdout/taban JSON soru setini (standart veya sorular[] bicimi) yukler.

    Desteklenen kalite iddialari (istege bagli):
      - expected / hedef: ilk-3'te donmesi beklenen kasa-ici goreli belge yolu
      - forbidden / yasak: gorunur sonuclar arasinda HIC donmemesi gereken belge yolu veya listesi
      - canary / kanarya: donen hicbir yanitta (veya tam govdede) gecmemesi gereken kanarya metni veya listesi
      - expect_empty / bos_bekle: gorunur sonuc listesinin bos donmesi gerektigi (cevaplanamaz soru)
      - tags / etiketler: arama suzgeci icin etiket listesi

    Donus: (gecerli_vakalar, gecersiz_veya_taninmayan_alanli_vakalar)
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_cases: list[tuple[int, dict]] = []
    invalid_cases: list[dict] = []
    reported_invalid: set[tuple[int, str]] = set()

    def _add_invalid(idx: int, reason: str, unknown_fields: list[str] | None = None) -> None:
        key = (idx, reason)
        if key in reported_invalid:
            return
        reported_invalid.add(key)
        entry: dict = {"index": idx, "reason": reason}
        if unknown_fields:
            entry["unknown_fields"] = unknown_fields
        invalid_cases.append(entry)

    if isinstance(data, list):
        for idx, x in enumerate(data):
            if isinstance(x, dict):
                raw_cases.append((idx, x))
            else:
                _add_invalid(idx, "nesne değil")
    elif isinstance(data, dict):
        if isinstance(data.get("cases"), list):
            for idx, x in enumerate(data["cases"]):
                if isinstance(x, dict):
                    raw_cases.append((idx, x))
                else:
                    _add_invalid(idx, "nesne değil")
        elif isinstance(data.get("sorular"), list):
            for idx, s in enumerate(data["sorular"]):
                if not isinstance(s, dict):
                    _add_invalid(idx, "nesne değil")
                    continue
                proj = s.get("proje") or s.get("project") or project
                if project and proj != project:
                    continue
                unk = sorted(k for k in s.keys() if k not in _KNOWN_HOLDOUT_KEYS)
                hedef = s.get("hedef") or s.get("expected")
                extra = {
                    k: s[k]
                    for k in ("forbidden", "yasak", "canary", "kanarya", "expect_empty", "bos_bekle", "tags", "etiketler")
                    if k in s
                }
                if unk:
                    extra["_unknown_fields"] = unk
                added = False
                for kind in ("yakin", "serbest"):
                    if s.get(kind):
                        raw_cases.append((idx, {"project": proj, "query": s[kind], "expected": hedef, "kind": kind, **extra}))
                        added = True
                if s.get("query") and not s.get("yakin") and not s.get("serbest"):
                    raw_cases.append((idx, {"project": proj, "query": s["query"], "expected": hedef, **extra}))
                    added = True
                if not added:
                    _add_invalid(idx, "tanınmayan alan" if unk else "sorgu yok", unk or None)
        else:
            _add_invalid(0, "cases veya sorular listesi yok")
    else:
        _add_invalid(0, "liste veya nesne bekleniyordu")

    out: list[dict] = []
    for idx, c in raw_cases:
        proj = c.get("project") or c.get("proje") or project
        if project and proj != project:
            continue
        unk = list(c.get("_unknown_fields") or [])
        if not unk:
            unk = sorted(k for k in c.keys() if k not in _KNOWN_HOLDOUT_KEYS and k != "_unknown_fields")
        if unk:
            _add_invalid(idx, "tanınmayan alan", unk)
        q_raw = c.get("query")
        if q_raw is not None and not isinstance(q_raw, str):
            _add_invalid(idx, "alan türü geçersiz: query")
            continue
        q = (q_raw or "").strip()
        exp_val = c.get("expected") if c.get("expected") is not None else c.get("hedef")
        if exp_val is not None and not isinstance(exp_val, str):
            _add_invalid(idx, "alan türü geçersiz: expected")
            continue
        exp_raw = (exp_val or "").strip()
        exp = _check_note_path(exp_raw) if exp_raw else None

        forb_raw = c.get("forbidden") if c.get("forbidden") is not None else c.get("yasak")
        forb_list, forb_err = _parse_str_list(forb_raw, "forbidden")
        if forb_err:
            _add_invalid(idx, forb_err)
            continue
        forbidden = [_check_note_path(p) for p in forb_list]

        canary_raw = c.get("canary") if c.get("canary") is not None else c.get("kanarya")
        canaries, canary_err = _parse_str_list(canary_raw, "canary")
        if canary_err:
            _add_invalid(idx, canary_err)
            continue

        ee_raw = c.get("expect_empty") if "expect_empty" in c else c.get("bos_bekle")
        if ee_raw is not None and not isinstance(ee_raw, bool):
            _add_invalid(idx, "alan türü geçersiz: expect_empty")
            continue
        expect_empty = bool(ee_raw)

        tags_raw = c.get("tags") if c.get("tags") is not None else c.get("etiketler")
        tags, tags_err = _parse_str_list(tags_raw, "tags")
        if tags_err:
            _add_invalid(idx, tags_err)
            continue

        if not q or (exp is None and not expect_empty and not forbidden and not canaries):
            if not unk:
                _add_invalid(idx, "eksik sorgu veya iddia")
            continue
        out.append({
            "project": proj,
            "query": q,
            "expected": exp,
            "kind": c.get("kind"),
            "forbidden": forbidden,
            "canaries": canaries,
            "expect_empty": expect_empty,
            "tags": tags,
        })
    return out, invalid_cases


def eval_search_misses(
    vault_root,
    project: str | None = None,
    holdout_path: str | Path | None = None,
    limit: int = 10,
    state_dir=None,
    reranker=None,
) -> dict:
    """Kayitli kacan aramalari ve (verilmisse) ayri holdout/kalite soru setini olcer (doc_usage sayacini etkilemez)."""
    ctx = _ctx(vault_root, state_dir)
    req_limit = max(1, int(limit))
    search_cap = max(3, req_limit)
    misses = list_search_misses(ctx.vault_root, project=project)
    if holdout_path:
        holdout_cases, holdout_invalid = _load_holdout_cases(Path(holdout_path), project=project)
    else:
        holdout_cases, holdout_invalid = None, []

    conn = store.connect(ctx.state_dir)
    try:
        store.sync_vault(conn, ctx.vault_root)
        syn_groups = config.load_synonyms(ctx.vault_root)
        gate_reranker = _gate_external(ctx, reranker)
        body_cache: dict[str, str] = {}

        def _hit_response_text(hit: dict) -> str:
            return "\n".join([
                str(hit.get("doc_id") or ""),
                str(hit.get("title") or ""),
                str(hit.get("heading_path") or ""),
                str(hit.get("snippet") or ""),
            ])

        def _hit_doc_body(hit: dict) -> str:
            doc_id = str(hit.get("doc_id") or "")
            if not doc_id:
                return ""
            if doc_id not in body_cache:
                try:
                    full = Path(_fs_path(resolve_in_vault(ctx.vault_root, doc_id)))
                    body_cache[doc_id] = full.read_text(encoding="utf-8", errors="replace") if full.is_file() else ""
                except (OSError, PathTraversalError, VaultError):
                    body_cache[doc_id] = ""
            return body_cache[doc_id]

        def _match_canaries(texts: list[str], canaries: list[str] | tuple[str, ...]) -> list[str]:
            if not canaries or not texts:
                return []
            hay_low = [t.lower() for t in texts]
            hay_fold = [fold_tr(t) for t in texts]
            found: list[str] = []
            for cn in canaries:
                cn_low = cn.lower()
                cn_fold = fold_tr(cn)
                if any((cn_low in tl) or (cn_fold and cn_fold in tf) for tl, tf in zip(hay_low, hay_fold)):
                    found.append(cn)
            return found

        def _eval_one(
            proj: str | None,
            query: str,
            expected: str | None,
            initial_rank=None,
            kind=None,
            *,
            is_holdout: bool = False,
            forbidden: list[str] | tuple[str, ...] = (),
            canaries: list[str] | tuple[str, ...] = (),
            expect_empty: bool = False,
            tags: list[str] | tuple[str, ...] = (),
        ) -> dict:
            hits = search_vault(
                conn, query, project=proj, limit=search_cap,
                reranker=gate_reranker, synonym_groups=syn_groups,
                tags=list(tags) if tags else None,
            )
            ids = [r["doc_id"] for r in hits]
            if expected:
                rank = (ids.index(expected) + 1) if expected in ids else None
                hit3: bool | None = rank is not None and rank <= 3
            else:
                rank = None
                hit3 = None
            candidates: list[str] = []
            if expected and not hit3:
                try:
                    full = Path(_fs_path(resolve_in_vault(ctx.vault_root, expected)))
                    if full.is_file():
                        em, eb = parse_markdown(full.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n"))
                        _assert_access(expected, em, proj)
                        candidates = missing_query_terms(query, str(em.get("title") or "") + "\n" + eb)
                except (OSError, PathTraversalError, VaultError):
                    pass
            row: dict = {
                "project": proj,
                "query": query,
                "expected": expected,
                "rank": rank,
                "hit3": hit3,
                "top3": ids[:3],
                "synonym_candidates": candidates,
            }
            if initial_rank is not None or kind is None:
                row["initial_rank"] = initial_rank
            if kind is not None:
                row["kind"] = kind
            if is_holdout:
                visible_hits = hits[:req_limit]
                visible_ids = [r["doc_id"] for r in visible_hits]
                forb_set = set(forbidden)
                forbidden_hits = [doc_id for doc_id in visible_ids if doc_id in forb_set]
                canary_leaks = _match_canaries([_hit_response_text(h) for h in visible_hits], canaries)
                canary_in_doc = _match_canaries([_hit_doc_body(h) for h in visible_hits], canaries)
                empty_ok = (len(visible_hits) == 0) if expect_empty else True
                expected_ok = True if expected is None else bool(hit3)
                row["actual_count"] = len(visible_hits)
                row["expect_empty"] = expect_empty
                row["forbidden_hits"] = forbidden_hits
                row["canary_leaks"] = canary_leaks
                row["canary_in_returned_doc"] = canary_in_doc
                row["passed"] = expected_ok and empty_ok and not forbidden_hits and not canary_leaks and not canary_in_doc
            return row

        miss_rows = [
            _eval_one(m.get("project"), m["query"], m["expected"], initial_rank=m.get("initial_rank"))
            for m in misses
        ]
        miss_hit3 = sum(1 for r in miss_rows if r["hit3"])
        miss_summary = {
            "total": len(miss_rows),
            "hit3": miss_hit3,
            "still_missed": len(miss_rows) - miss_hit3,
            "out_of_limit": sum(1 for r in miss_rows if r["rank"] is None),
            "rows": miss_rows,
        }

        holdout_summary = None
        if holdout_cases is not None:
            h_rows = [
                _eval_one(
                    c.get("project"),
                    c["query"],
                    c.get("expected"),
                    kind=c.get("kind"),
                    is_holdout=True,
                    forbidden=c.get("forbidden") or (),
                    canaries=c.get("canaries") or (),
                    expect_empty=bool(c.get("expect_empty")),
                    tags=c.get("tags") or (),
                )
                for c in holdout_cases
            ]
            h_expected_total = sum(1 for r in h_rows if r["expected"])
            h_hit3 = sum(1 for r in h_rows if r["expected"] and r["hit3"])
            h_passed = sum(1 for r in h_rows if r["passed"])
            holdout_summary = {
                "total": len(h_rows),
                "expected_total": h_expected_total,
                "hit3": h_hit3,
                "out_of_limit": sum(1 for r in h_rows if r["expected"] and r["rank"] is None),
                "passed": h_passed,
                "failed": len(h_rows) - h_passed,
                "forbidden_violations": sum(1 for r in h_rows if r["forbidden_hits"]),
                "canary_leaks": sum(1 for r in h_rows if r["canary_leaks"]),
                "canary_in_returned_doc": sum(1 for r in h_rows if r["canary_in_returned_doc"]),
                "unexpected_non_empty": sum(1 for r in h_rows if r["expect_empty"] and r["actual_count"] > 0),
                "invalid_cases": holdout_invalid,
                "rows": h_rows,
            }
    finally:
        conn.close()

    return {"misses": miss_summary, "holdout": holdout_summary}


# ---------------------------------------------------------------- oturum yazim dokumu & geri alma onizlemesi


def _attach_session_meta(out: dict, sess: _Session) -> dict:
    if sess.session_tag:
        out["session"] = sess.session_tag
    if sess.writelog_error:
        out["writelog"] = "failed"
        out["writelog_warning"] = (
            f"Not kaydedildi ancak oturum günlüğüne (writelog.jsonl) yazılamadı: {sess.writelog_error}"
        )
    return out


def _doc_visible_in_scope(doc_id: str, rec_project: str | None, scope_project: str | None) -> bool:
    if scope_project is None:
        return True
    if doc_id.startswith(f"projects/{scope_project}/"):
        return True
    if doc_id.startswith("knowledge/") or doc_id in ("Core.md", "Kurallar.md"):
        return True
    if doc_id.startswith("receipts/"):
        return rec_project == scope_project
    return False


def _match_session_row(row: dict, session_id: str, harness: str | None) -> bool:
    r_sess = row.get("session")
    if not r_sess:
        return False
    r_har = row.get("harness") or row.get("actor") or "mcp"
    if harness:
        h = slugify(harness, 20)
        if r_har != h:
            return False
        want = _normalize_session_tag(session_id, h)
        return r_sess == want or r_sess == session_id.strip()
    raw_s = session_id.strip()
    if r_sess == raw_s:
        return True
    want_for_row = _normalize_session_tag(raw_s, r_har)
    return r_sess == want_for_row


def _current_file_sha(root: Path, doc_id: str) -> str | None:
    try:
        full = resolve_in_vault(root, doc_id)
        fs_full = _fs_path(full)
        if not os.path.isfile(fs_full):
            return None
        return sha256_bytes(Path(fs_full).read_bytes())
    except (OSError, PathTraversalError):
        return None


def _analyze_session_note(
    root: Path,
    state_dir: Path,
    doc_id: str,
    all_doc_rows: list[dict],
    target_session: str,
    target_harness: str,
) -> dict:
    """Bir oturumun tek bir not uzerindeki degisikliklerini ve salt-okuma geri alma durumunu cozumler."""
    def _is_own(r: dict) -> bool:
        return r.get("session") == target_session and (r.get("harness") or r.get("actor")) == target_harness

    own_indices = [i for i, r in enumerate(all_doc_rows) if _is_own(r)]
    first_own = all_doc_rows[own_indices[0]]
    last_own = all_doc_rows[own_indices[-1]]
    current_sha = _current_file_sha(root, doc_id)

    later_rows = all_doc_rows[own_indices[-1] + 1 :]
    later_writers: list[str] = []
    for lr in later_rows:
        if not _is_own(lr):
            label = lr.get("session") or f"{lr.get('harness') or lr.get('actor') or 'unknown'} (oturumsuz)"
            if label not in later_writers:
                later_writers.append(label)

    modified_by_other = bool(later_writers)
    modified_externally = (
        not modified_by_other and current_sha is not None and current_sha != last_own.get("after_sha256")
    )
    if modified_externally:
        later_writers.append("external")

    # Son kendi yazimdan geriye kesintisiz zinciri izle (arada baska yazici yoksa oturumun ilk before_sha256'sina iner)
    chain_writes = 1
    target_sha = last_own.get("before_sha256")
    chain_break = False
    for idx in range(own_indices[-1] - 1, -1, -1):
        r = all_doc_rows[idx]
        if not _is_own(r) or r.get("after_sha256") != target_sha:
            if any(_is_own(earlier) for earlier in all_doc_rows[: idx + 1]):
                chain_break = True
            break
        chain_writes += 1
        target_sha = r.get("before_sha256")

    backup_path = (
        writelog.find_backup_for_sha(state_dir, _backup_dir_for_doc(state_dir, doc_id), target_sha)
        if target_sha is not None
        else None
    )
    backup_available = backup_path is not None

    if modified_by_other:
        action = "skip"
        reason_code = "modified_by_other_session"
        reason = f"Sonradan başka oturum/ajan değiştirdi ({', '.join(later_writers)}); kör geri alma güvensiz."
    elif current_sha is None:
        action = "skip"
        reason_code = "note_deleted"
        reason = "Not diskten silinmiş."
    elif modified_externally:
        action = "skip"
        reason_code = "modified_externally"
        reason = "Oturumdan sonra dosya dışarıdan değiştirilmiş; kör geri alma güvensiz."
    elif target_sha is None:
        action = "skip"
        reason_code = "created_by_session"
        reason = "Not bu oturumda yeni oluşturuldu; geri dönülecek önceki sürüm yok."
    elif target_sha == current_sha:
        action = "already_at_target"
        reason_code = "already_at_target"
        reason = "Dosya zaten hedef önceki sürümle aynı."
    elif backup_available:
        action = "candidate"
        reason_code = "backup_verified"
        reason = "Bayt-birebir yedek doğrulandı; güvenli geri alma adayı (dosyaya dokunulmadı)."
    else:
        action = "skip"
        reason_code = "missing_backup"
        reason = "Önceki sürümün bayt-birebir yedeği bulunamadı."

    out = {
        "doc_id": doc_id,
        "session": target_session,
        "harness": target_harness,
        "writes": len(own_indices),
        "chain_writes": chain_writes,
        "first_ts": first_own.get("ts"),
        "last_ts": last_own.get("ts"),
        "actions": sorted({r.get("action") or "" for r in all_doc_rows if _is_own(r)} - {""}),
        "before_sha256": target_sha,
        "after_sha256": last_own.get("after_sha256"),
        "current_sha256": current_sha,
        "modified_after": modified_by_other or modified_externally,
        "later_writers": later_writers,
        "backup_available": backup_available,
        "backup_path": backup_path,
        "undo_action": action,
        "reason_code": reason_code,
        "reason": reason,
    }
    if chain_break:
        out["chain_break"] = True
    return out


def session_writes(
    vault_root,
    session_id: str | None = None,
    harness: str | None = None,
    project: str | None = None,
    limit: int = 50,
    state_dir=None,
) -> dict:
    """state_dir/writelog.jsonl uzerinden oturumda degisen notlari salt-okuma raporlar."""
    ctx = _ctx(vault_root, state_dir)
    all_rows = writelog.load_writelog(ctx.state_dir, now=_now())
    visible_rows = [r for r in all_rows if _doc_visible_in_scope(r["doc_id"], r.get("project"), project)]

    if not (session_id and str(session_id).strip()):
        # Oturum verilmediyse son oturum ozetlerini ve oturumsuz yazim sayisini listele
        by_sess: dict[tuple[str, str], dict] = {}
        unassigned_writes = 0
        for r in visible_rows:
            s_tag = r.get("session")
            h_tag = r.get("harness") or r.get("actor") or "mcp"
            if harness and h_tag != slugify(harness, 20):
                continue
            if not s_tag:
                unassigned_writes += 1
                continue
            key = (s_tag, h_tag)
            rec = by_sess.get(key)
            if rec is None:
                rec = {"session": s_tag, "harness": h_tag, "writes": 0, "docs": set(), "last_ts": r.get("ts") or ""}
                by_sess[key] = rec
            rec["writes"] += 1
            rec["docs"].add(r["doc_id"])
            if (r.get("ts") or "") > rec["last_ts"]:
                rec["last_ts"] = r.get("ts") or ""
        sessions = sorted(by_sess.values(), key=lambda x: x["last_ts"], reverse=True)[: max(1, int(limit))]
        return {
            "status": "ok",
            "retention_days": writelog.WRITELOG_RETENTION_DAYS,
            "project": project,
            "unassigned_writes": unassigned_writes,
            "sessions": [
                {
                    "session": s["session"],
                    "harness": s["harness"],
                    "writes": s["writes"],
                    "note_count": len(s["docs"]),
                    "last_ts": s["last_ts"],
                }
                for s in sessions
            ],
        }

    matched_all = [r for r in all_rows if _match_session_row(r, str(session_id), harness)]
    matched = [r for r in matched_all if _doc_visible_in_scope(r["doc_id"], r.get("project"), project)]
    out_of_scope_writes = sum(
        1 for r in matched_all
        if not _doc_visible_in_scope(r["doc_id"], r.get("project"), project)
        and (project is None or r.get("project") == project)
    )
    pairs = sorted({(r["session"], r.get("harness") or r.get("actor") or "mcp") for r in matched})
    if not pairs:
        return {
            "status": "ok",
            "retention_days": writelog.WRITELOG_RETENTION_DAYS,
            "project": project,
            "session": str(session_id),
            "harness": slugify(harness, 20) if harness else None,
            "out_of_scope_writes": out_of_scope_writes,
            "notes": [],
        }

    by_doc: dict[str, list[dict]] = {}
    for r in all_rows:
        by_doc.setdefault(r["doc_id"], []).append(r)

    notes: list[dict] = []
    for s_tag, h_tag in pairs:
        doc_ids = sorted({r["doc_id"] for r in matched if r["session"] == s_tag and (r.get("harness") or r.get("actor") or "mcp") == h_tag})
        for doc_id in doc_ids:
            notes.append(_analyze_session_note(ctx.vault_root, ctx.state_dir, doc_id, by_doc[doc_id], s_tag, h_tag))
    return {
        "status": "ok",
        "retention_days": writelog.WRITELOG_RETENTION_DAYS,
        "project": project,
        "session": pairs[0][0] if len(pairs) == 1 else str(session_id),
        "harness": pairs[0][1] if len(pairs) == 1 else None,
        "matched_sessions": [{"session": s, "harness": h} for s, h in pairs],
        "out_of_scope_writes": out_of_scope_writes,
        "notes": notes[: max(1, int(limit))],
    }


def session_undo_preview(
    vault_root,
    session_id: str,
    harness: str | None = None,
    project: str | None = None,
    state_dir=None,
) -> dict:
    """Belirtilen oturum icin salt-okuma geri alma plani uretir; hicbir dosyaya dokunmaz."""
    if not session_id or not str(session_id).strip():
        raise ValueError("session_id zorunludur.")
    ctx = _ctx(vault_root, state_dir)
    all_rows = writelog.load_writelog(ctx.state_dir, now=_now())
    matched_all = [r for r in all_rows if _match_session_row(r, str(session_id), harness)]
    matched = [r for r in matched_all if _doc_visible_in_scope(r["doc_id"], r.get("project"), project)]
    out_of_scope_writes = sum(
        1 for r in matched_all
        if not _doc_visible_in_scope(r["doc_id"], r.get("project"), project)
        and (project is None or r.get("project") == project)
    )
    pairs = sorted({(r["session"], r.get("harness") or r.get("actor") or "mcp") for r in matched})
    if len(pairs) > 1:
        labels = ", ".join(f"{s} ({h})" for s, h in pairs)
        raise ValueError(f"Bu oturum kimliği birden fazla istemcide geçiyor ({labels}); --harness / harness belirtin.")
    if not pairs:
        return {
            "status": "ok",
            "applied": False,
            "retention_days": writelog.WRITELOG_RETENTION_DAYS,
            "project": project,
            "session": str(session_id),
            "harness": slugify(harness, 20) if harness else None,
            "out_of_scope_writes": out_of_scope_writes,
            "notes": [],
            "summary": {"candidates": 0, "skipped": 0, "already_at_target": 0},
        }

    s_tag, h_tag = pairs[0]
    by_doc: dict[str, list[dict]] = {}
    for r in all_rows:
        by_doc.setdefault(r["doc_id"], []).append(r)

    doc_ids = sorted({r["doc_id"] for r in matched})
    notes = [_analyze_session_note(ctx.vault_root, ctx.state_dir, doc_id, by_doc[doc_id], s_tag, h_tag) for doc_id in doc_ids]
    return {
        "status": "ok",
        "applied": False,
        "retention_days": writelog.WRITELOG_RETENTION_DAYS,
        "project": project,
        "session": s_tag,
        "harness": h_tag,
        "out_of_scope_writes": out_of_scope_writes,
        "notes": notes,
        "summary": {
            "candidates": sum(1 for n in notes if n["undo_action"] == "candidate"),
            "skipped": sum(1 for n in notes if n["undo_action"] == "skip"),
            "already_at_target": sum(1 for n in notes if n["undo_action"] == "already_at_target"),
        },
    }
