"""Tag selection is pure. The executor takes the same lock as CI before discovery."""

import re
from pathlib import Path

from .locks import lock

TAG = re.compile("(test-)?sha-[a-f0-9]{12}")


def candidates(rows, protected, keep):
    result = []
    for prefix in ("sha-", "test-sha-"):
        pool = [
            (created, tag)
            for tag, ident, created in rows
            if tag.startswith(prefix) and TAG.fullmatch(tag) and ident not in protected
        ]
        result.extend(tag for _, tag in sorted(pool, reverse=True)[keep:])
    return sorted(result)


def active(path, keys):
    lines = Path(path).read_text().splitlines()
    refs = []
    for key in keys:
        values = [line.partition("=")[2] for line in lines if line.startswith(key + "=")]
        if len(values) != 1 or not re.fullmatch(r"[a-zA-Z0-9][\w./:@-]*", values[0]):
            raise ValueError(f"unresolved {key}")
        refs.extend(values)
    return refs


def cleanup(job, run, apply, pressure, protect):
    repo = job["repository"]
    if any(not t.startswith(repo + ":") or not TAG.fullmatch(t[len(repo) + 1 :]) for t in protect):
        raise ValueError("invalid protected tag")
    with lock(job["lock"], create=False):
        listing = run(
            "docker",
            "image",
            "ls",
            "--no-trunc",
            "--format",
            "{{.Tag}} {{.ID}} {{.CreatedAt}}",
            repo,
        )
        rows = [line.split(maxsplit=2) for line in listing.splitlines()]
        refs = active(job["env_file"], job["image_keys"])
        # A failed build can leave just one of its tags.
        refs.extend(t for t in protect if any(t == repo + ":" + row[0] for row in rows))
        ids = run("docker", "image", "inspect", "--format", "{{.Id}}", *refs).splitlines()
        if len(ids) != len(refs) or not all(re.fullmatch("sha256:[0-9a-f]{64}", i) for i in ids):
            raise ValueError("cannot resolve protected images")
        stale = candidates(rows, set(ids), job["keep"])
        if len(stale) > job["limit"]:
            raise ValueError("deletion limit exceeded")
        cache = pressure >= job["cache_threshold"]
        if apply:
            for tag in stale:
                run("docker", "image", "rm", repo + ":" + tag)
            if cache:
                run(
                    "docker",
                    "builder",
                    "prune",
                    "-f",
                    "--keep-storage",
                    f"{job['cache_gb']}GB",
                    timeout=600,
                )
        return dict(tags=stale, cache_prune=cache, keep_gb=job["cache_gb"])
