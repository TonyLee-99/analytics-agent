"""Reviewed bug: the only control on model spend was a lifetime call budget shared by everyone, so one user in
a loop could exhaust it for all. Each user now has a per-minute limit; over it, no model call is made."""

from .helpers import mock_llm, small_copilot


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def test_per_user_limit_blocks_without_calling_the_model(tmp_path):
    clock, llm = Clock(), mock_llm()
    cp = small_copilot(tmp_path, llm=llm, rate_limit_per_min=3, deadline_clock=clock, use_cache=False)
    got = [cp.ask("maria", f"how are potholes fixed {i}?").status for i in range(4)]
    assert got == ["answered"] * 3 + ["error"]
    calls = len(llm.calls)
    a = cp.ask("maria", "one more?")
    assert a.status == "error" and a.trace["error_type"] == "RateLimited" and len(llm.calls) == calls
    assert cp.ask("dev", "how are potholes fixed?").status != "error"  # other users unaffected
    clock.t += 60
    assert cp.ask("maria", "how are potholes fixed?").status == "answered"  # window slides


def test_limit_off_by_default(tmp_path):
    cp = small_copilot(tmp_path, use_cache=False)
    assert all(cp.ask("maria", f"potholes {i}?").status == "answered" for i in range(20))


def test_serving_turns_the_limit_on():
    from analytics_agent.copilot import serving

    assert serving.RATE_LIMIT_PER_MIN > 0
