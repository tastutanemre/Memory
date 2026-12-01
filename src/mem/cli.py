"""mem CLI: tum alt komutlar (okunabilir metin veya --json)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from . import __version__, config, harness, migrate, store, vault
from .dlp import DLPBlockedError
from .frontmatter import parse_markdown
from .lock import ConcurrencyConflictError, PathTraversalError, VaultLock

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_DLP, EXIT_CONFLICT, EXIT_UNREGISTERED = 0, 1, 2, 3, 4, 5


def _out(args, data, text: str | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(text if text is not None else json.dumps(data, ensure_ascii=False, indent=2))


def _vault_ctx(args) -> tuple[Path, Path | None]:
    if getattr(args, "vault", None):
        root = Path(args.vault)
        return root, None
    prof = config.get_profile(getattr(args, "profile", None))
    return Path(prof.vault_root), Path(prof.state_dir)


def _advisor_hooks(args, root: Path, sd: Path | None):
    """(reranker, advisor): yalniz acik istek/MEM_ADVISOR/profil ayari + personal/non-block ise baglanir."""
    explicit = getattr(args, "advisor", None)
    if explicit == "off":
        return None, None
    mode = config.effective_advisor_mode(root, explicit)  # work + --advisor gemini -> ValueError
    if mode != "gemini":
        return None, None
    from mem_advisor.gemini_decisions import build_for_profile

    name, dlp_mode = config.advisor_identity(root)
    return build_for_profile(mode, root, config.resolve_state_dir(root, sd), name, dlp_mode)


def _scope_or_exit(args, root: Path):
    project = getattr(args, "project", None)
    explicit_cwd = getattr(args, "cwd", None)
    cwd = explicit_cwd or (None if project else os.getcwd())
    return vault.resolve_scope(root, cwd=cwd, project=project)


def _unregistered(args, scope: dict) -> int:
    _out(args, scope, f"{scope['message']} (cwd: {scope.get('cwd')}) — hiçbir şey yazılmadı.")
    return EXIT_UNREGISTERED


# ---------------------------------------------------------------- komutlar


def cmd_init(args) -> int:
    name = args.profile or "work"
    root = Path(args.vault) if args.vault else config.default_vault_dir(name)
    mode = args.dlp
    prof = config.create_profile(name, root, dlp_mode=mode, advisor=args.advisor)
    res = vault.init_vault(root, name, dlp_mode=prof.dlp_mode, state_dir=prof.state_dir, advisor=prof.advisor)
    _out(args, res, f"Kasa hazır: {res['vault_root']}\nProfil: {name} (dlp: {res['dlp_mode']}"
                    f"{', advisor: ' + prof.advisor if prof.advisor != 'off' else ''})\n"
                    f"State: {res['state_dir']}\nOluşturulan: {', '.join(res['created']) or '-'}")
    return EXIT_OK


def cmd_project_add(args) -> int:
    root, sd = _vault_ctx(args)
    roots = args.root or [os.getcwd()]
    res = vault.register_project(root, args.slug, roots, name=args.name, description=args.description or "",
                                 state_dir=sd, tags=args.tag, budget_chars=args.budget,
                                 bootstrap_mode=args.bootstrap_mode)
    budget_note = f"\nBootstrap bütçesi: {res['bootstrap_budget_chars']} kr" if res.get("bootstrap_budget_chars") else ""
    mode_note = f"\nBootstrap modu: {res['bootstrap_mode']}" if res.get("bootstrap_mode") else ""
    _out(args, res, f"Proje {res['status']}: {res['slug']} ({res['name']})\nKökler: {', '.join(res['roots'])}{budget_note}{mode_note}")
    return EXIT_OK


def cmd_project_list(args) -> int:
    root, _ = _vault_ctx(args)
    projects = config.load_projects(root)
    _out(args, projects, "\n".join(f"{p['slug']}\t{p.get('name', '')}\t{'; '.join(p.get('roots', []))}"
                                   for p in projects) or "(kayıtlı proje yok)")
    return EXIT_OK


def _cli_session_id(args) -> str | None:
    return getattr(args, "session", None) or os.environ.get("MEM_SESSION_ID") or None


def cmd_decide(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    _reranker, advisor = _advisor_hooks(args, root, sd)
    res = vault.record_decision(
        root, None if args.shared else scope["project"], args.title, args.decision, context=args.context or "",
        alternatives=args.alternatives or "", rationale=args.rationale or "", supersedes=args.supersedes,
        sources=args.source, tags=args.tag, force=args.force, state_dir=sd, actor="cli",
        advisor=advisor, session_id=_cli_session_id(args), harness=args.harness)
    if res["status"] == "advisor_warning":
        warn_lines = "\n".join(f"  - {w}" for w in res["warnings"])
        _out(args, res, f"DANIŞMAN UYARISI: {res['message']}\n{warn_lines}\nMevcut: {res.get('existing') or '-'}")
        return EXIT_OK
    if res["status"] == "duplicate_warning":
        _out(args, res, f"UYARI: {res['message']}\nMevcut: {res['existing']}")
        return EXIT_OK
    _out(args, res, f"Karar kaydedildi: {res['path']}" + (f"\nYerine geçti: {', '.join(res['superseded'])}"
                                                          if res["superseded"] else ""))
    return EXIT_OK


def cmd_rule(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    rscope = args.scope or scope["project"] or "global"
    if scope["scope"] == "project" and rscope not in ("global", scope["project"]):
        raise vault.VaultError(f"Bu çalışma alanı '{scope['project']}' projesine ait; '{rscope}' kapsamına yazılamaz.")
    res = vault.add_rule(root, rscope, args.rule, args.reason or "", state_dir=sd, actor="cli",
                         tags=args.tag, supersedes=args.supersedes, remove=args.remove,
                         session_id=_cli_session_id(args), harness=args.harness)
    if res["status"] == "removed":
        _out(args, res, f"Kural kaldırıldı: {res['path']}\n{res['removed_line']}")
    else:
        _out(args, res, f"Kural {res['status']}: {res['path']}\n{res['line']}")
    return EXIT_OK


def cmd_search(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    q_str = " ".join(args.query or []).strip()
    if not q_str and not args.tag:
        raise ValueError("Arama sorgusu veya en az bir --tag gerekli.")
    reranker, _advisor = _advisor_hooks(args, root, sd)
    res = vault.search_memory(root, q_str, project=scope["project"], limit=args.limit,
                              include_superseded=args.include_superseded,
                              include_archived=args.include_archived, state_dir=sd,
                              reranker=reranker, tags=args.tag)
    lines = []
    for i, r in enumerate(res, 1):
        lines.append(f"{i}. [{r['kind']}] {r['title']}  ({r['doc_id']})  skor={r['score']:.4g}\n   {r['snippet']}")
    _out(args, res, "\n".join(lines) or "(sonuç yok)")
    return EXIT_OK


def cmd_read(args) -> int:
    root, _ = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    res = vault.read_note(
        root, args.path, project=scope["project"],
        heading=args.heading, start_line=args.start_line, end_line=args.end_line,
    )
    if res.get("partial"):
        ranges = res.get("ranges") or [[res["start_line"], res["end_line"]]]
        rng_str = ", ".join(f"{a}-{b}" for a, b in ranges)
        hdr = f"sha256: {res['sha256']} (satır {rng_str})"
        if res.get("heading"):
            hdr += f" · {res['heading']}"
        _out(args, res, f"{hdr}\n\n{res['section']}")
    else:
        _out(args, res, f"sha256: {res['sha256']}\n\n{res['content']}")
    return EXIT_OK


def cmd_miss(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    if args.list:
        items = vault.list_search_misses(root, project=scope["project"])
        text = "\n".join(
            f"- [{m.get('project') or 'genel'}] {m['query']} -> {m['expected']} "
            f"(ilk_sira={m.get('initial_rank') or '-'})"
            for m in items
        ) or "(kayıtlı kaçan arama yok)"
        _out(args, items, text)
        return EXIT_OK
    if not args.query or not args.expected:
        raise ValueError("--query ve --expected zorunludur (veya --list kullanın).")
    reranker, _advisor = _advisor_hooks(args, root, sd)
    target = scope["project"] or str(root)
    res = vault.record_search_miss(
        root, target, args.query, args.expected,
        note=args.note or "", state_dir=sd, actor="cli", reranker=reranker,
    )
    cand = res.get("synonym_candidates") or []
    rec = res["record"]
    msg = (
        f"Durum: {res['status']} ({res['path']})\n"
        f"Sorgu: {rec['query']} -> {rec['expected']} (ilk_sira={rec.get('initial_rank') or '-'})"
        + (f"\nEşanlamlı aday terimleri: {', '.join(cand)}" if cand else "")
    )
    _out(args, res, msg)
    return EXIT_OK


def cmd_eval(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    reranker, _advisor = _advisor_hooks(args, root, sd)
    res = vault.eval_search_misses(
        root, project=scope["project"], holdout_path=args.holdout,
        limit=args.limit, state_dir=sd, reranker=reranker,
    )
    m = res["misses"]
    lines = [
        f"Kayıtlı kaçanlar: ilk-3={m['hit3']}/{m['total']} (hâlâ kaçan={m['still_missed']}, ilk {args.limit} dışı={m['out_of_limit']})"
    ]
    for r in m["rows"]:
        cand = f" | aday: {', '.join(r['synonym_candidates'])}" if r["synonym_candidates"] else ""
        lines.append(f"  {str(r['rank'] or '-'):>3}  [{r['project'] or 'genel'}] {r['query']} -> {r['expected']}{cand}")
    h = res["holdout"]
    if h is not None:
        inv_cnt = len(h.get("invalid_cases") or [])
        lines.append(
            f"\nHoldout seti: geçti={h['passed']}/{h['total']}, "
            f"ilk-3={h['hit3']}/{h['expected_total']} "
            f"(ilk {args.limit} dışı={h['out_of_limit']}, "
            f"yasak={h['forbidden_violations']}, kanarya={h['canary_leaks']}, "
            f"belge-gövde-kanarya={h['canary_in_returned_doc']}, "
            f"boş-ihlali={h['unexpected_non_empty']}"
            + (f", geçersiz={inv_cnt}" if inv_cnt else "")
            + ")"
        )
        for r in h["rows"]:
            status = "OK" if r["passed"] else "FAIL"
            pos = "boş" if r["expect_empty"] else str(r["rank"] or "-")
            tag = f" ({r['kind']})" if r.get("kind") else ""
            issues: list[str] = []
            if r["forbidden_hits"]:
                issues.append("yasak: " + ", ".join(r["forbidden_hits"]))
            if r["canary_leaks"]:
                issues.append("kanarya: " + ", ".join(r["canary_leaks"]))
            if r.get("canary_in_returned_doc"):
                issues.append("belge-gövde-kanarya: " + ", ".join(r["canary_in_returned_doc"]))
            if r["expect_empty"] and r["actual_count"] > 0:
                issues.append(f"boş bekleniyordu ({r['actual_count']} sonuç)")
            tail = f" | {'; '.join(issues)}" if issues else ""
            lines.append(f"  [{status:>4}] {pos:>3}  [{r['project'] or 'genel'}]{tag} {r['query']}{tail}")
        for inv in h.get("invalid_cases") or []:
            unk = f" ({', '.join(inv['unknown_fields'])})" if inv.get("unknown_fields") else ""
            lines.append(f"  [GEÇERSİZ] satır #{inv['index']}: {inv['reason']}{unk}")
    _out(args, res, "\n".join(lines))
    if getattr(args, "strict", False):
        if h is not None and (h["failed"] > 0 or h["total"] == 0 or len(h.get("invalid_cases") or []) > 0):
            return EXIT_ERROR
        if h is None and m["still_missed"] > 0:
            return EXIT_ERROR
    return EXIT_OK


def cmd_bootstrap(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    reranker, _advisor = _advisor_hooks(args, root, sd)
    res = vault.bootstrap_context(root, sd, project=scope["project"], task_hint=args.task,
                                  budget_chars=args.budget, reranker=reranker,
                                  harness=args.harness, tags=args.tag, mode=args.mode)
    _out(args, res, res["text"])
    return EXIT_OK


def cmd_finish(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    target = scope["project"] or str(root)
    res = vault.finish_session(root, target, args.summary, open_threads=args.thread, refs=args.ref,
                               session_id=_cli_session_id(args), harness=args.harness, state_dir=sd,
                               close_threads=args.close_thread, threads_mode=args.threads_mode,
                               add_threads=args.add_thread)
    _out(args, res, f"Makbuz: {res['receipt']}\nOturum: {res['session_tag']}"
                    + (f"\nEklenen konular: {', '.join('t:' + t for t in res['added_threads'])}"
                       if res.get("added_threads") else "")
                    + (f"\nArşive taşındı: {', '.join(res['archived'])}" if res["archived"] else "")
                    + (f"\nKapatılamayan (eşleşmedi): {', '.join(res['unmatched_close'])}"
                       if res.get("unmatched_close") else ""))
    return EXIT_OK


def cmd_compact(args) -> int:
    root, sd = _vault_ctx(args)
    res = vault.compact_receipts(root, older_than_days=args.days, project=args.project,
                                 dry_run=args.dry_run, state_dir=sd)
    _out(args, res, f"Sıkıştırılan makbuz: {res['compacted']}"
                    + (f"\nÖzetler: {', '.join(res['summaries'])}" if res["summaries"] else ""))
    return EXIT_OK


def cmd_patch(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    res = vault.patch_note(root, args.path, args.sha256, [{"old": args.old, "new": args.new}], state_dir=sd,
                           project=scope["project"], actor="cli",
                           session_id=_cli_session_id(args), harness=args.harness)
    warn = f"\nUyarı: {res['writelog_warning']}" if res.get("writelog_warning") else ""
    _out(args, res, f"Yamalandı: {res['path']}\nYeni sha256: {res['sha256']}{warn}")
    return EXIT_OK


def cmd_session_writes(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    res = vault.session_writes(
        root, session_id=args.session, harness=args.harness,
        project=scope["project"], limit=args.limit, state_dir=sd,
    )
    if "sessions" in res:
        lines = [
            f"{s['session']} ({s['harness']}): {s['note_count']} not, {s['writes']} yazım — son={s['last_ts']}"
            for s in res["sessions"]
        ]
        if res.get("unassigned_writes"):
            lines.append(f"oturumsuz: {res['unassigned_writes']} yazım")
        _out(args, res, "\n".join(lines) or "(kayıtlı oturum yazımı yok)")
    else:
        lines = []
        for n in res["notes"]:
            flags = []
            flags.append("yedek=VAR" if n["backup_available"] else "yedek=YOK")
            if n["modified_after"]:
                flags.append(f"sonradan değişti ({', '.join(n['later_writers'])})")
            lines.append(f"- {n['doc_id']} [{n['undo_action']}] ({', '.join(flags)}) — {n['reason']}")
        if res.get("out_of_scope_writes"):
            lines.append(f"(kapsam dışı yazım: {res['out_of_scope_writes']})")
        _out(args, res, "\n".join(lines) or "(bu oturumda kayıtlı yazım yok)")
    return EXIT_OK


def cmd_session_undo(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    res = vault.session_undo_preview(
        root, args.session, harness=args.harness,
        project=scope["project"], state_dir=sd,
    )
    sm = res["summary"]
    oos = f", kapsam dışı={res['out_of_scope_writes']}" if res.get("out_of_scope_writes") else ""
    lines = [
        f"Geri alma önizlemesi (salt okuma, dosyaya dokunulmadı): oturum={res['session']} "
        f"(aday={sm['candidates']}, atlanan={sm['skipped']}, zaten hedefte={sm['already_at_target']}{oos})"
    ]
    for n in res["notes"]:
        b_info = f", yedek={n['backup_path']}" if n["backup_path"] else ""
        lines.append(f"- [{n['undo_action']}] {n['doc_id']} — {n['reason']}{b_info}")
    _out(args, res, "\n".join(lines))
    return EXIT_OK


def cmd_audit(args) -> int:
    root, sd = _vault_ctx(args)
    scope = _scope_or_exit(args, root)
    if scope["status"] != "ok":
        return _unregistered(args, scope)
    res = vault.audit_memory(root, project=scope["project"], state_dir=sd)
    sm = res["summary"]
    lines = [
        f"Hafıza doğruluk denetimi (salt okuma, taranan={res['scanned_docs']}): "
        f"kırık bağlantı={sm['broken_links']} ({sm['broken_link_targets']} hedef), "
        f"eskimiş adayı={sm['stale_completed']}, doğrulanamadı={sm['unverified']}"
    ]
    if res["broken_link_groups"]:
        lines.append("\n## Kırık bağlantılar (hedefe göre)")
        for g in res["broken_link_groups"]:
            sample = ", ".join(f"{s['doc_id']}:{s['line']}" for s in g["sources"][:4])
            more = f" (+{g['count'] - 4})" if g["count"] > 4 else ""
            lines.append(f"- {g['target']} ({g['count']} kaynak: {sample}{more})")
    if res["stale_completed"]:
        lines.append("\n## Eskimiş adayları (sonradan tamamlanma kanıtı var; kesin hüküm değildir)")
        for s in res["stale_completed"]:
            ids = ", ".join(s["matched_ids"])
            lines.append(
                f"- {s['doc_id']}:{s['line']} — {s['text']} "
                f"[eşleşen: {ids}; kanıt: {s['evidence_path']} ({s['evidence_date'] or '-'}) — {s['evidence_excerpt']}]"
            )
    if res["unverified"]:
        lines.append("\n## Doğrulanamadı")
        for u in res["unverified"]:
            lines.append(f"- {u['doc_id']}:{u['line']} — {u['text']} ({u['reason']})")
    _out(args, res, "\n".join(lines))
    return EXIT_OK


def cmd_sync(args) -> int:
    root, sd = _vault_ctx(args)
    res = vault.sync_index(root, sd)
    _out(args, res, ", ".join(f"{k}={v}" for k, v in res.items()))
    return EXIT_OK


def cmd_connect(args) -> int:
    res = harness.connect_harness(args.harness, args.profile or "work", config_root_override=args.config_root,
                                  dry_run=args.dry_run, uninstall=args.uninstall,
                                  advisor=args.advisor, install_skill=args.with_skill)
    lines = [f"{f['action']:10} {f['path']}" for f in res["files"]]
    _out(args, res, "\n".join(lines))
    return EXIT_OK


def _parse_project_spec(spec: str) -> tuple[str, str]:
    if "=" in spec:
        left, right = spec.split("=", 1)
        if left.strip() and "/" not in left and "\\" not in left and ":" not in left:
            if not right.strip():
                raise vault.VaultError(f"Geçersiz --project değeri (boş yol): {spec!r}")
            return vault.slugify(left.strip(), 63), right
    raw_path = spec
    slug = vault.slugify(Path(raw_path).resolve().name, 63)
    return slug, raw_path


def _resolve_profileless_owner() -> str:
    try:
        return config.get_profile(None).name
    except config.ProfileError:
        return "<belirsiz>"


def cmd_setup(args) -> int:
    existing_profiles = {p.name: p for p in config.list_profiles()}
    if args.profile:
        profile_name = args.profile
    else:
        try:
            profile_name = config.get_profile(None).name
        except config.ProfileError:
            if existing_profiles:
                raise
            profile_name = "work"

    if not config.PROFILE_NAME_RE.match(profile_name or ""):
        raise config.ProfileError(f"Gecersiz profil adi: {profile_name!r}")

    if profile_name in existing_profiles:
        mode = "upgraded"
        prof = existing_profiles[profile_name]
        root = Path(args.vault) if args.vault else Path(prof.vault_root)
        mpath = config.vault_meta_path(root)
        vmeta = config.read_vault_meta(root) if mpath.exists() else None
        if vmeta is not None:
            vprof = (vmeta.get("profile") or "").strip()
            if vprof and vprof != profile_name:
                raise ValueError(f"Hedef dizinde '{vprof}' profiline ait kasa zaten var: {root}")
        stored_dlp = (vmeta.get("dlp_mode") if vmeta else None) or prof.dlp_mode
        dlp_mode = args.dlp if args.dlp else stored_dlp
        stored_adv = (vmeta.get("advisor") if vmeta and "advisor" in vmeta else None) or prof.advisor
        adv_source = args.advisor if args.advisor is not None else (
            "off" if not config.can_use_advisor(profile_name, dlp_mode) else stored_adv
        )
        adv = config.validate_advisor_mode(adv_source, profile_name, dlp_mode)
        state_dir = Path(prof.state_dir)
        config.ensure_state_outside(root, state_dir)
        if not args.dry_run:
            if args.vault or args.dlp or args.advisor:
                prof = config.create_profile(profile_name, root, state_dir=prof.state_dir,
                                             dlp_mode=dlp_mode, advisor=adv)
                if mpath.exists():
                    meta = config.read_vault_meta(root)
                    if args.dlp:
                        meta["dlp_mode"] = dlp_mode
                    if adv == "off":
                        meta.pop("advisor", None)
                    else:
                        meta["advisor"] = adv
                    from .lock import atomic_write_text
                    atomic_write_text(mpath, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
            vault.init_vault(root, profile_name, dlp_mode=dlp_mode, state_dir=prof.state_dir,
                             advisor=adv)
            state_dir = Path(prof.state_dir)
    else:
        mode = "installed"
        root = Path(args.vault) if args.vault else config.default_vault_dir(profile_name)
        mpath = config.vault_meta_path(root)
        if mpath.exists():
            vmeta = config.read_vault_meta(root)
            vprof = (vmeta.get("profile") or "").strip()
            vdlp = vmeta.get("dlp_mode") or config.default_dlp_mode(vprof or profile_name)
            if vprof and vprof != profile_name:
                raise ValueError(f"Hedef dizinde '{vprof}' profiline ait kasa zaten var: {root}")
            if args.dlp and args.dlp != vdlp:
                raise ValueError(f"Hedef kasadaki dlp_mode ({vdlp!r}) istenen --dlp ({args.dlp!r}) ile çelişiyor: {root}")
            dlp_mode = vdlp
            adv_req = args.advisor if args.advisor is not None else vmeta.get("advisor")
        else:
            dlp_mode = args.dlp or config.default_dlp_mode(profile_name)
            adv_req = args.advisor
        adv = config.validate_advisor_mode(adv_req, profile_name, dlp_mode)
        state_dir = config.default_state_dir(profile_name)
        config.ensure_state_outside(root, state_dir)
        if not args.dry_run:
            prof = config.create_profile(profile_name, root, dlp_mode=dlp_mode, advisor=adv)
            vault.init_vault(root, profile_name, dlp_mode=prof.dlp_mode, state_dir=prof.state_dir,
                             advisor=prof.advisor)
            state_dir = Path(prof.state_dir)
            dlp_mode = prof.dlp_mode

    projects_added: list[dict] = []
    for spec in args.project or []:
        slug, raw_path = _parse_project_spec(spec)
        norm_root = vault._norm_root(raw_path)
        if args.dry_run:
            projects_added.append({"status": "dry_run", "slug": slug, "roots": [norm_root]})
        else:
            projects_added.append(vault.register_project(root, slug, [norm_root], state_dir=state_dir))

    unconnected_detected: list[str] = []
    skipped_other_profile: list[dict] = []
    skipped_unmanaged: list[dict] = []
    if args.harness:
        target_harnesses = list(dict.fromkeys(args.harness))
    else:
        target_harnesses = []
        for h in harness.detect_installed_harnesses(args.config_root):
            cprof = harness.connected_harness_profile(h, args.config_root)
            if cprof is None:
                if args.all_harnesses:
                    target_harnesses.append(h)
                else:
                    unconnected_detected.append(h)
            else:
                owner = cprof if cprof else _resolve_profileless_owner()
                if owner == profile_name:
                    target_harnesses.append(h)
                else:
                    skipped_other_profile.append({"harness": h, "profile": owner})

    connected: list[dict] = []
    for h in target_harnesses:
        try:
            connected.append(
                harness.connect_harness(
                    h,
                    profile_name,
                    config_root_override=args.config_root,
                    dry_run=args.dry_run,
                    advisor=args.advisor,
                    install_skill=not args.no_skill,
                    proposed_dlp=dlp_mode,
                )
            )
        except ValueError as exc:
            if not args.harness and "[mcp_servers.mem]" in str(exc):
                skipped_unmanaged.append({"harness": h, "reason": str(exc)})
            else:
                raise

    sync_res = None if args.dry_run else vault.sync_index(root, state_dir)
    out_mode = "dry_run" if args.dry_run else mode
    out = {
        "mode": out_mode,
        "profile": profile_name,
        "vault_root": str(root),
        "state_dir": str(state_dir),
        "dlp_mode": dlp_mode,
        "connected": connected,
        "unconnected_detected": unconnected_detected,
        "skipped_other_profile": skipped_other_profile,
        "skipped_unmanaged": skipped_unmanaged,
        "projects_added": projects_added,
        "sync": sync_res,
    }
    lines = [
        f"Mod: {out_mode} | Profil: {profile_name} (dlp: {dlp_mode})",
        f"Kasa: {root}",
        f"State: {state_dir}",
    ]
    if projects_added:
        lines.append("Projeler: " + ", ".join(f"{p['slug']} ({p['status']})" for p in projects_added))
    if connected:
        lines.append("Bağlanan/güncellenen istemciler:")
        for c in connected:
            fsum = ", ".join(f"{Path(f['path']).name}:{f['action']}" for f in c["files"])
            lines.append(f"  - {c['harness']}: {fsum}")
    else:
        lines.append("Bağlanan istemci: (yok)")
    if unconnected_detected:
        lines.append(
            "Algılanan ancak henüz bağlı olmayan istemciler (bağlamak için --harness <ad> veya --all-harnesses): "
            + ", ".join(unconnected_detected)
        )
    if skipped_other_profile:
        lines.append(
            "Başka profile bağlı olduğu için atlananlar: "
            + ", ".join(f"{s['harness']} ({s['profile']})" for s in skipped_other_profile)
        )
    if skipped_unmanaged:
        lines.append(
            "Elle yönetildiği için atlananlar: "
            + ", ".join(f"{s['harness']}" for s in skipped_unmanaged)
        )
    if sync_res is not None:
        lines.append("İndeks: " + ", ".join(f"{k}={v}" for k, v in sync_res.items()))
    if connected and not args.dry_run:
        lines.append("Not: Açık IDE/masaüstü istemcilerini değişikliklerin geçerli olması için yeniden başlatın.")
    _out(args, out, "\n".join(lines))
    return EXIT_OK


def cmd_import_v3(args) -> int:
    root, sd = _vault_ctx(args)
    res = migrate.import_from_beyin_v3(Path(args.source), root, dry_run=args.dry_run, state_dir=sd)
    _out(args, res, f"Aktarılan: {len(res['imported'])}  Atlanan(var): {len(res['skipped_existing'])}  "
                    f"DLP engelli: {len(res['blocked'])}  Eşlenemeyen: {res['unmapped']}"
                    + (f"\nKayıtsız projeler (mem project add ile kaydet): {', '.join(res['unregistered_projects'])}"
                       if res["unregistered_projects"] else ""))
    return EXIT_OK


def cmd_mcp(args) -> int:
    from .mcp_server import main_for_profile
    return main_for_profile(args.profile, vault_root=args.vault, vault_scope=args.vault_scope,
                            advisor_mode=args.advisor, default_harness=args.harness)


def cmd_profiles(args) -> int:
    ps = [{"name": p.name, "vault_root": p.vault_root, "state_dir": p.state_dir, "dlp_mode": p.dlp_mode,
           "advisor": p.advisor} for p in config.list_profiles()]
    _out(args, ps, "\n".join(f"{p['name']}\t{p['dlp_mode']}\tadvisor={p['advisor']}\t{p['vault_root']}"
                             for p in ps) or "(profil yok)")
    return EXIT_OK


def cmd_advisor(args) -> int:
    """Opsiyonel Gemini Decisions danismani: durum / ac / kapat / API anahtari (gizli, argv'siz)."""
    from mem_advisor.gemini_decisions import advisor_status, save_advisor_settings

    action = args.advisor_cmd
    if action == "set-key":
        if args.clear:
            save_advisor_settings(clear_key=True)
            _out(args, {"status": "cleared"}, "API anahtarı advisor.json'dan silindi.")
            return EXIT_OK
        if args.stdin:
            key = sys.stdin.readline()
        else:
            var = args.from_env
            key = os.environ.get(var) or ""
            if not key.strip():
                raise ValueError(f"Ortam değişkeni boş veya tanımsız: {var}")
        save_advisor_settings(gemini_api_key=key)
        _out(args, {"status": "saved"}, "API anahtarı kaydedildi (değeri hiçbir yerde gösterilmez).")
        return EXIT_OK
    prof = config.get_profile(getattr(args, "profile", None))
    if action == "enable":
        prof = config.set_profile_advisor(prof.name, "gemini")
    elif action == "disable":
        prof = config.set_profile_advisor(prof.name, "off")
    st = {"profile": prof.name, **advisor_status(prof.name, prof.dlp_mode, prof.advisor)}
    _out(args, st, f"profil={st['profile']} advisor={st['mode']} izinli={st['allowed']} "
                   f"anahtar={'var (' + str(st['key_source']) + ')' if st['key_configured'] else 'yok'} "
                   f"model={st['model']}")
    return EXIT_OK


def cmd_doctor(args) -> int:
    checks: list[tuple[str, str, str]] = []

    def add(level: str, name: str, detail: str = "") -> None:
        checks.append((level, name, detail))

    add("PASS" if sys.version_info >= (3, 11) else "FAIL", "Python >= 3.11", sys.version.split()[0])
    add("PASS" if store.fts5_available() else "FAIL", "SQLite FTS5", f"sqlite {sqlite3.sqlite_version}")
    try:
        root, sd = _vault_ctx(args)
    except ValueError as exc:
        add("FAIL", "Profil/kasa çözümlemesi", str(exc))
        return _doctor_report(args, checks)
    add("PASS" if root.is_dir() else "FAIL", "Kasa dizini", str(root))
    try:
        meta = config.read_vault_meta(root)
        mode = meta.get("dlp_mode")
        add("PASS", ".mem-vault.json", f"profil={meta.get('profile')} dlp={mode}")
        add("FAIL" if mode == "off" else "PASS", "DLP kalkanı açık", f"mod={mode}")
        adv_mode = config.effective_advisor_mode(root)
        add("PASS", "Harici danışman (advisor)",
            f"mod={adv_mode}" + ("" if config.can_use_advisor(meta.get("profile") or "", mode)
                                  else " (work/block: hava boşluklu)"))
        sdir = config.resolve_state_dir(root, sd)
        add("PASS", "state_dir kasa dışında", str(sdir))
    except ValueError as exc:
        add("FAIL", "Kasa meta/state", str(exc))
        return _doctor_report(args, checks)
    try:
        sdir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=sdir, prefix=".doctor-", delete=True):
            pass
        add("PASS", "state_dir yazılabilir")
        with VaultLock(sdir / "writer.lock", timeout=2.0):
            pass
        add("PASS", "Yazar kilidi alınabiliyor")
    except (OSError, TimeoutError) as exc:
        add("FAIL", "state_dir/kilit", str(exc))
    try:
        res = vault.sync_index(root, sdir)
        conn = store.connect(sdir)
        try:
            n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            p = conn.execute("SELECT COUNT(*) FROM passages").fetchone()[0]
            try:
                conn.execute("INSERT INTO passages_fts(passages_fts) VALUES('integrity-check')")
                add("PASS", "FTS5 bütünlük denetimi")
            except sqlite3.Error as exc:
                add("FAIL", "FTS5 bütünlük denetimi", str(exc))
        finally:
            conn.close()
        add("PASS", "İndeks senkronu", f"{n} belge, {p} pasaj, okunan={res['read_count']}")
    except (sqlite3.Error, OSError, ValueError) as exc:
        add("FAIL", "İndeks senkronu", str(exc))
    projects = config.load_projects(root)
    add("PASS" if projects else "WARN", "Kayıtlı projeler", f"{len(projects)} proje")
    for proj in projects:
        for r in proj.get("roots", []):
            if not Path(r).exists():
                add("WARN", f"Proje kökü bulunamadı ({proj['slug']})", r)
    def _read_doctor_rule(rel: str) -> str | None:
        p = root / rel
        if not p.exists() and not p.is_symlink():
            return None
        try:
            return parse_markdown(p.read_text(encoding="utf-8"))[1].strip()
        except (OSError, UnicodeDecodeError) as exc:
            add("FAIL", f"Kural dosyası okunamadı ({rel})", str(exc))
            return None

    core_body = _read_doctor_rule("Core.md") or ""
    grules_body = _read_doctor_rule("Kurallar.md") or ""
    v_mandatory = ["# Hafıza bağlamı — genel"]
    if core_body:
        v_mandatory.append("## Core\n\n" + core_body)
    if grules_body:
        v_mandatory.append("## Genel kurallar\n\n" + grules_body)
    vault_wide_len = len("\n\n".join(v_mandatory))
    invalid_budgets: list[str] = []
    try:
        v_budget = config.resolve_bootstrap_budget(root, project=None, strict=True)
    except ValueError as exc:
        invalid_budgets.append(f"genel ({exc})")
        v_budget = config.DEFAULT_BOOTSTRAP_BUDGET
    peak_len = vault_wide_len
    peak_budget = v_budget
    over: list[str] = []
    if 4 * vault_wide_len >= 3 * v_budget:
        over.append(f"genel ({vault_wide_len} kr{f', >{v_budget} bütçe aşımı' if vault_wide_len > v_budget else ''})")
    for proj in projects:
        slug = proj["slug"]
        pname = proj.get("name", slug)
        raw_p_budget = proj.get("bootstrap_budget_chars")
        if raw_p_budget is not None:
            try:
                p_budget = config.validate_budget_chars(raw_p_budget)
            except ValueError as exc:
                invalid_budgets.append(f"{slug} ({exc})")
                p_budget = v_budget
        else:
            p_budget = v_budget
        filtered_global = vault._filter_global_rules(grules_body, root, slug)
        prules = _read_doctor_rule(f"projects/{slug}/Kurallar.md")
        mandatory = [f"# Hafıza bağlamı — {pname} ({slug})"]
        if core_body:
            mandatory.append("## Core\n\n" + core_body)
        if filtered_global:
            mandatory.append("## Genel kurallar\n\n" + filtered_global)
        if prules is not None:
            mandatory.append(f"## Proje kuralları ({slug})\n\n" + (prules or "(kural yok)"))
        mlen = len("\n\n".join(mandatory))
        lhs = mlen * peak_budget
        rhs = peak_len * p_budget
        if lhs > rhs or (lhs == rhs and mlen > peak_len):
            peak_len, peak_budget = mlen, p_budget
        if 4 * mlen >= 3 * p_budget:
            over.append(f"{slug} ({mlen} kr{f', >{p_budget} bütçe aşımı' if mlen > p_budget else ''})")
    if invalid_budgets:
        add("WARN", "Bootstrap bütçe ayarı", f"geçersiz bütçe ayarı: {', '.join(invalid_budgets)}")
    invalid_modes: list[str] = []
    try:
        config.resolve_bootstrap_mode(root, project=None, strict=True)
    except ValueError as exc:
        invalid_modes.append(f"genel ({exc})")
    for proj in projects:
        raw_p_mode = proj.get("bootstrap_mode")
        if raw_p_mode is not None:
            try:
                config.validate_bootstrap_mode(raw_p_mode)
            except ValueError as exc:
                invalid_modes.append(f"{proj['slug']} ({exc})")
    if invalid_modes:
        add("WARN", "Bootstrap modu ayarı", f"geçersiz mod ayarı: {', '.join(invalid_modes)}")
    peak_pct = round(peak_len * 100 / peak_budget)
    if over:
        add("WARN", "Bootstrap kural bütçesi",
            f"en yüksek={peak_len} kr (%{peak_pct} / {peak_budget}); aşan kapsamlar: {', '.join(over)}")
    else:
        add("PASS", "Bootstrap kural bütçesi", f"en yüksek={peak_len} kr (%{peak_pct} / {peak_budget})")

    try:
        health = vault.usage_health_summary(root, sdir)
        # Makbuz yuku
        r_detail = (
            f"aktif={health['active_receipts']}, arşiv={health['archived_receipts']}, "
            f"{health['compact_days']}+ gün (compact adayı)={health['compactable_receipts']}"
        )
        if health["compactable_receipts"] >= 20 or health["active_receipts"] >= 400:
            add("WARN", "Makbuz yükü", r_detail + "; 'mem compact' çalıştırılabilir")
        else:
            add("PASS", "Makbuz yükü", r_detail)

        # Bayat acik konular
        stale = health["stale_projects"]
        if stale:
            s_list = ", ".join(f"{x['project']} ({x['open_count']} açık, {x['age_days']}g)" for x in stale[:6])
            if len(stale) > 6:
                s_list += f" (+{len(stale) - 6})"
            add("WARN", "Bayat açık konular",
                f"{len(stale)} proje ({health['stale_thread_days']}+ gün güncellenmedi): {s_list}")
        else:
            add("PASS", "Bayat açık konular",
                f"0 bayat proje (eşik: {health['stale_thread_days']} gün; toplam {health['total_open_threads']} açık konu)")

        # Kullanim sayaci (30 gun; salt bilgilendirme — dusuk okunma silme gerekcesi degildir)
        u_note = (
            "sayaç yeni başladı"
            if health["tracked_usage_rows"] == 0
            else f"son {health['unused_days']}g dönen={health['hit_within_window']}/{health['total_active_notes']} aktif not"
        )
        add(
            "PASS",
            f"Kullanım sayacı ({health['unused_days']} gün)",
            f"{u_note}, hiç dönmeyen={health['unhit_within_window']} (karar={health['unhit_decisions']}; "
            "bilgi amaçlı — düşük okunma silme gerekçesi değildir)",
        )
    except (sqlite3.Error, OSError, ValueError) as exc:
        add("WARN", "Kullanım/sağlık özeti", str(exc))
    syn_path = config.synonyms_file(root)
    if syn_path.is_file():
        try:
            groups = config.load_synonyms(root, strict=True)
            add("PASS", "Eşanlamlılar (synonyms.json)", f"{len(groups)} grup")
        except (OSError, ValueError) as exc:
            add("WARN", "Eşanlamlılar (synonyms.json)", f"okunamadı: {exc}")
    try:
        misses = vault.list_search_misses(root)
        if misses:
            ev = vault.eval_search_misses(root, state_dir=sdir)["misses"]
            add("PASS", "Kaçan aramalar",
                f"kayıtlı={ev['total']}, hâlâ ilk 3 dışı={ev['still_missed']} (detay: 'mem eval')")
    except (sqlite3.Error, OSError, ValueError) as exc:
        add("WARN", "Kaçan aramalar", str(exc))
    return _doctor_report(args, checks)


