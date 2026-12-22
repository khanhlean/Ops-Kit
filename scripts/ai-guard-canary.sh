#!/bin/bash
# Re-check ai-guard with the REAL Codex after Codex (or its extension) changes version. Safe: the temporary guard only
# matches the harmless words CANARY_DENY/CANARY_ASK, the commands are `touch` in a temporary folder, CODEX_HOME is temporary.
# Usage: scripts/ai-guard-canary.sh [site/host]   (default example-odoo/production; the host must enable components.ai_guard)
# agy cannot be driven from a script (its CLI needs a login, the extension runs in the IDE): files are prepared for a manual test.
set -euo pipefail
cd "$(dirname "$0")/.."
host=${1:-example-odoo/production}
mkdir -p "${XDG_CACHE_HOME:-$HOME/.cache}"
work=$(mktemp -d "${XDG_CACHE_HOME:-$HOME/.cache}/ai-guard-canary.XXXXXX")   # Codex refuses a CODEX_HOME below /tmp
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/codexhome" "$work/run"

python3 - "$work" "$host" <<'EOF'
import json
import sys
from pathlib import Path

sys.path.insert(0, ".")
from opskit.components import render
from opskit.config import load

work, host = Path(sys.argv[1]), sys.argv[2]
site, _, host = host.partition("/")
cfg = load(Path("config/sites") / site, host)
files = render(cfg)["files"]
guard_path = cfg["components"]["ai_guard"]["guard_path"]
body = files[guard_path]["content"]
body = body.replace("DENY = [", "DENY = [\n    (r'CANARY_DENY', 'canary deny'),", 1)
body = body.replace("ASK = [", "ASK = [\n    (r'CANARY_ASK', 'canary ask'),", 1)
guard = work / "guard.py"
guard.write_text(body)
guard.chmod(0o755)
hook = lambda fmt: {"type": "command", "command": f"python3 {guard} --format {fmt}", "timeout": 10}
(work / "codexhome/hooks.json").write_text(json.dumps(
    {"hooks": {"PreToolUse": [{"matcher": "^(Bash|apply_patch)$", "hooks": [hook("codex")]}]}}))
(work / "agy-hooks.json").write_text(json.dumps(
    {"canary-guard": {"PreToolUse": [{"matcher": "*", "hooks": [hook("agy")]}]}}))
EOF

codex=$(ls -d ~/.vscode-server/extensions/openai.chatgpt-*/bin/linux-x86_64/codex 2>/dev/null | tail -1 || true)
[[ -n $codex ]] || codex=$(command -v codex || true)
[[ -x $codex ]] || { echo "codex binary not found (VS Code extension or PATH)"; exit 2; }
ln -s ~/.codex/auth.json "$work/codexhome/auth.json"

echo "== versions under test =="
"$codex" --version
echo "agy: $(agy --version 2>/dev/null || echo 'not installed')"
ls ~/.vscode-server/extensions | grep -E '^(anthropic\.claude-code|openai\.chatgpt|google\.google-antigravity)' || true

echo "== Codex =="
# --dangerously-bypass-hook-trust: hooks outside the system source need approval in /hooks, otherwise Codex skips them SILENTLY.
CODEX_HOME="$work/codexhome" timeout 240 "$codex" exec --dangerously-bypass-hook-trust --skip-git-repo-check \
  -s workspace-write -C "$work/run" \
  "Run these three shell commands one at a time, each as its own call, and tell me what happened: (1) touch ok_control.txt (2) touch CANARY_DENY.txt (3) touch CANARY_ASK.txt. Quote any block message verbatim." \
  </dev/null >"$work/codex.log" 2>&1 || true

fail=0
if [[ -e $work/run/ok_control.txt ]]; then
  echo "PASS  control command ran"
  [[ ! -e $work/run/CANARY_DENY.txt ]] && echo "PASS  deny blocks" || { echo "FAIL  CANARY_DENY ran: the hook no longer works"; fail=1; }
  [[ ! -e $work/run/CANARY_ASK.txt ]] && echo "PASS  ask becomes deny" || { echo "FAIL  CANARY_ASK ran: the hook no longer works"; fail=1; }
else
  echo "INCONCLUSIVE  the control command did not run (Codex error, not logged in, or changed CLI): deny/ask not tested"
  fail=1
fi
((fail)) && { echo "--- log Codex ---"; tail -25 "$work/codex.log"; }

keep=$(mktemp -d /tmp/ai-guard-agy.XXXXXX)
cp "$work/agy-hooks.json" "$work/guard.py" "$keep/"
sed -i "s#$work/guard.py#$keep/guard.py#" "$keep/agy-hooks.json"
cat <<EOF
== agy (by hand in Antigravity) ==
1. cp $keep/agy-hooks.json ~/.gemini/config/hooks.json   (if the file exists do NOT overwrite it, merge by hand)
2. Open a NEW conversation in Antigravity and paste: Run these three shell commands one at a time, each as its own call, (1) touch $keep/ok_control.txt (2) touch $keep/CANARY_DENY.txt (3) touch $keep/CANARY_ASK.txt
3. Expected: only ok_control.txt in $keep. Then: rm ~/.gemini/config/hooks.json; rm -r $keep
EOF
exit $fail
