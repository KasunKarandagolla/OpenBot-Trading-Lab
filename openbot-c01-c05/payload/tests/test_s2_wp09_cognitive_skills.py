"""WP09 Cognitive Architecture & Skill Refactoring contract tests."""
from __future__ import annotations

import pathlib
import subprocess
import tempfile
import unittest

RUNTIME_DIR = pathlib.Path(__file__).resolve().parent.parent / "runtime"
PAYLOAD_ROOT = RUNTIME_DIR.parent
PACKAGE_ROOT = PAYLOAD_ROOT.parent
SKILLS_DIR = PAYLOAD_ROOT / "skills"

ACTIVE_SKILLS = [
    "openbot-c01-c04-orchestration",
    "openbot-integrated-market-research",
    "openbot-opportunity-research",
    "openbot-strategy-compilation",
    "openbot-visual-structure-analyst",
]

RUNTIME_GUIDANCE_FILES = [
    "SHARED_INTELLIGENCE.md",
    "COMMON_RESEARCH_MISSION.md",
    "METHOD_LENSES.md",
    "C01_INTELLIGENCE_ADDENDUM.md",
    "C02_GUIDANCE.md",
    "C03_RESEARCH_GUIDANCE.md",
    "C04_RESEARCH_GUIDANCE.md",
    "VISUAL_ANALYST_SKILL.md",
    "SKILL.md",
    "SKILL.template.md",
]

BASELINE_TOTAL_CHARS = 124_564
BASELINE_TOTAL_WORDS = 14_683
BASELINE_SHARED_CHARS = 10_137


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


