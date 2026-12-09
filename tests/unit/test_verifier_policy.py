from services.investigation.offline import split_hunks
from services.verification.verifier import changed_files, policy_violations

DIFF = """diff --git a/shopapp/payments/pricing.py b/shopapp/payments/pricing.py
--- a/shopapp/payments/pricing.py
+++ b/shopapp/payments/pricing.py
@@ -1,3 +1,3 @@
 a
-b
+c
@@ -10,2 +10,2 @@
-x
+y
"""


def test_clean_patch_passes_policy():
    assert policy_violations(DIFF) == []
    assert changed_files(DIFF) == ["shopapp/payments/pricing.py"]


def test_touching_tests_is_rejected():
    bad = DIFF.replace("shopapp/payments/pricing.py", "tests/unit/test_pricing.py")
    assert any("test" in p for p in policy_violations(bad))


def test_oversized_and_deleting_patches_are_rejected():
    big = DIFF + "\n".join(f"+line{i}" for i in range(100))
    assert any("minimal" in p for p in policy_violations(big))
    assert any("delete" in p for p in policy_violations("deleted file mode 100644\n" + DIFF))
    assert policy_violations("") == ["empty diff"]


def test_split_hunks():
    header, hunks = split_hunks(DIFF)
    assert header.startswith("diff --git") and [(s, n) for s, n, _ in hunks] == [(1, 3), (10, 2)]
