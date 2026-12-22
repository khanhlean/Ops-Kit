"""Offline dashboard: no listener, JS, secrets, or dependency on a remote API."""

from datetime import datetime, timezone
from html import escape


def dashboard(report, rows, org=""):
    brand = escape((org + " Ops").strip())
    host = escape(report["host"])
    alert = " · ".join(map(escape, report["issues"])) or "No active alerts"
    badges = "".join(
        f'<article>{k.upper()}<b>{report[k]}%</b><meter min="0" max="100" value="{report[k]}"></meter></article>'
        for k in ["disk", "inode"]
    )
    body = ""
    for row in rows:
        date = datetime.fromtimestamp(row["started"], timezone.utc).strftime("%d %b %H:%M")
        body += f"<tr><td>{date}</td><td>{escape(row['job'])}</td><td>{escape(row['status'])}</td><td>{row['duration']:.2f}s</td></tr>"
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{brand} · {host}</title>
<style>
body{{font:16px system-ui;background:#f3f6fa;color:#17324b;max-width:820px;margin:6vh auto;padding:1rem}}
section{{display:flex;gap:1rem}}article,table{{background:white;border-radius:12px;padding:1rem;flex:1}}b{{display:block;font-size:2rem}}meter,table{{width:100%}}td,th{{text-align:left;padding:.6rem;border-bottom:1px solid #eee}}p{{border-left:4px solid #477dff;padding-left:1rem}}
</style><header>{brand.upper()} · {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}</header>
<h1>{host} · {escape(report["mode"])}</h1><section>{badges}</section><p>{alert}</p>
<h2>Recent runs</h2><table><tr><th>UTC</th><th>Job</th><th>Result</th><th>Duration</th></tr>
{body or '<tr><td colspan="4">No recorded runs</td></tr>'}</table></html>"""
