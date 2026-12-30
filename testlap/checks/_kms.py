"""Pre-login dock exercise. Read back kernel scanout state, not a claim about visible pixels."""
from contextlib import contextmanager
import ctypes as C
from dataclasses import dataclass
import errno
import mmap
import os
from pathlib import Path
import re
import time


class _Unavailable(Exception):
    """Not enough evidence, or unsafe to take over these outputs."""


class _Failed(Exception):
    """An advertised modeset failed, or the kernel did not keep the requested state."""


# xf86drmMode.h. Only the prefixes we read are needed for libdrm-owned objects.
_U = C.c_uint32
_P = C.POINTER


class _Resources(C.Structure):
    _fields_ = [("count_fbs", C.c_int), ("fbs", _P(_U)), ("count_crtcs", C.c_int), ("crtcs", _P(_U)),
                ("count_connectors", C.c_int), ("connectors", _P(_U))]


class _Mode(C.Structure):
    _fields_ = [("clock", _U), ("hdisplay", C.c_uint16), ("horizontal", C.c_uint16 * 4),
                ("vdisplay", C.c_uint16), ("vertical", C.c_uint16 * 4), ("vrefresh", _U),
                ("flags", _U), ("type", _U), ("name", C.c_char * 32)]

    def timing(self):
        return (self.clock, self.hdisplay, *self.horizontal, self.vdisplay, *self.vertical, self.flags)

    def label(self):
        return f"{self.hdisplay}x{self.vdisplay}@{self.vrefresh} ({self.clock} kHz)"


class _Properties(C.Structure):
    _fields_ = [("count_props", _U), ("props", _P(_U)), ("prop_values", _P(C.c_uint64))]


class _Property(C.Structure):
    _fields_ = [("id", _U), ("flags", _U), ("name", C.c_char * 32)]


class _Connector(C.Structure):
    _fields_ = [("id", _U), ("encoder", _U), ("type", _U), ("number", _U), ("connection", C.c_int),
                ("mm_width", _U), ("mm_height", _U), ("subpixel", C.c_int),
                ("count_modes", C.c_int), ("modes", _P(_Mode)), *_Properties._fields_,
                ("count_encoders", C.c_int), ("encoders", _P(_U))]


class _Crtc(C.Structure):
    _fields_ = [("id", _U), ("fb", _U), ("x", _U), ("y", _U), ("width", _U), ("height", _U),
                ("valid", C.c_int), ("mode", _Mode)]


@dataclass
class _Port:
    id: int
    name: str
    crtc: int
    connected: bool
    link: int | None
    mask: int = 0
    preferred: _Mode | None = None


@dataclass
class _Scanout:
    active: bool
    fb: int
    mode: _Mode | None


def _check(rc):
    # libdrm functions return either -errno or -1 with errno set by ioctl.
    if rc < 0:
        code = C.get_errno() if rc == -1 else -rc
        raise OSError(code, os.strerror(code))


