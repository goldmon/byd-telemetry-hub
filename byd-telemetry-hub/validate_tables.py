"""Validate a candidate wbsk_tables.json BEFORE installing it into pybyd.

Usage:
    ./venv/bin/python validate_tables.py <path-to-candidate-json>

What it does (no network, no login):
  1. Structure check — JSON object with exactly the 16 expected keys;
     byte tables decode to 256 bytes, u32 T-tables to 1024 bytes.
  2. Golden-vector crypto checks — runs the public test vectors from the
     pyBYD CN branch (tests/test_wbsk.py, originally BYD-re scripts/test_wbsk.js)
     against YOUR candidate tables: key parsing, single-block encrypt/decrypt,
     and a full captured-envelope decrypt. If all pass, the table set is
     functionally correct for WBSK.

Exit codes: 0 = valid (safe to install), 1 = invalid or vector mismatch,
2 = usage/file error.

NOTE: this script only VERIFIES an existing file — it does not extract tables
from binaries. If validation passes, install with:

    mkdir -p venv/lib/python3.13/site-packages/pybyd/data
    cp <candidate> venv/lib/python3.13/site-packages/pybyd/data/wbsk_tables.json
    ./venv/bin/python check_cloud.py
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

BYTE_KEYS = [
    "encInitXor", "encRoundXor", "encSbox", "encFinalXor",
    "decInitXor", "decRoundXor", "decInvSbox", "decFinalXor",
]
U32_KEYS = ["encTe0", "encTe1", "encTe2", "encTe3",
            "decTd0", "decTd1", "decTd2", "decTd3"]

# ---------------------------------------------------------------- golden data
ENC_KEY_HEX = (
    "9fca018f72712b15e23c275ea5e06a92d8b98404cf0bf960955596ff47dd2adf"
    "8f9e0c3ca1363e8be88cb6fced211933e5c3484c20c7bc3ae1eb8541027fef4a"
    "20b2f302d93582f7f4349fef05c16d389956ae9f2a7aea278fd5232229e38cac"
    "a017ffbaf5138d2cadbca917b4694fb2882a64809c095387b7353608ca3a1791"
    "3e5863770465986995c684ea7db01e0c35c69fd169a8e14ec5123beb5b8dad6e"
    "1c5198f34ed1c44d5f9b15035673df5953e5e42351f58052c1483fa4cf93c646"
    "a396081355a46d5a7e0ce30d54049802829cd78c1a77c7db8f74acb244b73c51"
    "47f161ee25bd702112cec97c339a6b3314527d12"
)
DEC_KEY_HEX = (
    "72ca0163b22e2973656a67ac1ae1490a61133824a0cd235bcfcd6032dba79d3c"
    "a51b1c4d1b03068566ff084645dcc9e6e8a28b39c71e72dec3fe4074109a84f5"
    "564d3f43f4854fb634bf633dabe218a5b73470dff70b07161b76c74d92bffa15"
    "bcb7fa4fc448a0fe83b62c9dd97f36d1d1d7613028041bb1dd328397bbf8c8bf"
    "6f81321f5e2d4982761a375bded52a1de198169839fabad771bc677b57f806c1"
    "ca385f43627e9a5081c43d7c9d9fa86e7e78cc0a8050a2420a76c842abbe93eb"
    "38f2487bdf93087cd24097a16539da2f86feb693432daf8f0618cbf97ffea3a7"
    "62b7b91050f8634a8d3ceb25ea7d2b3264a77337"
)
DEC2_KEY_HEX = (
    "71ca0160b689febe1c11e07bc8f8cec81decf71b6c3e0be299a35211888c2fb1"
    "77958e57a6e971d0a874ecb50991786faf3a34b178f13a668bd14b81a82d3f79"
    "9f6f0c8bd002406c8b6fdd54b3bb30c0c7d27c906dba87decde28717a0874abac"
    "f41755646b4a2c06854615ab00ae53136cbea3302b047659e7a42f792a7369fc"
    "130d8ffdc114a7a2cf2fa669b9b337905ff58fe3cc40b9b1edf37ebe50d36b34"
    "16abbd32837895b8ea1f22b9eab35efd791d9153208630297b8b953a9ca33265"
    "854c33959979b9eb1d049326986851170f4b51d151f43a30c6298a8c03503477"
    "336b2000c49746181ca30eabded6d3088b7f615"
)

ENVELOPE_B64 = (
    "k0rtymBTcdIh022mIpcJEMGrPoHX2Qz2jwcluQ300c0X2oQVmVi92chOWl6iWgTiy"
    "6cteRnVFgm8SWVamBCTRTJNJ46s79Yrj3PqTACkyi178Q1iWq3onlsyenp8Rc9XEw"
    "+mqFmA9H8ls8pABVpW+tLfGipTZycvbkp9SS6wTmdmHd4+POky6LV4r3XeQ+qchV6"
    "Ldkkvd6CwHL4U5VvPiFSP26G9YoZCS5ddr8sbPnGW3cOKwMh2x2e6lZMNtTbE5dQd"
    "2sct9pm7/pKhs72EeOV36g+Y+iZvEIOVixAVNf+ipnRN/TiNA6sG36b/9vF5SBz7k"
    "Cs2fmTCNf9eU4qka4t/MBPGFXV8ybNNQtfF6FZub0NrhkiPT1QDXfr2mfoe8/29Wf"
    "/kISW4E3aRKXmWW4fLuzUpdhYirjzie6ROwkoEGM9UVQVV5h3Ff4m5lcEIQQmXgo"
    "X98qyHKBpWDdq7bsTkpFY1MgzNEkH88aO6mLkv9AF9Xlm+Q9ehtVA0eYfaE0+Tf5b"
    "oUD/vSTlPljxmLwTq2VfXjYIioxpMr1HGx6LRUDFzNUjL9hsM/Fi2hXRsTl194nnr"
    "rvqw1tfKim7m5k4KXMRnvcoHEiAZCaxSxZVUhyVcnPvHbmsp9/0LZPLKOrromENif"
    "2lJ4a1L7cTsmnt+OaoffcIOCouh2JY5+CgoMYwg+3wg4YUdDhogOxqJweQnlB7xFN"
    "njCzhk0p7BuQpMq4tIa6LG3ddfL+Zug1Q4SYHWxMU5SEAdOujT4pwCuzDAxOt0cVI"
    "SiDbPh7YGy5uesILUA1/JSj/IrQZg5BzzWChKPU18eoyTdSj631sJLKVolOH4UjXU"
    "0riZDuxtFtXkn9xjNKoUjX/Km0bFZT2ivHCA29kqME8vEWybrXt8Rt9+ksV52ymz"
    "LnHiU61TlYWtYU6rmTfo5pGjWRELaxhJbZBjK7Y9B87Wn2rJey/b+HO+y4WqL0IUs"
    "4mspS/ocP4UExRGQLvN+jWN2DrmMz7fi0VXYXCrnJ1Q1aCbhLvrtySBH7qOhsEBMm"
    "OqHA7n0P4be4jOyo/0WxVs0AwlQhgjPNstQErRp7A/dkY/p+uYr8OT5GsCQ+f4fsZ"
    "eQ3+DIsv3sWXbn7OMIxmFaJZ5pMkCl2SbPiehUWdIL3vrcRtVR8CT3JSaI9BpOo9C"
    "RvkhZvjBYhaMwEJPljXepPxwFiiZJRzytzZAJq0HPuVamP1tE7T4tWDXgHTgycQeM"
    "HE6E+HeKrOFaCDIr09vpIhfHohvkUs0bEyiSzejmqJHyV7MW1vJ5v2V9l5SoQYMhv"
    "KuwL/MujQlsQEqi97+U25+w5Y="
)
ENVELOPE_OUTER_IV = "54cc5558c551c155c4c05cc4c158ca58"


def _check_structure(data: object) -> list[str]:
    """Return a list of structural problems (empty == OK)."""
    problems: list[str] = []
    if not isinstance(data, dict):
        return ["top-level JSON must be an object"]
    keys = set(data.keys())
    expected = set(BYTE_KEYS) | set(U32_KEYS)
    for missing in sorted(expected - keys):
        problems.append(f"missing key: {missing}")
    for extra in sorted(keys - expected):
        problems.append(f"unexpected key (ignored by pybyd but suspicious): {extra}")
    for k, want_size in [(k, 256) for k in BYTE_KEYS] + [(k, 1024) for k in U32_KEYS]:
        if k not in data:
            continue
        val = data[k]
        if not isinstance(val, str):
            problems.append(f"{k}: value must be a base64 string")
            continue
        try:
            buf = base64.b64decode(val)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{k}: bad base64 ({exc})")
            continue
        if len(buf) != want_size:
            problems.append(f"{k}: decoded size {len(buf)} != expected {want_size}")
    return problems


def _run_golden_vectors(data: dict) -> list[str]:
    """Run public golden vectors against the candidate tables. Returns failures."""
    from pybyd._crypto import wbsk  # CN branch only

    t = wbsk.WbskTables({str(k): str(v) for k, v in data.items()})
    failures: list[str] = []

    def check(name: str, fn) -> None:
        try:
            fn()
            print(f"  [PASS] {name}")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {exc}")
            print(f"  [FAIL] {name}: {exc}")

    def v_parse_enc():
        p = wbsk.parse_wbc_key(ENC_KEY_HEX)
        assert p.mode == 0x10, f"mode={p.mode:#x}"
        assert p.num_rounds == 14, f"rounds={p.num_rounds}"

    def v_parse_dec():
        p = wbsk.parse_wbc_key(DEC_KEY_HEX)
        assert p.mode == 0x11, f"mode={p.mode:#x}"

    def v_encrypt_block():
        k = wbsk.parse_wbc_key(ENC_KEY_HEX)
        inp = bytes.fromhex("f355d6f4f4c7d0d6d9d9ded855715572")
        iv = bytes.fromhex("98893a8b94a08d89999b8f3684ab9589")
        xored = bytes(a ^ b for a, b in zip(inp, iv))
        out = wbsk.wbc_encrypt_block(t, xored, k.key_data, k.num_rounds)
        assert bytes(out).hex() == "a368c168ee2db39b7a555738e498f084", \
            f"got {bytes(out).hex()}"

    def v_decrypt_block_1():
        k = wbsk.parse_wbc_key(DEC_KEY_HEX)
        inp = bytes.fromhex("ac167b36509cd8b448bc5b6544ad0a80")
        iv = bytes.fromhex("54cc5558c551c155c4c05cc4c158ca58")
        blk = wbsk.wbc_decrypt_block(t, inp, k.key_data, k.num_rounds)
        out = bytes(a ^ b for a, b in zip(blk, iv))
        assert out.hex() == "99c9911c5317c0595cc459c8d8d8dcc0", f"got {out.hex()}"

    def v_decrypt_block_2():
        k = wbsk.parse_wbc_key(DEC2_KEY_HEX)
        inp = bytes.fromhex("9ca134a1bb87dc5de9666ec1b251f012")
        iv = bytes.fromhex("5115c91d52901715555d1fca129d5615")
        blk = wbsk.wbc_decrypt_block(t, inp, k.key_data, k.num_rounds)
        out = bytes(a ^ b for a, b in zip(blk, iv))
        assert out.hex() == "de4458d0d01c52585757595344c644ca", f"got {out.hex()}"

    def v_envelope_decrypt():
        result = wbsk.decrypt_wbsk_envelope(
            t, ENVELOPE_B64, DEC_KEY_HEX, DEC2_KEY_HEX, ENVELOPE_OUTER_IV
        )
        obj = json.loads(result)
        assert obj.get("functionType") == "0", f"unexpected payload: {str(obj)[:120]}"
        assert obj.get("version") == "502", f"unexpected version field: {obj.get('version')}"

    check("parse_wbc_key (encrypt mode 0x10, 14 rounds)", v_parse_enc)
    check("parse_wbc_key (decrypt mode 0x11)", v_parse_dec)
    check("wbc_encrypt_block golden", v_encrypt_block)
    check("wbc_decrypt_block golden #1", v_decrypt_block_1)
    check("wbc_decrypt_block golden #2", v_decrypt_block_2)
    check("full captured-envelope decrypt (strongest test)", v_envelope_decrypt)
    return failures


def main() -> None:
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    path = Path(sys.argv[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] cannot read/parse {path}: {exc}")
        sys.exit(2)

    print(f"=== WBSK table validation: {path} ===")
    problems = _check_structure(data)
    if problems:
        for p in problems:
            print(f"  [STRUCTURE] {p}")
        sys.exit(1)
    print("  [PASS] structure (16 keys, sizes OK)")

    try:
        from pybyd._crypto import wbsk as _w  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] installed pybyd lacks CN crypto module (need requirements-cn.txt build): {exc}")
        sys.exit(2)

    failures = _run_golden_vectors(data)
    if failures:
        print(f"\n[RESULT] INVALID — {len(failures)} golden vector(s) failed. Do NOT install.")
        sys.exit(1)
    print("\n[RESULT] VALID — all golden vectors passed. Install with:")
    sp = Path(__file__).resolve().parent / "venv/lib/python3.13/site-packages/pybyd/data"
    print(f"  mkdir -p {sp}")
    print(f"  cp {path} {sp}/wbsk_tables.json")
    print("  ./venv/bin/python check_cloud.py")
    sys.exit(0)


if __name__ == "__main__":
    main()
