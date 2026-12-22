#!/usr/bin/env python3
"""Outside-in watch of another host (staging watches production): probe each URL, mail once
when it fails DOWN_AFTER runs in a row and once when it answers 200 again.
SMTP password comes from a root 600 env file (SMTP_PASSWORD=...); state lives in a JSON file."""
import json, os, smtplib, socket, sys, urllib.request
from email.message import EmailMessage

URLS = '@@urls@@'.split(',')
STATE = '@@state@@'
ENV_FILE = '@@env_file@@'
SMTP_HOST, SMTP_PORT = '@@smtp_host@@', '@@smtp_port@@'
SMTP_USER, MAIL_FROM, MAIL_TO = '@@smtp_user@@', '@@mail_from@@', '@@mail_to@@'
DOWN_AFTER = 2  # with a 1-minute timer: mail ~1 minute after the first failure, one blip is not an outage


def step(fails, ok):
    """(consecutive failures so far, this probe ok) -> (new count, 'down' | 'up' | None)."""
    if ok:
        return 0, ('up' if fails >= DOWN_AFTER else None)
    fails += 1
    return fails, ('down' if fails == DOWN_AFTER else None)


def probe(url):
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.status == 200, f'HTTP {r.status}'
    except Exception as e:  # any failure (DNS, TLS, timeout, 5xx) counts as down
        return False, str(e)[:300]


def mail(subject, body):
    env = dict(l.strip().split('=', 1) for l in open(ENV_FILE) if '=' in l and not l.startswith('#'))
    msg = EmailMessage()
    msg['Subject'], msg['From'], msg['To'] = subject, MAIL_FROM, MAIL_TO
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, int(SMTP_PORT), timeout=30) as s:
        s.login(SMTP_USER, env['SMTP_PASSWORD'])
        s.send_message(msg)


def main():
    if sys.argv[1:] == ['--test-mail']:
        mail('[TEST] prod-watch', f'{socket.gethostname()} can send mail. Watched:\n' + '\n'.join(URLS))
        print('test mail sent to', MAIL_TO)
        return
    try:
        state = json.load(open(STATE))
    except (OSError, ValueError):
        state = {}
    me = socket.gethostname()
    for url in URLS:
        ok, detail = probe(url)
        state[url], event = step(state.get(url, 0), ok)
        print(url, 'ok' if ok else 'FAIL', detail, event or '')
        if event == 'down':
            mail(f'[DOWN] {url}', f'{me} could not reach {url} {DOWN_AFTER} times in a row.\nError: {detail}')
        elif event == 'up':
            mail(f'[UP] {url}', f'{me} can reach {url} again ({detail}).')
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, STATE)


if __name__ == '__main__':
    sys.exit(main())
