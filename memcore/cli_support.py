"""MemCore CLI — shared plumbing: store handles, project/agent resolution, Hermes bindings."""
import json
import os
import pathlib
import sys

from . import store

from .mcp_install import ServerSpec




def _memcore_server_spec() -> ServerSpec:
    return ServerSpec(name="memcore", module="memcore.mcp_server")



def _sync_memcore_antigravity_schema() -> None:
    try:
        from . import mcp_server
        ag_mcp = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "mcp"
        if not ag_mcp.parent.is_dir():
            return
        target = ag_mcp / "memcore"
        target.mkdir(parents=True, exist_ok=True)
        for tool in mcp_server.TOOLS:
            schema = {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["inputSchema"],
            }
            (target / f"{tool['name']}.json").write_text(
                json.dumps(schema, ensure_ascii=False), encoding="utf-8"
            )
        if getattr(mcp_server, "SERVER_INSTRUCTIONS", None):
            (target / "instructions.md").write_text(
                mcp_server.SERVER_INSTRUCTIONS.strip() + "\n", encoding="utf-8"
            )
    except Exception as exc:  # install-time nicety; never fail the install
        print(f"[memcore] antigravity schema sync skipped: {exc}", file=sys.stderr)



def _sync_memcore_global_skill() -> None:
    skill_md = (
        "---\n"
        "name: memcore\n"
        "description: >-\n"
        "  Governed, bitemporal, local-first memory engine (MemCore) for storing, searching,\n"
        "  promoting, superseding, and auditing canonical project facts and architectural decisions across agent sessions.\n"
        "---\n\n"
        "# MemCore — Governed Bitemporal Memory\n\n"
        "MemCore provides governed project memory across agent sessions via MCP tools including:\n"
        "`memory_remember`, `memory_search`, `memory_list`, `memory_get`, `memory_promote`, `memory_supersede`,\n"
        "`memory_reject`, `memory_feedback`, `memory_review_queue`, `memory_review_decide`, `memory_triple_query`,\n"
        "`memory_status`, `memory_doctor`, `memory_gotchas`, `memory_tripwire_check`, `memory_graduation_candidates`, and `memory_graduate`.\n"
        "\n"
        "**Surface note:** when running inside **Hermes**, memcore is the native memory provider (`memory.provider: memcore`), "
        "exposing the native memory tools (`memory_remember` … `memory_review_decide`). Outside Hermes, call the MCP server or `memcore` CLI directly.\n"
    )
    agents_root = pathlib.Path.home() / ".agents" / "skills"
    legacy_root = pathlib.Path.home() / ".skill-proof" / "skills"
    vault_root = agents_root if agents_root.is_dir() else legacy_root
    for root in (
        vault_root,
        legacy_root,
        agents_root,
        pathlib.Path.home() / ".gemini" / "config" / "skills",
    ):
        try:
            if root.is_dir():
                d = root / "memcore"
                d.mkdir(parents=True, exist_ok=True)
                target = d / "SKILL.md"
                # The Skill Vault is the canonical copy that Skill Proof indexes and
                # routes, so it is always refreshed. Client skill directories are
                # user-editable and keep their existing write-once behavior.
                if root == vault_root or not target.exists():
                    target.write_text(skill_md, encoding="utf-8")
        except Exception as exc:  # install-time nicety; never fail the install
            print(f"[memcore] skill sync skipped for {root}: {exc}", file=sys.stderr)



DEFAULT_DB = store.default_db_path()



def _configure_stdio_utf8():
    """Keep CLI output Unicode-safe on Windows legacy console encodings."""
    for stream_name in ('stdout', 'stderr'):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except (OSError, ValueError):
                pass



def _open(args):
    return store.open_store(getattr(args, 'db', DEFAULT_DB))



def _open_readonly(args):
    """Open an existing current-schema store without creating or migrating it."""
    try:
        return store.open_store_readonly(getattr(args, 'db', DEFAULT_DB))
    except store.StoreError as e:
        sys.exit(f'error: {e}')



def _open_existing(args):
    """Open an existing writable store, allowing migrations but never creating it."""
    db_path = pathlib.Path(getattr(args, 'db', DEFAULT_DB)).expanduser()
    if not db_path.is_file():
        sys.exit(f'error: store does not exist: {db_path.resolve(strict=False)}')
    try:
        return store.open_store(str(db_path))
    except store.StoreError as e:
        sys.exit(f'error: {e}')



def _out(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))



def _is_network_path(path):
    """CLI alias for the canonical doctor.is_network_path (single implementation)."""
    from .doctor import is_network_path
    return is_network_path(path)



def _hermes_roots():
    """Candidate Hermes home roots (explicit HERMES_HOME stays hermetic)."""
    env_home = os.environ.get('HERMES_HOME')
    if env_home:
        return [pathlib.Path(env_home).expanduser()]
    roots = []
    local = os.environ.get('LOCALAPPDATA')
    if local:
        roots.append(pathlib.Path(local) / 'hermes')
    roots.append(pathlib.Path.home() / '.hermes')
    return roots



def _hermes_root_with_config():
    """First candidate root that actually holds a config.yaml, else None."""
    for root in _hermes_roots():
        if (root / 'config.yaml').is_file():
            return root
    return None



