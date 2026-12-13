from fractions import Fraction
import av


class H264Encoder:
    """One zero-delay Annex B stream per device. No B-frames or lookahead."""

    def __init__(self, width, height, fps, quality):
        self.settings = (width, height, fps, quality)
        self.index = 0
        self.codec = av.CodecContext.create("libx264", "w")
        self.codec.width = width & ~1
        self.codec.height = height & ~1
        self.codec.pix_fmt = "yuv420p"
        self.codec.time_base = Fraction(1, fps)
        self.codec.framerate = Fraction(fps, 1)
        self.codec.thread_count = 3
        self.codec.options = {
            "preset": "ultrafast", "tune": "zerolatency",
            "crf": str(max(14, min(30, 18 + (90-quality)//3))),
            "x264-params": f"keyint={fps}:repeat-headers=1:annexb=1:bframes=0",
        }
        self.codec.open()

    def encode(self, frame):
        source = av.VideoFrame(frame.width, frame.height, "bgra")
        plane = source.planes[0]
        row = frame.width * 4
        stride = frame.stride or row
        pitch = plane.line_size
        if stride == pitch:
            plane.update(frame.data)
        else:
            src, dst = memoryview(frame.data), memoryview(plane)
            for y in range(frame.height):
                dst[y*pitch:y*pitch+row] = src[y*stride:y*stride+row]
        video = source.reformat(self.codec.width, self.codec.height, "yuv420p")
        video.pts = self.index
        self.index += 1
        packets = self.codec.encode(video)
        if len(packets) != 1:
            raise RuntimeError("Expected one low-latency video packet")
        return bytes(packets[0]), packets[0].is_keyframe
