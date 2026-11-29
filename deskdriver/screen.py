"""The screen buffer: a PipeWire stream of the shared screen, decoded with GStreamer, latest frame kept."""
import io
import logging
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402
import cv2  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

log = logging.getLogger("desk.screen")


class Screen:
    def __init__(self, fd: int, node: int, fit: tuple[int, int] | None = None):
        """`fit` (w, h): the stream is a window holding a game of that size, scaled and letter/pillarboxed (gamescope).
        Each frame is cut down to the game's area and scaled back to (w, h), so frame pixels are game pixels."""
        Gst.init(None)
        self.fit = fit
        self.rect = None                   # (x, y, w, h) of the game inside the stream, found from what is lit
        self._acc = None
        self._acc_n = 0
        self.lock = threading.Lock()
        self.frame: np.ndarray | None = None   # (h, w, 3) RGB
        self.size = (0, 0)
        self.count = 0
        self.ts = 0.0
        self.error: str | None = None
        self._ready = threading.Event()
        desc = (f"pipewiresrc fd={fd} path={node} do-timestamp=true keepalive-time=500 "
                "! videoconvert ! video/x-raw,format=RGBx "
                "! appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false")
        self.pipeline = Gst.parse_launch(desc)
        sink = self.pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_sample)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        self.pipeline.set_state(Gst.State.PLAYING)

    def wait_first_frame(self, timeout: float = 15) -> bool:
        return self._ready.wait(timeout)

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)

    def _on_error(self, _bus, msg):
        err, dbg = msg.parse_error()
        self.error = f"{err.message} ({dbg})"
        log.error("stream error: %s", self.error)

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        s = sample.get_caps().get_structure(0)
        w, h = s.get_value("width"), s.get_value("height")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            data = bytes(info.data)
        finally:
            buf.unmap(info)
        stride = len(data) // h
        arr = np.frombuffer(data, np.uint8)[: stride * h].reshape(h, stride)[:, : w * 4].reshape(h, w, 4)
        rgb = arr[:, :, :3]
        if self.fit:
            rgb = self._fit(rgb)
            h, w = rgb.shape[:2]
        with self.lock:
            self.frame = np.ascontiguousarray(rgb)
            self.size = (w, h)
            self.count += 1
            self.ts = time.time()
        self._ready.set()
        return Gst.FlowReturn.OK

    def _fit(self, rgb: np.ndarray) -> np.ndarray:
        """Find the game inside the shared window (the union of lit pixels over a few seconds, widened to the
        game's aspect: the game always fills one side of the window) and scale it to the game's own size."""
        lit = rgb[::4, ::4].max(axis=2) > 6
        self._acc = lit if self._acc is None or self._acc.shape != lit.shape else (self._acc | lit)
        self._acc_n += 1
        if self.rect is None or self._acc_n % 15 == 0:
            rows, cols = np.nonzero(self._acc.any(axis=1))[0], np.nonzero(self._acc.any(axis=0))[0]
            if len(rows) and len(cols):
                x0, x1, y0, y1 = cols[0] * 4, cols[-1] * 4 + 4, rows[0] * 4, rows[-1] * 4 + 4
                bw, bh = x1 - x0, y1 - y0
                a = self.fit[0] / self.fit[1]
                if bw / bh < a:                     # dark edge columns: the height is right, widen to the aspect
                    nw = bh * a; x0 = (x0 + x1) / 2 - nw / 2; bw = nw
                else:
                    nh = bw / a; y0 = (y0 + y1) / 2 - nh / 2; bh = nh
                H, W = rgb.shape[:2]
                x0, y0 = max(0, int(round(x0))), max(0, int(round(y0)))
                self.rect = (x0, y0, min(W - x0, int(round(bw))), min(H - y0, int(round(bh))))
            if self._acc_n >= 150:                  # forget old light now and then: the window may be resized
                self._acc, self._acc_n = None, 0
        if not self.rect:
            return rgb
        x, y, w, h = self.rect
        return cv2.resize(rgb[y: y + h, x: x + w], self.fit, interpolation=cv2.INTER_LINEAR)

    def snapshot(self) -> tuple[np.ndarray, float] | tuple[None, float]:
        with self.lock:
            return (self.frame, self.ts)

    def image(self, scale: float = 1.0, region: tuple[int, int, int, int] | None = None,
              fmt: str = "png", quality: int = 85) -> tuple[bytes, tuple[int, int]]:
        """Encode the latest frame. `region` is (x, y, w, h) in frame pixels, applied before scaling."""
        frame, _ = self.snapshot()
        if frame is None:
            raise RuntimeError("no frame yet")
        if region:
            x, y, w, h = region
            frame = frame[max(0, y): y + h, max(0, x): x + w]
        img = Image.fromarray(frame, "RGB")
        if scale != 1.0:
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                             Image.LANCZOS if scale < 1 else Image.NEAREST)
        out = io.BytesIO()
        if fmt == "jpeg":
            img.save(out, "JPEG", quality=quality)
        else:
            img.save(out, "PNG", compress_level=3)
        return out.getvalue(), img.size
