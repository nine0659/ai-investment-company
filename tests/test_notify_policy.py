"""2026-12-21 사용자 요청: 텔레그램 정기 브리핑 발송만 끄고 분석·생성·저장은 계속(자회사 입력 재료)."""
import types

from services import notify_policy as NP


def test_default_is_muted_and_toggle(monkeypatch):
    monkeypatch.delenv("NOTIFY_BRIEFINGS", raising=False)
    store = {}

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k):
            return types.SimpleNamespace(scalar=lambda: store.get("v"))
    monkeypatch.setattr("db.database.get_conn", lambda: _Conn())
    assert NP.briefings_muted() is True                    # 설정 없음 = 끔(사용자 결정)
    store["v"] = "on"
    assert NP.briefings_muted() is False
    store["v"] = "off"
    assert NP.skip("시험") is True


def test_db_error_means_muted(monkeypatch):
    monkeypatch.delenv("NOTIFY_BRIEFINGS", raising=False)
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr("db.database.get_conn", boom)
    assert NP.briefings_muted() is True


def test_approval_cards_not_sent_when_muted(monkeypatch):
    sent = []
    monkeypatch.setattr(NP, "briefings_muted", lambda: True)
    monkeypatch.setattr("clients.telegram_client.send_message_with_buttons", lambda *a, **k: sent.append(a))
    from services.recommendation_service import send_new_position_approvals
    send_new_position_approvals("2026-12-21", [{"code": "005930", "name": "삼성전자", "entry_price": 1,
                                                "target_price": 2, "stop_price": 1, "rationale": "x"}])
    assert sent == []


def test_weekly_picks_generated_but_not_sent(monkeypatch):
    sent, jobs = [], []
    monkeypatch.setattr(NP, "briefings_muted", lambda: True)
    monkeypatch.setattr("clients.telegram_client.send_message", lambda t, *a, **k: sent.append(t) or True)
    monkeypatch.setattr("agents.midterm_agent.run_analysis", lambda send=False: "국내 추천 본문")
    monkeypatch.setattr("agents.us_invest_agent.run", lambda send=False: "")
    monkeypatch.setattr("services.job_ledger.record_job", lambda *a, **k: jobs.append(a))
    import scheduler
    scheduler.job_weekly_picks()
    assert sent == [] and jobs and jobs[-1][1] == "success"


def test_graph_send_node_skips_when_muted(monkeypatch):
    sent = []
    monkeypatch.setattr(NP, "briefings_muted", lambda: True)
    import graph.investment_graph as G
    monkeypatch.setattr(G, "send_message", lambda t, *a, **k: sent.append(t) or True)
    monkeypatch.setattr(G, "send_error_alert", lambda t, *a, **k: sent.append(t) or True)
    monkeypatch.setattr("services.decision_guard.check_send_gate",
                        lambda *a, **k: {"blocked": False, "reason": ""}, raising=False)
    state = {"ceo_report": "브리핑 본문", "run_type": "pre_market", "date": "2026-12-21", "errors": [],
             "ceo_decisions": {}, "deep_report_summary": "요약"}
    G.node_send_telegram(state)
    assert sent == []
