"""Retry a transient model request without repeating any UI or publication steps."""

import time


def request_decision(client, **kwargs):
    # qa_client creates a dedicated SDK client, sometimes behind a chat adapter.
    # Disable its built-in retries only for this decision path.
    transport = getattr(client.responses, 'client', client)
    if hasattr(transport, 'max_retries'):
        transport.max_retries = 0
    create = client.responses.create
    for delay in (2, 5, None):
        try:
            return create(**kwargs)
        except Exception as exc:
            if (delay is None or getattr(exc, 'status_code', None) not in {429, 502, 503, 504}
                    or getattr(exc, 'code', None) in {'insufficient_quota', 'credit_balance_exhausted'}):
                raise
            time.sleep(delay)
