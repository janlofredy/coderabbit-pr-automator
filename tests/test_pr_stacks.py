"""
Unit tests for pr_stacks.py - Smart Ready to Merge & Stack Identification.
"""

import unittest
from pr_stacks import identify_pr_stacks
from daily_summary import compute_pr_summary_status


class TestPrStacks(unittest.TestCase):
    def test_single_pr_not_stacked(self):
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "base_ref": "main",
                "head_ref": "feat-a",
                "ready_to_merge": True
            }
        ]
        result = identify_pr_stacks(prs)
        self.assertEqual(len(result), 1)
        pr = result[0]
        self.assertFalse(pr["is_stacked"])
        self.assertFalse(pr["is_stack_root"])
        self.assertFalse(pr["is_stack_blocked"])
        self.assertTrue(pr["ready_to_merge"])
        self.assertEqual(pr["stack_position"], 1)
        self.assertEqual(pr["stack_total"], 1)
        self.assertEqual(pr["stack_mergeable_to"], 0)
        self.assertFalse(pr["can_be_stack_merged"])
        self.assertEqual(pr["stack_mergeable_label"], "")

    def test_linear_stack_sequence_1_and_2_ready_3_unready(self):
        """
        In a 3-part stack, if 1 and 2 are ready to merge they should both be green (ready_to_merge=True),
        and PR 3 is not ready. All PRs in the stack show 'Can be stacked merged to 2/3 stack'.
        """
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "title": "Part 1 (Root)",
                "base_ref": "main",
                "head_ref": "feat-1",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "title": "Part 2 (Middle)",
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#3",
                "repo": "owner/repo",
                "number": 3,
                "title": "Part 3 (Leaf)",
                "base_ref": "feat-2",
                "head_ref": "feat-3",
                "ready_to_merge": False  # Not approved locally yet
            }
        ]

        result = identify_pr_stacks(prs)
        self.assertEqual(len(result), 3)

        p1 = next(p for p in result if p["number"] == 1)
        p2 = next(p for p in result if p["number"] == 2)
        p3 = next(p for p in result if p["number"] == 3)

        # PR 1 is the Root - Ready to merge (Green)
        self.assertTrue(p1["is_stacked"])
        self.assertTrue(p1["is_stack_root"])
        self.assertFalse(p1["is_stack_blocked"])
        self.assertEqual(p1["stack_position"], 1)
        self.assertEqual(p1["stack_total"], 3)
        self.assertEqual(p1["stack_children_numbers"], [2])
        self.assertTrue(p1["ready_to_merge"])
        self.assertEqual(p1["stack_mergeable_to"], 2)
        self.assertTrue(p1["can_be_stack_merged"])
        self.assertEqual(p1["stack_mergeable_label"], "Can be stacked merged to 2/3 stack")

        # PR 2 is in sequence and ready - also Ready to merge (Green)!
        self.assertTrue(p2["is_stacked"])
        self.assertFalse(p2["is_stack_root"])
        self.assertFalse(p2["is_stack_blocked"])
        self.assertEqual(p2["stack_parent_number"], 1)
        self.assertEqual(p2["stack_position"], 2)
        self.assertEqual(p2["stack_total"], 3)
        self.assertEqual(p2["stack_children_numbers"], [3])
        self.assertTrue(p2["local_ready_to_merge"])
        self.assertTrue(p2["ready_to_merge"])
        self.assertFalse(p2["ready_to_merge_blocked_by_stack"])
        self.assertEqual(p2["stack_mergeable_to"], 2)
        self.assertTrue(p2["can_be_stack_merged"])
        self.assertEqual(p2["stack_mergeable_label"], "Can be stacked merged to 2/3 stack")

        # PR 3 is Leaf - not ready locally, so not ready to merge
        self.assertTrue(p3["is_stacked"])
        self.assertFalse(p3["is_stack_root"])
        self.assertFalse(p3["is_stack_blocked"])  # Not blocked by parents because parents 1 and 2 are ready!
        self.assertEqual(p3["stack_parent_number"], 2)
        self.assertEqual(p3["stack_position"], 3)
        self.assertEqual(p3["stack_total"], 3)
        self.assertEqual(p3["stack_children_numbers"], [])
        self.assertFalse(p3["ready_to_merge"])
        # Indicator shows PR 1 and 2 can be stacked merged!
        self.assertEqual(p3["stack_mergeable_to"], 2)
        self.assertTrue(p3["can_be_stack_merged"])
        self.assertEqual(p3["stack_mergeable_label"], "Can be stacked merged to 2/3 stack")

    def test_linear_stack_sequence_2_and_3_ready_but_1_unready_keeps_blocked(self):
        """
        If 3 and 2 are ready but 1 isn't, keep 2 and 3 blocked!
        """
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "title": "Part 1 (Root - Unready)",
                "base_ref": "main",
                "head_ref": "feat-1",
                "ready_to_merge": False  # Blocked / changes requested / failing CI
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "title": "Part 2 (Middle - Approved)",
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#3",
                "repo": "owner/repo",
                "number": 3,
                "title": "Part 3 (Leaf - Approved)",
                "base_ref": "feat-2",
                "head_ref": "feat-3",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p1 = next(p for p in result if p["number"] == 1)
        p2 = next(p for p in result if p["number"] == 2)
        p3 = next(p for p in result if p["number"] == 3)

        # PR 1 is Root and unready
        self.assertFalse(p1["ready_to_merge"])
        self.assertEqual(p1["stack_mergeable_to"], 0)
        self.assertFalse(p1["can_be_stack_merged"])

        # PR 2 is blocked by upstream PR 1
        self.assertTrue(p2["is_stack_blocked"])
        self.assertFalse(p2["ready_to_merge"])
        self.assertTrue(p2["ready_to_merge_blocked_by_stack"])
        self.assertIn("#1", p2["stack_block_reason"])
        self.assertEqual(p2["stack_mergeable_to"], 0)

        # PR 3 is blocked because upstream sequence is broken by PR 1
        self.assertTrue(p3["is_stack_blocked"])
        self.assertFalse(p3["ready_to_merge"])
        self.assertTrue(p3["ready_to_merge_blocked_by_stack"])
        self.assertIn("#1", p3["stack_block_reason"])
        self.assertEqual(p3["stack_mergeable_to"], 0)

    def test_linear_stack_sequence_all_three_ready(self):
        """
        If all 3 PRs in sequence are ready, all 3 are green and show 'Can be stacked merged to 3/3 stack'.
        """
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "base_ref": "main",
                "head_ref": "feat-1",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#3",
                "repo": "owner/repo",
                "number": 3,
                "base_ref": "feat-2",
                "head_ref": "feat-3",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p1 = next(p for p in result if p["number"] == 1)
        p2 = next(p for p in result if p["number"] == 2)
        p3 = next(p for p in result if p["number"] == 3)

        self.assertTrue(p1["ready_to_merge"])
        self.assertTrue(p2["ready_to_merge"])
        self.assertTrue(p3["ready_to_merge"])

        self.assertEqual(p1["stack_mergeable_to"], 3)
        self.assertEqual(p2["stack_mergeable_to"], 3)
        self.assertEqual(p3["stack_mergeable_to"], 3)

        self.assertEqual(p1["stack_mergeable_label"], "Can be stacked merged to 3/3 stack")
        self.assertEqual(p2["stack_mergeable_label"], "Can be stacked merged to 3/3 stack")
        self.assertEqual(p3["stack_mergeable_label"], "Can be stacked merged to 3/3 stack")

    def test_linear_stack_sequence_broken_middle(self):
        """
        If 1 is ready, 2 is unready, and 3 is ready:
        1 is green (ready), 2 is unready, 3 is blocked by 2.
        Indicator shows 'Can be stacked merged to 1/3 stack'.
        """
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "base_ref": "main",
                "head_ref": "feat-1",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "ready_to_merge": False
            },
            {
                "pr_key": "owner/repo#3",
                "repo": "owner/repo",
                "number": 3,
                "base_ref": "feat-2",
                "head_ref": "feat-3",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p1 = next(p for p in result if p["number"] == 1)
        p2 = next(p for p in result if p["number"] == 2)
        p3 = next(p for p in result if p["number"] == 3)

        self.assertTrue(p1["ready_to_merge"])
        self.assertFalse(p2["ready_to_merge"])
        self.assertFalse(p3["ready_to_merge"])
        self.assertTrue(p3["is_stack_blocked"])
        self.assertIn("#2", p3["stack_block_reason"])

        self.assertEqual(p1["stack_mergeable_to"], 1)
        self.assertEqual(p2["stack_mergeable_to"], 1)
        self.assertEqual(p3["stack_mergeable_to"], 1)
        self.assertEqual(p1["stack_mergeable_label"], "Can be stacked merged to 1/3 stack")

    def test_unblocking_when_parent_pr_is_merged(self):
        # PR #1 was merged, so only PR #2 and PR #3 remain in open PRs
        prs = [
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "title": "Part 2",
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "ready_to_merge": False  # PR 2 is root now, but not ready
            },
            {
                "pr_key": "owner/repo#3",
                "repo": "owner/repo",
                "number": 3,
                "title": "Part 3",
                "base_ref": "feat-2",
                "head_ref": "feat-3",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p2 = next(p for p in result if p["number"] == 2)
        p3 = next(p for p in result if p["number"] == 3)

        # PR #2 has no open parent in the repository, so it is now root
        self.assertTrue(p2["is_stack_root"])
        self.assertFalse(p2["is_stack_blocked"])
        self.assertFalse(p2["ready_to_merge"])

        # PR #3 is blocked by unready parent PR #2
        self.assertTrue(p3["is_stack_blocked"])
        self.assertFalse(p3["ready_to_merge"])

    def test_branching_tree_stack(self):
        prs = [
            {
                "pr_key": "owner/repo#10",
                "repo": "owner/repo",
                "number": 10,
                "base_ref": "main",
                "head_ref": "feat-base",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#11",
                "repo": "owner/repo",
                "number": 11,
                "base_ref": "feat-base",
                "head_ref": "feat-branch-a",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#12",
                "repo": "owner/repo",
                "number": 12,
                "base_ref": "feat-base",
                "head_ref": "feat-branch-b",
                "ready_to_merge": False  # Branch B is not ready
            }
        ]

        result = identify_pr_stacks(prs)
        p10 = next(p for p in result if p["number"] == 10)
        p11 = next(p for p in result if p["number"] == 11)
        p12 = next(p for p in result if p["number"] == 12)

        self.assertEqual(sorted(p10["stack_children_numbers"]), [11, 12])
        self.assertTrue(p10["ready_to_merge"])
        self.assertEqual(p11["stack_parent_number"], 10)
        self.assertTrue(p11["ready_to_merge"])  # Branch A is ready in sequence!
        self.assertEqual(p12["stack_parent_number"], 10)
        self.assertFalse(p12["ready_to_merge"])  # Branch B is not locally ready

    def test_cross_repo_isolation(self):
        prs = [
            {
                "pr_key": "owner/repo1#1",
                "repo": "owner/repo1",
                "number": 1,
                "base_ref": "main",
                "head_ref": "shared-branch-name",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo2#2",
                "repo": "owner/repo2",
                "number": 2,
                "base_ref": "shared-branch-name",
                "head_ref": "feat-other",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p1 = next(p for p in result if p["pr_key"] == "owner/repo1#1")
        p2 = next(p for p in result if p["pr_key"] == "owner/repo2#2")

        # In different repos, they should not stack together!
        self.assertFalse(p1["is_stacked"])
        self.assertFalse(p2["is_stacked"])
        self.assertTrue(p1["ready_to_merge"])
        self.assertTrue(p2["ready_to_merge"])

    def test_cycle_prevention(self):
        # A circular reference between two PR branches
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "base_ref": "feat-b",
                "head_ref": "feat-a",
                "ready_to_merge": True
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "base_ref": "feat-a",
                "head_ref": "feat-b",
                "ready_to_merge": True
            }
        ]

        # Should safely terminate without infinite loop
        result = identify_pr_stacks(prs)
        self.assertEqual(len(result), 2)

    def test_text_based_dependency_detection(self):
        prs = [
            {
                "pr_key": "owner/repo#10",
                "repo": "owner/repo",
                "number": 10,
                "base_ref": "main",
                "head_ref": "feat-1",
                "ready_to_merge": False  # Root not ready
            },
            {
                "pr_key": "owner/repo#11",
                "repo": "owner/repo",
                "number": 11,
                "title": "Feature B (Depends on #10)",
                "base_ref": "main",
                "head_ref": "feat-2",
                "ready_to_merge": True
            }
        ]

        result = identify_pr_stacks(prs)
        p11 = next(p for p in result if p["number"] == 11)
        self.assertTrue(p11["is_stacked"])
        self.assertTrue(p11["is_stack_blocked"])
        self.assertEqual(p11["stack_parent_number"], 10)
        self.assertFalse(p11["ready_to_merge"])

    def test_compute_pr_summary_status_with_stacks(self):
        # A blocked stacked PR should resolve to "Needs Work"
        blocked_pr = {
            "status_badge": "APPROVED_BY_YOU",
            "ready_to_merge": False,
            "is_stack_blocked": True,
            "stack_parent_number": 5
        }
        st = compute_pr_summary_status(blocked_pr)
        self.assertEqual(st, "Needs Work")

        # An unblocked root PR should resolve to "Ready to Merge"
        root_pr = {
            "status_badge": "APPROVED_BY_YOU",
            "ready_to_merge": True,
            "is_stack_blocked": False,
            "is_stack_root": True
        }
        st_root = compute_pr_summary_status(root_pr)
        self.assertEqual(st_root, "Ready to Merge")

        # An unblocked sequence child PR (both 1 and 2 ready) should resolve to "Ready to Merge"
        sequence_child_pr = {
            "status_badge": "APPROVED_BY_YOU",
            "ready_to_merge": True,
            "is_stack_blocked": False,
            "is_stack_child": True,
            "stack_position": 2,
            "stack_total": 3,
            "stack_mergeable_to": 2
        }
        st_child = compute_pr_summary_status(sequence_child_pr)
        self.assertEqual(st_child, "Ready to Merge")

    def test_draft_pr_in_stack_blocks_merging(self):
        """
        If a PR in a stack is in draft, it cannot be merged, and downstream PRs are blocked.
        """
        prs = [
            {
                "pr_key": "owner/repo#1",
                "repo": "owner/repo",
                "number": 1,
                "base_ref": "main",
                "head_ref": "feat-1",
                "is_draft": True,
                "ready_to_merge": True  # Even if approvals exist locally, draft prevents ready_to_merge
            },
            {
                "pr_key": "owner/repo#2",
                "repo": "owner/repo",
                "number": 2,
                "base_ref": "feat-1",
                "head_ref": "feat-2",
                "is_draft": False,
                "ready_to_merge": True
            }
        ]
        result = identify_pr_stacks(prs)
        p1 = next(p for p in result if p["number"] == 1)
        p2 = next(p for p in result if p["number"] == 2)

        self.assertTrue(p1["is_draft"])
        self.assertFalse(p1["ready_to_merge"])
        self.assertFalse(p1["local_ready_to_merge"])

        # PR 2 is blocked because upstream PR 1 is in draft / not mergeable
        self.assertFalse(p2["is_draft"])
        self.assertTrue(p2["is_stack_blocked"])
        self.assertFalse(p2["ready_to_merge"])


if __name__ == "__main__":
    unittest.main()
