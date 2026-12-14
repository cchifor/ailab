"""Fault helpers shared by the rehearsal and its unit test."""


def flip_last_bit(data):
    """`data` with the low bit of its last byte flipped: ALWAYS a different byte string. (Setting the last byte to zero is a
    no-op whenever that byte already is zero, about one run in 256, because age ciphertext is random.)"""
    if not data:
        raise ValueError("nothing to corrupt")
    return data[:-1] + bytes([data[-1] ^ 1])
