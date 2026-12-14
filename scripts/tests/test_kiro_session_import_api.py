import unittest
import asyncio
from uuid import uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from phoenix.server.api.routers.v1.recordings import router
from phoenix.server.recording import RecordingGate


class KiroSessionImportAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.state.recording_gate = RecordingGate()
        self.app.state.db = object()
        self.app.include_router(router, prefix="/v1")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1234)),
            base_url="http://127.0.0.1:6006",
        )
        self.body = {"session_id": "sess_a2150126-9bcd-4987-9934-bd49db63d0bf"}

    async def asyncTearDown(self):
        queue = getattr(self.app.state, "kiro_session_queue", None)
        if queue is not None:
            await queue.close()
        await self.client.aclose()
        self.app.state.recording_gate.close()

    async def test_browser_origin_cannot_import_local_session(self):
        response = await self.client.post(
            "/v1/recordings/kiro-session/import", json=self.body,
            headers={"origin": "http://untrusted.example"},
        )
        self.assertEqual(response.status_code, 403)

    async def test_remote_client_cannot_import_local_session(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("192.0.2.1", 1234)),
            base_url="http://127.0.0.1:6006",
        ) as client:
            response = await client.post("/v1/recordings/kiro-session/import", json=self.body)
        self.assertEqual(response.status_code, 403)

    async def test_client_cannot_select_transcript_path_or_supply_spans(self):
        for extra in ({"path": "C:/private"}, {"spans": []}):
            response = await self.client.post(
                "/v1/recordings/kiro-session/import", json={**self.body, **extra}
            )
            self.assertEqual(response.status_code, 422)

    async def test_invalid_session_id_is_rejected(self):
        response = await self.client.post(
            "/v1/recordings/kiro-session/import", json={"session_id": "../other"}
        )
        self.assertEqual(response.status_code, 422)

    async def test_only_server_parsed_spans_are_ingested_and_read_back(self):
        ident = str(uuid4())
        imported = SimpleNamespace(
            import_id=ident, requests=(object(),), expected_span_keys=frozenset({("aa", "bb")}),
            coverage={"logical_steps": 1}, gaps=(), through_record_id="last-record",
        )
        readback = SimpleNamespace(
            storage="verified", persisted_span_keys=imported.expected_span_keys,
            project_relay_id="Project:1", session_relay_id="Session:1",
        )
        with patch("phoenix.server.kiro_session_history.load_snapshot", return_value=SimpleNamespace(sha256="a" * 64)) as load, \
             patch("phoenix.server.kiro_session_history.build_import", return_value=imported), \
             patch("phoenix.server.api.routers.v1.traces._add_spans", new_callable=AsyncMock) as ingest, \
             patch("phoenix.server.recording_readback.settle_recording_spans", new_callable=AsyncMock, return_value=readback) as settle:
            response = await self.client.post(
                "/v1/recordings/kiro-session/import",
                json={**self.body, "through_turn_id": "turn-1"},
            )
        self.assertEqual(response.status_code, 200)
        receipt = response.json()
        self.assertEqual(receipt["state"], "imported")
        self.assertEqual(receipt["storage"], "verified")
        self.assertEqual(receipt["gaps"], [])
        load.assert_called_once_with(self.body["session_id"], through_turn_id="turn-1")
        self.assertIs(ingest.await_args.args[0], imported.requests[0])
        self.assertFalse(ingest.await_args.kwargs["recording_enabled"])
        self.assertEqual(settle.await_args.kwargs["project_name"], "kiro-session-history")

    async def test_large_import_gets_a_readback_deadline_that_scales_with_its_span_count(self):
        keys = frozenset((f"{i:016x}", f"{i:016x}") for i in range(2535))
        imported = SimpleNamespace(
            import_id=str(uuid4()), requests=(object(),), expected_span_keys=keys,
            coverage={"logical_steps": 1}, gaps=(), through_record_id="last-record",
        )
        readback = SimpleNamespace(
            storage="verified", persisted_span_keys=keys,
            project_relay_id="Project:1", session_relay_id="Session:1",
        )
        with patch("phoenix.server.kiro_session_history.load_snapshot", return_value=SimpleNamespace(sha256="a" * 64)), \
             patch("phoenix.server.kiro_session_history.build_import", return_value=imported), \
             patch("phoenix.server.api.routers.v1.traces._add_spans", new_callable=AsyncMock), \
             patch("phoenix.server.recording_readback.settle_recording_spans", new_callable=AsyncMock, return_value=readback) as settle:
            response = await self.client.post("/v1/recordings/kiro-session/import", json=self.body)
        self.assertEqual(response.status_code, 200)
        # Ingestion runs near 160 spans/s here: a fixed 5 s window verified only ~800 of 2535 spans.
        self.assertGreaterEqual(settle.await_args.kwargs["timeout_sec"], 20.0)
        self.assertLessEqual(settle.await_args.kwargs["timeout_sec"], 60.0)
    async def test_partial_storage_never_claims_complete_import(self):
        imported = SimpleNamespace(
            import_id=str(uuid4()), requests=(object(),), expected_span_keys=frozenset({("aa", "bb")}),
            coverage={}, gaps=(), through_record_id="last-record",
        )
        readback = SimpleNamespace(
            storage="partial", persisted_span_keys=frozenset(),
            project_relay_id=None, session_relay_id=None,
        )
        with patch("phoenix.server.kiro_session_history.load_snapshot", return_value=SimpleNamespace(sha256="a" * 64)), \
             patch("phoenix.server.kiro_session_history.build_import", return_value=imported), \
             patch("phoenix.server.api.routers.v1.traces._add_spans", new_callable=AsyncMock), \
             patch("phoenix.server.recording_readback.settle_recording_spans", new_callable=AsyncMock, return_value=readback):
            response = await self.client.post("/v1/recordings/kiro-session/import", json=self.body)
        receipt = response.json()
        self.assertEqual(receipt["state"], "incomplete")
        self.assertIn("storage_not_verified", receipt["gaps"])
        self.assertIsNone(receipt["timeline_url"])

    async def test_batch_failure_stays_incomplete_and_same_snapshot_retry_verifies_all_keys(self):
        from contextlib import contextmanager
        from unittest.mock import Mock

        held = []
        @contextmanager
        def importing():
            held.append(True)
            try:
                yield
            finally:
                held.pop()

        self.app.state.history_deletion_guard = SimpleNamespace(importing=importing, deleted=Mock(return_value=False))
        keys = frozenset({('aa', 'one'), ('aa', 'two')})
        batches = (object(), object())
        imported = SimpleNamespace(import_id=str(uuid4()), requests=batches, expected_span_keys=keys,
                                   coverage={'complete': True}, gaps=(), through_record_id='last')
        calls = []
        async def ingest(batch, *args, **kwargs):
            self.assertTrue(held)
            calls.append(batch)
            if len(calls) == 2:
                raise RuntimeError('fixture batch unavailable')

        partial = SimpleNamespace(storage='partial', persisted_span_keys=frozenset({('aa', 'one')}), project_relay_id=None, session_relay_id=None)
        complete = SimpleNamespace(storage='verified', persisted_span_keys=keys, project_relay_id='Project:1', session_relay_id='Session:1')
        with patch('phoenix.server.kiro_session_history.load_snapshot', return_value=SimpleNamespace(sha256='a' * 64)), \
             patch('phoenix.server.kiro_session_history.build_import', return_value=imported), \
             patch('phoenix.server.api.routers.v1.traces._add_spans', side_effect=ingest), \
             patch('phoenix.server.recording_readback.settle_recording_spans', new_callable=AsyncMock, side_effect=[partial, complete]) as settle:
            first = (await self.client.post('/v1/recordings/kiro-session/import', json=self.body)).json()
            self.assertEqual(first['state'], 'incomplete')
            self.assertIn('storage_enqueue_failed', first['gaps'])
            self.assertEqual(first['expected_spans'], 2)
            self.assertEqual(first['persisted_spans'], 1)
            retry = (await self.client.post('/v1/recordings/kiro-session/import', json=self.body)).json()
        self.assertEqual(retry['import_id'], first['import_id'])
        self.assertEqual(retry['state'], 'imported')
        self.assertEqual(retry['persisted_spans'], 2)
        self.assertEqual(calls, [batches[0], batches[1], batches[0], batches[1]])
        self.assertTrue(all(call.kwargs['expected_span_keys'] == keys for call in settle.await_args_list))
        self.assertEqual(held, [])

    async def test_deleted_v5_snapshot_cannot_reappear_as_v6_but_new_source_hash_can_import(self):
        from uuid import NAMESPACE_URL, uuid5
        from phoenix.server.history_deletion import HistoryDeletionGuard

        project = 'kiro-session-history'
        old_hash, new_hash = 'a' * 64, 'b' * 64
        session = self.body['session_id']
        v5_id = str(uuid5(NAMESPACE_URL, 'kiro-session-history:v5:' + session + ':' + old_hash))
        current_id = str(uuid5(NAMESPACE_URL, 'kiro-session-history:v6:' + session + ':' + old_hash))
        new_id = str(uuid5(NAMESPACE_URL, 'kiro-session-history:v6:' + session + ':' + new_hash))
        gate = self.app.state.recording_gate
        gate.mark_history_deleted(project, v5_id)
        self.app.state.history_deletion_guard = HistoryDeletionGuard(gate, asyncio.Lock())
        keys = frozenset({('aa', 'one')})
        imported = SimpleNamespace(import_id=current_id, requests=(object(),), expected_span_keys=keys,
                                   coverage={'complete': True}, gaps=(), through_record_id='last')
        readback = SimpleNamespace(storage='verified', persisted_span_keys=keys,
                                   project_relay_id='Project:1', session_relay_id='Session:1')
        with patch('phoenix.server.kiro_session_history.load_snapshot', return_value=SimpleNamespace(sha256=old_hash)) as load, \
             patch('phoenix.server.kiro_session_history.build_import', return_value=imported), \
             patch('phoenix.server.api.routers.v1.traces._add_spans', new_callable=AsyncMock) as ingest, \
             patch('phoenix.server.recording_readback.settle_recording_spans', new_callable=AsyncMock, return_value=readback) as settle:
            blocked = await self.client.post('/v1/recordings/kiro-session/import', json=self.body)
            self.assertEqual(blocked.status_code, 409)
            self.assertIn('permanently deleted', blocked.json()['detail'])
            ingest.assert_not_awaited()
            settle.assert_not_awaited()
            self.assertTrue(gate.history_deleted(project, v5_id))
            self.assertFalse(gate.history_deleted(project, current_id))
            load.return_value = SimpleNamespace(sha256=new_hash)
            imported.import_id = new_id
            fresh = await self.client.post('/v1/recordings/kiro-session/import', json=self.body)
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(fresh.json()['state'], 'imported')
        self.assertEqual(fresh.json()['import_id'], new_id)
        self.assertTrue(gate.history_deleted(project, v5_id))
        ingest.assert_awaited_once()

    async def test_current_schema_snapshot_tombstone_still_blocks_import(self):
        from uuid import NAMESPACE_URL, uuid5
        from phoenix.server.history_deletion import HistoryDeletionGuard

        digest = 'c' * 64
        current_id = str(uuid5(NAMESPACE_URL, 'kiro-session-history:v6:' + self.body['session_id'] + ':' + digest))
        gate = self.app.state.recording_gate
        gate.mark_history_deleted('kiro-session-history', current_id)
        self.app.state.history_deletion_guard = HistoryDeletionGuard(gate, asyncio.Lock())
        imported = SimpleNamespace(import_id=current_id)
        with patch('phoenix.server.kiro_session_history.load_snapshot', return_value=SimpleNamespace(sha256=digest)), \
             patch('phoenix.server.kiro_session_history.build_import', return_value=imported), \
             patch('phoenix.server.api.routers.v1.traces._add_spans', new_callable=AsyncMock) as ingest:
            response = await self.client.post('/v1/recordings/kiro-session/import', json=self.body)
        self.assertEqual(response.status_code, 409)
        ingest.assert_not_awaited()

    async def test_queue_handoff_returns_before_source_turn_finishes(self):
        finished = asyncio.Event()
        receipt = {"state": "imported", "storage": "verified", "gaps": [],
                   "coverage": {"complete": True}, "import_id": str(uuid4())}

        async def import_after_turn(body, request):
            await finished.wait()
            return receipt

        body = {**self.body, "through_turn_id": "turn-1"}
        with patch("phoenix.server.api.routers.v1.recordings.import_kiro_session", side_effect=import_after_turn):
            response = await asyncio.wait_for(
                self.client.post("/v1/recordings/kiro-session/queue", json=body), timeout=1,
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn(response.json()["state"], ("queued", "running"))
            finished.set()
            for _ in range(20):
                status = await self.client.post("/v1/recordings/kiro-session/queue/status", json=body)
                if status.json().get("state") == "completed":
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(status.json()["receipt"], receipt)

    async def test_queue_requires_explicit_turn_boundary(self):
        response = await self.client.post("/v1/recordings/kiro-session/queue", json=self.body)
        self.assertEqual(response.status_code, 422)

    async def test_browser_cannot_queue_local_import(self):
        response = await self.client.post(
            "/v1/recordings/kiro-session/queue", json={**self.body, "through_turn_id": "turn-1"},
            headers={"origin": "http://untrusted.example"},
        )
        self.assertEqual(response.status_code, 403)
