"""MemCore CLI — `doctor` health report: integrity, bindings, deployment."""
import json
import os
import pathlib
import sys

from . import core
from . import ingest
from . import store
from .write_support import __version__ as _PKG_VERSION
from .cli_support import DEFAULT_DB
from .cli_support import _discover_hermes_memcore_bindings
from .cli_support import _is_network_path
from .cli_support import _resolve_project_ref





# ── doctor ─────────────────────────────────────────────────────────────

def _plugin_deployment_report() -> dict:
    """Compare the deployed Hermes plugin runtime against the Git source.

    Reuses scripts/deploy_hermes_plugin.py so the runtime file allowlist has
    exactly one definition. doctor stays healthy when the script cannot be
    imported (doctor must not depend on repo layout).
    """
    try:
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        deploy = _load_deploy_module(repo_root / 'scripts' / 'deploy_hermes_plugin.py')
        target = deploy.default_target()
        plan = deploy.deployment_plan(target)
    except Exception as exc:  # noqa: BLE001 - doctor must not crash on this check
        return {'available': False, 'error': str(exc)}

    if not target.is_dir():
        return {
            'available': True,
            'target': str(target),
            'missing_plugin': True,
            'files': plan,
            'out_of_sync': None,
        }
    changed = [item for item in plan if item['state'] != 'same']
    return {
        'available': True,
        'target': str(target),
        'missing_plugin': False,
        'files': plan,
        'out_of_sync': changed or None,
    }




