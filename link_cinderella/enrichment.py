"""Small public metadata adapters; failures never become evidence of replacement."""
import gzip
import hashlib
import json
import re
from urllib.parse import quote, urlsplit


def enrich_destination(observation, fetcher, evidence_dir):
    parts = urlsplit(observation['requested_url'])
    host = (parts.hostname or '').lower().removeprefix('www.')
    code = ''
    if host == 'discord.gg':
        code = parts.path.strip('/')
    elif host in {'discord.com', 'discordapp.com'} and parts.path.startswith('/invite/'):
        code = parts.path.removeprefix('/invite/').strip('/')
    if not re.fullmatch(r'[A-Za-z0-9_-]{2,80}', code):
        return
    url = 'https://discord.com/api/v10/invites/' + quote(code, safe='') + '?with_counts=true&with_expiration=true'
    response = fetcher.fetch(url, limit=300_000)
    if response.status != 200 or response.error or response.truncated:
        return
    try:
        data = json.loads(response.body)
        guild = data['guild']
        if not isinstance(guild, dict) or not isinstance(guild.get('name'), str):
            return
    except (ValueError, KeyError, TypeError):
        return
    digest = hashlib.sha256(response.body).hexdigest()
    filename = digest + '.response.gz'
    path = evidence_dir / filename
    if not path.exists():
        path.write_bytes(gzip.compress(response.body, mtime=0))
    fields = {key: guild[key] for key in ('id', 'name', 'description') if guild.get(key)}
    text = 'Discord public invite metadata: ' + json.dumps(fields, ensure_ascii=False)[:2200]
    observation.setdefault('context_blocks', []).insert(0, {'kind': 'identity', 'text': text})
    observation.setdefault('metadata_sources', []).append({'url': url, 'at': response.at,
        'evidence': 'evidence/' + filename, 'sha256': digest})
