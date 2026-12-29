"""Unit tests for built-in service health probing engine and background scheduler."""

from __future__ import annotations

import unittest
from support_backend.monitor import (
    AI_DEEP_SERVICE_KEYS,
    BUILTIN_SERVICE_KEYS,
    DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_MONITOR_RETENTION_DAYS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    ServiceSpec,
    sanitize_endpoint_url,
)

class SanitizeEndpointUrlTest(unittest.TestCase):
    def test_strips_userinfo_query_and_fragment(self) -> None:
        self.assertEqual(
            sanitize_endpoint_url("https://user:pass@api.example.com:8443/v1/models?api_key=sk-123#frag"),
            "https://api.example.com:8443/v1/models",
        )
        self.assertEqual(
            sanitize_endpoint_url("HTTP://API.WEIXIN.QQ.COM/cgi-bin/token?secret=topsecret"),
            "http://api.weixin.qq.com/cgi-bin/token",
        )
        self.assertEqual(sanitize_endpoint_url("not-a-url"), "")
        self.assertEqual(sanitize_endpoint_url("ftp://example.com/file"), "")
        self.assertEqual(sanitize_endpoint_url("https://bad host/v1"), "")

    def test_constants_and_specs(self) -> None:
        self.assertEqual(DEFAULT_MONITOR_INTERVAL_SECONDS, 300.0)
        self.assertEqual(DEFAULT_MONITOR_RETENTION_DAYS, 14)
        self.assertEqual(DEFAULT_PROBE_TIMEOUT_SECONDS, 6.0)
        self.assertEqual(DEFAULT_DEEP_PROBE_TIMEOUT_SECONDS, 12.0)
        self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
        self.assertEqual(AI_DEEP_SERVICE_KEYS, ("decision_api", "rag_llm_api", "rag_embedding_api"))
        spec = ServiceSpec(key="x", name="X", group="external_api", description="desc", supports_deep=True)
        self.assertTrue(spec.supports_deep)

if __name__ == "__main__":
    from test_monitor_provider_probes import ServiceMonitorProbesTest as _ServiceMonitorProbesTest
    from test_monitor_cloud_and_local_runtime import ServiceMonitorProbesTestCloudAndLocalRuntime as _ServiceMonitorProbesTestCloudAndLocalRuntime
    from test_monitor_index_docstore import ServiceMonitorProbesTestIndexDocstore as _ServiceMonitorProbesTestIndexDocstore
    from test_monitor_payload_and_status import ServiceMonitorProbesTestPayloadAndStatus as _ServiceMonitorProbesTestPayloadAndStatus
    from test_monitor_deep_probe_and_retention import ServiceMonitorProbesTestDeepProbeAndRetention as _ServiceMonitorProbesTestDeepProbeAndRetention
    unittest.main()
