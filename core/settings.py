"""Local configuration. Environment variables take precedence over .env."""
import os
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
for line in (ROOT / '.env').read_text(encoding='utf-8').splitlines() if (ROOT / '.env').exists() else []:
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))

def number(name, default, minimum=0.1):
    value = float(os.getenv(name, default))
    if not minimum <= value < float('inf'):
        raise ValueError(f'Invalid {name}')
    return value

STALE_SECONDS = number('BLISTER_STALE_SECONDS', '5')
POLL_SECONDS = number('BLISTER_POLL_SECONDS', '1')
OLLAMA_MODEL = os.getenv('BLISTER_OLLAMA_MODEL', 'qwen2.5:1.5b')
OLLAMA_URL = os.getenv('BLISTER_OLLAMA_URL', 'http://127.0.0.1:11434/api/chat')
GEMINI_API_KEY = os.getenv('BLISTER_GEMINI_API_KEY', '').strip()
GEMINI_MODEL = os.getenv('BLISTER_GEMINI_MODEL', 'gemini-flash-lite-latest').strip()

# Browser Auth is same-origin. Plain HTTP is restricted to this local simulation host.
from urllib.parse import urlsplit
WEB_ORIGIN = os.getenv('BLISTER_WEB_ORIGIN','http://127.0.0.1:8000').rstrip('/')
_web = urlsplit(WEB_ORIGIN)
if (_web.scheme not in ('http','https') or not _web.hostname or _web.path or _web.query or _web.fragment
        or _web.username or _web.password or (_web.scheme=='http' and _web.hostname not in ('127.0.0.1','localhost','::1'))):
    raise ValueError('BLISTER_WEB_ORIGIN requires HTTPS, or HTTP on loopback only')
COOKIE_SECURE = _web.scheme=='https'
WEB_HOST = _web.hostname
SESSION_HOURS = int(os.getenv('BLISTER_SESSION_HOURS','8'))
if not 1 <= SESSION_HOURS <= 24:
    raise ValueError('BLISTER_SESSION_HOURS must be 1-24')
