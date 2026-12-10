"""Local AI reads the same service as FastAPI; no HTTP calls back into itself."""
import json
from database.service import snapshot

def build_context(run_id=None):
    return snapshot(run_id)

if __name__=='__main__':
    print(json.dumps(build_context(),ensure_ascii=False,indent=2,default=str))
