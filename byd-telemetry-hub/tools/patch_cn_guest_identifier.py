"""Re-apply the CN guest-account patch to an installed pybyd (CN branch).

Background
----------
The pyBYD CN branch (jkaberg/pyBYD PR #28, pinned in requirements-cn.txt)
addresses every vehicle request with ``identifierType=0`` ("owner"). For a
shared / "family and friends" account the cloud refuses those requests with
``code=240 该功能需要车主认证``. The BYD app declares guest context instead:
vehicle requests for shared cars (list entries carrying an ``empowerId``) go
out with ``identifierType=1``. Verified live 2026-12-26 against
dilinksuperappserver-cn.byd.auto — realtime telemetry, mileage and GPS all
work afterwards.

Usage
-----
    python tools/patch_cn_guest_identifier.py [path/to/cn_envelope.py]

Default target: the cn_envelope.py inside this project's venv (Pi layout).
Idempotent: running it twice is a no-op on an already-patched file.
"""
from __future__ import annotations

import glob
import sys

OLD = '''    id_type = 0 if inner.get("vin") else 2'''
NEW = '''    vin = inner.get("vin")
    if vin and str(vin).upper() in _GUEST_VINS:
        # Shared ("family/friends") car: the cloud refuses vehicle requests
        # from this account with identifierType=0 (code=240 该功能需要车主认证);
        # declaring guest context (1) is what the BYD app sends. Verified live
        # 2026-12-26 against dilinksuperappserver-cn: realtime + mileage OK.
        id_type = 1
    elif vin:
        id_type = 0  # owner addressing own car by VIN
    else:
        id_type = 2  # account-level request (no vehicle)'''

REGISTRY_ANCHOR = "def build_cn_inner_base("
REGISTRY = '''#: VINs this account reaches as a guest ("family/friends" shared car).
#: Seeded from the vehicle list (entries carrying an ``empowerId``); see
#: :func:`register_guest_vins`. Vehicle requests for these VINs must carry
#: ``identifierType=1``; owners keep 0.
_GUEST_VINS: set[str] = set()


def register_guest_vins(vins) -> None:
    """Mark vehicles shared with this account (empowerId present in list)."""
    _GUEST_VINS.update(str(v).upper() for v in vins if v)


'''

DEFAULT_GLOB = "/home/pi/byd-telemetry-hub/venv/lib/python3*/site-packages/pybyd/_api/cn_envelope.py"


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else None
    candidates = [target] if target else glob.glob(DEFAULT_GLOB)
    path = next((c for c in candidates if c and __import__("os").path.exists(c)), None)
    if not path:
        print(f"cn_envelope.py not found (tried: {candidates})")
        return 1

    s = open(path, encoding="utf-8").read()
    if "_GUEST_VINS" in s and "register_guest_vins" in s:
        print(f"already patched: {path}")
        return 0
    assert OLD in s, "expected id_type line not found — pybyd layout changed?"
    assert REGISTRY_ANCHOR in s, "anchor 'def build_cn_inner_base(' not found"
    s = s.replace(OLD, NEW)
    s = s.replace(REGISTRY_ANCHOR, REGISTRY + REGISTRY_ANCHOR, 1)
    open(path, "w", encoding="utf-8").write(s)
    print(f"patched: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
