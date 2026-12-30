"""模型上游熔断器的确定性时钟与真实多线程回归。"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from src.agent.route_breaker import CircuitBreaker


class CircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.breaker = CircuitBreaker(threshold=2, cooldown=5, clock=lambda: self.now)

    def trip(self):
        self.breaker.acquire().finish("failure")
        self.breaker.acquire().finish("failure")
        self.assertEqual(self.breaker.snapshot()["state"], "open")

    def test_default_threshold_and_cooldown(self):
        breaker = CircuitBreaker(clock=lambda: self.now)
        for _ in range(3):
            breaker.acquire().finish("failure")
        self.assertIsNone(breaker.acquire())
        self.assertEqual(breaker.snapshot()["retry_after_seconds"], 30.0)

    def test_consecutive_failures_ignore_cancellation_and_reset_on_success(self):
        self.breaker.acquire().finish("failure")
        self.breaker.acquire().finish("neutral")
        self.assertEqual(self.breaker.snapshot()["failures"], 1)
        self.breaker.acquire().finish("success")
        self.assertEqual(self.breaker.snapshot()["failures"], 0)
        self.trip()
        self.assertIsNone(self.breaker.acquire())
        self.now += 4.5
        self.assertIsNone(self.breaker.acquire())
        self.assertEqual(self.breaker.snapshot()["retry_after_seconds"], 0.5)
        self.now += 0.5
        self.assertEqual(self.breaker.snapshot()["retry_after_seconds"], 0.0)
        probe = self.breaker.acquire()
        self.assertEqual(self.breaker.snapshot()["state"], "half_open")
        self.assertIsNone(self.breaker.acquire())
        probe.finish("success")
        self.assertEqual(self.breaker.snapshot(), {
            "state": "closed", "failures": 0, "retry_after_seconds": 0.0,
        })

    def test_failed_or_cancelled_probe_restarts_cooldown(self):
        self.trip()
        for outcome, expected in (("neutral", 2), ("failure", 3)):
            self.now += 5
            probe = self.breaker.acquire()
            self.now += 60
            self.assertIsNone(self.breaker.acquire())
            probe.finish(outcome)
            probe.finish("success")
            self.assertEqual(self.breaker.snapshot(), {
                "state": "open", "failures": expected, "retry_after_seconds": 5.0,
            })
            self.assertIsNone(self.breaker.acquire())
        self.now += 5
        self.breaker.acquire().finish("success")
        self.assertEqual(self.breaker.snapshot()["state"], "closed")

    def test_late_results_cannot_override_trip_probe_or_recovery(self):
        old = [self.breaker.acquire() for _ in range(3)]
        self.trip()
        self.now += 2
        old[0].finish("success")
        self.assertIsNone(self.breaker.acquire())
        self.now += 3
        probe = self.breaker.acquire()
        old[1].finish("success")
        self.assertIsNone(self.breaker.acquire())
        probe.finish("success")
        old[2].finish("failure")
        self.assertEqual(self.breaker.snapshot()["failures"], 0)

    def test_only_one_thread_gets_the_probe(self):
        self.trip()
        self.now += 5
        barrier = Barrier(12, timeout=5)

        def race(_):
            barrier.wait()
            return self.breaker.acquire()

        with ThreadPoolExecutor(max_workers=12) as pool:
            permits = [permit for permit in pool.map(race, range(12)) if permit]
        self.assertEqual(len(permits), 1)
        permits[0].finish("success")
        self.assertEqual(self.breaker.snapshot()["state"], "closed")

    def test_concurrent_duplicate_finish_counts_once(self):
        permit = self.breaker.acquire()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(permit.finish, ["failure"] * 32))
        permit.finish("success")
        self.assertEqual(self.breaker.snapshot()["failures"], 1)
        self.assertEqual(self.breaker.snapshot()["state"], "closed")

    def test_invalid_outcome_does_not_consume_permit(self):
        permit = self.breaker.acquire()
        with self.assertRaises(ValueError):
            permit.finish("bad")
        permit.finish("failure")
        self.assertEqual(self.breaker.snapshot()["failures"], 1)

    def test_strict_configuration(self):
        for value in (0, -1, 1.5, True, "3"):
            with self.subTest(threshold=value), self.assertRaises(ValueError):
                CircuitBreaker(threshold=value)
        for value in (0, -1, True, 10**400, float("inf"), float("nan"), "30"):
            with self.subTest(cooldown=value), self.assertRaises(ValueError):
                CircuitBreaker(cooldown=value)
        with self.assertRaises(ValueError):
            CircuitBreaker(clock=None)


if __name__ == "__main__":
    unittest.main()
