#!/usr/bin/env python3
"""Crop a DSI Studio model to an .mz source grid using DSI Studio, without resampling.

Only Python's standard library is needed. DSI's gzipped MAT-v4 containers store
geometry as flat, row-major arrays; no voxel or displacement arrays are decoded.
"""

import argparse
import gzip
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile


FORMATS = {0: 'd', 1: 'f', 2: 'i', 3: 'h', 4: 'H', 5: 'B', 6: 'Q', 7: 'q'}
VOXEL_TOLERANCE = 1e-4
GEOMETRY_TOLERANCE = 1e-5


def read_fields(path, names):
    """Read small metadata arrays, streaming past all other MAT-v4 matrices."""
    fields = {}
    with gzip.open(path, 'rb') as stream:
        while len(fields) < len(names):
            header = stream.read(20)
            if not header:
                break
            if len(header) != 20:
                raise ValueError(f'{path}: truncated matrix header')
            # MAT-v4's thousands digit identifies IEEE little/big endian.
            for endian, machine in (('<', 0), ('>', 1)):
                dtype, rows, cols, imaginary, name_size = struct.unpack(endian + '5i', header)
                if (dtype // 1000 == machine and dtype // 100 % 10 == 0
                        and dtype // 10 % 10 in FORMATS and dtype % 10 in (0, 1)
                        and rows >= 0 and cols >= 0 and imaginary in (0, 1)
                        and 0 < name_size <= 4096):
                    break
            else:
                raise ValueError(f'{path}: unsupported or invalid MAT-v4 header')
            name_bytes = stream.read(name_size)
            if len(name_bytes) != name_size or not name_bytes.endswith(b'\0'):
                raise ValueError(f'{path}: invalid matrix name')
            name = name_bytes[:-1].decode('ascii')
            fmt = FORMATS[dtype // 10 % 10]
            count = rows * cols
            byte_count = count * struct.calcsize(fmt) * (1 + imaginary)
            if name in names:
                if imaginary or count > 16:
                    raise ValueError(f'{path}: invalid geometry field {name}')
                data = stream.read(byte_count)
                if len(data) != byte_count:
                    raise ValueError(f'{path}: truncated geometry field {name}')
                fields[name] = list(struct.unpack(endian + fmt * count, data))
            else:
                start = stream.tell()
                if stream.seek(byte_count, os.SEEK_CUR) != start + byte_count:
                    raise ValueError(f'{path}: truncated matrix {name}')
    missing = set(names) - fields.keys()
    if missing:
        raise ValueError(f'{path}: missing geometry fields: {", ".join(sorted(missing))}')
    return fields


def read_geometry(path, mapping=False):
    names = ('dimension_from', 'voxel_size_from', 'trans_from') if mapping else (
        'dimension', 'voxel_size', 'trans')
    fields = read_fields(path, names)
    dimensions, voxel_size, affine = (fields[name] for name in names)
    if [len(dimensions), len(voxel_size), len(affine)] != [3, 3, 16]:
        raise ValueError(f'{path}: expected 3 dimensions, 3 voxel sizes and a 4x4 affine')
    if not all(math.isfinite(value) for values in (dimensions, voxel_size, affine) for value in values):
        raise ValueError(f'{path}: geometry contains non-finite values')
    if any(value <= 0 or value != int(value) for value in dimensions):
        raise ValueError(f'{path}: dimensions must be positive integers')
    if any(value <= 0 for value in voxel_size):
        raise ValueError(f'{path}: voxel sizes must be positive')
    if not close(affine[12:], [0, 0, 0, 1]):
        raise ValueError(f'{path}: invalid homogeneous affine')
    for column in range(3):
        length = math.sqrt(sum(affine[row * 4 + column] ** 2 for row in range(3)))
        if not close([length], [voxel_size[column]]):
            raise ValueError(f'{path}: voxel sizes disagree with the affine')
    return {'dimensions': [int(value) for value in dimensions],
            'voxel_size': voxel_size, 'affine': affine}


def close(first, second):
    return all(math.isclose(a, b, rel_tol=1e-6, abs_tol=GEOMETRY_TOLERANCE)
               for a, b in zip(first, second))


def solve_offset(affine, translation):
    """Solve the 3x3 voxel basis, including oblique grids, without NumPy."""
    matrix = [affine[row * 4:row * 4 + 3] + [translation[row]] for row in range(3)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(matrix[row][column]))
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        divisor = matrix[column][column]
        if abs(divisor) < 1e-12:
            raise ValueError('The model affine is singular')
        matrix[column] = [value / divisor for value in matrix[column]]
        for row in range(3):
            if row != column:
                factor = matrix[row][column]
                matrix[row] = [a - factor * b for a, b in zip(matrix[row], matrix[column])]
    return [matrix[row][3] for row in range(3)]


def crop_plan(model, target):
    basis = [row * 4 + column for row in range(3) for column in range(3)]
    if not close(model['voxel_size'], target['voxel_size']) or not close(
            [model['affine'][i] for i in basis], [target['affine'][i] for i in basis]):
        raise ValueError('Mapping changes voxel size or orientation; an integer crop cannot match it')
    translation = [target['affine'][i] - model['affine'][i] for i in (3, 7, 11)]
    offset = solve_offset(model['affine'], translation)
    integers = [round(value) for value in offset]
    if any(abs(value - integer) > VOXEL_TOLERANCE for value, integer in zip(offset, integers)):
        raise ValueError(f'Mapping requires a fractional voxel offset {offset}; refusing to interpolate')
    if any(start < 0 or start + size > full for start, size, full in zip(
            integers, target['dimensions'], model['dimensions'])):
        raise ValueError(f'Mapping crop {integers} + {target["dimensions"]} exceeds model bounds '
                         f'{model["dimensions"]}')
    changed = integers != [0, 0, 0] or model['dimensions'] != target['dimensions']
    command = None
    if changed:
        shift = ' '.join(str(-value) for value in integers)
        dimensions = ' '.join(str(value) for value in target['dimensions'])
        # Set the exact target header after copying voxels. In particular, DSI's
        # translocate command only adjusts diagonal affine terms on oblique grids.
        affine = ' '.join(format(value, '.17g') for value in target['affine'])
        command = f'translocate:{shift}+resize:{dimensions}+set_transformation:{affine}'
    return {'original_geometry': model, 'mapping_source_geometry': target,
            'offset_voxels': integers, 'cropped': changed, 'interpolation': 'none',
            'dsi_img_command': command}


def verify_geometry(actual, expected):
    if (actual['dimensions'] != expected['dimensions']
            or not close(actual['voxel_size'], expected['voxel_size'])
            or not close(actual['affine'], expected['affine'])):
        raise ValueError('Cropped model geometry does not match the mapping source grid')


def crop_model(model, mapping, output, report=None, dsi_studio='dsi_studio',
               thread_count=1, dry_run=False):
    model, mapping, output = (Path(path) for path in (model, mapping, output))
    if output.resolve() in (model.resolve(), mapping.resolve()):
        raise ValueError('Output must differ from the input model and mapping')
    if report is not None and Path(report).resolve() in (
            model.resolve(), mapping.resolve(), output.resolve()):
        raise ValueError('Report must differ from the model, mapping and output')
    if thread_count < 1:
        raise ValueError('thread-count must be positive')
    plan = crop_plan(read_geometry(model), read_geometry(mapping, mapping=True))
    plan.update(model=str(model), mapping=str(mapping), output=str(output), verified=False)
    if not dry_run:
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.dsi-crop-', dir=output.parent) as temporary:
            cropped = Path(temporary) / 'cropped.fz'
            if plan['cropped']:
                subprocess.run([dsi_studio, '--action=img', f'--thread_count={thread_count}',
                                f'--source={model}', f'--cmd={plan["dsi_img_command"]}',
                                f'--output={cropped}'], check=True)
            else:
                shutil.copyfile(model, cropped)
            verify_geometry(read_geometry(cropped), plan['mapping_source_geometry'])
            os.replace(cropped, output)
        plan['verified'] = True
    if report is not None:
        Path(report).write_text(json.dumps(plan, indent=2) + '\n')
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True, help='Original full-grid .fz model (kept unchanged).')
    parser.add_argument('--mapping', required=True, help='QA/RD .mz mapping (kept unchanged).')
    parser.add_argument('--output', required=True, help='Cropped .fz model for AutoTrack.')
    parser.add_argument('--report', help='Write crop geometry and the DSI command as JSON.')
    parser.add_argument('--dsi-studio', default='dsi_studio', help='DSI Studio executable.')
    parser.add_argument('--thread-count', type=int, default=1)
    parser.add_argument('--dry-run', action='store_true', help='Inspect the crop without running DSI Studio.')
    args = parser.parse_args()
    try:
        plan = crop_model(args.model, args.mapping, args.output, args.report,
                          args.dsi_studio, args.thread_count, args.dry_run)
    except (OSError, ValueError, EOFError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Error cropping DSI model: {error}\n')
    print(json.dumps(plan, indent=2))


if __name__ == '__main__':
    main()