class _Drm:
    def __init__(self, fd):
        self.fd = fd
        lib = self.lib = C.CDLL("libdrm.so.2", use_errno=True)
        # Opening a primary node grants master only if it is free. Never call drmSetMaster.
        if lib.drmIsMaster(fd) != 1:
            raise _Unavailable("Another client owns the display device.")
        # Expose CRTC_ID and ACTIVE for readback. Use synchronous SETCRTC on this atomic driver.
        _check(lib.drmSetClientCap(fd, C.c_uint64(3), C.c_uint64(1)))  # DRM_CLIENT_CAP_ATOMIC
        lib.drmModeGetResources.restype = _P(_Resources)
        lib.drmModeGetConnectorCurrent.restype = _P(_Connector)
        lib.drmModeGetProperty.restype = _P(_Property)
        lib.drmModeObjectGetProperties.restype = _P(_Properties)
        lib.drmModeGetCrtc.restype = _P(_Crtc)
        lib.drmModeConnectorGetPossibleCrtcs.restype = _U
        lib.drmModeCreateDumbBuffer.argtypes = [C.c_int, _U, _U, _U, _U, _P(_U), _P(_U), _P(C.c_uint64)]
        lib.drmModeMapDumbBuffer.argtypes = [C.c_int, _U, _P(C.c_uint64)]
        lib.drmModeAddFB.argtypes = [C.c_int, _U, _U, C.c_uint8, C.c_uint8, _U, _U, _P(_U)]
        lib.drmModeSetCrtc.argtypes = [C.c_int, _U, _U, _U, _U, _P(_U), C.c_int, _P(_Mode)]
        self.names = {}
        with self._get(lib.drmModeGetResources, lib.drmModeFreeResources) as res:
            if not res.count_crtcs or not res.count_connectors:
                raise _Unavailable("This card has no display resources.")
            self.crtcs = res.crtcs[:res.count_crtcs]
            self.connectors = res.connectors[:res.count_connectors]

    @contextmanager
    def _get(self, get, free, *args):
        ptr = get(self.fd, *args)
        if not ptr:
            raise _Unavailable(f"Could not read KMS state ({get.__name__}).")
        try:
            yield ptr.contents
        finally:
            free(ptr)

    def _properties(self, obj):
        values = {}
        for i in range(obj.count_props):
            prop = obj.props[i]
            if prop not in self.names:
                with self._get(self.lib.drmModeGetProperty, self.lib.drmModeFreeProperty, prop) as item:
                    self.names[prop] = item.name
            values[self.names[prop]] = obj.prop_values[i]
        return values

    def port(self, oid):
        lib = self.lib
        # GetConnectorCurrent does not force a new probe or retrain the link being measured.
        with self._get(lib.drmModeGetConnectorCurrent, lib.drmModeFreeConnector, oid) as c:
            props = self._properties(c)
            if b"CRTC_ID" not in props:
                raise _Unavailable("Missing connector CRTC assignment.")
            name = f"DP-{c.number}" if c.type == 10 else ""  # DRM_MODE_CONNECTOR_DisplayPort
            port = _Port(oid, name, props[b"CRTC_ID"], c.connection == 1, props.get(b"link-status"))
            if name and port.connected:
                port.mask = lib.drmModeConnectorGetPossibleCrtcs(self.fd, C.byref(c))
                for i in range(c.count_modes):
                    if c.modes[i].type & (1 << 3):  # DRM_MODE_TYPE_PREFERRED
                        port.preferred = _Mode.from_buffer_copy(c.modes[i])
                        break
            return port

    def scanout(self, crtc):
        lib = self.lib
        with self._get(lib.drmModeObjectGetProperties, lib.drmModeFreeObjectProperties,
                       crtc, _U(0xCCCCCCCC)) as obj:  # DRM_MODE_OBJECT_CRTC
            active = self._properties(obj).get(b"ACTIVE")
        if active is None:
            raise _Unavailable("Missing CRTC ACTIVE property.")
        with self._get(lib.drmModeGetCrtc, lib.drmModeFreeCrtc, crtc) as state:
            return _Scanout(bool(active), state.fb, _Mode.from_buffer_copy(state.mode) if state.valid else None)

    def framebuffer(self, mode, gray):
        handle, pitch, fb = _U(), _U(), _U()
        size, offset = C.c_uint64(), C.c_uint64()
        width, height = mode.hdisplay, mode.vdisplay
        # Sink data selects the mode. Bound the amount of pinned memory per display.
        if width * height * 4 > 128 * 1024 * 1024:
            raise _Unavailable("The preferred mode exceeds the probe's framebuffer limit.")
        _check(self.lib.drmModeCreateDumbBuffer(self.fd, width, height, 32, 0, C.byref(handle),
                                                C.byref(pitch), C.byref(size)))
        _check(self.lib.drmModeMapDumbBuffer(self.fd, handle, C.byref(offset)))
        with mmap.mmap(self.fd, size.value, offset=offset.value) as pixels:
            C.memset(C.addressof(C.c_char.from_buffer(pixels)), gray, size.value)
        _check(self.lib.drmModeAddFB(self.fd, width, height, 24, 32, pitch, handle, C.byref(fb)))
        return fb.value

    def set_crtc(self, crtc, connector=0, fb=0, mode=None):
        _check(self.lib.drmModeSetCrtc(self.fd, crtc, fb, 0, 0, C.byref(_U(connector)) if connector else None,
                                      int(bool(connector)), C.byref(mode) if mode else None))


@contextmanager
def _session(card):
    if not re.fullmatch(r"/dev/dri/card[0-9]+", str(card)):
        raise _Unavailable("Not a DRM primary node.")
    if "systemd.unit=multi-user.target" not in Path("/proc/cmdline").read_text().split():
        raise _Unavailable("Not a pre-login trial boot.")
    fd = os.open(card, os.O_RDWR | os.O_NOFOLLOW)
    try:
        try:
            drm = _Drm(fd)
        except AttributeError as e:
            raise _Unavailable("This libdrm lacks required KMS functions.") from e
        yield drm
    finally:
        # The fd owns both dumb buffers and FBs. Close also removes them from scanout,
        # releases master and lets the kernel restore fbcon, including on timeout/kill.
        os.close(fd)


