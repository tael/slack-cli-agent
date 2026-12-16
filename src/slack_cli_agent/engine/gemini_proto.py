"""Protobuf field readers for the Antigravity CLI conversation store."""

from __future__ import annotations

#: step_type values seen in real conversation DBs. The format is internal to
#: the Antigravity CLI and undocumented, so an unknown value is kept as a
#: plain assistant turn rather than dropped.
GEMINI_USER_STEP = 14
GEMINI_MODEL_STEP = 15
GEMINI_TOOL_STEP = 132

#: protobuf caps a varint at 64 bits, which is 10 bytes. Anything longer is
#: corrupt, and without the cap a garbled run reads as an absurd number
#: instead of failing.
MAX_VARINT_BYTES = 10


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    for read in range(MAX_VARINT_BYTES):
        if pos >= len(data):
            break
        byte = data[pos]
        # The tenth byte carries the top bit of a 64-bit value, so anything
        # above 0x01 there overflows — length alone doesn't bound it.
        if read == MAX_VARINT_BYTES - 1 and byte > 0x01:
            break
        value |= (byte & 0x7F) << shift
        pos += 1
        if not byte & 0x80:
            return value, pos
        shift += 7
    raise ValueError("varint 이 끝나지 않았다")


def _as_signed64(value: int) -> int:
    """protobuf writes a negative int64 as its two's-complement varint."""
    return value - (1 << 64) if value >= 1 << 63 else value


def _gemini_step_ts(metadata: bytes | None) -> float | None:
    """Reads the protobuf Timestamp field 1 of metadata.

    Found by field number rather than by position: protobuf does not
    promise an order, so reading the head byte would drop every row the
    day the CLI adds a field before this one. Only the seconds are taken
    — the rest of metadata is the tool payload and an opaque blob, and
    reverse-engineering those adds a second thing to break per CLI update
    for no extra signal.

    Seconds and nanos are both read: truncating to whole seconds pushed
    every step onto a second boundary, and the gaps then summed past the total
    span.
    """
    if not metadata:
        return None
    inner = _proto_field(metadata, 1)
    if not inner:
        return None
    try:
        seconds = _proto_varint_field(inner, 1)
        nanos = _proto_varint_field(inner, 2)
    except ValueError:
        return None
    # `is None` rather than falsy: epoch 0 is a real time, and dropping it
    # would silently lose a whole session.
    if seconds is None:
        return None
    return float(_as_signed64(seconds)) + (_as_signed64(nanos) / 1e9 if nanos is not None else 0.0)


def _proto_field(data: bytes, field: int) -> bytes | None:
    """The first length-delimited field with that number, or None.

    A declared length past the end of the buffer means the value is
    truncated; returning what is there would pass a cut-off value off as
    whole. Groups (wire types 3 and 4) are deprecated and the CLI does not
    use them — meeting one stops the scan rather than guessing its extent.
    """
    pos = 0
    while pos < len(data):
        try:
            tag, pos = _read_varint(data, pos)
        except ValueError:
            return None
        wire = tag & 0x07
        if wire == 2:
            try:
                length, pos = _read_varint(data, pos)
            except ValueError:
                return None
            if pos + length > len(data):
                return None
            chunk = data[pos : pos + length]
            if tag >> 3 == field:
                return chunk
            pos += length
        elif wire == 0:
            try:
                _, pos = _read_varint(data, pos)
            except ValueError:
                return None
        elif wire == 5:
            pos += 4
        elif wire == 1:
            pos += 8
        else:
            return None
    return None


def _proto_varint_field(data: bytes, field: int) -> int | None:
    """The first varint field with that number. Raises on a corrupt varint."""
    pos = 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        wire = tag & 0x07
        if wire == 0:
            value, pos = _read_varint(data, pos)
            if tag >> 3 == field:
                return value
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            if pos + length > len(data):
                return None
            pos += length
        elif wire == 5:
            pos += 4
        elif wire == 1:
            pos += 8
        else:
            return None
    return None


#: step_payload nests the tool call as field 5 -> field 4, and the name is
#: field 2 of that (field 1 is the call id). There is no published schema to
#: check this against.
GEMINI_TOOL_PATH = (5, 4, 2)


def _gemini_tool_brief(payload: bytes | None) -> str:
    if not payload:
        return ""
    data: bytes | None = payload
    for field in GEMINI_TOOL_PATH:
        if data is None:
            return ""
        data = _proto_field(data, field)
    if data is None:
        return ""
    try:
        return data.decode()
    except UnicodeDecodeError:
        return ""
