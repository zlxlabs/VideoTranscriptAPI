from collections import Counter
from time import monotonic

import pytest


@pytest.fixture
def assert_webhook_posts():
    def check(condition, records, wecom_notifier, feishu_notifier, expected):
        expected = Counter(expected)
        timeout = 5
        deadline = monotonic() + timeout
        with condition:
            ready = condition.wait_for(lambda: Counter(records) >= expected, timeout=timeout)
            observed = Counter(records)
        assert ready, (
            f"Missing HTTP POSTs: {expected - observed}; extra: {observed - expected}"
        )

        # Reaching the expected counts is not proof that no extra POST is
        # still queued. All sends were enqueued before this check was called.
        managers = (
            *wecom_notifier.webhook_managers.values(), *feishu_notifier._managers.values(),
        )
        for manager in managers:
            for result in manager.results.values():
                assert result.wait(timeout=max(0, deadline - monotonic())), (
                    f"Queued HTTP send did not finish: {manager.webhook_url}"
                )

        with condition:
            assert Counter(records) == expected

    return check
