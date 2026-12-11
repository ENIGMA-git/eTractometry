#!/usr/bin/env python3
"""Crop DWI NIfTIs before DSI Studio SRC creation; Python >= 3.9.

Dependencies: numpy, nibabel; DIPY for --bval mode.
No resampling, masking of DWI values, reorientation of outputs, or b-vector
rotation is performed.

The crop rule follows TIPL's public match_resolution implementation:
https://github.com/frankyeh/TIPL/blob/master/reg/mm_reg.hpp
"""
import os
import sys
import json
import shutil
import argparse
import platform
import tempfile
import numpy as np
import nibabel as nib
from pathlib import Path
from datetime import datetime, timezone
from nibabel.orientations import (apply_orientation, axcodes2ornt, inv_ornt_aff, io_orientation, ornt_transform)


VERSION = "1.2.0"
B0_THRESHOLD = 50.0


def load_nifti(path, *, keep_file_open=False):
    image = nib.load(str(path))
    if not isinstance(image, (nib.Nifti1Image, nib.Nifti2Image)):
        raise ValueError(f"Expected single-file NIfTI: {path}")
    if image.ndim not in (3, 4) or min(image.shape) < 1:
        raise ValueError(f"Expected nonempty 3D/4D image: {path}")
    if image.get_data_dtype().kind not in "uif":
        raise ValueError(f"Expected real numeric voxel data: {path}")
    if not np.isfinite(image.affine).all():
        raise ValueError(f"Nonfinite affine: {path}")
    if np.linalg.matrix_rank(image.affine[:3, :3]) != 3:
        raise ValueError(f"Singular affine: {path}")
    if not (int(image.header["qform_code"]) or
            int(image.header["sform_code"])):
        raise ValueError(f"An explicit qform or sform is required: {path}")
    if keep_file_open:
        return type(image).from_file_map(image.file_map, keep_file_open=True)
    return image


def require_same_grid(image, reference, name):
    same = (
        image.shape[:3] == reference.shape[:3]
        and np.allclose(image.affine, reference.affine, rtol=0, atol=1e-4)
        and image.header.get_xyzt_units()[0]
        == reference.header.get_xyzt_units()[0]
    )
    if not same:
        raise ValueError(
            f"{name} is not on the DWI voxel grid; no resampling allowed"
        )


def read_3d(image, name):
    if image.ndim != 3:
        raise ValueError(f"{name} must be 3D")
    data = image.get_fdata(dtype=np.float32, caching="unchanged")
    if not np.isfinite(data).all():
        raise ValueError(f"{name} contains NaN/Inf")
    return data


def mask_from_b0(dwi, bval_path):
    try:
        gradients = np.loadtxt(bval_path, ndmin=2)
    except ValueError as error:
        raise ValueError(f"Invalid b-value file {bval_path}: {error}") from error

    volume_count = dwi.shape[3]
    if gradients.shape == (volume_count, 4):
        bvals = gradients[:, 0]
        input_format = "btable"
    elif gradients.shape in ((1, volume_count), (volume_count, 1)):
        bvals = gradients.ravel()
        input_format = "bval"
    else:
        raise ValueError(
            f"Expected one b-value per DWI volume ({volume_count} total) "
            f"or a {volume_count}-row b-table with 4 columns: {bval_path}"
        )
    if not np.isfinite(bvals).all():
        raise ValueError(f"B-values contain NaN/Inf: {bval_path}")
    b0_indices = np.flatnonzero(bvals <= B0_THRESHOLD)
    if not b0_indices.size:
        raise ValueError(
            f"No b0 volumes at b <= {B0_THRESHOLD:g} s/mm²: {bval_path}"
        )

    try:
        import dipy
        from dipy.segment.mask import median_otsu
    except ImportError as error:
        raise ImportError(f"--bval requires DIPY with median_otsu: {error}") from error

    # Read scaled b0 volumes individually through the NIfTI proxy.
    mean_b0 = np.zeros(dwi.shape[:3], dtype=np.float64)
    for index in b0_indices:
        volume = np.asarray(dwi.dataobj[..., int(index)], dtype=np.float64)
        if not np.isfinite(volume).all():
            raise ValueError(f"DWI b0 volume at index {index} contains NaN/Inf")
        mean_b0 += volume / b0_indices.size

    _, mask_data = median_otsu(mean_b0)
    if not mask_data.any():
        raise ValueError("DIPY generated an empty b0 mask")

    return mask_data, {
        "method": "median_otsu",
        "bval_path": str(bval_path.resolve()),
        "input_format": input_format,
        "b0_threshold": B0_THRESHOLD,
        "b0_indices": b0_indices.tolist(),
        "dipy_version": dipy.__version__,
    }


