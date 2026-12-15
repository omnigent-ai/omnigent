"""permessage-deflate for the runner and host tunnel clients: large messages go out raw.

Runners and hosts dial their tunnel with ``websockets.connect``, which offers
permessage-deflate by default, and every server accepts it. websockets then
compresses each whole outgoing message inside ``send``, on the client's event
loop. Runner replies often carry file content as base64 in JSON: a Files-panel
read of an image or archive is one message of up to ~14 MB, and a download is a
run of ~90 KB chunks. Deflating base64 at zlib's default level costs about
100 ms per MB and saves almost nothing, so one 8 MB read froze the runner's loop
for about a second, stalling that session's streamed reply, its event posts and
every other request it was serving.

A message larger than :data:`TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES` is sent
uncompressed (RSV1 clear), which RFC 7692 allows on a connection that negotiated
compression. The server's websockets decoder passes such a message through
without touching its inflate window, so no server change or capability is
needed. Smaller messages, nearly all of the tunnel's traffic, stay compressed.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from websockets import frames
from websockets.extensions.base import ClientExtensionFactory, Extension
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.typing import ExtensionParameter

# Compressing this much at zlib's default level costs the loop at most a few ms.
TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES: Final[int] = 64 * 1024


class LargeMessagesUncompressedDeflate(PerMessageDeflate):
    """permessage-deflate that sends messages above a size uncompressed."""

    def __init__(self, base: PerMessageDeflate, max_compressed_bytes: int) -> None:
        super().__init__(
            base.remote_no_context_takeover,
            base.local_no_context_takeover,
            base.remote_max_window_bits,
            base.local_max_window_bits,
            base.compress_settings,
        )
        self._max_compressed_bytes = max_compressed_bytes
        # Whether the message being sent went out uncompressed, so its
        # continuation frames do too.
        self._sending_uncompressed = False

    def encode(self, frame: frames.Frame) -> frames.Frame:
        """Compress *frame* unless it belongs to a message too large to compress on the loop.

        :param frame: An outgoing frame.
        :returns: The frame to write: compressed with RSV1 set on a message's first
            frame, or *frame* unchanged for control frames and large messages.
        """
        if frame.opcode in frames.CTRL_OPCODES:
            return frame
        if frame.opcode is not frames.OP_CONT:
            self._sending_uncompressed = len(frame.data) > self._max_compressed_bytes
        if self._sending_uncompressed:
            # The encoder never sees this message, and the peer's decoder skips a
            # message without RSV1, so both keep the same LZ77 window.
            return frame
        return super().encode(frame)


class _TunnelClientDeflateFactory(ClientPerMessageDeflateFactory):
    """websockets' default client permessage-deflate offer, sending large messages raw."""

    def process_response_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> PerMessageDeflate:
        """Negotiate as websockets does, then cap the size of the messages it compresses.

        :param params: The server's accepted permessage-deflate parameters.
        :param accepted_extensions: Extensions already accepted for this handshake.
        :returns: The connection's extension.
        """
        extension = super().process_response_params(params, accepted_extensions)
        return LargeMessagesUncompressedDeflate(extension, TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES)


def tunnel_client_extensions() -> list[ClientExtensionFactory]:
    """Extensions for a runner or host tunnel's ``websockets.connect(extensions=...)``.

    The same offer ``websockets.connect`` makes by default (its ``compression``
    argument then adds nothing, since permessage-deflate is already present),
    except that messages above :data:`TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES`
    go out uncompressed.

    :returns: A fresh list holding the tunnel's permessage-deflate factory.
    """
    return [_TunnelClientDeflateFactory(compress_settings={"memLevel": 5})]
