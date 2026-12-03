"""REAL-browser dashboard test (Playwright / Chromium). Not run in the build sandbox. The existing jsdom tests cannot catch
layout, SVG rendering or real fetch/CORS behaviour; this does.
  pip install playwright && playwright install chromium
  python scripts/browser_test.py            # starts TraceMind on :8021 with simulated data, saves screenshots to docs/screenshots/"""
import os, subprocess, sys, tempfile, time, pathlib
import httpx
ROOT = pathlib.Path(__file__).resolve().parent.parent
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("pip install playwright && playwright install chromium")
PORT = 8021; BASE = f"http://127.0.0.1:{PORT}"
DB = tempfile.mkdtemp() + "/b.db"
subprocess.check_call([sys.executable, "scripts/seed_simulated.py", "--db", DB, "--fault", "db_down"], cwd=ROOT)   # seed BEFORE starting the server
env = {**os.environ, "PORT": str(PORT), "DB_PATH": DB, "GRAPH_BACKEND": "memory", "LLM_AUTO_DETECT": "false", "ALLOW_RESET": "true",
       "DETECTOR_INTERVAL_S": "0"}
tm = subprocess.Popen([sys.executable, "-m", "tracemind.app"], cwd=ROOT, env=env)
results = []
def check(name, ok): results.append(ok); print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
try:
    for _ in range(60):
        try: httpx.get(BASE + "/api/health", timeout=1); break
        except Exception: time.sleep(0.5)
    shots = ROOT / "docs" / "screenshots"; shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1400, "height": 900}); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        pg.goto(BASE + "/#/overview"); pg.wait_for_selector("#view h1", timeout=10000); check("overview renders", True)
        pg.goto(BASE + "/#/incidents"); pg.wait_for_timeout(1000)
        link = pg.query_selector("a[href^='#/incidents/INC']")
        if link:
            iid = link.get_attribute("href").split("/")[2]
            for tab in ("rca", "graph", "explain", "analysis", "lifecycle", "traces", "logs", "metrics"):
                pg.goto(f"{BASE}/#/incidents/{iid}/{tab}"); pg.wait_for_timeout(900)
                pg.screenshot(path=str(shots / f"{tab}.png")); check(f"{tab} tab renders", pg.query_selector("#tabbody .error-box") is None)
            box = pg.query_selector("#gsvg").bounding_box() if pg.query_selector("#gsvg") else None
            check("graph SVG has non-zero size in a real layout", bool(box and box["width"] > 200 and box["height"] > 100))
        else: check("an incident exists (seed data)", False)
        check("no JS errors in console", not errs); print("  js errors:", errs[:3]); b.close()
finally:
    tm.terminate()
sys.exit(0 if all(results) else 1)
