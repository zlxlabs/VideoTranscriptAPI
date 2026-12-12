from pathlib import Path


def test_agents_declares_saas_risk_tier():
    agents = Path(__file__).resolve().parents[1] / "AGENTS.md"
    assert agents.read_text(encoding="utf-8").splitlines()[0] == "risk-tier: saas"
