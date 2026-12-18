"""Conservative H.264 level signalling for WebRTC decoders."""


class _Bits:
    def __init__(self, data: bytes):
        self.bits = "".join(f"{byte:08b}" for byte in data)

    def read(self, size: int) -> int:
        if len(self.bits) < size:
            raise ValueError("Truncated SPS")
        value = int(self.bits[:size], 2)
        self.bits = self.bits[size:]
        return value

    def ue(self) -> int:
        """Read an unsigned Exp-Golomb code."""
        zeros = self.bits.index("1")
        if zeros > 31:
            raise ValueError("Invalid SPS code")
        return self.read(2 * zeros + 1) - 1


def _compatible_vui(bits: _Bits) -> bool:
    if bits.read(1) and bits.read(8) == 255:  # Extended aspect ratio
        bits.read(32)
    if bits.read(1):
        bits.read(1)  # Overscan
    if bits.read(1):
        bits.read(4)  # Video format and full range
        if bits.read(1):
            bits.read(24)  # Colour description
    if bits.read(1):
        bits.ue()
        bits.ue()
    if not bits.read(1):
        return False
    tick, scale = bits.read(32), bits.read(32)
    # Tuya VFR 720p cameras set fixed_frame_rate_flag=0 while advertising a
    # nominal <=30 fps timebase and VCL HRD bounds well within Level 3.1.
    bits.read(1)  # fixed_frame_rate_flag
    if not tick or not 0 < scale <= 60 * tick:
        return False

    # Only handle a single VCL HRD schedule, with no separate NAL HRD.
    if bits.read(1) or not bits.read(1) or bits.ue() != 0:
        return False
    rate_scale, size_scale = bits.read(4), bits.read(4)
    rate = (bits.ue() + 1) << (6 + rate_scale)
    size = (bits.ue() + 1) << (4 + size_scale)
    bits.read(23)  # CBR, four delay lengths, low delay and picture structure
    if bits.read(1):  # Unhandled bitstream restrictions
        return False
    return rate <= 14_000_000 and size <= 14_000_000 and bits.bits in {"1" + "0" * n for n in range(8)}


def _compatible_sps(bits: _Bits) -> bool:
    if bits.ue() > 31 or bits.ue() > 12:  # SPS id and frame number length
        return False
    order = bits.ue()
    if order == 0:
        if bits.ue() > 12:
            return False
    elif order != 2:
        return False
    if bits.ue() > 5 or bits.read(1):  # Reference frames and frame number gaps
        return False
    if (bits.ue(), bits.ue()) != (79, 44):  # 80 x 45 macroblocks, 720p
        return False
    if not bits.read(1) or not bits.read(1):  # frame_mbs_only_flag and direct_8x8_inference_flag (required for 3.1)
        return False
    return not bits.read(1) and bool(bits.read(1)) and _compatible_vui(bits)


def normalize_sps(nal: bytes) -> bytes:
    """Lower overstated Main 5.1 to 3.1 only for supported 720p SPS layouts."""
    if not 4 < len(nal) <= 256 or nal[0] not in (39, 71, 103) or nal[1:4] != b"\x4d\x00\x33":
        return nal
    try:
        if _compatible_sps(_Bits(nal[4:].replace(b"\x00\x00\x03", b"\x00\x00"))):
            return nal[:3] + b"\x1f" + nal[4:]
    except ValueError:
        pass  # Preserve incomplete or unsupported parameter sets verbatim.
    return nal
