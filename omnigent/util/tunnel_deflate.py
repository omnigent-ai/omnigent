"""permessage-deflate for runner and host tunnel clients: incompressible large messages go raw.

Runners and hosts dial their tunnel with ``websockets.connect``, which offers
permessage-deflate by default, and every server accepts it. websockets then
compresses each whole outgoing message inside ``send``, on the client's event
loop. Runner replies often carry file content as base64 in JSON: a Files-panel
read of an image or archive is one message of up to ~14 MB, and a download is a
run of ~90 KB chunks. Deflating base64 at zlib's default level costs 70-100 ms
per MB and saves only about a fifth of it (deflate's Huffman stage can't do
better than 6 bits of entropy per character), so one 8 MB read froze the
runner's loop for about a second, stalling that session's streamed reply, its
event posts and every other request it was serving.

Large text is the opposite case: source files, conversation history and file
listings deflate to 7-25% of their size at 3-35 ms per MB, which matters when
the tunnel crosses a real network. So a message larger than
:data:`TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES` is first probed: a few small
samples spread across it are deflated at level 1 (well under a millisecond). If
they don't shrink below :data:`TUNNEL_CLIENT_DEFLATE_MAX_PROBE_RATIO`, the
message is sent uncompressed (RSV1 clear), which RFC 7692 allows on a connection
that negotiated compression. The server's websockets decoder passes such a
message through without touching its inflate window, so no server change or
capability is needed. Every other message, nearly all of the tunnel's traffic,
is compressed as before.
"""

from __future__ import annotations

import zlib
from collections.abc import Sequence
from typing import Final

from websockets import frames
from websockets.extensions.base import ClientExtensionFactory, Extension
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.typing import ExtensionParameter

# Messages up to this size are always compressed: at most a few ms of loop time.
TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES: Final[int] = 64 * 1024
# A larger message goes out raw when its samples deflate (at level 1) to more than this
# fraction of their size. Base64 of binary data probes at ~0.76; source code, JSON
# history and listings at 0.1-0.35.
TUNNEL_CLIENT_DEFLATE_MAX_PROBE_RATIO: Final[float] = 0.6
_PROBE_SAMPLE_BYTES: Final[int] = 4096
_PROBE_POSITIONS: Final[tuple[float, ...]] = (0.25, 0.5, 0.75)


def looks_incompressible(data: bytes | bytearray | memoryview) -> bool:
    """Whether *data* is large and deflate would barely shrink it, judged from samples.

    :param data: An outgoing message's payload.
    :returns: True when *data* is above :data:`TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES`
        and samples spread across it deflate at level 1 to more than
        :data:`TUNNEL_CLIENT_DEFLATE_MAX_PROBE_RATIO` of their size.
    """
    size = len(data)
    if size <= TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES:
        return False
    view = memoryview(data)
    sample = b"".join(
        view[int(size * at) : int(size * at) + _PROBE_SAMPLE_BYTES] for at in _PROBE_POSITIONS
    )
    return len(zlib.compress(sample, 1)) > len(sample) * TUNNEL_CLIENT_DEFLATE_MAX_PROBE_RATIO


class IncompressibleMessagesRawDeflate(PerMessageDeflate):
    """permessage-deflate that sends large, incompressible messages uncompressed."""

    def __init__(self, base: PerMessageDeflate) -> None:
        super().__init__(
            base.remote_no_context_takeover,
            base.local_no_context_takeover,
            base.remote_max_window_bits,
            base.local_max_window_bits,
            base.compress_settings,
        )
        # Whether the message being sent went out uncompressed, so its
        # continuation frames do too.
        self._sending_uncompressed = False

    def encode(self, frame: frames.Frame) -> frames.Frame:
        """Compress *frame* unless its message is large and wouldn't compress.

        :param frame: An outgoing frame.
        :returns: The frame to write: compressed with RSV1 set on a message's first
            frame, or *frame* unchanged for control frames and messages that
            :func:`looks_incompressible`.
        """
        if frame.opcode in frames.CTRL_OPCODES:
            return frame
        if frame.opcode is not frames.OP_CONT:
            self._sending_uncompressed = looks_incompressible(frame.data)
        if self._sending_uncompressed:
            # The encoder never sees this message, and the peer's decoder skips a
            # message without RSV1, so both keep the same LZ77 window.
            return frame
        return super().encode(frame)


class _TunnelClientDeflateFactory(ClientPerMessageDeflateFactory):
    """websockets' default client permessage-deflate offer, sending incompressible messages raw."""

    def process_response_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> PerMessageDeflate:
        """Negotiate as websockets does, then skip compressing incompressible messages.

        :param params: The server's accepted permessage-deflate parameters.
        :param accepted_extensions: Extensions already accepted for this handshake.
        :returns: The connection's extension.
        """
        extension = super().process_response_params(params, accepted_extensions)
        return IncompressibleMessagesRawDeflate(extension)


def tunnel_client_extensions() -> list[ClientExtensionFactory]:
    """Extensions for a runner or host tunnel's ``websockets.connect(extensions=...)``.

    The same offer ``websockets.connect`` makes by default (its ``compression``
    argument then adds nothing, since permessage-deflate is already present),
    except that large messages deflate would barely shrink (base64 file
    content) go out uncompressed; see :func:`looks_incompressible`.

    :returns: A fresh list holding the tunnel's permessage-deflate factory.
    """
    return [_TunnelClientDeflateFactory(compress_settings={"memLevel": 5})]
