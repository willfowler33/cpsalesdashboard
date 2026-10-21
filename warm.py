"""Rebuild the preset date ranges so the dashboard always loads from fresh cache.
Run by salesdashboard-warm.timer every 15 minutes. Also prunes old custom ranges."""
import os, glob, time, sys
import app

ok = 0
for name, (s, e) in app.presets().items():
    try:
        app.get(s, e, force=True)
        ok += 1
    except Exception as ex:
        print(f"warm {name} failed: {type(ex).__name__}: {ex}", file=sys.stderr)

for p in glob.glob(os.path.join(app.CACHE, "*.json")):
    if time.time() - os.path.getmtime(p) > 3 * 86400:
        os.remove(p)
print(f"warmed {ok}/{len(app.presets())} ranges")
