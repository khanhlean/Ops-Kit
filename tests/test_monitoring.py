import unittest
from unittest.mock import patch

from opskit.monitoring import probes, publish


class LocalIntegration(unittest.TestCase):
    cfg = dict(grafana=3000, victoria=8428, loki=3100, loki_job="", publish=True)

    @patch("opskit.monitoring.request")
    def test_no_logs_detected_even_when_metrics_up(self, get):
        get.side_effect = [
            {"database": "ok"},
            {"status": "success", "data": {"result": [{"value": [1, "1"]}]}},
            {"status": "success", "data": {"result": []}},
        ]
        self.assertEqual(probes(self.cfg, "prod"), dict(grafana=1, victoria=1, loki=0))
        # A silent remote server must not mark this host's stack as broken.
        self.assertIn("host%3D%22prod%22", get.call_args_list[1].args[1])
        self.assertIn("job%3D~%22.%2B%22", get.call_args.args[1])  # empty loki_job = any job

    @patch("opskit.monitoring.request")
    def test_loki_job_from_config(self, get):
        get.return_value = {"status": "success", "data": {"result": [{"value": [1, "5"]}]}}
        self.assertEqual(
            probes(dict(self.cfg, grafana=0, victoria=0, loki_job="odoo"), "prod"), dict(loki=1)
        )
        self.assertIn("job%3D%22odoo%22", get.call_args.args[1])

    @patch("opskit.monitoring.request")
    def test_disabled_never_posts(self, post):
        report = dict(host="staging", disk=70, inode=12, memory_available=50, issues=["private"])
        publish({"publish": False}, report, "opskit")
        post.assert_not_called()
        publish(self.cfg, report, "opskit")
        self.assertNotIn(b"private", post.call_args.args[2])
        publish({"publish": True, "victoria": 0}, report, "opskit")
        self.assertEqual(post.call_args.args[0], 8429)  # shipping host: through vmagent
