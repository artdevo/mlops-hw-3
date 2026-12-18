from pathlib import Path

from app.settings import load_agent_config

ROOT = Path(__file__).resolve().parents[2]


def test_config_loads_and_version_is_stable():
    a = load_agent_config("baseline", ROOT)
    b = load_agent_config("baseline", ROOT)
    assert a.version == b.version and a.version.startswith("baseline-")
    assert a.limits.max_steps > 0 and "NimbusDesk" in a.prompt


def test_candidate_differs_from_baseline_in_version():
    assert load_agent_config("baseline", ROOT).version != load_agent_config("candidate", ROOT).version


def test_candidate_differs_from_baseline_only_by_the_hypothesis():
    """Гарантия «одного основного изменения»: конфигурации и подсказка совпадают везде, кроме name и retrieval.tenant_slot."""
    import yaml
    base = yaml.safe_load((ROOT / "configs" / "baseline.yaml").read_text(encoding="utf-8"))
    cand = yaml.safe_load((ROOT / "configs" / "candidate.yaml").read_text(encoding="utf-8"))
    assert base["retrieval"]["tenant_slot"] == 0 and cand["retrieval"]["tenant_slot"] == 1
    for cfg in (base, cand):
        cfg.pop("name")
        cfg["retrieval"].pop("tenant_slot")
    assert base == cand
