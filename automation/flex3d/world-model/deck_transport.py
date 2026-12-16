# Full resolution. Each residual is independent of earlier residuals.
def encode_delta(key, image, refs, at, cv, np):
    import zlib

    old = refs.get(key)
    if old and at - old[0] < 18 and old[1].shape == image.shape:
        base = old[1]
        diff = cv.absdiff(image[::4, ::4], base[::4, ::4])
        if diff.mean() < 24 and np.count_nonzero(diff > 48) < 0.13 * diff.size:
            delta = cv.addWeighted(image, 0.5, base, -0.5, 128)
            q = {"top": 61, "front": 40, "side": 39}[key]
            ok, buf = cv.imencode(".jpg", delta, [cv.IMWRITE_JPEG_QUALITY, q])
            if not ok:
                raise ValueError("residual")
            return "Z", zlib.compress(buf, 1)
    ok, buf = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 89])
    if not ok:
        raise ValueError("independent picture")
    refs[key] = (at, image)
    return "I", buf.tobytes()


def decode_delta(key, data, encoding, refs):
    import zlib

    import cv2 as cv
    import numpy as np

    if encoding == "Z":
        reader = zlib.decompressobj()
        try:
            data = reader.decompress(data, 3000000)
        except zlib.error as exc:
            raise ValueError("corrupt residual") from exc
        if not reader.eof or reader.unused_data:
            raise ValueError("residual length")
    frame = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_COLOR)
    if frame is None or frame.shape[:2] not in ((960, 1280), (720, 1280), (1080, 1920)):
        raise ValueError("picture size")
    if encoding == "I":
        refs[key] = frame
        return data
    base = refs.get(key)
    if encoding != "Z" or base is None or frame.shape != base.shape:
        raise ValueError("missing reference")
    image = cv.addWeighted(frame, 2, base, 1, -256)
    ok, buf = cv.imencode(".jpg", image, [cv.IMWRITE_JPEG_QUALITY, 94])
    if not ok:
        raise ValueError("decoded picture")
    return buf.tobytes()
