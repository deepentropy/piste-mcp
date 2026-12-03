import json

import pytest

from piste_mcp.quota import GLOBAL, Limits, QuotaExceeded, QuotaManager, parse_rate_limit_header

HEADER = '[{"window":0,"type":"throttle","remaining":39},{"window":50077,"type":"throttle","remaining":499966},{"window":0,"type":"throttle","remaining":19}]'


class FakeClock:
    def __init__(self, t=1_764_756_000.0):  # 03/12/2025 10:00 UTC
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def make(tmp_path, defaults=None, max_wait=30):
    clock = FakeClock()
    qm = QuotaManager(tmp_path, defaults or {}, max_wait, clock=clock, sleep=clock.sleep)
    return qm, clock


def test_parse_header():
    q = parse_rate_limit_header(HEADER)
    assert [x["remaining"] for x in q] == [39, 499966, 19]
    assert parse_rate_limit_header("not json") == []
    assert parse_rate_limit_header(None) == []


async def test_per_second_waits(tmp_path):
    qm, clock = make(tmp_path, {"default": Limits(per_second=2)})
    for _ in range(3):
        await qm.acquire("legifrance")
    assert clock.slept and clock.slept[0] == pytest.approx(1.0)


async def test_daily_cap_raises_and_persists(tmp_path):
    qm, clock = make(tmp_path, {"default": Limits(per_day=2)})
    await qm.acquire("judilibre")
    await qm.acquire("judilibre")
    with pytest.raises(QuotaExceeded):
        await qm.acquire("judilibre")
    usage = json.loads((tmp_path / "usage.json").read_text())
    assert usage["apis"]["judilibre"]["day"] == 2
    assert usage["apis"][GLOBAL]["total"] == 2
    # le lendemain (UTC), le compteur repart
    clock.t += 86_400
    await qm.acquire("judilibre")


async def test_global_limit_applies_across_apis(tmp_path):
    qm, _ = make(tmp_path, {GLOBAL: Limits(per_day=1)})
    await qm.acquire("a")
    with pytest.raises(QuotaExceeded):
        await qm.acquire("b")


async def test_gateway_exhausted_blocks(tmp_path):
    qm, clock = make(tmp_path, max_wait=5)
    qm.record_response("x", 200, {"x-rate-limit": '[{"window":0,"remaining":0}]'})
    await qm.acquire("x")
    assert clock.slept == [pytest.approx(1.0)]
    qm.record_response("x", 200, {"x-rate-limit": '[{"window":3600,"remaining":0}]'})
    with pytest.raises(QuotaExceeded):
        await qm.acquire("x")


async def test_429_retry_after(tmp_path):
    qm, clock = make(tmp_path)
    qm.record_response("x", 429, {"retry-after": "3"})
    await qm.acquire("x")
    assert clock.slept == [pytest.approx(3.0)]
    assert qm.status("x")["apis"]["x"]["usage"]["http_429"] == 1


async def test_set_and_reset_limits(tmp_path):
    qm, _ = make(tmp_path, {"default": Limits(per_second=10)})
    assert qm.set_limits("x", per_day=5).as_dict() == {"per_second": 10, "per_day": 5}
    assert qm.set_limits("x", per_second=0).as_dict() == {"per_day": 5}
    # rechargé depuis le disque
    qm2 = QuotaManager(tmp_path, {"default": Limits(per_second=10)})
    assert qm2._effective("x").as_dict() == {"per_day": 5}
    assert qm2.reset_limits("x").as_dict() == {"per_second": 10}


def test_status_reports_gateway(tmp_path):
    qm, _ = make(tmp_path)
    qm.record_response("legifrance", 200, {"x-rate-limit": HEADER})
    st = qm.status("legifrance")["apis"]["legifrance"]
    assert st["gateway"]["remaining_per_second_min"] == 19
    assert st["gateway"]["remaining_daily_min"] == 499966
