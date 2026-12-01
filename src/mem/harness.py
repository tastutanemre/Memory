"""Devin Desktop, Antigravity, Claude ve Codex icin seffaf MCP + global kural blogu baglayicisi."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

from . import config
from .lock import atomic_write_text

BLOCK_START = "<!-- mem-bridge:start -->"
BLOCK_END = "<!-- mem-bridge:end -->"
TOML_START = "# mem-bridge:start"
TOML_END = "# mem-bridge:end"
HARNESSES = ("devin", "antigravity", "claude", "claude-desktop", "codex")
HARNESS_FAMILY: dict[str, str] = {
    "claude-desktop": "claude",
}


def harness_family(name: str) -> str:
    """Istemci adini arac ailesine esler (tabloda yoksa kendi adini dondurur)."""
    return HARNESS_FAMILY.get(name, name)

RULE_BLOCK = f"""{BLOCK_START}
## Hafıza (mem) köprüsü

`mem` MCP sunucusu bağlıysa şu kurallara uy:

- Oturum başında `memory_bootstrap` çağır (cwd olarak aktif çalışma alanı yolunu ver) ve dönen kuralları uygula.
- Her `memory_*` çağrısında aktif çalışma alanı yolunu `cwd` parametresiyle gönder (sunucu IDE'nin başlattığı dizinde çalışır, repo dizininde değil).
- Mimari/ürün kararı verildiğinde `memory_decide` ile kaydet; eski bir kararın yerine geçiyorsa `supersedes` ver (`duplicate_warning` veya `advisor_warning` dönerse kullanıcı onayı olmadan `force=true` kullanma).
- Kullanıcı seni düzelttiğinde kalıcı kuralı `memory_rule` ile kaydet.
- Anlamlı bir iş bitince `memory_finish` ile özet, açık konular ve kaynakları yaz. Yeni açık konuyu `add_threads` ile ekle (başka oturumların maddelerini kapatmaz); biten maddeyi `close_threads` ile kimlik `t:...` veya tam metin vererek kapat. `open_threads` bu istemcinin tüm açık konu listesini baştan yazar; aynı istemcinin paralel oturumları varsa kullanma.
- `memory_bootstrap` `status: unregistered_workspace` dönerse bu repo hafıza beyaz listesinde değildir:
  hafızaya HİÇBİR ŞEY yazma ve hafızadan hiçbir bilgi aktarma.
- Parola, token, anahtar, bağlantı dizesi ve kişisel veriyi hafızaya asla yazma.
{BLOCK_END}
"""


# ---------------------------------------------------------------- yollar


def _home(override) -> Path:
    return Path(override) if override else Path.home()


def _devin_dir(override) -> Path:
    if override:
        return Path(override) / "devin"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "devin"
    return Path.home() / ".config" / "devin"


def _claude_desktop_config(override) -> Path:
    if override:
        return Path(override) / "claude-desktop" / "claude_desktop_config.json"
    if os.name == "nt":
        localappdata = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        msix_root = localappdata / "Claude-Data"
        if msix_root.is_dir():
            matches = sorted(msix_root.glob("claude_*/claude_desktop_config.json"))
            if matches:
                return matches[-1]
            dirs = sorted(p for p in msix_root.glob("claude_*") if p.is_dir())
            if dirs:
                return dirs[-1] / "claude_desktop_config.json"
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return appdata / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def default_mem_py() -> Path:
    return Path(__file__).resolve().parents[2] / "mem.py"


def default_skill_source(mem_py_path=None) -> Path:
    mp = Path(mem_py_path) if mem_py_path else default_mem_py()
    return mp.resolve().parent / "skills" / "memory" / "SKILL.md"


def _skill_path(harness: str, override) -> Path | None:
    home = _home(override)
    if harness == "devin":
        return _devin_dir(override) / "skills" / "memory" / "SKILL.md"
    if harness == "antigravity":
        return home / ".gemini" / "config" / "skills" / "memory" / "SKILL.md"
    if harness == "claude":
        return home / ".claude" / "skills" / "memory" / "SKILL.md"
    if harness == "codex":
        return home / ".codex" / "skills" / "memory" / "SKILL.md"
    if harness == "claude-desktop":
        return None
    raise ValueError(f"Bilinmeyen harness: {harness!r}. Seçenekler: {', '.join(HARNESSES)}")


def detect_installed_harnesses(config_root_override=None) -> list[str]:
    """Diskte kurulu olan istemcileri HARNESSES sırasıyla tespit eder (olmayan klasör yaratmaz)."""
    home = _home(config_root_override)
    checks = {
        "devin": _devin_dir(config_root_override).is_dir(),
        "antigravity": (home / ".gemini").is_dir(),
        "claude": (home / ".claude").is_dir() or (home / ".claude.json").is_file(),
        "claude-desktop": _claude_desktop_config(config_root_override).parent.is_dir(),
        "codex": (home / ".codex").is_dir(),
    }
    return [h for h in HARNESSES if checks.get(h)]


def _extract_profile_arg(args) -> str:
    if not isinstance(args, list):
        return ""
    for i, item in enumerate(args):
        if item == "--profile" and i + 1 < len(args) and isinstance(args[i + 1], str):
            return args[i + 1]
        if isinstance(item, str) and item.startswith("--profile="):
            return item.split("=", 1)[1]
    return ""


def _extract_entry_profile(mem_entry: dict) -> str:
    prof = _extract_profile_arg(mem_entry.get("args"))
    if prof:
        return prof
    env = mem_entry.get("env")
    if isinstance(env, dict):
        env_prof = env.get("MEM_PROFILE")
        if isinstance(env_prof, str) and env_prof.strip():
            return env_prof.strip()
    return ""


def _is_mem_skill(text: str) -> bool:
    return "memory_bootstrap" in text and "name: memory" in text


def connected_harness_profile(harness: str, config_root_override=None) -> str | None:
    """İstemci MCP ayarında `mem` sunucusu tanımlıysa `--profile` (veya `env.MEM_PROFILE`) değerini döndürür.

    Tanımlı değilse veya okunamazsa `None`, tanımlı ama açık profil yoksa `""` döndürür.
    """
    t = _targets(harness, config_root_override)
    mcp_path: Path = t["mcp"]
    try:
        text = _read(mcp_path)
    except (OSError, UnicodeDecodeError):
        return None
    if text is None:
        return None
    if t["mcp_kind"] == "json":
        try:
            data = _json_load(mcp_path, text)
        except ValueError:
            return None
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            return None
        mem_entry = servers.get("mem")
        if not isinstance(mem_entry, dict):
            return None
        return _extract_entry_profile(mem_entry)
    try:
        data = tomllib.loads(text.lstrip("\ufeff"))
    except tomllib.TOMLDecodeError:
        return None
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return None
    mem_entry = servers.get("mem")
    if not isinstance(mem_entry, dict):
        return None
    return _extract_entry_profile(mem_entry)


def _targets(harness: str, override) -> dict:
    home = _home(override)
    if harness == "devin":
        d = _devin_dir(override)
        return {"mcp": d / "mcp_config.json", "mcp_kind": "json", "rules": d / "AGENTS.md"}
    if harness == "antigravity":
        return {"mcp": home / ".gemini" / "config" / "mcp_config.json", "mcp_kind": "json",
                "rules": home / ".gemini" / "config" / "GEMINI.md"}
    if harness == "claude":
        return {"mcp": home / ".claude.json", "mcp_kind": "json", "rules": home / ".claude" / "CLAUDE.md"}
    if harness == "claude-desktop":
        return {"mcp": _claude_desktop_config(override), "mcp_kind": "json", "rules": None, "vault_scope": True}
    if harness == "codex":
        return {"mcp": home / ".codex" / "config.toml", "mcp_kind": "toml", "rules": home / ".codex" / "AGENTS.md"}
    raise ValueError(f"Bilinmeyen harness: {harness!r}. Seçenekler: {', '.join(HARNESSES)}")


# ---------------------------------------------------------------- dosya yardimcilari


def _read(path: Path) -> str | None:
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _write(path: Path, text: str, dry_run: bool, original: str | None) -> str:
    if original is not None and original == text:
        return "unchanged"
    if dry_run:
        return "dry_run"
    if original is not None:
        bak = path.with_name(path.name + ".bak")
        if not bak.exists():
            atomic_write_text(bak, original)
    atomic_write_text(path, text)
    return "created" if original is None else "updated"


def _upsert_block(text: str | None, block: str, start: str, end: str, uninstall: bool) -> str | None:
    text = text or ""
    if start in text and end in text:
        pre, rest = text.split(start, 1)
        _, post = rest.split(end, 1)
        post = post[1:] if post.startswith("\n") else post
        if uninstall:
            out = (pre.rstrip("\n") + ("\n\n" if pre.strip() and post.strip() else "") + post.lstrip("\n")
                   if (pre.strip() or post.strip()) else "")
            return out if out.strip() else ""
        return pre + block.rstrip("\n") + "\n" + post
    if uninstall:
        return text
    if not text.strip():
        return block
    return text.rstrip("\n") + "\n\n" + block


def _json_load(path: Path, text: str | None) -> dict:
    if text is None or not text.strip():
        return {}
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except ValueError as exc:
        raise ValueError(f"{path} geçerli JSON değil; dokunulmadı: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} beklenen biçimde değil (nesne değil); dokunulmadı.")
    return data


def _mcp_entry(profile_name: str, mem_py: Path, python: str, vault_scope: bool = False,
               advisor: str | None = None, harness_name: str | None = None) -> dict:
    args = [str(mem_py), "mcp", "--profile", profile_name]
    if harness_name:
        args += ["--harness", harness_name]
    if vault_scope:
        args.append("--vault-scope")
    if advisor in config.ADVISOR_MODES:
        args += ["--advisor", advisor]
    return {"command": python, "args": args}


def _toml_block(entry: dict) -> str:
    args = ", ".join(json.dumps(a, ensure_ascii=False) for a in entry["args"])
    return (f"{TOML_START}\n[mcp_servers.mem]\ncommand = {json.dumps(entry['command'], ensure_ascii=False)}\n"
            f"args = [{args}]\n{TOML_END}\n")


def _validate_connect_advisor(profile_name: str, advisor: str | None,
                              proposed_dlp: str | None = None) -> str | None:
    if advisor is None or advisor == "":
        return None
    if not isinstance(advisor, str):
        raise ValueError(f"Gecersiz advisor modu: {advisor!r}")
    adv = advisor.strip().lower()
    if adv not in config.ADVISOR_MODES:
        raise ValueError(f"Gecersiz advisor modu: {advisor!r}")
    if adv == "off":
        return "off"
    if (profile_name or "").strip().lower() == "work":
        raise ValueError("`work` profili harici danisman (advisor) ile baglanamaz; hava bosluklu kalir.")
    if proposed_dlp is not None:
        return config.validate_advisor_mode(adv, profile_name, proposed_dlp)
    try:
        prof = config.get_profile(profile_name) if profile_name else None
    except config.ProfileError:
        prof = None
    if prof is not None:
        vname, vdlp = config.advisor_identity(prof.vault_root)
        name_eff = "work" if "work" in {prof.name.strip().lower(), vname.strip().lower()} else prof.name
        dlp_eff = "block" if "block" in {prof.dlp_mode, vdlp} else prof.dlp_mode
        return config.validate_advisor_mode(adv, name_eff, dlp_eff)
    return config.validate_advisor_mode(adv, profile_name, config.default_dlp_mode(profile_name))


# ---------------------------------------------------------------- ana islev


def connect_harness(harness: str, profile_name: str, config_root_override=None, dry_run: bool = False,
                    uninstall: bool = False, mem_py_path=None, python_exe: str | None = None,
                    advisor: str | None = None, install_skill: bool = False,
                    proposed_dlp: str | None = None) -> dict:
    """MCP kaydi + global kural blogu yazar (veya uninstall ile yalniz kendi kayitlarini kaldirir).

    Acik `advisor` ("gemini" veya "off") verilirse MCP argumanlarina yazilir; `None` ise profil varsayilani korunur.
    `install_skill=True` iken (ve desteklenen istemcilerde) global `skills/memory/SKILL.md` de kurulur/guncellenir.
    """
    adv = None if uninstall else _validate_connect_advisor(profile_name, advisor, proposed_dlp=proposed_dlp)
    t = _targets(harness, config_root_override)
    mem_py = Path(mem_py_path) if mem_py_path else default_mem_py()
    entry = _mcp_entry(profile_name, mem_py, python_exe or sys.executable,
                       vault_scope=bool(t.get("vault_scope")), advisor=adv, harness_name=harness)
    files: list[dict] = []

    # --- MCP kaydi
    mcp_path: Path = t["mcp"]
    original = _read(mcp_path)
    if t["mcp_kind"] == "json":
        data = _json_load(mcp_path, original)
        servers = data.get("mcpServers")
        if servers is not None and not isinstance(servers, dict):
            raise ValueError(f"{mcp_path}: mcpServers nesne olmalı; dokunulmadı.")
        if uninstall:
            if isinstance(servers, dict):
                servers.pop("mem", None)
            if original is None:
                new_text = None
            elif data == {"mcpServers": {}}:
                new_text = ""
            else:
                new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            data.setdefault("mcpServers", {})
            data["mcpServers"]["mem"] = entry
            new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    else:
        block = _toml_block(entry)
        new_text = _upsert_block(original, block, TOML_START, TOML_END, uninstall)
        if original is not None and f"[mcp_servers.mem]" in original and TOML_START not in original and not uninstall:
            raise ValueError(f"{mcp_path}: [mcp_servers.mem] zaten elle tanımlı; dokunulmadı.")
    files.append(_apply(mcp_path, original, new_text, dry_run, uninstall))

    # --- kural blogu
    rules_path: Path | None = t["rules"]
    if rules_path is not None:
        roriginal = _read(rules_path)
        rnew = _upsert_block(roriginal, RULE_BLOCK, BLOCK_START, BLOCK_END, uninstall)
        files.append(_apply(rules_path, roriginal, rnew, dry_run, uninstall))

    # --- global skill dosyasi
    skill_dst = _skill_path(harness, config_root_override)
    if skill_dst is not None:
        if uninstall:
            sorig = _read(skill_dst)
            if sorig is not None:
                if _is_mem_skill(sorig):
                    files.append(_apply(skill_dst, sorig, "", dry_run, True))
                else:
                    files.append({"path": str(skill_dst), "action": "skipped_foreign"})
        elif install_skill:
            skill_src = default_skill_source(mem_py)
            if skill_src.is_file():
                stext = skill_src.read_text(encoding="utf-8").replace("\r\n", "\n")
                files.append(_apply(skill_dst, _read(skill_dst), stext, dry_run, False))

    return {"harness": harness, "profile": profile_name, "uninstall": uninstall, "dry_run": dry_run,
            "mcp_entry": entry, "files": files}


def _apply(path: Path, original: str | None, new_text: str | None, dry_run: bool, uninstall: bool) -> dict:
    if uninstall:
        if original is None:
            return {"path": str(path), "action": "unchanged"}
        if new_text is not None and not new_text.strip():
            if dry_run:
                return {"path": str(path), "action": "dry_run"}
            bak = path.with_name(path.name + ".bak")
            if not bak.exists():
                atomic_write_text(bak, original)
            path.unlink()
            return {"path": str(path), "action": "removed"}
        action = _write(path, new_text or "", dry_run, original)
        return {"path": str(path), "action": action}
    return {"path": str(path), "action": _write(path, new_text or "", dry_run, original)}
