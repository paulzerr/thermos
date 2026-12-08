"""Check censoring against an independently calculable survival example."""
import unittest

from analyze_connections import model_cost, survival_curve


class ConnectionAnalysisTests(unittest.TestCase):
    def test_timeout_censors_at_deadline_even_when_cancellation_takes_longer(self) -> None:
        rows: list = [
            {'outcome': 'ready', 'limit_seconds': 10, 'attempts': [{'connect_seconds': 2}]},
            {'outcome': 'connect_timeout', 'limit_seconds': 4, 'attempts': [{'connect_seconds': 40}]},
            {'outcome': 'ready', 'limit_seconds': 10, 'attempts': [{'connect_seconds': 6}]},
            {'outcome': 'discovery_failed', 'limit_seconds': 10, 'attempts': []},
        ]
        curve: list = survival_curve(rows)
        # One of three succeeds at 2; censor at 4 removes one from the risk set;
        # the remaining connection succeeds at 6. Area to 6 is 2 + 4*(2/3).
        self.assertAlmostEqual(model_cost(curve, 6, 0), 14 / 3)
        # At 4: (area 10/3 + overhead 2 + failed probability 2/3 * cost 3) / (1/3).
        self.assertAlmostEqual(model_cost(curve, 4, 2, 3), 22)
        self.assertAlmostEqual(model_cost(curve, 30, 0), 14 / 3)


if __name__ == '__main__':
    unittest.main()