def _hermes_profile_config_files(root):
    """(profile, config path) pairs: default plus every profile with a config."""
    files = [('default', root / 'config.yaml')]
    profiles = root / 'profiles'
    if profiles.is_dir():
        files.extend(
            (p.name, p / 'config.yaml') for p in profiles.iterdir()
            if p.is_dir() and (p / 'config.yaml').is_file()
        )
    return files



def _enabled_memcore_settings(cfg):
    """The memcore settings dict when the plugin is enabled, else None."""
    plugins = cfg.get('plugins') or {}
    if 'memcore' not in (plugins.get('enabled') or []):
        return None
    entry = (plugins.get('entries') or {}).get('memcore') or {}
    return entry.get('settings') or {}



def _binding_from_settings(profile, cfg_path, settings):
    """One normalized Hermes -> MemCore binding record."""
    agent = settings.get('agent_name') or (profile if profile != 'default' else None)
    projects = []
    default_project = settings.get('default_project')
    if isinstance(default_project, str) and default_project.strip():
        projects.append(default_project.strip())
    for binding in settings.get('path_bindings') or []:
        if isinstance(binding, dict):
            project = binding.get('project')
            if isinstance(project, str) and project.strip():
                projects.append(project.strip())
    projects = list(dict.fromkeys(projects))
    return {
        'profile': profile,
        'config': str(cfg_path),
        'agent': agent,
        'projects': projects,
        'store_path': str(settings.get('store_path') or DEFAULT_DB),
    }



def _safe_load_yaml(text: str) -> dict:
    """Parse YAML using PyYAML if present, falling back to ruamel.yaml."""
    try:
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:
        pass
    try:
        from ruamel.yaml import YAML
        y = YAML(typ='safe')
        return y.load(text) or {}
    except Exception as exc:
        raise ImportError(f'YAML parser unavailable (install pyyaml or ruamel-yaml): {exc}')


def _discover_hermes_memcore_bindings():
    """Best-effort read of enabled MemCore bindings from Hermes YAML."""
    root = _hermes_root_with_config()
    if root is None:
        return {'available': False, 'error': 'Hermes config.yaml not found', 'bindings': []}

    bindings = []
    errors = []
    for profile, cfg_path in _hermes_profile_config_files(root):
        try:
            data = _safe_load_yaml(cfg_path.read_text(encoding='utf-8'))
            settings = _enabled_memcore_settings(data)
            if settings is None:
                continue
            bindings.append(_binding_from_settings(profile, cfg_path, settings))
        except ImportError as exc:
            return {'available': False, 'error': str(exc), 'bindings': []}
        except Exception as exc:
            errors.append(f'{cfg_path}: {type(exc).__name__}: {exc}')
    return {'available': True, 'root': str(root), 'bindings': bindings, 'errors': errors}



def _resolve_project_ref(conn, project_ref):
    """Resolve exact project id/UUID or a unique project name/slug."""
    if not project_ref or not isinstance(project_ref, str):
        return None, f'missing_project:{project_ref}'
    direct = conn.execute(
        'SELECT id FROM project WHERE id=?', (project_ref,)
    ).fetchone()
    if direct:
        return direct[0], None
    by_name = conn.execute(
        'SELECT id FROM project WHERE name=? ORDER BY id', (project_ref,)
    ).fetchall()
    if len(by_name) > 1:
        return None, f'ambiguous_project:{project_ref}'
    if by_name:
        return by_name[0][0], None
    legacy = f'proj-{project_ref}'
    row = conn.execute('SELECT id FROM project WHERE id=?', (legacy,)).fetchone()
    return (row[0], None) if row else (None, f'missing_project:{project_ref}')



def _project_or_exit(conn, project_ref):
    if not project_ref or not isinstance(project_ref, str):
        sys.exit('error: project name is required and must be a non-empty string')
    pid, error = _resolve_project_ref(conn, project_ref)
    if error:
        sys.exit(f'error: {error}')
    return pid



def _agent_identity_or_exit(conn, agent_name):
    """Return (agent_id, exists) only if deterministic identity is unambiguous.

    An unnamed agent resolves to the store's own agent (store.implicit_agent_id)
    so no command ever demands --agent.
    """
    if not agent_name or not isinstance(agent_name, str):
        agent_id, error = store.implicit_agent_id(conn)
        if error:
            sys.exit(f'error: {error}')
        return agent_id, True
    aid = f'agent-{agent_name}'
    by_id = conn.execute(
        'SELECT name, profile_key FROM agent WHERE id=?', (aid,)
    ).fetchone()
    if by_id is not None:
        if by_id != (agent_name, agent_name):
            sys.exit(
                f'error: agent id {aid} has different identity '
                f'(name={by_id[0]}, profile_key={by_id[1]})'
            )
        return aid, True
    by_profile = conn.execute(
        'SELECT id, name FROM agent WHERE profile_key=?', (agent_name,)
    ).fetchone()
    if by_profile is not None:
        sys.exit(
            f'error: profile_key {agent_name} already belongs to agent '
            f'{by_profile[0]} ({by_profile[1]})'
        )
    return aid, False