def _doctor_report(args, checks) -> int:
    failed = any(c[0] == "FAIL" for c in checks)
    data = {"ok": not failed, "checks": [{"level": a, "name": b, "detail": c} for a, b, c in checks]}
    _out(args, data, "\n".join(f"[{a}] {b}" + (f" — {c}" if c else "") for a, b, c in checks)
         + f"\n\nSonuç: {'HATA VAR' if failed else 'TAMAM'}")
    return EXIT_ERROR if failed else EXIT_OK


# ---------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profile", help="profil adı (varsayılan: MEM_PROFILE veya kayıtlı varsayılan)")
    common.add_argument("--vault", help="kasa yolunu doğrudan ver (profil yerine)")
    common.add_argument("--json", action="store_true", help="JSON çıktı")

    advisor_opt = argparse.ArgumentParser(add_help=False)
    advisor_opt.add_argument("--advisor", choices=config.ADVISOR_MODES,
                             help="harici danışman (varsayılan: profil ayarı / MEM_ADVISOR; work'te reddedilir)")

    scoped = argparse.ArgumentParser(add_help=False)
    scoped.add_argument("--project", help="proje slug'ı (cwd yerine)")
    scoped.add_argument("--cwd", help="çalışma alanı yolu (varsayılan: geçerli dizin)")

    p = argparse.ArgumentParser(prog="mem", description="İkinci Beyin (mem) motoru")
    p.add_argument("--version", action="version", version=f"mem {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", parents=[common], help="kasa ve profil oluştur")
    s.add_argument("--dlp", choices=("block", "redact"), help="DLP modu (work: block, diğer: redact)")
    s.add_argument("--advisor", choices=config.ADVISOR_MODES,
                   help="opsiyonel Gemini Decisions danışmanı (yalnız work olmayan/block olmayan profiller)")
    s.set_defaults(func=cmd_init)

    pr = sub.add_parser("project", help="proje beyaz listesi")
    psub = pr.add_subparsers(dest="project_cmd", required=True)
    s = psub.add_parser("add", parents=[common], help="projeyi kaydet")
    s.add_argument("slug")
    s.add_argument("--root", action="append", help="repo kökü (tekrarlanabilir; varsayılan: geçerli dizin)")
    s.add_argument("--name")
    s.add_argument("--description")
    s.add_argument("--tag", action="append", help="proje etiketi (kural filtreleme için, ör. python, android)")
    s.add_argument("--budget", type=int, default=None,
                   help="proje bazlı bootstrap karakter bütçesi (500..50000; varsayılan: kasa/12000)")
    s.add_argument("--bootstrap-mode", choices=config.BOOTSTRAP_MODES, default=None,
                   help="proje bazlı bootstrap biçimi ('full' veya 'map'; varsayılan: kasa/'full')")
    s.set_defaults(func=cmd_project_add)
    s = psub.add_parser("list", parents=[common], help="kayıtlı projeler")
    s.set_defaults(func=cmd_project_list)

    s = sub.add_parser("decide", parents=[common, scoped, advisor_opt], help="karar (ADR) kaydet")
    s.add_argument("--title", required=True)
    s.add_argument("--decision", required=True)
    s.add_argument("--context")
    s.add_argument("--alternatives")
    s.add_argument("--rationale")
    s.add_argument("--supersedes", action="append")
    s.add_argument("--source", action="append")
    s.add_argument("--tag", action="append")
    s.add_argument("--force", action="store_true")
    s.add_argument("--shared", action="store_true", help="karar projeye değil knowledge/kararlar/ altına yazılır")
    s.add_argument("--session", help="yazımı oturum kimliğine bağla")
    s.add_argument("--harness", default="cli")
    s.set_defaults(func=cmd_decide)

    s = sub.add_parser("rule", parents=[common, scoped], help="kural ekle, güncelle veya kaldır")
    s.add_argument("rule")
    s.add_argument("--reason")
    s.add_argument("--scope", help="'global' veya proje slug'ı")
    s.add_argument("--tag", action="append", help="kural etiketi (tekrarlanabilir; genel kuralları projeye göre filtreler)")
    s.add_argument("--supersedes", help="yerine geçilecek mevcut kural metni (arşive taşınır)")
    s.add_argument("--remove", action="store_true", help="verilen rule metniyle eşleşen mevcut kuralı kaldırıp arşive taşır")
    s.add_argument("--session", help="yazımı oturum kimliğine bağla")
    s.add_argument("--harness", default="cli")
    s.set_defaults(func=cmd_rule)

    s = sub.add_parser("search", parents=[common, scoped, advisor_opt], help="hafızada ara")
    s.add_argument("query", nargs="*")
    s.add_argument("--tag", action="append", help="frontmatter etiket süzgeci (tekrarlanabilir; sorgusuz da çalışır)")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--include-superseded", action="store_true")
    s.add_argument("--include-archived", action="store_true")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("read", parents=[common, scoped], help="not oku (isteğe bağlı bölüm veya satır aralığı)")
    s.add_argument("path")
    s.add_argument("--heading", help="yalnız belirtilen başlık yolunu (heading_path) oku")
    s.add_argument("--start-line", type=int, help="1-tabanlı başlangıç satırı")
    s.add_argument("--end-line", type=int, help="1-tabanlı bitiş satırı (dahil)")
    s.set_defaults(func=cmd_read)

    s = sub.add_parser("bootstrap", parents=[common, scoped, advisor_opt], help="oturum bağlamı")
    s.add_argument("--task", help="görev ipucu")
    s.add_argument("--budget", type=int, default=None,
                   help="hedef karakter bütçesi (500..50000; varsayılan: proje > kasa > 12000)")
    s.add_argument("--mode", choices=config.BOOTSTRAP_MODES, default=None,
                   help="bağlam biçimi ('full' veya 'map'; varsayılan: proje > kasa > 'full')")
    s.add_argument("--harness", help="istemci/rol kimliği (harness:* kural filtresi için)")
    s.add_argument("--tag", action="append", help="oturum etiketi (proje kuralı etiket filtresi için, tekrarlanabilir)")
    s.set_defaults(func=cmd_bootstrap)

    s = sub.add_parser("finish", parents=[common, scoped], help="oturumu bitir (makbuz + devir kartı)")
    s.add_argument("--summary", required=True)
    s.add_argument("--thread", action="append", help="açık konu (tekrarlanabilir)")
    s.add_argument("--add-thread", action="append",
                   help="yalnız ekle: mevcut açık konuları kapatmadan yeni konu ekler (tekrarlanabilir)")
    s.add_argument("--close-thread", action="append", help="kapatılacak açık konu kimliği veya tam metni")
    s.add_argument("--threads-mode", choices=("merge", "replace"), default="merge",
                   help="açık konular güncelleme modu (varsayılan: merge)")
    s.add_argument("--ref", action="append")
    s.add_argument("--session")
    s.add_argument("--harness", default="cli")
    s.set_defaults(func=cmd_finish)

    s = sub.add_parser("patch", parents=[common, scoped], help="sha256 kilitli tek düzenleme")
    s.add_argument("path")
    s.add_argument("--sha256", required=True)
    s.add_argument("--old", required=True)
    s.add_argument("--new", required=True)
    s.add_argument("--session", help="yazımı oturum kimliğine bağla")
    s.add_argument("--harness", default="cli")
    s.set_defaults(func=cmd_patch)

    s = sub.add_parser("session-writes", parents=[common, scoped],
                       help="oturumda değişen notları, yedek durumunu ve sonraki yazıcıları salt okunur listele")
    s.add_argument("--session", help="oturum kimliği (verilmezse son oturumları özetler)")
    s.add_argument("--harness", help="istemci/harness süzgeci")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_session_writes)

    s = sub.add_parser("session-undo", parents=[common, scoped],
                       help="belirtilen oturum için salt okunur geri alma planı (önizleme; dosyaya dokunmaz)")
    s.add_argument("--session", required=True, help="oturum kimliği")
    s.add_argument("--harness", help="istemci/harness kimliği (birden fazla istemcide aynı kimlik varsa zorunlu)")
    s.set_defaults(func=cmd_session_undo)

    s = sub.add_parser("sync", parents=[common], help="indeksi eşitle")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("compact", parents=[common], help="eski oturum makbuzlarını aylık özet notunda sıkıştır")
    s.add_argument("--days", type=int, default=14, help="bu günden eski makbuzları sıkıştır (varsayılan: 14)")
    s.add_argument("--project", help="yalnız belirtilen proje slug'ı için sıkıştır")
    s.add_argument("--dry-run", action="store_true", help="değişiklik yazmadan önizle")
    s.set_defaults(func=cmd_compact)

    s = sub.add_parser("miss", parents=[common, scoped, advisor_opt],
                       help="kaçan aramayı beklenen notla kaydet veya listele")
    s.add_argument("--query", help="hedefi kaçıran arama sorgusu")
    s.add_argument("--expected", help="çıkması beklenen notun kasa içi yolu")
    s.add_argument("--note", help="isteğe bağlı kısa açıklama")
    s.add_argument("--list", action="store_true", help="kayıtlı kaçan aramaları listele")
    s.set_defaults(func=cmd_miss)

    s = sub.add_parser("eval", parents=[common, scoped, advisor_opt],
                       help="kayıtlı kaçan aramaları ve (verilirse) holdout soru setini ölç")
    s.add_argument("--holdout", help="daha önce görülmemiş ayrı holdout/taban JSON soru seti yolu")
    s.add_argument("--limit", type=int, default=10, help="arama derinliği (varsayılan: 10)")
    s.add_argument("--strict", action="store_true", help="holdout kalite kontrolünde ihlal veya kaçan varsa sıfır dışı çıkış kodu döndür")
    s.set_defaults(func=cmd_eval)

    s = sub.add_parser("doctor", parents=[common], help="kurulum sağlık denetimi")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("audit", parents=[common, scoped],
                       help="salt okunur içerik denetimi (kırık bağlantılar + iş/PR tamamlanma kanıtı)")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("setup", parents=[common, advisor_opt],
                       help="tek komutta kurulum/güncelleme (kasa + proje + istemci + skill)")
    s.add_argument("--dlp", choices=("block", "redact"), help="DLP modu (work: block, diğer: redact)")
    s.add_argument("--harness", action="append", choices=harness.HARNESSES,
                   help="bağlanacak istemci (verilmezse yalnız zaten bu profile bağlı olanlar güncellenir)")
    s.add_argument("--all-harnesses", action="store_true",
                   help="algılanan ve başka profile bağlı olmayan tüm kurulu istemcileri bağla")
    s.add_argument("--no-skill", action="store_true", help="global SKILL.md kopyalamasını atla")
    s.add_argument("--project", action="append", metavar="[SLUG=]PATH",
                   help="beyaz listeye eklenecek proje kökü (tekrarlanabilir)")
    s.add_argument("--dry-run", action="store_true", help="değişiklik yazmadan önizle")
    s.add_argument("--config-root", help="gerçek ev dizini yerine bu kökü kullan (test/izolasyon)")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("connect", parents=[common, advisor_opt], help="Devin/Antigravity/Claude/Codex bağla")
    s.add_argument("harness", choices=harness.HARNESSES)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--uninstall", action="store_true")
    s.add_argument("--with-skill", action="store_true", help="global skills/memory/SKILL.md dosyasını da kur/güncelle")
    s.add_argument("--config-root", help="gerçek ev dizini yerine bu kökü kullan (test/izolasyon)")
    s.set_defaults(func=cmd_connect)

    s = sub.add_parser("import-v3", parents=[common], help="eski Markdown kasasını içe aktar (salt-okunur)")
    s.add_argument("source")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_import_v3)

    s = sub.add_parser("profiles", parents=[common], help="kayıtlı profiller")
    s.set_defaults(func=cmd_profiles)

    s = sub.add_parser("advisor", help="opsiyonel Gemini Decisions danışmanı (work ve block olmayan profiller)")
    asub = s.add_subparsers(dest="advisor_cmd", required=True)
    for nm, hlp in (("status", "durum"), ("enable", "profilde aç"), ("disable", "profilde kapat")):
        a = asub.add_parser(nm, parents=[common], help=hlp)
        a.set_defaults(func=cmd_advisor)
    a = asub.add_parser("set-key", parents=[common], help="API anahtarını advisor.json'a kaydet (argv'de düz metin yok)")
    grp = a.add_mutually_exclusive_group(required=True)
    grp.add_argument("--stdin", action="store_true", help="anahtarı stdin'in ilk satırından oku")
    grp.add_argument("--from-env", nargs="?", const="GEMINI_API_KEY", metavar="VAR",
                     help="anahtarı bu ortam değişkeninden oku (varsayılan: GEMINI_API_KEY)")
    grp.add_argument("--clear", action="store_true", help="kayıtlı anahtarı sil")
    a.set_defaults(func=cmd_advisor)

    s = sub.add_parser("mcp", parents=[common, advisor_opt], help="MCP stdio sunucusu")
    s.add_argument("--harness", help="bağlı istemci kimliği (connect tarafından atanır)")
    s.add_argument("--vault-scope", action="store_true",
                   help="masaüstü sohbet istemcileri (ör. Claude Desktop) için varsayılan kapsamı kasa kökü yap")
    s.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not (argv and argv[0] == "mcp"):
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8")
                except (ValueError, OSError):
                    pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except DLPBlockedError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return EXIT_DLP
    except ConcurrencyConflictError as exc:
        print(f"Hata: {exc} (güncel sha256: {exc.current_sha256})", file=sys.stderr)
        return EXIT_CONFLICT
    except (ValueError, PathTraversalError, FileNotFoundError, TimeoutError, OSError) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
