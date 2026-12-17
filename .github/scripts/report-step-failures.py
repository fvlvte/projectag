"""Fail an Actions matrix leg after all of its check steps have run."""

import json
import os


failed = [
    name
    for name, result in json.loads(os.environ["STEPS"]).items()
    if name.startswith("check-") and result["outcome"] == "failure"
]
for name in failed:
    print(f"::error title=Core check failed::{name.removeprefix('check-')}")
raise SystemExit(bool(failed))
