#!/usr/bin/env python3
"""Restore a DSI-Studio --action=reg .mz mapping to match .fz grid."""

import argparse
import gzip
import os
import shutil
import struct
import numpy as np

DTYPES = {0: "<f8", 10: "<f4", 20: "<u4", 30: "<i2", 40: "<u2", 50: "<u1", 60: "<u8"}


def _open_mat(path):
    with open(path, "rb") as raw:
        is_gz = raw.read(2) == b"\x1f\x8b"
    return gzip.open(path, "rb") if is_gz else open(path, "rb")


def _rotation_matrix(theta):
    sx, cx = np.sin(theta[0]), np.cos(theta[0])
    sy, cy = np.sin(theta[1]), np.cos(theta[1])
    sz, cz = np.sin(theta[2]), np.cos(theta[2])
    return np.array([
        [cy * cz, cy * sz, -sy],
        [-cx * sz + sx * cz * sy, cx * cz + sx * sz * sy, sx * cy],
        [sx * sz + cx * cz * sy, -sx * cz + cx * sz * sy, cx * cy],
    ], dtype=np.float64)


def _rotation_angles(m):
    sy = np.hypot(m[0, 0], m[0, 1])
    if sy > 1e-6:
        return np.array([np.arctan2(m[1, 2], m[2, 2]), np.arctan2(-m[0, 2], sy), np.arctan2(m[0, 1], m[0, 0])])
    return np.array([np.arctan2(-m[2, 1], m[1, 1]), np.arctan2(-m[0, 2], sy), 0.0])


def _affine_to_matrix(arg, from_dim, from_vs, to_dim, to_vs):
    trans, rot, scale, aff = arg[0:3], arg[3:6], arg[6:9], arg[9:12]
    shear = np.array([[1.0, aff[0], aff[1]], [0.0, 1.0, aff[2]], [0.0, 0.0, 1.0]])
    sr = shear @ np.diag(scale) @ _rotation_matrix(rot)
    shift = sr @ (-0.5 * from_dim * from_vs + trans)
    M = np.eye(4, dtype=np.float64)
    M[:3, :3] = (sr * from_vs[None, :]) / to_vs[:, None]
    M[:3, 3] = shift / to_vs + 0.5 * to_dim
    return M


def _matrix_to_affine(M, from_dim, from_vs, to_dim, to_vs):
    t = (M[:3, 3] - 0.5 * to_dim) * to_vs
    R = (M[:3, :3] * to_vs[:, None]) / from_vs[None, :]
    iR = np.linalg.inv(R)
    trans = iR @ t + 0.5 * from_dim * from_vs

    Q_qr, R_up = np.linalg.qr(iR)
    U = np.linalg.inv(R_up)
    Q = Q_qr.T.copy()
    for i in range(3):
        if U[i, i] < 0:
            U[: i + 1, i] = -U[: i + 1, i]
            Q[i, :] = -Q[i, :]

    scale = np.diag(U)
    aff = np.array([U[0, 1] / U[1, 1], U[0, 2] / U[2, 2], U[1, 2] / U[2, 2]])
    return np.concatenate([trans, _rotation_angles(Q), scale, aff]).astype(np.float32)


