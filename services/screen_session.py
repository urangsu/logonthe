"""Read console-session state without credentials or changing security settings."""
import ctypes
from functools import lru_cache
import plistlib
import sys


def classify_session(session):
    if not isinstance(session, dict):
        return "screen_session_unavailable"
    if session.get("CGSSessionScreenIsLocked") is True or session.get("kCGSSessionScreenIsLocked") is True:
        return "screen_locked"
    if session.get("kCGSSessionOnConsoleKey", session.get("kCGSessionOnConsoleKey")) is True:
        return None
    return "screen_session_unavailable"


@lru_cache(maxsize=1)
def _libraries():
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
    cg.CGSessionCopyCurrentDictionary.argtypes = []
    cf.CFPropertyListCreateData.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long, ctypes.c_ulong, ctypes.c_void_p]
    cf.CFPropertyListCreateData.restype = ctypes.c_void_p
    cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
    cf.CFDataGetLength.restype = ctypes.c_long
    cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    cf.CFDataGetBytePtr.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    return cg, cf


def screen_block_reason():
    if sys.platform != "darwin":
        return None
    session = data = None
    try:
        cg, cf = _libraries()
        session = cg.CGSessionCopyCurrentDictionary()
        if not session:
            return "screen_session_unavailable"
        data = cf.CFPropertyListCreateData(None, session, 100, 0, None)
        if not data:
            return "screen_session_unavailable"
        raw = ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))
        return classify_session(plistlib.loads(raw))
    except Exception:
        return "screen_session_unavailable"
    finally:
        if data:
            cf.CFRelease(data)
        if session:
            cf.CFRelease(session)
