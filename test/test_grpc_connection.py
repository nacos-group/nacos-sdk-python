import asyncio
import gc
import unittest

import grpc

from v2.nacos.transport.grpc_connection import GrpcConnection
from v2.nacos.transport.grpcauto import nacos_grpc_service_pb2_grpc as pb
from v2.nacos.transport.grpcauto.nacos_grpc_service_pb2 import Payload


class Peer(pb.BiRequestStreamServicer):
    def __init__(self):
        self.received = asyncio.Queue()

    async def requestBiStream(self, requests, context):
        payload = await anext(requests)
        self.received.put_nowait(payload)
        if payload.body.value == b"abort":
            await context.abort(grpc.StatusCode.UNAVAILABLE, "test disconnect")
        elif payload.body.value == b"wait":
            await anext(requests, None)


class TrackedConnection(GrpcConnection):
    async def request_payloads(self):
        # Observe the actual consumer without touching grpcio internals.
        self.sender = asyncio.current_task()
        async for payload in super().request_payloads():
            yield payload


class TestGrpcConnection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peer = Peer()
        server = grpc.aio.server()
        pb.add_BiRequestStreamServicer_to_server(self.peer, server)
        self.port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        self.addAsyncCleanup(server.stop, 0)

    def connection(self):
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{self.port}")
        return TrackedConnection(None, "test", channel, pb.RequestStub(channel),
                                 pb.BiRequestStreamStub(channel))

    async def exercise_stream(self, mode):
        conn = self.connection()
        try:
            call = conn.bi_stream_send()
            payload = Payload()
            payload.body.value = mode
            await conn.send_bi_request(payload)
            self.assertEqual(await asyncio.wait_for(self.peer.received.get(), 3), payload)
            if mode == b"abort":
                with self.assertRaises(grpc.aio.AioRpcError) as error:
                    await asyncio.wait_for(call.read(), 3)
                self.assertEqual(error.exception.code(), grpc.StatusCode.UNAVAILABLE)
            elif mode == b"eof":
                self.assertIs(await asyncio.wait_for(call.read(), 3), grpc.aio.EOF)
            else:
                await conn.close()
            # asyncio.wait does not cancel a stuck sender on timeout.
            _, pending = await asyncio.wait({conn.sender}, timeout=2)
            self.assertFalse(pending)
        finally:
            await conn.close()

    async def test_abort_and_replacement_streams(self):
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        errors = []
        loop.set_exception_handler(lambda _, ctx: errors.append(ctx["message"]))
        try:
            for _ in range(3):
                await self.exercise_stream(b"abort")
                await asyncio.sleep(0)
                gc.collect()
                self.assertEqual(errors, [])
        finally:
            loop.set_exception_handler(previous)

    async def test_normal_eof(self):
        await self.exercise_stream(b"eof")

    async def test_local_shutdown(self):
        await self.exercise_stream(b"wait")

    async def test_close_discards_queued_payloads(self):
        conn = self.connection()
        iterator = conn.request_payloads()
        waiting = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        await conn.send_bi_request(Payload())
        await conn.close()
        await conn.close()
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(waiting, 2)
        with self.assertRaises(EOFError):
            await conn.send_bi_request(Payload())