def b0_mask_image(dwi, mask_data):
    image = type(dwi)(mask_data.astype(np.uint8), dwi.affine)
    image.set_qform(*dwi.get_qform(coded=True))
    image.set_sform(*dwi.get_sform(coded=True))
    image.header.set_zooms(dwi.header.get_zooms()[:3])
    image.header.set_xyzt_units(dwi.header.get_xyzt_units()[0])
    return image


def bbox(support):
    """Positive support, with exclusive upper bounds for Python slices."""
    if support.ndim != 3 or not support.any():
        raise ValueError("Foreground is empty")
    lower, upper = [], []
    for axis in range(3):
        occupied = np.flatnonzero(np.any(
            support, axis=tuple(i for i in range(3) if i != axis)
        ))
        lower.append(int(occupied[0]))
        upper.append(int(occupied[-1]) + 1)
    return np.array(lower), np.array(upper)


def choose_crop(support, trigger, margin):
    shape = np.array(support.shape, dtype=np.int64)
    lower, upper = bbox(support)
    triggered = (upper - lower).astype(np.float32) < (
        shape.astype(np.float32) * np.float32(trigger)
    )
    if triggered.any():
        padding = shape.astype(np.float32) * np.float32(margin)
        # C++ converts padded coordinates to int: truncation toward zero.
        start = np.maximum(
            0, np.trunc(lower.astype(np.float32) - padding)
        ).astype(int)
        stop = np.minimum(
            shape, np.trunc(upper.astype(np.float32) + padding)
        ).astype(int)
    else:
        start, stop = np.zeros(3, dtype=int), shape.copy()
    return start, stop, {
        "shape": shape.tolist(),
        "foreground_start": lower.tolist(),
        "foreground_stop_exclusive": upper.tolist(),
        "foreground_fraction_by_axis": ((upper - lower) / shape).tolist(),
        "triggered_axes": triggered.tolist(),
        "crop_start": start.tolist(),
        "crop_stop_exclusive": stop.tolist(),
    }


def upper_median(values):
    """TIPL-style upper median, with chunk medians for large buffers."""
    def middle(v):
        k = v.size // 2
        return np.partition(v, k)[k]

    if values.size < 2048:
        return middle(values)
    return middle(np.array([
        middle(v) for v in np.array_split(values, 256)
    ]))

def lps_transform(image):
    return ornt_transform(
        io_orientation(image.affine),
        axcodes2ornt(("L", "P", "S")),
    )


def native_bounds(start, stop, transform, native_shape):
    mapping = inv_ornt_aff(transform, native_shape)
    first = nib.affines.apply_affine(mapping, start)
    last = nib.affines.apply_affine(mapping, stop - 1)
    return (
        np.rint(np.minimum(first, last)).astype(int),
        np.rint(np.maximum(first, last)).astype(int) + 1,
    )

