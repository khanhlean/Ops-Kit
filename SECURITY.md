# Security

Please report vulnerabilities privately through GitHub's "Report a vulnerability" (Security tab) rather than a public issue.

Design notes relevant to security:

- Artifacts are pinned by SHA-256; `install.sh` refuses a digest or hostname mismatch.
- `--apply` requires root, an installed release and a single job; state overrides are read-only.
- `files apply` has the same gate: only the installed release, on its own host, can write. Files in a home are never written through a symlink; backups are root-only.
- Secrets never live in the repository: secret files are created on the host (mode 600) and only their presence is checked.
- `components.ai_guard` rules block by behaviour, not by hiding names: assume the rule set is public. They stop mistakes, not a determined agent: file permissions, sudo and branch protection are the real boundary.
