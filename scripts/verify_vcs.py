"""Verify GitHub/GitLab deployment+commit sync against a REAL test repository (not run in the build sandbox).
  GITHUB_TOKEN=... VCS_PROVIDER=github VCS_REPOS="checkout-service=owner/test-repo" python scripts/verify_vcs.py
  GITLAB_TOKEN=... VCS_PROVIDER=gitlab VCS_REPOS="checkout-service=group/test-repo" python scripts/verify_vcs.py
Use a throwaway repo with a few commits/deployments/releases; the token needs read-only repo scope."""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tracemind.config import Settings  # noqa: E402
from tracemind.store import Store  # noqa: E402
from tracemind.vcs import VCSClient  # noqa: E402
c = VCSClient(Settings.from_env())
if not c.configured: sys.exit("not configured: set the token and VCS_REPOS (see docs)")
ok, d = c.ping(); print("ping:", ok, d)
st = Store(":memory:"); r = c.sync(st, int((time.time() - 30 * 86400) * 1e9)); print("sync:", r)
print("deployments:", len(st.query("SELECT 1 FROM deployments")), "commits:", len(st.query("SELECT 1 FROM commits")))
sys.exit(0 if ok else 1)
