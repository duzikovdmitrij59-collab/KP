"""Create local private files once. Never print credentials or replace old ones."""
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def configure():
    folder = ROOT / 'secrets'
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    names = ('user_key', 'attacker_key', 'sd_key', 'sv_key', 'admin_key',
        'app_db_password', 'postgres_password', 'grafana_password')
    existing = [name for name in names if (folder / name).exists()]
    if existing and len(existing) != len(names):
        raise SystemExit('Incomplete secrets directory; restore its complete backup. Existing files were kept.')
    if not existing:
        for name in names:
            with (folder / name).open('x', encoding='utf-8') as file:
                os.chmod(file.name, 0o600)
                file.write(secrets.token_urlsafe(32) + '\n')
    for name in names:
        value = (folder / name).read_text().strip()
        if len(value) < 24 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in value):
            raise SystemExit('Invalid private file: ' + name)
        (folder / name).chmod(0o600)
    url = 'postgresql://pattern_app:' + (folder / 'app_db_password').read_text().strip() + '@db:5432/pattern\n'
    path = folder / 'database_url'
    if path.exists() and path.read_text() != url:
        raise SystemExit('Database settings disagree; original credentials were kept.')
    if not path.exists():
        with path.open('x', encoding='utf-8') as file:
            os.chmod(file.name, 0o600)
            file.write(url)
    path.chmod(0o600)
    (ROOT / 'results').mkdir(exist_ok=True)
    print('Private settings ready. Existing credentials were preserved.')


if __name__ == '__main__':
    configure()