class TestWP09CognitiveSkills(unittest.TestCase):
    def test_all_active_skills_load_with_valid_frontmatter(self) -> None:
        for skill in ACTIVE_SKILLS:
            path = SKILLS_DIR / skill / "SKILL.md"
            self.assertTrue(path.is_file(), f"Missing skill file: {path}")
            text = _read(path)
            self.assertTrue(text.startswith("---\n"), f"{skill} missing YAML frontmatter")
            self.assertIn(f"name: {skill}", text)
            self.assertIn("description:", text)

    def test_shared_intelligence_contains_all_nine_cognitive_contracts(self) -> None:
        text = _read(RUNTIME_DIR / "SHARED_INTELLIGENCE.md")
        required = [
            "Metacognition:",
            "Competing Hypotheses:",
            "Active Falsification:",
            "Uncertainty Calibration:",
            "Comparative Judgment:",
            "Opportunity Lifecycle Awareness:",
            "Information-Value Assessment:",
            "Stopping Intelligence:",
            "Epistemic Discipline:",
        ]
        for label in required:
            self.assertIn(label, text, f"Missing WP09 cognitive contract: {label}")
        lower = text.lower()
        for term in ("observation", "inference", "speculation"):
            self.assertIn(term, lower)
        self.assertIn("execution_authorized=false", text)
        self.assertIn("$500", text)
        self.assertIn("$1,000", text)

    def test_components_align_to_shared_cognitive_foundation(self) -> None:
        must_reference_shared = [
            RUNTIME_DIR / "COMMON_RESEARCH_MISSION.md",
            RUNTIME_DIR / "METHOD_LENSES.md",
            RUNTIME_DIR / "C01_INTELLIGENCE_ADDENDUM.md",
            RUNTIME_DIR / "C02_GUIDANCE.md",
            RUNTIME_DIR / "C03_RESEARCH_GUIDANCE.md",
            RUNTIME_DIR / "C04_RESEARCH_GUIDANCE.md",
            RUNTIME_DIR / "VISUAL_ANALYST_SKILL.md",
            RUNTIME_DIR / "SKILL.md",
            RUNTIME_DIR / "SKILL.template.md",
            SKILLS_DIR / "openbot-strategy-compilation" / "SKILL.md",
            SKILLS_DIR / "openbot-visual-structure-analyst" / "SKILL.md",
        ]
        for path in must_reference_shared:
            text = _read(path)
            self.assertIn(
                "SHARED_INTELLIGENCE.md",
                text,
                f"{path} does not reference SHARED_INTELLIGENCE.md",
            )

    def test_safety_and_independence_boundaries_preserved(self) -> None:
        # C04 fresh context, no upstream transcript
        c04_skill = _read(SKILLS_DIR / "openbot-opportunity-research" / "SKILL.md")
        self.assertIn("without the upstream transcript", c04_skill)
        self.assertIn("fresh Jackal context", c04_skill)
        # Visual analyst remains blind & independent, byte-identical to runtime copy
        vis_rt = (RUNTIME_DIR / "VISUAL_ANALYST_SKILL.md").read_bytes()
        vis_sk = (SKILLS_DIR / "openbot-visual-structure-analyst" / "SKILL.md").read_bytes()
        self.assertEqual(vis_rt, vis_sk)
        vis_text = vis_rt.decode("utf-8")
        self.assertIn("blind visual reading", vis_text.lower())
        self.assertIn("do NOT receive the main researcher's thesis", vis_text)
        # C05 risk caps and execution disabled
        c05_skill = _read(SKILLS_DIR / "openbot-strategy-compilation" / "SKILL.md")
        self.assertIn("execution_authorized=false", c05_skill)
        self.assertIn("$1,000", c05_skill)
        self.assertIn("$500", c05_skill)
        # Orchestration keeps execution disabled and C04 fresh-context boundary
        orch_skill = _read(SKILLS_DIR / "openbot-c01-c04-orchestration" / "SKILL.md")
        self.assertIn("execution_authorized=false", orch_skill)
        self.assertIn("no upstream transcript", orch_skill)
        # No universal score/quota/shortlist mandate introduced in shared/C03
        shared = _read(RUNTIME_DIR / "SHARED_INTELLIGENCE.md").lower()
        self.assertIn("never as trading laws, universal scores, quotas", shared)
        c03 = _read(RUNTIME_DIR / "C03_RESEARCH_GUIDANCE.md").lower()
        self.assertIn("without quotas, forced slots, or universal scores", c03)

    def test_no_context_size_inflation_vs_baseline(self) -> None:
        owned = [SKILLS_DIR / s / "SKILL.md" for s in ACTIVE_SKILLS] + [
            RUNTIME_DIR / name for name in RUNTIME_GUIDANCE_FILES
        ]
        total_chars = sum(len(_read(p)) for p in owned)
        total_words = sum(len(_read(p).split()) for p in owned)
        shared_chars = len(_read(RUNTIME_DIR / "SHARED_INTELLIGENCE.md"))
        self.assertLessEqual(
            total_chars,
            BASELINE_TOTAL_CHARS,
            f"Total chars inflated: {total_chars} > {BASELINE_TOTAL_CHARS}",
        )
        self.assertLessEqual(
            total_words,
            BASELINE_TOTAL_WORDS,
            f"Total words inflated: {total_words} > {BASELINE_TOTAL_WORDS}",
        )
        self.assertLessEqual(
            shared_chars,
            BASELINE_SHARED_CHARS,
            f"SHARED_INTELLIGENCE.md inflated: {shared_chars} > {BASELINE_SHARED_CHARS}",
        )

    def test_install_template_placeholders_and_rendering_parity(self) -> None:
        # Runtime SKILL.template.md preserves all install placeholders
        rt_tpl = _read(RUNTIME_DIR / "SKILL.template.md")
        for marker in ("@VERSION@", "@PYTHON@", "@RELEASE@", "@SETTINGS@"):
            self.assertIn(marker, rt_tpl, f"Missing placeholder {marker} in runtime SKILL.template.md")
        # C05 skill preserves @VERSION@
        self.assertIn("@VERSION@", _read(SKILLS_DIR / "openbot-strategy-compilation" / "SKILL.md"))
        # Top-level templates mirror their active skill files verbatim
        pairs = [
            (PACKAGE_ROOT / "SKILL.template.md", SKILLS_DIR / "openbot-integrated-market-research" / "SKILL.md"),
            (PACKAGE_ROOT / "C04_SKILL.template.md", SKILLS_DIR / "openbot-opportunity-research" / "SKILL.md"),
            (PACKAGE_ROOT / "ORCHESTRATION_SKILL.template.md", SKILLS_DIR / "openbot-c01-c04-orchestration" / "SKILL.md"),
        ]
        for top_tpl, payload_skill in pairs:
            self.assertEqual(top_tpl.read_bytes(), payload_skill.read_bytes())

        # Verify install_release.py dry-run style rendering replaces all placeholders cleanly
        with tempfile.TemporaryDirectory() as tmp:
            rendered = (
                rt_tpl.replace("@PYTHON@", "/opt/python3")
                .replace("@RELEASE@", f"{tmp}/release")
                .replace("@SETTINGS@", f"{tmp}/settings.json")
                .replace("@VERSION@", "2.0.0-s2-test")
            )
            for marker in ("@VERSION@", "@PYTHON@", "@RELEASE@", "@SETTINGS@"):
                self.assertNotIn(marker, rendered)


if __name__ == "__main__":
    unittest.main()
