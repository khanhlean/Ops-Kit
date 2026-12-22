#!/usr/bin/env python3
"""Stops or questions dangerous commands of AI tools on a PRODUCTION server.

One rule set (DENY/ASK/ASK_PATHS), three hook formats: --format claude (default) | codex | agy.
  deny = an AI never does this;  ask = a human must approve;  (no output) = allowed.
  claude: stdin {"tool_name","tool_input"}  -> hookSpecificOutput.permissionDecision (deny|ask)
  codex : same format, but Codex does not support "ask" yet (the command still runs), so ask becomes deny
  agy   : stdin {"toolCall":{"name","args"}} -> {"decision": deny, "reason"}; ask becomes deny (Turbo mode approves by itself)
Other tools: `ai-guard.py --check '<command>'`, exit 2 = deny/ask.
It stops mistakes, not a determined agent: file permissions and sudo are the real boundary.
"""
import json
import os
import re
import sys

# Files holding passwords: an AI may neither read nor edit them (the owner opens them by hand).
SECRET = r'(?:@@secret_files@@)(?![\w-])|\.env(?![\w.-])'
SECRET_WHY = 'This file holds passwords: an AI may not read or edit it, the owner opens it by hand.'
PROD_SERVICES = r'(@@prod_services@@|postgresql\S*|nginx|docker|containerd)'

# Paths a shell command may read but not change without a human.
PROTECTED = (r'(?:@@prod_root@@|/etc/(?:nginx|systemd|postgresql|claude-code|codex)|@@config_dir_re@@|@@docker_env_re@@'
             r'|@@guard_path_re@@|\S*/\.gemini/config)(?=[/\s\'"*;|&)]|$)')
ARGS = r'[^;|&\n]*'  # the rest of one simple command
PROTECTED_WHY = 'Shell command changes or deletes a protected production path.'

DENY = [
    (r'@@allow_push_env@@', 'Only the owner sets @@allow_push_env@@.'),
    (SECRET, SECRET_WHY),
    (r'--no-verify\b', 'Do not skip git hooks.'),
    (r'\bgit\b.*\bpush\b.*@@prod_branch_re@@', 'Pushing the production branch deploys: owner only.'),
    (r'\b(dropdb|DROP\s+DATABASE)\b[^;|&]*\b@@prod_db@@\b(?!_)', 'Never drop the production database.'),
]
ASK = [
    (rf'\bsystemctl\s+(\S+\s+)*(restart|stop|start|kill|reload|try-restart|reload-or-restart|reload-or-try-restart|disable|mask)\s+(\S+\s+)*{PROD_SERVICES}(\.service)?\b',
     'Restarts or stops a production service: the owner approves.'),
    (rf'\bservice\s+{PROD_SERVICES}\s+(restart|stop|start|reload|force-reload)\b', 'Restarts or stops a production service: the owner approves.'),
    (rf'\bdocker(-compose|\s+compose)\b{ARGS}\s(down|stop|restart|rm|kill|pause)\b', 'Docker Compose on production: stops or removes containers.'),
    (r'\bdocker\s+(container|volume|network|builder|system)\s+(stop|rm|kill|restart|pause|prune)\b', 'Docker on production: stops or removes resources.'),
    (r'\bdocker\s+(stop|rm|kill|restart|system\s+prune|image\s+(rm|prune)|rmi)\b', 'Docker on production: stops or removes containers or images.'),
    (r'(?:@@deploy_commands@@)(?![\w-])(?![^;|&]*--dry-run)', 'Real production deploy (no --dry-run).'),
    (r'\bgit\b.*\bpush\b', 'git push.'),
    (r'\b(dropdb|DROP\s+DATABASE|ALTER\s+DATABASE|pg_restore|TRUNCATE)\b', 'Database operation that cannot be undone.'),
    (r'\bpsql\b.*\b(DELETE\s+FROM|UPDATE\s+\S+\s+SET|INSERT\s+INTO|ALTER\s+TABLE|DROP\s+\w+)\b', 'Writes to the database with raw SQL.'),
    (r'\brm\s+(-\S+\s+)+[\'"]?/(?!tmp/)([\w.-]+/?)?\*?[\'"]?(\s|$|[;|&])', 'Deletes a top-level system directory.'),
    (rf'\b(rm|rmdir|unlink|shred|truncate|tee|chmod|chown|mv)\s{ARGS}?(?<=[\s\'"=]){PROTECTED}', PROTECTED_WHY),
    (rf'>\s*[\'"]?{PROTECTED}', PROTECTED_WHY),
    # cp and friends: only the destination (last argument) matters, copying out is a read
    (rf'\b(cp|install|ln|rsync)\s{ARGS}\s[\'"]?{PROTECTED}[^\s;|&]*(\s+\d?>\S+)*\s*($|[;|&\n])', PROTECTED_WHY),
    (rf'\b(sed|perl)\s.*?(-\w*i\b|--in-place).*[\s\'"]{PROTECTED}', PROTECTED_WHY),
    (rf'\bfind\s+[\'"]?{PROTECTED}.*(-delete\b|-exec(dir)?\s+(sudo\s+)?(rm|mv|shred)\b)', PROTECTED_WHY),
    (r'\b(reboot|shutdown|poweroff|halt)\b', 'Reboots or powers off the server.'),
    (r'\bapt(-get)?\s+(install|upgrade|full-upgrade|dist-upgrade|remove|purge|autoremove)\b', 'Installs or removes packages on production.'),
]
ASK_PATHS = [
    (r'^@@prod_root@@/', 'Edits the production checkout: work on a development branch.'),
    (r'^@@docker_env_re@@$|^@@config_dir_re@@/|^/etc/systemd/|^/etc/nginx/|^/etc/postgresql/', 'Edits production configuration.'),
    (r'^/etc/(claude-code|codex)/|/\.gemini/config/hooks\.json$|^@@guard_path_re@@$', 'Edits the ai-guard itself.'),
]


