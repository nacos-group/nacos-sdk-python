import asyncio

import grpc

from v2.nacos.common.nacos_exception import NacosException, CLIENT_DISCONNECT
from v2.nacos.transport.connection import Connection
from v2.nacos.transport.grpc_util import GrpcUtils
from v2.nacos.transport.grpcauto.nacos_grpc_service_pb2 import Payload
from v2.nacos.transport.grpcauto.nacos_grpc_service_pb2_grpc import RequestStub, BiRequestStreamStub
from v2.nacos.transport.model.rpc_request import Request
from v2.nacos.transport.model.rpc_response import Response


class GrpcConnection(Connection):
    def __init__(self, server_info, connection_id, channel, client: RequestStub, bi_stream_client: BiRequestStreamStub):
        super().__init__(connection_id=connection_id, server_info=server_info)
        self.channel = channel
        self.client = client
        self.bi_stream_client = bi_stream_client
        self.queue = asyncio.Queue()
        self._sender_closed = False
        self._stop_sentinel = object()

    async def request(self, request: Request, timeout_millis) -> Response:
        payload = GrpcUtils.convert_request_to_payload(request)
        try:
            response_payload = await self.client.request(payload, timeout=timeout_millis / 1000.0)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None:
                cancelling = getattr(current_task, 'cancelling', None)
                if callable(cancelling) and cancelling() > 0:
                    raise
            raise NacosException(CLIENT_DISCONNECT, 'in-flight rpc cancelled by connection close') from None
        return GrpcUtils.parse(response_payload)

    def set_channel(self, channel: grpc.Channel) -> None:
        self.channel = channel

    def _stop_sender(self) -> None:
        if self._sender_closed:
            return
        # Mark closed first so queued payloads cannot precede the wake-up signal.
        self._sender_closed = True
        self.queue.put_nowait(self._stop_sentinel)

    async def close(self) -> None:
        self._stop_sender()
        if self.channel:
            await self.channel.close()

    async def send_bi_request(self, payload: Payload) -> None:
        if self._sender_closed:
            raise EOFError("gRPC request stream is closed")
        await self.queue.put(payload)

    async def request_payloads(self):
        while not self._sender_closed:
            try:
                payload = await self.queue.get()
                if self._sender_closed or payload is self._stop_sentinel:
                    return
                yield payload
            except NacosException:
                pass

    def bi_stream_send(self):
        call = self.bi_stream_client.requestBiStream(self.request_payloads())
        # A remote abort or EOF can finish the RPC while the sender waits on queue.get().
        call.add_done_callback(lambda _: self._stop_sender())
        return call