def _set(drm, crtc, *args):
    try:
        drm.set_crtc(crtc, *args)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOSPC, errno.ERANGE, errno.EIO, errno.ETIMEDOUT, errno.EPIPE):
            raise
        raise _Failed(f"Kernel refused the modeset on CRTC {crtc} ({errno.errorcode[e.errno]}).") from e


def _run(drm, names, facts, log):
    ports = [drm.port(oid) for oid in drm.connectors]
    targets = {p.name: p for p in ports if p.name in names and p.connected}
    if len(names) != 2 or len(targets) != 2 or "" in targets:
        raise _Unavailable("Two connected external DisplayPort outputs are required.")
    primary, secondary = names
    reserved = {p.crtc for p in ports if p.name not in targets and p.crtc}
    original = {p.crtc for p in targets.values() if p.crtc}
    if original & reserved:
        raise _Unavailable("A dock CRTC also drives another output.")
    for crtc in drm.crtcs:
        if crtc not in original and crtc not in reserved:
            state = drm.scanout(crtc)
            if state.active or state.fb or state.mode:
                reserved.add(crtc)

    # Mask bits index the kernel's CRTC array, NOT numeric object IDs. Do not search
    # for a working permutation after a refusal: that would hide routing regressions.
    assigned = {}
    facts["crtcs"] = drm.crtcs
    facts["outputs"] = {}
    for name in (secondary, primary):
        p = targets[name]
        if not p.preferred or p.link is None:
            raise _Unavailable(f"Missing preferred mode or link status on {name}.")
        choices = [c for i, c in enumerate(drm.crtcs) if p.mask & (1 << i)]
        facts["outputs"][name] = {"original": p.crtc, "possible": choices, "preferred": p.preferred.label()}
        crtc = next((c for c in choices if c not in reserved and c not in assigned.values()), None)
        if crtc is None:
            raise _Unavailable(f"No free advertised CRTC for {name}.")
        assigned[name] = crtc
        facts["outputs"][name]["chosen"] = crtc

    buffers = {name: drm.framebuffer(targets[name].preferred, gray) for name, gray in zip(names, (96, 48))}
    for name in names:
        facts["outputs"][name]["fb"] = buffers[name]
    log(f"Dock KMS: secondary first; {facts['outputs']}")
    facts["phase"] = "release dock outputs"
    for crtc in sorted(original):
        _set(drm, crtc)

    for phase, name, enable in (("secondary first", secondary, True), ("both", primary, True),
                                ("primary off", primary, False), ("primary back", primary, True)):
        facts["phase"] = phase
        log(f"Dock KMS: {phase}")
        if enable:
            current = drm.port(targets[name].id)
            if (not current.connected or current.mask != targets[name].mask or not current.preferred
                    or current.preferred.timing() != targets[name].preferred.timing()):
                raise _Unavailable(f"The advertised routes or preferred mode changed on {name}.")
            _set(drm, assigned[name], targets[name].id, buffers[name], targets[name].preferred)
        else:
            _set(drm, assigned[name])
        # Give asynchronous bad-link notifications time to reach DRM after the blocking commit.
        time.sleep(1)
        sample = facts["readback"][phase] = {}
        for output in names:
            p = drm.port(targets[output].id)
            crtc = assigned[output]
            state = drm.scanout(crtc)
            sample[output] = {"connected": p.connected, "crtc": p.crtc, "link_status": p.link,
                              "active": state.active, "fb": state.fb, "mode": state.mode.label() if state.mode else None}
            if not p.connected or p.name != output or p.link is None:
                raise _Unavailable(f"Lost the display or its KMS evidence on {output}.")
            if output == primary and (name == secondary or not enable):
                if p.crtc or state.active or state.fb or state.mode:
                    raise _Failed("Primary output did not switch off.")
            elif (p.crtc != crtc or p.link != 0 or not state.active or state.fb != buffers[output]
                  or not state.mode or state.mode.timing() != targets[output].preferred.timing()):
                raise _Failed(f"{output} did not keep active preferred-mode scanout with a good link.")


def exercise(card: Path, connectors: list[str], log) -> dict:
    """Called only by the opt-in dock check in its time-limited trial child."""
    facts = {"phase": "setup", "readback": {}}
    try:
        with _session(card) as drm:
            _run(drm, connectors, facts, log)
    except _Failed as e:
        status, summary = "fail", f"{facts['phase']}: {e}"
    except _Unavailable as e:
        status, summary = "inconclusive", f"{facts['phase']}: {e}"
    except OSError as e:
        facts["error"] = str(e)
        status, summary = "inconclusive", f"{facts['phase']}: KMS unavailable ({e.strerror or 'libdrm error'})."
    else:
        status, summary = "pass", "Both preferred modes active again after cycling the primary; secondary stayed active."
    return {"status": status, "summary": summary, "facts": facts}
