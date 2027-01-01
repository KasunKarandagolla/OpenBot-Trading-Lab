"""Load the installed Jackal CLI with process-local qualification limits."""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import sys


def resolve_runtime():
    """Resolve only the release that contains this installed tool."""
    release = Path(__file__).resolve().parents[1]
    manifest = json.loads((release / "INSTALLED_MANIFEST.json").read_bytes())
    if release.name != manifest["version"]:
        raise ValueError("Installed release identity mismatch")
    for name in ("tools/run_live_qualification.py", "runtime/shared_evidence.py",
                 *(f"runtime/{entry}" for entry in sorted(ENTRY_POINTS))):
        if hashlib.sha256((release / name).read_bytes()).hexdigest() != manifest["files"][name]:
            raise ValueError(f"Installed release digest mismatch: {name}")
    return release / "runtime"


ENTRY_POINTS = {
    "research_session.py", "c03_tool.py", "c04_orchestrator.py", "c04_tool.py", "c05_worker.py",
}


def main():
    parser = argparse.ArgumentParser(usage="%(prog)s BUDGET_FILE ENTRY_POINT [CLI_ARGS ...]")
    parser.add_argument("budget_file", type=Path)
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("entry_point", nargs="?", choices=sorted(ENTRY_POINTS))
    parser.add_argument("cli_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    runtime = resolve_runtime()
    if not args.inspect and args.entry_point is None:
        parser.error("An entry point is required")
    if args.inspect and args.entry_point is not None:
        parser.error("--inspect does not invoke an entry point")
    budget = json.loads(args.budget_file.read_text(encoding="utf-8-sig"))
    live_settings = Path(budget["live_settings_path"])
    raw_settings = live_settings.read_bytes()
    if hashlib.sha256(raw_settings).hexdigest() != budget["live_settings_sha256"]:
        parser.error("Authorized qualification settings changed")
    settings = json.loads(raw_settings.decode("utf-8-sig"))
    if (settings["execution_authorized"] is not False or settings["basis_enabled"] is not False
            or settings["basis_routine_breadth"] is not False or settings["c05_shadow_enabled"] is not True):
        parser.error("Shadow execution or retired-service lock failed")
    if "--allow-degraded-no-webhook" in args.cli_args:
        parser.error("Signed wake-up verification is mandatory for qualification")

    sys.path.insert(0, str(runtime))
    import shared_evidence as resources

    ordinary_soft = resources.DEFAULT_SOFT_BUDGET_BYTES
    ordinary_hard = resources.DEFAULT_HARD_BUDGET_BYTES
    reserve = resources.DEFAULT_CORE_RESERVE_BYTES
    soft = budget["qualification_soft_bytes"]
    hard = budget["qualification_hard_bytes"]
    if not ordinary_soft <= soft <= ordinary_soft + 100_000_000:
        parser.error("Invalid qualification soft limit")
    if not ordinary_hard <= hard <= ordinary_hard + 100_000_000 or hard - soft != reserve:
        parser.error("Invalid qualification hard limit or protection reserve")
    ledger_path = Path(settings["bandwidth_ledger_path"]).resolve()
    if args.inspect:
        print(json.dumps({"release": runtime.parent.name, "runtime": str(runtime), "soft_bytes": soft,
                          "hard_bytes": hard, "protection_reserve_bytes": reserve,
                          "shadow_enabled": True, "execution_authorized": False, "basis_enabled": False}))
        return
    installed_init = resources.DailyBandwidthLedger.__init__

    def qualification_init(ledger, path, **kwargs):
        if Path(path).resolve() == ledger_path:
            kwargs.setdefault("soft_bytes", soft)
            kwargs.setdefault("hard_bytes", hard)
        installed_init(ledger, path, **kwargs)

    # The installed admission logic is unchanged. CLI-created ledgers on this shared
    # path receive the temporary limits only inside the qualification process.
    resources.DailyBandwidthLedger.__init__ = qualification_init
    resources.DEFAULT_SOFT_BUDGET_BYTES = soft
    resources.DEFAULT_HARD_BUDGET_BYTES = hard

    script = runtime / args.entry_point
    sys.argv = [str(script), *args.cli_args]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