def _read_fz_space(fz_path):
    meta = {}
    with _open_mat(fz_path) as f:
        while len(meta) < 3:
            hdr = f.read(20)
            if not hdr:
                break
            mtype, rows, cols, _, namelen = struct.unpack("<5I", hdr)
            name = f.read(namelen).rstrip(b"\x00").decode("latin1")
            dtype = np.dtype(DTYPES[(mtype // 10) * 10])
            nbytes = rows * cols * dtype.itemsize
            if name in ("dimension", "voxel_size", "trans"):
                meta[name] = np.frombuffer(f.read(nbytes), dtype=dtype).astype(np.float64)
            else:
                f.seek(nbytes, 1)

    if "dimension" not in meta or "voxel_size" not in meta:
        raise ValueError(f"Missing dimension or voxel_size in {fz_path}")
    dim = meta["dimension"][:3]
    if "trans" in meta:
        trans = meta["trans"].reshape(4, 4)
    else:
        vs = meta["voxel_size"][:3]
        trans = np.array([
            [-vs[0], 0.0, 0.0, vs[0] * (dim[0] - 1.0)],
            [0.0, -vs[1], 0.0, vs[1] * (dim[1] - 1.0)],
            [0.0, 0.0, vs[2], 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
    return dim, np.linalg.norm(trans[:3, :3], axis=0), trans


def restore_mz_grid(mz_path, fz_path, output_path=None):
    out_path = output_path or mz_path
    new_Is, new_Ivs, new_IR = _read_fz_space(fz_path)

    records, vals = [], {}
    with _open_mat(mz_path) as f:
        while True:
            hdr = f.read(20)
            if not hdr:
                break
            mtype, rows, cols, imagf, namelen = struct.unpack("<5I", hdr)
            raw_name = f.read(namelen)
            name = raw_name.rstrip(b"\x00").decode("latin1")
            dtype = np.dtype(DTYPES[(mtype // 10) * 10])
            data = f.read(rows * cols * dtype.itemsize)
            records.append((name, raw_name, mtype, rows, cols, imagf, data))
            if name in ("dimension", "voxel_size", "trans", "dimension_from", "voxel_size_from", "trans_from", "arg"):
                vals[name] = np.frombuffer(data, dtype=dtype).astype(np.float64)

    required = {"dimension", "voxel_size", "trans", "dimension_from", "voxel_size_from", "trans_from", "arg"}
    if not required.issubset(vals):
        raise ValueError(f"Invalid .mz file {mz_path}; missing {sorted(required - vals.keys())}")

    Its, Itvs = vals["dimension"][:3], vals["voxel_size"][:3]
    old_ItR = vals["trans"].reshape(4, 4)
    new_ItR = old_ItR
    if np.array_equal(np.round(Its * Itvs), [160, 200, 160]):
        new_ItR = np.array([
            [-Itvs[0], 0.0, 0.0, 79.5],
            [0.0, -Itvs[1], 0.0, 81.5],
            [0.0, 0.0, Itvs[2], -72.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)

    old_Is = vals["dimension_from"][:3]
    old_IR = vals["trans_from"].reshape(4, 4)
    same_I = np.array_equal(new_Is, old_Is) and np.allclose(new_IR, old_IR, atol=1e-5)
    same_It = np.allclose(new_ItR, old_ItR, atol=1e-5)

    if same_I and same_It:
        if os.path.abspath(mz_path) != os.path.abspath(out_path):
            shutil.copyfile(mz_path, out_path)
    else:
        T_old = _affine_to_matrix(vals["arg"], Its, Itvs, old_Is, vals["voxel_size_from"][:3])
        T_it = T_old if same_It else T_old @ np.linalg.inv(old_ItR) @ new_ItR
        T_new = np.linalg.inv(new_IR) @ old_IR @ T_it
        new_arg = _matrix_to_affine(T_new, Its, Itvs, new_Is, new_Ivs)

        updates = {
            "trans": (10, 1, 16, new_ItR.astype("<f4").reshape(16).tobytes()),
            "dimension_from": (20, 1, 3, np.round(new_Is).astype("<u4").tobytes()),
            "voxel_size_from": (10, 1, 3, new_Ivs.astype("<f4").tobytes()),
            "trans_from": (10, 1, 16, new_IR.astype("<f4").reshape(16).tobytes()),
            "arg": (10, 1, 12, new_arg.astype("<f4").reshape(12).tobytes()),
            "T": (10, 4, 4, T_new.astype("<f4").reshape(16).tobytes()),
        }
        tmp_path = out_path + ".tmp"
        with gzip.open(tmp_path, "wb") as out:
            for name, raw_name, mtype, rows, cols, imagf, data in records:
                if name in updates:
                    mtype, rows, cols, data = updates[name]
                out.write(struct.pack("<5I", mtype, rows, cols, imagf, len(raw_name)))
                out.write(raw_name)
                out.write(data)
        os.replace(tmp_path, out_path)

    fz_mtime = os.path.getmtime(fz_path)
    if os.path.getmtime(out_path) <= fz_mtime:
        os.utime(out_path, (fz_mtime + 1.0, fz_mtime + 1.0))


def main():
    parser = argparse.ArgumentParser(description="Restore a DSI-Studio --action=reg .mz to match .fz grid.")
    parser.add_argument("--mz", required=True, help="Input .mz mapping file from dsi_studio --action=reg.")
    parser.add_argument("--fz", required=True, help="Target DSI-Studio .fz / .fib.gz file.")
    parser.add_argument("--output", help="Output .mz path (defaults to updating --mz in-place).")
    args = parser.parse_args()
    restore_mz_grid(args.mz, args.fz, args.output)


if __name__ == "__main__":
    main()
