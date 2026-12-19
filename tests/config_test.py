"""Config guardrail tests.

The validator exists to make three architectural rules unbreakable by editing YAML:
the linkage layer may not reuse the dedup metric, every event family must roll up to
exactly one supergroup, and weight sets must sum to 1.0.

    ./.venv/bin/python -m tests.config_test
"""

from __future__ import annotations

import copy
import sys
import tempfile
from pathlib import Path

import yaml

from newsfeed.config import ConfigError, load
from tests import _summary

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          f"{(' -- ' + detail) if detail and not condition else ''}")


def expect_rejected(name: str, mutate) -> None:
    raw = copy.deepcopy(BASE)
    mutate(raw)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
        yaml.safe_dump(raw, handle)
        path = handle.name
    try:
        load(path)
    except ConfigError as exc:
        check(name, True)
        print(f"          -> {exc}".replace(path, "<config>"))
        return
    finally:
        Path(path).unlink()
    check(name, False, "config was ACCEPTED")


BASE = yaml.safe_load(Path("config.yaml").read_text())


def main() -> int:
    check("the shipped config.yaml is valid", load("config.yaml") is not None)

    print("\n== the dedup metric may not leak into event linkage ==")
    expect_rejected(
        "linkage carrying a near_dup_threshold is refused",
        lambda r: r["linkage"].update(near_dup_threshold=0.85),
    )
    expect_rejected(
        "a text_similarity linkage weight is refused",
        lambda r: r["linkage"]["weights"].update(text_similarity=0.1),
    )

    print("\n== supergroup mapping must be total and unambiguous (correction 3) ==")
    expect_rejected(
        "an event family in two supergroups is refused",
        lambda r: r["linkage"]["supergroups"]["monetary"].append("gst"),
    )
    expect_rejected(
        "an event family in no supergroup is refused",
        lambda r: r["linkage"]["supergroups"]["policy"].remove("gst"),
    )
    expect_rejected(
        "a supergroup naming an unknown family is refused",
        lambda r: r["linkage"]["supergroups"]["policy"].append("not_a_family"),
    )

    print("\n== weights and thresholds must be coherent ==")
    expect_rejected(
        "linkage weights that do not sum to 1.0 are refused",
        lambda r: r["linkage"]["weights"].update(entity=0.9),
    )
    expect_rejected(
        "anchor redistribution that does not sum to 1.0 is refused",
        lambda r: r["linkage"]["anchor_redistribution"].update(entity=0.9),
    )
    expect_rejected(
        "redistributing back into the anchor weight is refused",
        lambda r: r["linkage"]["anchor_redistribution"].update(anchor=0.0),
    )
    expect_rejected(
        "a review floor above the link threshold is refused",
        lambda r: r["linkage"]["thresholds"].update(review_floor=0.9),
    )
    expect_rejected(
        "a tier 0 poll ceiling above the global maximum is refused",
        lambda r: r["polling"].update(tier0_max_interval_sec=99999),
    )
    expect_rejected(
        "a non-integer minhash seed is refused (determinism)",
        lambda r: r["dedup"].update(minhash_seed="random"),
    )
    expect_rejected(
        "a missing required key is refused",
        lambda r: r["timestamps"].pop("future_skew_tolerance_sec"),
    )

    print("\n== per-host request timeouts ==")
    from newsfeed.daemon import Daemon
    from newsfeed.hostpolicy import HostPolicy
    cfg = load(Path("config.yaml"))
    hp = HostPolicy(cfg)

    class _S:  # the two attributes _timeout_for reads
        pass
    stub = _S(); stub.cfg = cfg
    def timeout_of(key):
        src = next(x for x in cfg["sources"] if x["key"] == key)
        st = _S(); st.host = hp.register(src["feed_url"], int(src["tier"]))
        return Daemon._timeout_for(stub, st)
    check("both EIA feeds get the eia.gov override (30s)",
          timeout_of("eia_press") == 30 and timeout_of("eia_today_in_energy") == 30,
          f"{timeout_of('eia_press')}, {timeout_of('eia_today_in_energy')}")
    check("other hosts keep the default", timeout_of("fed_press_all") == cfg.get("http.timeout_sec"))
    expect_rejected("an override longer than the shutdown grace is rejected",
                    lambda r: r["http"].setdefault("host_timeout_sec", {}).update({"eia.gov": 999}))
    expect_rejected("an override keyed by a URL is rejected",
                    lambda r: r["http"].setdefault("host_timeout_sec", {}).update({"https://eia.gov/x": 20}))
    expect_rejected("grace + lock wait that crowds out the state save is rejected",
                    lambda r: r["http"].update({"shutdown_grace_sec": 75}))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(_summary.run(main, PASS, FAIL))