def plan_crop(reference, protected_mask, args):
    work = reference
    offset = np.zeros(3, dtype=int)
    protected_start, protected_stop = bbox(protected_mask)
    history = []
    for _ in range(args.max_passes + 1):
        start, stop, entry = choose_crop(
            work, args.trigger, args.margin
        )
        history.append(entry)
        if not any(entry["triggered_axes"]):
            return offset, offset + np.array(work.shape), history
        if len(history) > args.max_passes:
            raise ValueError(
                "Crop did not stabilize; increase --max-passes "
                "or inspect reference"
            )
        new_start, new_stop = offset + start, offset + stop
        if (
            np.any(new_start > protected_start)
            or np.any(new_stop < protected_stop)
        ):
            raise ValueError(
                "Reference-driven crop would exclude positive mask voxels; "
                "inspect the QA reference and mask rather than "
                "discarding anatomy"
            )
        if np.all(start == 0) and np.array_equal(stop, work.shape):
            raise ValueError(
                "Crop criterion triggered but bounds cannot shrink"
            )
        work = work[tuple(
            slice(int(a), int(b)) for a, b in zip(start, stop)
        )]
        offset = new_start
    raise RuntimeError("Unexpected crop-planning state")

def write_crop(image, start, stop, destination):
    slices = tuple(
        slice(int(a), int(b)) for a, b in zip(start, stop)
    )
    slices += (slice(None),) * (image.ndim - 3)

    # Preserve stored values and avoid requantization.
    # For .nii.gz this can load one complete input image into RAM.
    data = image.dataobj
    if nib.is_proxy(data):
        raw = data.get_unscaled()[slices]
        slope, intercept = data.slope, data.inter
    else:
        raw = data[slices]
        slope, intercept = 1.0, 0.0
    shift = np.eye(4)
    shift[:3, 3] = start
    header = image.header.copy()
    header.set_data_shape(raw.shape)

    slice_axis = header.get_dim_info()[2]
    spatial_crop = np.any(start != 0) or np.any(
        stop != image.shape[:3]
    )
    if spatial_crop and int(header["slice_code"]) and (
        slice_axis is None
        or start[slice_axis] != 0
        or stop[slice_axis] != image.shape[slice_axis]
    ):
        raise ValueError(
            "Crop changes an axis with active NIfTI slice timing metadata; "
            "update/remove that metadata explicitly before cropping"
        )

    output = type(image)(
        raw, image.affine @ shift, header=header
    )
    for form in ("qform", "sform"):
        matrix, code = getattr(image, f"get_{form}")(coded=True)
        getattr(output, f"set_{form}")(
            matrix @ shift if int(code) else None,
            code=int(code),
        )
    output.header.set_zooms(image.header.get_zooms())
    output.header.set_slope_inter(slope, intercept)
    nib.save(output, str(destination))


def versions():
    result = {
        "helper": VERSION,
        "python": platform.python_version(),
        "numpy": np.__version__,
        "nibabel": nib.__version__,
    }
    return result


def emit(report):
    return json.dumps(report, indent=2, allow_nan=False) + "\n"