def _load_deploy_module(path: pathlib.Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location('memcore_deploy_helper', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module




def inspect_full_doctor_report(db_path: str | pathlib.Path, skip_binding: bool = False) -> dict:
    """Gather the complete storage, governance, journal, binding, and deploy health report."""
    conn = store.open_store_readonly(str(db_path))
    try:
        expanded = pathlib.Path(str(db_path)).expanduser()
        report: dict = {}
        report.update(store.inspect_storage_health(conn, str(db_path)))
        report.update(core.inspect_governance_health(conn))
        report['journal'] = ingest.journal_stats(conn)
        report['journal_age'] = ingest.journal_age(conn)
        report['network_path'] = _is_network_path(expanded)
        report['store_parent_writable'] = os.access(expanded.parent, os.W_OK)
        config_check, binding_drift = _check_profile_binding_drift(
            conn, expanded, skip_binding=skip_binding
        )
        report['config_check'] = config_check
        report['binding_drift'] = binding_drift
    finally:
        conn.close()
    report['plugin_deployment'] = _plugin_deployment_report()
    return report


def _hermes_plugin_required(report: dict) -> bool:
    """True when the caller explicitly configured a Hermes plugin path or MemCore Hermes bindings."""
    if os.environ.get('MEMCORE_HERMES_PLUGIN_DIR'):
        return True
    cfg = report.get('config_check') or {}
    return bool(cfg.get('bindings'))


def build_doctor_envelope(report: dict, skip_binding: bool = False) -> dict:
    """Build Contract 2 standalone JSON envelope for ``memcore doctor --json``."""
    checks: list[dict[str, str]] = []

    # 1. sqlite_integrity
    int_bad = (
        report['integrity_check'] != 'ok'
        or report['foreign_key_violations'] > 0
        or report['journal_mode'] != 'wal'
        or report['orphaned_memory_versions'] > 0
        or report['orphaned_audit_events'] > 0
        or report['idempotency_violations'] > 0
        or bool(report['current_version_ownership_violations'])
        or report['migration_locks'] != 'none'
        or not report['store_parent_writable']
    )
    checks.append({
        'id': 'sqlite_integrity',
        'status': 'fail' if int_bad else 'ok',
        'detail': (
            f"integrity={report['integrity_check']}, journal_mode={report['journal_mode']}, "
            f"fk_violations={report['foreign_key_violations']}"
        ),
        'fix_hint': 'Inspect PRAGMA integrity_check and restore from snapshot if damaged' if int_bad else '',
    })

    # 2. fts_indexes
    tw_fts = report.get('tripwire_fts_index') or {'available': False, 'in_sync': True}
    fts_ok = (
        report['fts_index']['in_sync']
        and report['decision_fts_index']['in_sync']
        and tw_fts.get('in_sync', True)
    )
    checks.append({
        'id': 'fts_indexes',
        'status': 'ok' if fts_ok else 'fail',
        'detail': (
            f"memory_fts={report['fts_index']['in_sync']}, "
            f"decision_fts={report['decision_fts_index']['in_sync']}, "
            f"tripwire_fts={tw_fts.get('in_sync', True)}"
        ),
        'fix_hint': 'Rebuild FTS5 index via SQLite FTS rebuild command' if not fts_ok else '',
    })

    # 3. governance
    gov_bad = (
        bool(report['memory_fingerprint_violations'])
        or bool(report['unguarded_rejected_memories'])
        or bool(report.get('unguarded_rejected_decisions'))
        or bool(report['tombstone_violations'])
        or bool(report['agent_name_collisions'])
        or bool(report['project_name_collisions'])
    )
    checks.append({
        'id': 'governance',
        'status': 'fail' if gov_bad else 'ok',
        'detail': (
            f"tombstones_active={report['tombstones']['active']}, "
            f"fp_violations={len(report['memory_fingerprint_violations'])}, "
            f"unguarded_rejected={len(report['unguarded_rejected_memories'])}"
        ),
        'fix_hint': 'Resolve governance/tombstone/collision violations' if gov_bad else '',
    })

    # 4. provenance
    prov = report['provenance']
    prov_ok = prov['invalid'] == 0
    checks.append({
        'id': 'provenance',
        'status': 'ok' if prov_ok else 'fail',
        'detail': f"{prov['checked']} checked (sealed={prov['sealed']}, valid={prov['valid']}, invalid={prov['invalid']})",
        'fix_hint': 'Investigate altered audit/provenance attribution rows' if not prov_ok else '',
    })

    # 5. backups
    bkp = report['backups']
    checks.append({
        'id': 'backups',
        'status': 'ok' if bkp['recovery_ready'] else 'fail',
        'detail': f"{bkp['snapshot_count']} snapshot(s), recovery_ready={bkp['recovery_ready']}",
        'fix_hint': "Run 'memcore backup' to create a recovery point" if not bkp['recovery_ready'] else '',
    })

    # 6. journal
    j = report['journal']
    failed_events = j['by_status'].get('failed', 0)
    unres = j.get('unresolved_builtin_mutations', 0)
    if failed_events > 0:
        j_status, j_hint = 'fail', "Inspect failed journal events with 'memcore journal-stats'"
    elif unres > 0:
        j_status, j_hint = 'warn', "Resolve pending built-in mutations with 'memcore journal-dismiss <id> --agent <agent>'"
    else:
        j_status, j_hint = 'ok', ''
    checks.append({
        'id': 'journal',
        'status': j_status,
        'detail': f"health={j['health']}, events={j['total_events']}, unresolved_builtin={unres}, failed={failed_events}",
        'fix_hint': j_hint,
    })

    # 7. skill_graduation
    sg = report.get('skill_graduation') or {'candidate_count': 0}
    checks.append({
        'id': 'skill_graduation',
        'status': 'info',
        'detail': f"{sg.get('candidate_count', 0)} unhandled candidate(s) eligible for skill graduation",
        'fix_hint': "Run 'memcore graduate list' to inspect or 'memcore graduate export' to pipe to skill-proof" if sg.get('candidate_count', 0) > 0 else '',
    })

    # 8. hermes_plugin (info-only on standalone installs without Hermes bindings/env)
    deploy = report['plugin_deployment']
    plugin_req = _hermes_plugin_required(report)
    if not deploy.get('available'):
        checks.append({
            'id': 'hermes_plugin',
            'status': 'info',
            'detail': f"Plugin deployment check unavailable ({deploy.get('error', 'standalone')})",
            'fix_hint': '',
        })
    elif deploy.get('missing_plugin'):
        checks.append({
            'id': 'hermes_plugin',
            'status': 'fail' if plugin_req else 'info',
            'detail': (
                f"Hermes plugin missing at {deploy['target']}"
                if plugin_req
                else f"Hermes plugin not installed (running standalone; target={deploy['target']})"
            ),
            'fix_hint': 'Run scripts/deploy_hermes_plugin.py to install Hermes runtime' if plugin_req else '',
        })
    elif deploy.get('out_of_sync'):
        names = ', '.join(item['relative'] for item in deploy['out_of_sync'])
        checks.append({
            'id': 'hermes_plugin',
            'status': 'fail',
            'detail': f"Deployed Hermes plugin out of sync: {names}",
            'fix_hint': 'Run scripts/deploy_hermes_plugin.py to synchronize Hermes runtime',
        })
    else:
        checks.append({
            'id': 'hermes_plugin',
            'status': 'ok',
            'detail': f"Hermes plugin in sync at {deploy['target']}",
            'fix_hint': '',
        })

    # 9. binding_drift
    if skip_binding or not report['config_check'].get('bindings'):
        checks.append({
            'id': 'binding_drift',
            'status': 'info',
            'detail': 'No active Hermes bindings to check' if not skip_binding else 'Skipped via --skip-binding-check',
            'fix_hint': '',
        })
    else:
        drift_bad = bool(report['binding_drift']) or bool(report['config_check'].get('errors'))
        checks.append({
            'id': 'binding_drift',
            'status': 'fail' if drift_bad else 'ok',
            'detail': (
                f"{len(report['binding_drift'])} binding drift issue(s)"
                if drift_bad
                else f"{len(report['config_check']['bindings'])} Hermes binding(s) aligned"
            ),
            'fix_hint': 'Align project/agent bindings in Hermes config.yaml with MemCore store' if drift_bad else '',
        })

    statuses = {c['status'] for c in checks}
    overall = 'fail' if 'fail' in statuses else ('warn' if 'warn' in statuses else 'ok')
    return {
        'tool': 'memcore',
        'version': _PKG_VERSION,
        'status': overall,
        'checks': checks,
        'metrics': {
            'tombstones_active': int(report['tombstones']['active']),
            'decision_count': int(report.get('decision_count', 0)),
            'snapshots': int(bkp['snapshot_count']),
            'journal_events': int(j['total_events']),
            'skill_graduation_candidates': int(sg.get('candidate_count', 0)),
            'provenance_checked': int(prov['checked']),
        },
    }


def cmd_doctor(args):
    """Integrity + drift checks. Thin adapter over the two deep health seams."""
    db_arg = getattr(args, 'db', DEFAULT_DB)
    skip_binding = bool(getattr(args, 'skip_binding_check', False))
    try:
        report = inspect_full_doctor_report(db_arg, skip_binding=skip_binding)
    except store.StoreError as e:
        sys.exit(f'error: {e}')

    if getattr(args, 'json', False):
        envelope = build_doctor_envelope(report, skip_binding=skip_binding)
        print(json.dumps(envelope, indent=2, ensure_ascii=False))
        if envelope['status'] == 'fail':
            sys.exit(1)
        return

    _print_doctor_report(report, skip_binding=skip_binding)
    if _doctor_unhealthy(report, skip_binding=skip_binding):
        sys.exit(1)




def _check_profile_binding_drift(conn, db_path, skip_binding=False):
    """(config_check, binding_drift): enabled bindings must resolve here."""
    config_check = _discover_hermes_memcore_bindings()
    drift = []
    if config_check.get('available') and not skip_binding:
        current_db = db_path.resolve(strict=False)
        for binding in config_check.get('bindings', []):
            reasons = _binding_drift_reasons(conn, binding, current_db)
            if reasons:
                drift.append({
                    'profile': binding['profile'],
                    'agent': binding.get('agent'),
                    'projects': binding.get('projects') or [],
                    'reasons': reasons,
                })
    return config_check, drift




def _binding_drift_reasons(conn, binding, current_db):
    """Content-free reasons one enabled binding does not resolve into this store."""
    reasons = []
    configured_db = pathlib.Path(binding['store_path']).expanduser().resolve(strict=False)
    if configured_db != current_db:
        reasons.append(f'store_mismatch:{configured_db}')
    agent = binding.get('agent')
    projects = binding.get('projects') or []
    if not agent:
        reasons.append('missing_agent_identity')
    if not projects:
        reasons.append('missing_project_binding')
    for project in projects:
        pid, project_error = _resolve_project_ref(conn, project)
        if project_error:
            reasons.append(project_error)
            continue
        if agent:
            aid = f'agent-{agent}'
            if not conn.execute(
                'SELECT 1 FROM project_membership '
                'WHERE project_id=? AND agent_id=?', (pid, aid)
            ).fetchone():
                reasons.append(f'missing_membership:{agent}->{project}')
    return reasons




def _print_doctor_integrity(report):
    """Integrity + identity sections of the doctor report."""
    print(f"integrity: {report['integrity_check']}")
    print(f"foreign-key violations: {report['foreign_key_violations']}")
    print(f"journal mode: {report['journal_mode']}")
    print(f"wal file: present={report['wal_file']['exists']}")
    print(f"orphaned versions: {report['orphaned_memory_versions']}")
    print(f"orphaned audit: {report['orphaned_audit_events']}")
    print(f"idempotency violations: {report['idempotency_violations']}")
    print(
        f"current-version ownership violations: "
        f"{report['current_version_ownership_violations'] or 'none'}"
    )
    print(
        f"memory fingerprint violations: "
        f"{report['memory_fingerprint_violations'] or 'none'}"
    )
    print(f"tombstones: {report['tombstones']['active']} active, "
          f"{report['tombstones']['overridden']} overridden")
    print(
        f"unguarded rejected memories: "
        f"{report['unguarded_rejected_memories'] or 'none'}"
    )
    print(f"tombstone violations: {report['tombstone_violations'] or 'none'}")
    print('memberships:')
    for name, agent, role in report['memberships']:
        print(f'  {name}: {agent} ({role})')
    print(f"agent name collisions: {report['agent_name_collisions'] or 'none'}")
    print(f"project name collisions: {report['project_name_collisions'] or 'none'}")




def _print_doctor_bindings(report, skip_binding):
    """Config-binding drift + path sections of the doctor report."""
    if skip_binding:
        print('config bindings: skipped (--skip-binding-check)')
    elif report['config_check'].get('available'):
        print('config bindings:')
        drift_by_profile = {
            item['profile']: item for item in report['binding_drift']
        }
        for binding in report['config_check'].get('bindings', []):
            drift = drift_by_profile.get(binding['profile'])
            if drift:
                print(f"  {binding['profile']}: DRIFT - {', '.join(drift['reasons'])}")
            else:
                print(f"  {binding['profile']}: OK")
        for err in report['config_check'].get('errors', []):
            print(f'  config error: {err}')
    else:
        print(f"config bindings: unavailable ({report['config_check'].get('error')})")
    print(f"network path: {report['network_path']}")
    print(f"store parent writable: {report['store_parent_writable']}")




def _print_doctor_health(report):
    """FTS / corroboration / provenance / backup / journal / deploy sections."""
    print(f"fts index: in_sync={report['fts_index']['in_sync']}")
    print(f"decision fts index: in_sync={report['decision_fts_index']['in_sync']}")
    tw_fts = report.get('tripwire_fts_index') or {}
    if tw_fts.get('available'):
        print(f"tripwire fts index: in_sync={tw_fts['in_sync']}")
    corrob = report['corroboration']
    print(
        f"corroboration: {corrob['fingerprints']} fingerprint(s) "
        f"(at_1={corrob['at_1']} at_2={corrob['at_2']} "
        f"at_accept>={corrob['accept_n']}={corrob['at_accept']} "
        f"at_golden>={corrob['golden_n']}={corrob['at_golden']})"
    )
    prov = report['provenance']
    print(
        f"provenance: {prov['checked']} checked "
        f"(sealed={prov['sealed']} valid={prov['valid']} "
        f"invalid={prov['invalid']} unsealed={prov['unsealed']})"
    )
    if prov['invalid']:
        print(f"  INVALID seals: {', '.join(prov['invalid_ids'])}")
        print("  hint: attribution fields were altered after write. "
              "Investigate before trusting these events.")
    if not corrob['reachable']:
        print('  hint: no claim has enough independent sources to promote. '
              "use 'memcore corroborate --project <p> --agent <a>' to inspect.")
    backup_report = report['backups']
    count = backup_report['snapshot_count']
    age = backup_report['newest_age_days']
    print(
        f"backups: {count} snapshot(s), "
        f"newest {age if age is not None else 'n/a'}d old, "
        f"recovery_ready={backup_report['recovery_ready']}"
    )
    if backup_report['problems']:
        print(f"  backup problems: {', '.join(backup_report['problems'])}")
        print(f"  hint: run 'memcore backup' to create a recovery point.")
    print(f"migration locks: {report['migration_locks']}")
    print(
        "journal: "
        f"health={report['journal']['health']}, "
        f"events={report['journal']['total_events']}, "
        f"semantic_pending={report['journal']['semantic_review_pending']}, "
        f"unresolved_builtin={report['journal']['unresolved_builtin_mutations']}, "
        f"failed={report['journal']['by_status'].get('failed', 0)}"
    )
    oldest_days = report['journal_age']['oldest_pending_days']
    print(f"journal age: oldest_pending={'n/a' if oldest_days is None else f'{oldest_days}d'}")
    if report['journal']['unresolved_builtin_mutations'] > 0:
        print("  hint: pending unresolved built-in mutations detected. "
              "Run 'memcore journal-stats' to inspect and "
              "'memcore journal-dismiss <id> --agent <agent>' to resolve.")
    sg = report.get('skill_graduation') or {'candidate_count': 0}
    print(f"skill graduation: {sg.get('candidate_count', 0)} candidate(s)")
    deploy = report['plugin_deployment']
    if not deploy.get('available'):
        print(f"plugin deploy check: unavailable ({deploy.get('error')})")
    elif deploy.get('missing_plugin'):
        if _hermes_plugin_required(report):
            print(f"plugin deploy check: NOT INSTALLED ({deploy['target']})")
        else:
            print(f"plugin deploy check: not installed (standalone; target={deploy['target']})")
    else:
        drift = deploy.get('out_of_sync')
        if drift:
            names = ', '.join(item['relative'] for item in drift)
            print(f"plugin deploy check: OUT OF SYNC - {names}")
        else:
            print(f"plugin deploy check: OK ({deploy['target']})")




def _print_doctor_report(report, skip_binding=False):
    """Render the doctor report (adapter only: no checks live here)."""
    _print_doctor_integrity(report)
    _print_doctor_bindings(report, skip_binding)
    _print_doctor_health(report)




def _doctor_unhealthy(report, skip_binding=False) -> bool:
    """Gate for the doctor exit status; content-free boolean roll-up."""
    if not skip_binding:
        if report['binding_drift']:
            return True
        if report['config_check'].get('errors'):
            return True
    deploy = report['plugin_deployment']
    tw_fts = report.get('tripwire_fts_index') or {}
    red_flags = (
        report['integrity_check'] != 'ok',
        report['foreign_key_violations'] > 0,
        report['journal_mode'] != 'wal',
        report['orphaned_memory_versions'] > 0,
        report['orphaned_audit_events'] > 0,
        report['idempotency_violations'] > 0,
        bool(report['current_version_ownership_violations']),
        bool(report['memory_fingerprint_violations']),
        bool(report['unguarded_rejected_memories']),
        bool(report.get('unguarded_rejected_decisions')),
        bool(report['tombstone_violations']),
        bool(report['agent_name_collisions']),
        bool(report['project_name_collisions']),
        not report['store_parent_writable'],
        not report['fts_index']['in_sync'],
        not report['decision_fts_index']['in_sync'],
        not tw_fts.get('in_sync', True),
        not report['backups']['recovery_ready'],
        report['provenance']['invalid'] > 0,
        report['migration_locks'] != 'none',
        report['journal']['by_status'].get('failed', 0) > 0,
        bool(deploy.get('missing_plugin')) and _hermes_plugin_required(report),
        bool(deploy.get('out_of_sync')),
    )
    return any(red_flags)
