"""Frozen numerical reference from 03f1f14, independent of P5 production functions.

Only unsupported-input exceptions are represented as ValueError here. Arithmetic,
orientation, alpha, padding, interpolation, normalization and axis order preserve
the baseline adapters. Canonical byte comparisons use C-order little-endian f32;
this does not claim that NumPy strides themselves are model input semantics.
"""

import io

import numpy as np
from PIL import Image, ImageCms, ImageOps

BASELINE = "03f1f14"


def wd_reference(raw, p):
    size = p["size"]
    with Image.open(io.BytesIO(raw)) as image:
        image = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGBA", image.size, "white")
        canvas.alpha_composite(image)
        image = canvas.convert("RGB")
        side = max(image.size)
        if side * side > 40_000_000:
            raise ValueError("baseline square pixel limit")
        padded = Image.new("RGB", (side, side), "white")
        padded.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        arr = np.asarray(padded.resize((size, size), Image.Resampling.BICUBIC), dtype=np.float32)
    if p["color"] == "BGR":
        arr = arr[:, :, ::-1].copy()
    if p["normalization"] in {"UNIT", "IMAGENET"}:
        arr = arr / 255
    if p["normalization"] == "IMAGENET":
        arr = (arr - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array(
            [0.229, 0.224, 0.225], dtype=np.float32
        )
    if p["layout"] == "NCHW":
        arr = arr.transpose(2, 0, 1)
    return arr[None].astype(np.float32)


def pixai_reference(raw, size):
    import torch
    from torchvision.transforms import functional as tf

    if len(raw) > 100 * 1024 * 1024:
        raise ValueError("baseline byte limit")
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 40_000_000 or getattr(image, "n_frames", 1) != 1:
            raise ValueError("baseline static pixel limit")
        image = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGBA", image.size, "white")
        canvas.alpha_composite(image)
        image = canvas.convert("RGB")
        tensor = tf.to_tensor(image)
    h, w = tensor.shape[-2:]
    if h != size or w != size:
        ratio = min(size / h, size / w)
        nh, nw = int(h * ratio), int(w * ratio)
        if nh < 1 or nw < 1:
            raise ValueError("baseline aspect limit")
        tensor = tf.resize(tensor, [nh, nw], interpolation=tf.InterpolationMode.BILINEAR, antialias=True)
        dh, dw = size - nh, size - nw
        tensor = tf.pad(tensor, [dw // 2, dh // 2, dw - dw // 2, dh - dh // 2], 0)
    tensor = tf.normalize(tensor, [0.5, 0.5, 0.5], [0.5, 0.5, 0.5])
    if tuple(tensor.shape) != (3, size, size) or not bool(torch.isfinite(tensor).all()):
        raise ValueError("baseline tensor invalid")
    return tensor.unsqueeze(0)


def image_cases():
    """Generated fixture bytes only, including deliberately non-normalized ICC."""
    result = {}

    def save(name, image, fmt="PNG", **kwargs):
        out = io.BytesIO()
        image.save(out, format=fmt, **kwargs)
        result[name] = out.getvalue()
        image.close()

    y, x = np.indices((23, 37))
    rgb = np.stack(((x * 17 + y * 9) % 256, (x * 3 + y * 21) % 256, (x * 31 + y * 5) % 256), axis=-1).astype(
        "uint8"
    )
    save("rgb_odd", Image.fromarray(rgb))
    alpha = ((x * 19 + y * 7) % 256).astype("uint8")
    save("rgba_varying_alpha", Image.fromarray(np.dstack((rgb, alpha))))
    palette = Image.fromarray(((x + 3 * y) % 16).astype("uint8"), mode="P")
    palette.putpalette([v for i in range(256) for v in (i, (i * 7) % 256, 255 - i)])
    save("palette_transparency", palette, transparency=bytes(range(0, 256, 16)))
    save(
        "rgb_srgb_icc",
        Image.fromarray(rgb),
        icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(),
    )
    # The baseline ignores profiles. This deliberate channel/profile mismatch
    # catches accidental adoption of display-rendition ICC conversion.
    save(
        "rgb_lab_icc_ignored",
        Image.fromarray(rgb),
        icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes(),
    )
    exif = Image.Exif()
    exif[274] = 6
    save("jpeg_exif_6", Image.fromarray(rgb), "JPEG", quality=91, exif=exif)
    save("jpeg_cmyk", Image.fromarray(rgb).convert("CMYK"), "JPEG", quality=91)
    save("gray16", Image.fromarray(((x * 1401 + y * 79) % 65536).astype("uint16")))
    save("thin_1x64", Image.new("RGB", (1, 64), (17, 89, 231)))
    return result
