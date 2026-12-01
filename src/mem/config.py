"""Profil (work / personal / ozel) ve state dizini yonetimi, izinli repo beyaz listesi."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .lock import atomic_write_text, read_text_retry
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
DLP_MODES = ("block", "redact", "off")
ADVISOR_MODES = ("off", "gemini")
VAULT_SCOPE = "_vault"


class ProfileError(ValueError):
    """Profil bulunamadi veya gecersiz."""


@dataclass
class Profile:
    name: str
    vault_root: str
    state_dir: str
    dlp_mode: str
    advisor: str = "off"

    def to_dict(self) -> dict:
        data = {
            "vault_root": self.vault_root,
            "state_dir": self.state_dir,
            "dlp_mode": self.dlp_mode,
        }
        if self.advisor != "off":  # eski profiles.json bicimi korunur
            data["advisor"] = self.advisor
        return data


# ---------------------------------------------------------------- yollar


def mem_home() -> Path:
    env = os.environ.get("MEM_HOME")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "mem-engine"
    return Path.home() / ".local" / "share" / "mem-engine"


def profiles_path() -> Path:
    return mem_home() / "profiles.json"


def default_state_dir(profile_name: str) -> Path:
    return mem_home() / "state" / profile_name


def advisor_config_path() -> Path:
    """Harici danisman ayarlari (API anahtari dahil); kasa DISINDA, MEM_HOME altinda."""
    return mem_home() / "advisor.json"


def default_vault_dir(profile_name: str) -> Path:
    if os.environ.get("MEM_HOME"):
        return mem_home() / "vaults" / profile_name
    return Path.home() / "MemVault" / profile_name


def norm_path(p) -> str:
    """Karsilastirma icin normalize yol: realpath, `/` ayiracli, kucuk harf."""
    s = os.path.realpath(os.path.abspath(str(p)))
    s = s.replace("\\", "/")
    if len(s) > 1 and s.endswith("/") and not re.match(r"^[A-Za-z]:/$", s):
        s = s.rstrip("/")
    return s.lower()


def is_within(child, parent) -> bool:
    c = norm_path(child)
    p = norm_path(parent)
    if c == p:
        return True
    if not p.endswith("/"):
        p += "/"
    return c.startswith(p)


def ensure_state_outside(vault_root, state_dir) -> None:
    """state_dir ile vault_root kesisemez (iki yonlu)."""
    if is_within(state_dir, vault_root) or is_within(vault_root, state_dir):
        raise ValueError(
            "state_dir kasa (vault_root) ile kesisemez: indeks ve kilit dosyalari kasanin disinda olmali."
        )


def default_dlp_mode(profile_name: str) -> str:
    return "block" if profile_name == "work" else "redact"


def can_use_advisor(profile_name: str, dlp_mode: str) -> bool:
    """Harici danisman YALNIZ `work` olmayan ve dlp_mode != block profillerde acilabilir."""
    return (profile_name or "").strip().lower() != "work" and dlp_mode != "block"


def validate_advisor_mode(advisor: str | None, profile_name: str, dlp_mode: str) -> str:
    """None/bos -> "off"; gecersiz mod veya yasakli profil/DLP birlesimi ValueError."""
    mode = (advisor or "off").strip().lower() or "off"
    if mode not in ADVISOR_MODES:
        raise ValueError(f"Gecersiz advisor modu: {advisor!r} (izinli: {ADVISOR_MODES})")
    if mode != "off" and not can_use_advisor(profile_name, dlp_mode):
        raise ValueError(
            "Harici danisman (advisor) `work` profilinde veya dlp_mode=block kasalarda kullanilamaz; "
            "bu profiller hava bosluklu kalir."
        )
    return mode


# ---------------------------------------------------------------- profiller


def _load_registry() -> dict:
    path = profiles_path()
    if not path.exists():
        return {"schema": 1, "default": None, "profiles": {}}
    try:
        data = json.loads(read_text_retry(path))
    except (OSError, ValueError) as exc:
        raise ProfileError(f"profiles.json okunamadi: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError("profiles.json gecersiz")
    data.setdefault("profiles", {})
    data.setdefault("default", None)
    return data


def _save_registry(data: dict) -> None:
    atomic_write_text(profiles_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _stored_advisor(entry: dict) -> str:
    val = entry.get("advisor") or "off"
    return val if val in ADVISOR_MODES else "off"


def list_profiles() -> list[Profile]:
    data = _load_registry()
    out = []
    for name, p in data["profiles"].items():
        out.append(
            Profile(
                name=name,
                vault_root=p["vault_root"],
                state_dir=p.get("state_dir") or str(default_state_dir(name)),
                dlp_mode=p.get("dlp_mode") or default_dlp_mode(name),
                advisor=_stored_advisor(p),
            )
        )
    return out


def create_profile(name: str, vault_root, state_dir=None, dlp_mode: str | None = None,
                   advisor: str | None = None) -> Profile:
    if not PROFILE_NAME_RE.match(name or ""):
        raise ProfileError(f"Gecersiz profil adi: {name!r}")
    mode = dlp_mode or default_dlp_mode(name)
    if mode not in DLP_MODES:
        raise ValueError(f"Gecersiz dlp_mode: {mode!r}")
    vroot = os.path.abspath(str(vault_root))
    sdir = os.path.abspath(str(state_dir)) if state_dir else str(default_state_dir(name))
    adv = validate_advisor_mode(advisor, name, mode)
    ensure_state_outside(vroot, sdir)
    data = _load_registry()
    prof = Profile(name, vroot, sdir, mode, adv)
    data["profiles"][name] = prof.to_dict()
    if not data.get("default"):
        data["default"] = name
    _save_registry(data)
    return prof


def set_profile_advisor(name: str, advisor: str) -> Profile:
    """Kayitli profilin advisor modunu kalici degistirir (work/block icin gemini reddedilir)."""
    data = _load_registry()
    entry = data["profiles"].get(name)
    if entry is None:
        raise ProfileError(f"Profil bulunamadi: {name!r}. Kayitli profiller: {sorted(data['profiles'])}")
    vroot = entry["vault_root"]
    mode = entry.get("dlp_mode") or default_dlp_mode(name)
    meta_path = vault_meta_path(vroot)
    meta: dict | None = None
    if meta_path.exists():
        try:
            meta = read_vault_meta(vroot)
        except ValueError:
            meta = None
    name_check = "work" if meta and (meta.get("profile") or "").strip().lower() == "work" else name
    mode_check = "block" if meta and meta.get("dlp_mode") == "block" else mode
    adv = validate_advisor_mode(advisor, name_check, mode_check)
    if adv == "off":
        entry.pop("advisor", None)
    else:
        entry["advisor"] = adv
    _save_registry(data)
    if isinstance(meta, dict):
        if adv == "off":
            meta.pop("advisor", None)
        else:
            meta["advisor"] = adv
        atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    state = entry.get("state_dir") or str(default_state_dir(name))
    return Profile(name, vroot, state, mode, adv)


def get_profile(name: str | None = None) -> Profile:
    data = _load_registry()
    profiles = data["profiles"]
    wanted = name or os.environ.get("MEM_PROFILE") or data.get("default")
    if not wanted:
        if len(profiles) == 1:
            wanted = next(iter(profiles))
        else:
            raise ProfileError("Profil secilmedi ve kayitli varsayilan profil yok. `mem init` calistirin.")
    if wanted not in profiles:
        raise ProfileError(f"Profil bulunamadi: {wanted!r}. Kayitli profiller: {sorted(profiles)}")
    p = profiles[wanted]
    state = p.get("state_dir") or str(default_state_dir(wanted))
    ensure_state_outside(p["vault_root"], state)
    return Profile(wanted, p["vault_root"], state, p.get("dlp_mode") or default_dlp_mode(wanted),
                   _stored_advisor(p))


def profile_for_vault(vault_root) -> Profile | None:
    for p in list_profiles():
        if norm_path(p.vault_root) == norm_path(vault_root):
            return p
    return None


# ---------------------------------------------------------------- kasa meta


def vault_meta_path(vault_root) -> Path:
    return Path(vault_root) / ".mem-vault.json"


def read_vault_meta(vault_root) -> dict:
    path = vault_meta_path(vault_root)
    if not path.exists():
        raise ValueError(f"Kasa baslatilmamis (.mem-vault.json yok): {vault_root}")
    try:
        return json.loads(read_text_retry(path))
    except (OSError, ValueError) as exc:
        raise ValueError(f".mem-vault.json okunamadi: {exc}") from exc


def new_vault_meta(profile_name: str, dlp_mode: str, advisor: str = "off") -> dict:
    meta = {
        "schema": 1,
        "profile": profile_name,
        "dlp_mode": dlp_mode,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    if advisor != "off":
        meta["advisor"] = advisor
    return meta


def _advisor_context(vault_root) -> tuple[dict, Profile | None, str, str]:
    try:
        meta = read_vault_meta(vault_root)
    except ValueError:
        meta = {}
    try:
        prof = profile_for_vault(vault_root)
    except ProfileError:
        prof = None
    name = (prof.name if prof else None) or meta.get("profile") or "default"
    dlp_mode = (prof.dlp_mode if prof else None) or meta.get("dlp_mode") or default_dlp_mode(name)
    # Savunma derinligi: profil kaydi ile kasa meta'sindan biri bile work/block diyorsa kapali kal.
    if "work" in {(meta.get("profile") or "").strip().lower(), name.strip().lower()}:
        name = "work"
    if "block" in {meta.get("dlp_mode"), dlp_mode}:
        dlp_mode = "block"
    return meta, prof, name, dlp_mode


def advisor_identity(vault_root) -> tuple[str, str]:
    """(profil_adi, dlp_modu) - danisman kapisi icin en kisitlayici birlesim."""
    _meta, _prof, name, dlp_mode = _advisor_context(vault_root)
    return name, dlp_mode


def effective_advisor_mode(vault_root, explicit: str | None = None) -> str:
    """Etkin danisman modu: acik istek > MEM_ADVISOR > profil > kasa meta > "off".

    Acik istek (CLI/arg) yasakli profilde ValueError verir; ortam/profil kaynakli istek
    yasakli profilde sessizce "off" olur (work asla harici cagri yapmaz).
    """
    meta, prof, name, dlp_mode = _advisor_context(vault_root)
    if explicit:
        return validate_advisor_mode(explicit, name, dlp_mode)
    wanted = (os.environ.get("MEM_ADVISOR") or "").strip().lower()
    if wanted not in ADVISOR_MODES:
        wanted = ""
    if not wanted:
        wanted = (prof.advisor if prof else None) or meta.get("advisor") or "off"
    if wanted not in ADVISOR_MODES or not can_use_advisor(name, dlp_mode):
        return "off"
    return wanted


def resolve_state_dir(vault_root, state_dir=None) -> Path:
    """Acik state_dir > profiles.json eslesmesi > MEM_HOME/state/<profil>."""
    if state_dir:
        sdir = Path(state_dir)
    else:
        prof = profile_for_vault(vault_root)
        if prof is not None:
            sdir = Path(prof.state_dir)
        else:
            try:
                name = read_vault_meta(vault_root).get("profile") or "default"
            except ValueError:
                name = "default"
            sdir = default_state_dir(name)
    ensure_state_outside(vault_root, sdir)
    return sdir


# ---------------------------------------------------------------- projeler


def projects_file(vault_root) -> Path:
    return Path(vault_root) / "projects.json"


def load_projects(vault_root) -> list[dict]:
    path = projects_file(vault_root)
    if not path.exists():
        return []
    try:
        data = json.loads(read_text_retry(path))
    except (OSError, ValueError):
        return []
    projects = data.get("projects", []) if isinstance(data, dict) else []
    return [p for p in projects if isinstance(p, dict) and p.get("slug")]


def save_projects(vault_root, projects: list[dict]) -> None:
    atomic_write_text(
        projects_file(vault_root),
        json.dumps({"projects": projects}, ensure_ascii=False, indent=2) + "\n",
    )


def get_project(vault_root, slug: str) -> dict | None:
    for p in load_projects(vault_root):
        if p["slug"] == slug:
            return p
    return None


def resolve_project(vault_root, cwd) -> dict | None:
    """cwd izinli roots icindeyse projeyi, kasa icindeyse `_vault` kapsamini, yoksa None (en uzun kok kazanir)."""
    if not cwd:
        return None
    best = None
    best_len = -1
    if is_within(cwd, vault_root):
        best = {"slug": VAULT_SCOPE, "name": VAULT_SCOPE, "roots": [str(vault_root)], "description": ""}
        best_len = len(norm_path(vault_root))
    for proj in load_projects(vault_root):
        for root in proj.get("roots", []):
            if is_within(cwd, root):
                n = len(norm_path(root))
                if n > best_len:
                    best, best_len = proj, n
    return best


# ---------------------------------------------------------------- bootstrap butcesi

DEFAULT_BOOTSTRAP_BUDGET = 12000
MIN_BOOTSTRAP_BUDGET = 500
MAX_BOOTSTRAP_BUDGET = 50000
BOOTSTRAP_MODES = ("full", "map")
DEFAULT_BOOTSTRAP_MODE = "full"


def validate_bootstrap_mode(value) -> str:
    if not isinstance(value, str):
        raise ValueError("bootstrap_mode 'full' veya 'map' olmalı.")
    norm = value.strip().lower()
    if norm not in BOOTSTRAP_MODES:
        raise ValueError(f"Geçersiz bootstrap_mode: {value!r} (izin verilenler: {', '.join(BOOTSTRAP_MODES)}).")
    return norm


def resolve_bootstrap_mode(
    vault_root, project: str | None = None, override: str | None = None, strict: bool = False
) -> str:
    """Oncelik sirasi: cagri override -> proje bootstrap_mode -> kasa bootstrap_mode -> 'full'."""
    if override is not None:
        return validate_bootstrap_mode(override)
    if project:
        proj = get_project(vault_root, project)
        if proj and proj.get("bootstrap_mode") is not None:
            try:
                return validate_bootstrap_mode(proj["bootstrap_mode"])
            except ValueError:
                if strict:
                    raise
    try:
        meta = read_vault_meta(vault_root)
    except ValueError:
        meta = {}
    if meta.get("bootstrap_mode") is not None:
        try:
            return validate_bootstrap_mode(meta["bootstrap_mode"])
        except ValueError:
            if strict:
                raise
    return DEFAULT_BOOTSTRAP_MODE


def validate_budget_chars(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("budget_chars tamsayı olmalı.")
    if value < MIN_BOOTSTRAP_BUDGET or value > MAX_BOOTSTRAP_BUDGET:
        raise ValueError(f"budget_chars {MIN_BOOTSTRAP_BUDGET}..{MAX_BOOTSTRAP_BUDGET} aralığında olmalı.")
    return value


def resolve_bootstrap_budget(
    vault_root, project: str | None = None, override: int | None = None, strict: bool = False
) -> int:
    """Oncelik sirasi: cagri override -> proje bootstrap_budget_chars -> kasa bootstrap_budget_chars -> 12000."""
    if override is not None:
        return validate_budget_chars(override)
    if project:
        proj = get_project(vault_root, project)
        if proj and proj.get("bootstrap_budget_chars") is not None:
            try:
                return validate_budget_chars(proj["bootstrap_budget_chars"])
            except ValueError:
                if strict:
                    raise
    try:
        meta = read_vault_meta(vault_root)
    except ValueError:
        meta = {}
    if meta.get("bootstrap_budget_chars") is not None:
        try:
            return validate_budget_chars(meta["bootstrap_budget_chars"])
        except ValueError:
            if strict:
                raise
    return DEFAULT_BOOTSTRAP_BUDGET


# ---------------------------------------------------------------- esanlamlilar (offline arama)


def synonyms_file(vault_root) -> Path:
    return Path(vault_root) / "synonyms.json"


def _parse_synonym_groups(data) -> list[list[str]]:
    """synonyms.json icerigini normalleştirilmiş esanlamli gruplarina (list[list[str]]) donusturur."""
    raw_groups: list[list[str]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list):
                raw_groups.append([str(x).strip() for x in item if isinstance(x, str) and x.strip()])
    elif isinstance(data, dict):
        if isinstance(data.get("groups"), list):
            for item in data["groups"]:
                if isinstance(item, list):
                    raw_groups.append([str(x).strip() for x in item if isinstance(x, str) and x.strip()])
        else:
            for k, v in data.items():
                if not isinstance(k, str) or not k.strip():
                    continue
                if isinstance(v, list):
                    grp = [k.strip()] + [str(x).strip() for x in v if isinstance(x, str) and x.strip()]
                    raw_groups.append(grp)
    return [g for g in raw_groups if len(g) >= 2]


def load_synonyms(vault_root, strict: bool = False) -> list[list[str]]:
    """Kasa icindeki istege bagli synonyms.json dosyasini yukler (yoksa [])."""
    path = synonyms_file(vault_root)
    if not path.is_file():
        return []
    try:
        data = json.loads(read_text_retry(path))
    except (OSError, ValueError):
        if strict:
            raise
        return []
    if not isinstance(data, (list, dict)):
        if strict:
            raise ValueError("synonyms.json bir JSON nesnesi veya listesi olmalı.")
        return []
    return _parse_synonym_groups(data)
