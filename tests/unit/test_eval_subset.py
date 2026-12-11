from collections import Counter

from evaluation.catalog import build_catalog
from evaluation.run_agent_eval import SUBSET_PER_FAMILY, stratified_subset


def test_stratified_subset_covers_every_family_and_sec88():
    full = build_catalog()
    sub = stratified_subset(full)
    assert len(sub) >= 30
    fams = Counter(s.family for s in sub)
    assert set(fams) == {s.family for s in full}
    assert all(fams[f] == n for f, n in SUBSET_PER_FAMILY.items())
    assert sum(s.id.startswith("code-payments-limit-currency-regression-") for s in sub) == 4
    assert [s.id for s in stratified_subset(full)] == [s.id for s in sub]  # deterministic
    assert len({s.id for s in sub}) == len(sub)
