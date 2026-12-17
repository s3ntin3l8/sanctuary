"""The gate's fairness rule, run through the real Lua script on a real Redis.

The unit tests mock the script, so they pin the Python wrapper only; the rule
(an aged incompatible waiter closes the gate to newcomers of the holding family,
oldest waiter first) lives in Lua and needs a server to be exercised.
"""

import time

import pytest
import redis

import app.services.model_gate as mg

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def client():
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:8-alpine") as container:
        yield redis.Redis(
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(6379)),
            decode_responses=True,
        )


@pytest.fixture
def acquire(client):
    client.flushall()
    script = client.register_script(mg._ACQUIRE_LUA)

    def _acquire(
        family: str, call_id: str, fairness: int = 120, host: str = "h1"
    ) -> int:
        return script(
            keys=[
                mg._call_prefix(host) + call_id,
                mg._wait_prefix(host) + call_id,
                mg._call_prefix(host),
                mg._wait_prefix(host),
            ],
            args=[
                family,
                600,
                fairness,
                30,
                *sorted(mg.COMPATIBILITY[family]),
            ],
        )

    return _acquire


def _release(client, call_id: str, host: str = "h1") -> None:
    client.delete(mg._call_prefix(host) + call_id)


def test_same_family_calls_overlap_and_a_conflicting_family_waits(acquire):
    assert acquire("qwen", "q1") == 1
    assert acquire("qwen", "q2") == 1
    assert acquire("chandra", "c1") == 0  # ordinary conflict, marker written


def test_before_the_threshold_newcomers_of_the_holding_family_still_get_in(acquire):
    assert acquire("qwen", "q1") == 1
    assert acquire("chandra", "c1") == 0
    assert acquire("qwen", "q2", fairness=3600) == 1


def test_past_the_threshold_newcomers_are_refused_with_the_fairness_reason(
    client, acquire
):
    assert acquire("qwen", "q1") == 1
    assert acquire("chandra", "c1") == 0
    time.sleep(1.1)
    assert acquire("qwen", "q2", fairness=1) == mg._BLOCKED_BY_FAIRNESS

    # the in-flight call drains, the aged waiter gets the gate, the marker goes
    _release(client, "q1")
    assert acquire("chandra", "c1") == 1
    assert not client.exists(mg._wait_prefix("h1") + "c1")


def test_two_incompatible_aged_waiters_do_not_deadlock(client, acquire):
    assert acquire("qwen", "q1") == 1
    assert acquire("chandra", "c1", fairness=0) == 0
    time.sleep(1.1)
    assert acquire("qwen", "q2", fairness=0) == mg._BLOCKED_BY_FAIRNESS
    _release(client, "q1")
    assert acquire("qwen", "q2", fairness=0) == mg._BLOCKED_BY_FAIRNESS  # c1 is older
    assert acquire("chandra", "c1", fairness=0) == 1


def test_embed_is_never_held_off(acquire):
    assert acquire("qwen", "q1") == 1
    assert acquire("chandra", "c1") == 0
    time.sleep(1.1)
    assert acquire("embed", "e1", fairness=1) == 1


def test_ocr_and_chat_on_one_host_exclude_each_other(acquire):
    assert acquire("chandra", "c1") == 1
    assert acquire("qwen", "q1") == 0


def test_ocr_and_chat_on_two_hosts_run_at_the_same_time(acquire):
    assert acquire("chandra", "c1", host="ocr-box") == 1
    assert acquire("qwen", "q1", host="chat-box") == 1


def test_fairness_applies_per_host(acquire):
    assert acquire("qwen", "q1", host="a") == 1
    assert acquire("chandra", "c1", host="a") == 0
    time.sleep(1.1)
    assert acquire("qwen", "q2", fairness=1, host="a") == mg._BLOCKED_BY_FAIRNESS
    # the aged waiter on host a does not hold off the other host
    assert acquire("qwen", "q3", fairness=1, host="b") == 1


def test_a_verifier_with_another_model_waits_for_chat_and_gets_its_turn(
    client, acquire
):
    assert acquire("qwen", "q1") == 1
    assert acquire("verifier", "v1", fairness=1) == 0
    assert acquire("qwen", "q2") == 1  # not aged yet: chat still overlaps
    time.sleep(1.1)
    assert acquire("qwen", "q3", fairness=1) == mg._BLOCKED_BY_FAIRNESS
    _release(client, "q1")
    _release(client, "q2")
    assert acquire("verifier", "v1", fairness=1) == 1
    assert acquire("qwen", "q4") == 0  # and chat now waits for it


def test_a_verifier_with_the_chat_model_runs_next_to_chat_calls(acquire):
    # `_gate_for` takes the `qwen` family for it.
    assert acquire("qwen", "q1") == 1
    assert acquire("qwen", "v1") == 1
    assert acquire("chandra", "c1") == 0


def test_a_verifier_excludes_ocr_and_never_embeddings(acquire):
    assert acquire("verifier", "v1") == 1
    assert acquire("chandra", "c1") == 0
    assert acquire("embed", "e1") == 1
