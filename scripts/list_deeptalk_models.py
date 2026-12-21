#!/usr/bin/env python3
"""List model IDs the DeepTalk gateway serves for DEEPTALK_API_KEY (read from .env)."""
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from env_config import load_project_env

load_project_env()
key=os.environ.get('DEEPTALK_API_KEY','').strip()
if not key:
    raise SystemExit('Isi DEEPTALK_API_KEY di .env')
req=Request('https://llms.deeptalk.id/v1/models',headers={'Authorization':'Bearer '+key,'Accept':'application/json'})
try:
    with urlopen(req,timeout=30) as r: data=json.load(r)
except HTTPError as e:
    raise SystemExit(f'HTTP {e.code}: {e.read(300).decode(errors="replace")}')
except (URLError,TimeoutError) as e:
    raise SystemExit('Gateway tidak bisa dihubungi: '+str(e))
for m in data.get('data',[]):
    print(m.get('id',''))