def crop(args):
    dwi = load_nifti(args.dwi, keep_file_open=args.bval is not None)
    if dwi.ndim != 4:
        raise ValueError(
            "DWI must be 4D, including its volume dimension"
        )
    dwi_stem = args.dwi.name.removesuffix(".gz").removesuffix(".nii")
    mask_generation = None
    if args.mask is not None:
        mask = load_nifti(args.mask)
        require_same_grid(mask, dwi, "Mask")
        mask_data = read_3d(mask, "Mask") > args.mask_threshold
        mask_stem = args.mask.name.removesuffix(".gz").removesuffix(".nii")
        mask_input = args.mask
    else:
        mask_data, mask_generation = mask_from_b0(dwi, args.bval)
        mask = b0_mask_image(dwi, mask_data)
        mask_stem = dwi_stem
        mask_input = args.bval

    images = [
        (f"{dwi_stem}_crop.nii.gz", dwi),
        (f"{mask_stem}_mcrop.nii.gz", mask),
    ]
    report_name = f"{dwi_stem}_crop_report.json"
    used_names = {name for name, _ in images}
    used_names.add(report_name)
    for path in args.extra:
        image = load_nifti(path)
        require_same_grid(image, dwi, str(path))
        if path.name in used_names:
            raise ValueError(
                f"Duplicate/reserved output filename: {path.name}"
            )
        used_names.add(path.name)
        images.append((path.name, image))

    transform = lps_transform(dwi)
    protected = apply_orientation(mask_data, transform)
    reference = protected

    start_lps, stop_lps, history = plan_crop(
        reference, protected, args
    )
    start, stop = native_bounds(
        start_lps, stop_lps, transform, dwi.shape[:3]
    )
    outdir = args.out_dir.resolve()
    inputs = [args.dwi, mask_input, *args.extra]
    if any(
        outdir == p.resolve() or outdir in p.resolve().parents
        for p in inputs
    ):
        raise ValueError(
            "Output directory must not contain any input files"
        )

    shift = np.eye(4)
    shift[:3, 3] = start
    report = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "versions": versions(),
        "dry_run": args.dry_run,
        "trigger_fraction": args.trigger,
        "margin_fraction": args.margin,
        "original_shape": list(dwi.shape),
        "output_shape": (
            (stop - start).tolist() + [int(dwi.shape[3])]
        ),
        "native_start": start.tolist(),
        "native_stop_exclusive": stop.tolist(),
        "original_affine": dwi.affine.tolist(),
        "output_affine": (dwi.affine @ shift).tolist(),
        "voxel_sizes": list(map(
            float, dwi.header.get_zooms()[:3]
        )),
        "mask_source": "bval" if mask_generation is not None else "file",
        "mask_voxels_retained": int(mask_data.sum()),
        "crop_passes": len(history) - 1,
        "passes_in_lps_axes": history,
        "inputs": [str(p.resolve()) for p in inputs],
        "outputs": {
            name: str(outdir / name)
            for name in sorted(used_names)
        },
    }
    if mask_generation is not None:
        report["mask_generation"] = mask_generation
    if args.dry_run:
        print(emit(report), end="")
        return 0

    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".crop-dwi-", dir=outdir.parent
    ) as staging:
        stage = Path(staging)
        for name, image in images:
            write_crop(image, start, stop, stage / name)
        (stage / report_name).write_text(
            emit(report), encoding="utf-8"
        )
        for item in stage.iterdir():
            os.replace(item, outdir / item.name)

    print(emit(report), end="")
    return 0

def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=VERSION
    )
    for flag in ("dwi", "out-dir"):
        parser.add_argument(
            f"--{flag}", type=Path, required=True
        )
    mask_inputs = parser.add_mutually_exclusive_group(required=True)
    mask_inputs.add_argument("--mask", type=Path, help="3D mask on the DWI grid")
    mask_inputs.add_argument(
        "--bval", type=Path,
        help=(
            "B-value file or four-column b-table (bval, bx, by, bz). "
            f"Generate a DIPY mask from volumes with b <= {B0_THRESHOLD:g} s/mm²."
        ),
    )
    parser.add_argument(
        "--extra", type=Path, action="append", default=[],
        help="Additional image on the same grid; repeat as needed",
    )
    parser.add_argument(
        "--mask-threshold", type=float, default=0.0,
        help="Foreground in a supplied --mask is strictly greater than this value",
    )
    parser.add_argument(
        "--max-passes", type=int, default=16,
        help="Repeat the crop rule until the reference is stable",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print JSON; write nothing",
    )
    parser.add_argument(
        "--trigger", type=float, default=0.70
    )
    parser.add_argument(
        "--margin", type=float, default=0.05
    )
    parser.set_defaults(func=crop)

    args = parser.parse_args()
    if not (0 < args.trigger < 1) or not (0 <= args.margin < 0.5):
        parser.error(
            "Require 0 < trigger < 1 and 0 <= margin < 0.5"
        )
    if (
        args.max_passes < 1
        or not np.isfinite(args.mask_threshold)
    ):
        parser.error(
            "Require --max-passes >= 1 and a finite mask threshold"
        )
    try:
        return crop(args)
    except (
        OSError, ValueError, ImportError,
        nib.filebasedimages.ImageFileError,
    ) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
    