"""Build-time step after `camoucat fetch`: bake the Windows fontconfig, prune other fonts.

The sidecar pins the Camoufox identity to Windows, so only the font groups the
Windows identity reads are needed (groups.json `readBy.win`). Camoucat writes its
fontconfig into the cache at launch, which the read-only runtime cannot do, so it
is generated here, before the unused groups are deleted.
"""

import json
import re
import shutil
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
from camoucat import launch_options  # noqa: E402

launch_options(os="windows", headless=True)

(install,) = Path("/opt/cache/camoucat/browsers/official").iterdir()
fonts = install / "fonts"
groups = json.loads((fonts / "groups.json").read_text())
keep = set(groups["readBy"]["win"])
drop = set(groups["groups"]) - keep
assert keep and drop and keep <= set(groups["groups"]), (keep, drop)

for name in sorted(drop):
    shutil.rmtree(fonts / name)

(conf,) = Path("/opt/cache/camoucat/fontconfig").glob("fonts-*.conf")
listed = set(
    re.findall(rf"<dir>{re.escape(str(fonts))}/([^<]+)</dir>", conf.read_text())
)
assert listed == keep, (listed, keep)
for name in keep:
    assert (fonts / name).is_dir(), name
assert (fonts / "TwemojiMozilla.ttf").is_file()
print(f"fonts kept {sorted(keep)}, pruned {sorted(drop)}")
