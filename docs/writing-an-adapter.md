# Writing a New Capture Adapter in 15 Minutes

Start with [`base.py`](../src/knowledge_wiki/adapters/base.py) and [`adapters/__init__.py`](../src/knowledge_wiki/adapters/__init__.py), then inspect routing and persistence in [`capture.py`](../src/knowledge_wiki/capture.py).

## Contract and wiring

Implement the `SourceAdapter` protocol: a `name`, `matches(url) -> bool`, and `capture(url, *, attachments_dir, asr_adapter=None, language="auto", download_media=False, episode_hint=None, fetcher=None) -> CapturePayload`. `CapturePayload` carries source ID, kind, title, original/canonical URLs and normalized `evidence_md`; optional fields include transcript, attachments, metadata and warnings. `HttpFetcher` is `Callable[[str, int], bytes]`; pass a finite timeout to it. Use `is_network_restricted_error` to recognize blocked DNS/outbound access and preserve useful diagnostics.

Register and export the adapter in `adapters/__init__.py`, then add it to the ordered adapter list/routing in `capture.py`. Put specific hosts before broad URL handlers so a general web adapter cannot shadow a specialized source. Keep routing deterministic.

## Evidence and failure behavior

Normalize evidence as readable Markdown with stable line anchors for text or timestamp anchors for transcripts. Preserve the source wording and provenance; downstream `seal` requires verbatim excerpts. Optional parsers should import lazily and fail gracefully with an actionable `WikiError`, an `ErrorCode` appropriate to the failing stage, and structured `repair_hints` (for example, install the optional extra or use local import). Never leave network or subprocess work without an explicit timeout.

## Offline test sketch

Use `unittest`, temporary directories and an injected fetcher; the core test must not access the network:

```python
class AdapterTest(unittest.TestCase):
    def test_normalizes_fixture(self):
        adapter = ExampleAdapter()
        payload = adapter.capture(
            "https://example.test/item", attachments_dir=Path(self.temp.name),
            fetcher=lambda url, timeout: b"fixture response",
        )
        self.assertIn("fixture response", payload.evidence_md)
```

Before release, update both `README.md` and `README.zh-CN.md` if the adapter changes supported sources, commands, flags, errors or user-visible behavior.