PATCH_FILE = re.compile(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$', re.M)
PATH_KEY = re.compile(r'file|path', re.I)


READ_TOOL = re.compile(r'(Read|Grep|Glob)$|(view|read|list|grep|find|search)_')


def decide(cmd, paths, reading=False):
    for pat, why in DENY:
        if re.search(pat, cmd, re.I):
            return 'deny', why
    if any(re.search(SECRET, p) for p in paths):
        return 'deny', SECRET_WHY
    for pat, why in ASK:
        if re.search(pat, cmd, re.I):
            return 'ask', why
    for path in [] if reading else paths:
        for pat, why in ASK_PATHS:
            if re.search(pat, path):
                return 'ask', why
    return None, None


def normalize(paths, cwd):
    """Absolute, without // or .. , so a different spelling of a path meets the same rule."""
    return [re.sub('^/+', '/', os.path.normpath(os.path.join(cwd or '', p))) for p in paths]


def extract(fmt, data):
    """-> (shell command, [file paths]) of the tool call; ('', []) when it is neither."""
    if fmt == 'agy':
        call = data.get('toolCall') or {}
        args = call.get('args') or {}
        if call.get('name') == 'run_command':
            return str(args.get('CommandLine') or args.get('command') or ''), []
        return '', [v for k, v in args.items() if isinstance(v, str) and PATH_KEY.search(k)]
    tool = data.get('tool_name', '')
    inp = data.get('tool_input') or {}
    if tool == 'apply_patch':  # Codex: the patch text sits in tool_input.command
        return '', PATCH_FILE.findall(str(inp.get('command', '')))
    paths = [inp[k] for k in ('file_path', 'notebook_path', 'path') if isinstance(inp.get(k), str)]
    return (str(inp.get('command', '')) if tool == 'Bash' or 'command' in inp else ''), paths


def emit(fmt, d, why):
    if fmt == 'agy':
        # Turbo mode auto-approves ask/force_ask (seen 2026-12-20), so a prompt cannot be the guard: ask -> deny
        if d == 'ask':
            why = f'{why} agy cannot ask: the owner runs this command.'
        return {'decision': 'deny', 'reason': f'[ai-guard] {why}'}
    if fmt == 'codex' and d == 'ask':
        d, why = 'deny', f'{why} Codex cannot ask: the owner runs this command.'
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse', 'permissionDecision': d,
        'permissionDecisionReason': f'[ai-guard] {why}'}}


def main():
    args = sys.argv[1:]
    fmt = 'claude'
    if args[:1] == ['--format'] and len(args) >= 2:
        fmt, args = args[1], args[2:]
    if fmt not in ('claude', 'codex', 'agy'):
        sys.exit(f'ai-guard: unknown --format {fmt}')
    if len(args) == 2 and args[0] == '--check':
        d, why = decide(args[1], [])
        if d:
            print(f'{d}: {why}', file=sys.stderr)
            sys.exit(2)
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    cmd, paths = extract(fmt, data)
    tool = data.get('tool_name') or (data.get('toolCall') or {}).get('name') or ''
    d, why = decide(cmd, normalize(paths, data.get('cwd')), bool(READ_TOOL.match(tool)))
    if d:
        print(json.dumps(emit(fmt, d, why), ensure_ascii=False))


if __name__ == '__main__':
    main()
