"""Check tracked local documentation links and Skill references without network access."""
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

root = Path(__file__).resolve().parents[1]
paths = subprocess.check_output(['git', 'ls-files', '-z', '*.md'], cwd=root).decode().split('\0')
missing = []
for path in filter(None, paths):
    src = root / path
    text = src.read_text(encoding='utf8')
    links = re.findall(r'\]\(([^)]+)\)', text)
    if path == 'SKILL.md':
        links.extend(re.findall(r'`((?:docs|references|scripts)/[\w./-]+)`', text))
    for link in links:
        url = urlsplit(link)
        if not url.scheme and not url.netloc and not (src.parent / unquote(url.path)).exists():
            missing.append(f'{path} -> {link}')
if missing:
    raise SystemExit('\n'.join(missing))
print('Local references verified')
