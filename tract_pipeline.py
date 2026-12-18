#!/usr/bin/env python3

import os
import re
import sys
import shlex
import select
import shutil
import logging
import argparse
import subprocess
from datetime import datetime

logging.basicConfig(stream=sys.stdout, format='%(asctime)s,%(msecs)d [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S', encoding='utf-8', level=logging.INFO, force=True)

ATLAS_CONTENTS = ("HCP-MMP.nii.gz", "human_qa.1mm.nii.gz", "human_qa.2mm.nii.gz", "human_QA_1mm.nii.gz", "human_ISO_1mm.nii.gz",
    "full/tt_gz", "full/pngs", "sparse/human.tt.gz", "sparse/human.txt", "sparse/human_roi.nii.gz", "sparse/human_roi.txt",
    "sparse/human_roa.nii.gz", "sparse/human_roa.txt")


def parse_args():
    parser = argparse.ArgumentParser(description="The ENIGMA-Tractometry Toolbox: an end-to-end pipeline for white matter bundle segmentation, along-tract profiling (MeTA, BUAN), and visual QC reports.")
    parser.add_argument("--output_dir", required=True, help="Output directory for all derivatives: diffusion models, white matter bundles, tractometry profiles, spreadsheets, and QC reports.")
    parser.add_argument("--dataset", help="Dataset (cohort or site) name.")
    parser.add_argument("--subjects", help="Text file of subject IDs.")
    parser.add_argument("--dwi", help="Preprocessed diffusion-weighted image (DWI) path pattern, NIfTI (.nii.gz) or DSI-Studio source (.sz).")
    parser.add_argument("--mask", help="Brain mask path. Required for NIfTI DWI; optional for .sz, where DSI-Studio creates one.")
    parser.add_argument("--bval", help="b-value file (FSL format) path. Required for NIfTI DWI.")
    parser.add_argument("--bvec", help="b-vector file (FSL format gradient directions) path. Required for NIfTI DWI.")
    parser.add_argument("--b_table", help="DSI-Studio b-table path (b-value and x y z per volume). Used instead of --bval/--bvec when given.")
    parser.add_argument("--atlas", help="eTractometry atlas directory (defaults to ./atlas in this repository).")

    parser.add_argument("--profile", help="Comma-separated Nextflow profiles: one executor (local, sge, slurm, pbs, pbspro, lsf), and one engine (docker, apptainer, singularity, conda, hybrid) e.g. local,apptainer.")
    parser.add_argument("--container", help="eTractometry container: .sif file or URI for apptainer/singularity/hybrid (defaults to bin/eTractometry.sif), or Docker image for docker (defaults to etractometry:1.0.0).")
    parser.add_argument("--queue", help="Cluster queue or partition (uses scheduler default when omitted).")
    parser.add_argument("--n_parallel", type=int, default=600, help="Maximum number of queued or running jobs")
    parser.add_argument("--dsi_studio", help="Path to the DSI-Studio executable. Required with the conda engine.")
    parser.add_argument("--conda_env", help="Path to the conda environment with the Python packages. Required with the conda and hybrid engines.")

    parser.add_argument("--methods", default="meta", help="Comma-separated tractometry methods: meta (Medial Tractography Analysis), buan (Bundle Analytics), or none to stop after diffusion modeling and bundle segmentation.")
    parser.add_argument("--bundles", default="primary", help="Comma-separated bundles to run: a category from configs/bundles.config (default primary), all, or bundle group or bundle names or name prefixes, e.g. Association, Association_Cingulum, Association_ArcuateFasciculusL.")
    parser.add_argument("--metrics", default="dti_fa,md,ad,rd", help="Comma-separated diffusion metric maps exported from the DSI-Studio GQI model.")
    parser.add_argument("--extra_maps", nargs="+", help="Extra subject-space metric maps (e.g. NODDI) sampled along each bundle with the --metrics maps, as name=path pattern pairs, e.g. icvf=/data/{subject}_icvf.nii.gz odi=/data/{subject}_odi.nii.gz.")
    parser.add_argument("--similarity_percentile", default="50", help="Comma-separated percentile thresholds in [0, 100] applied to each subject's MNI-space bundle density map before comparing it with the HCP1065 atlas bundle; 50 is always included.")

    parser.add_argument("--restart", action="store_true", help="Re-evaluate every task instead of resuming the last run (storeDir cache hits still skip work).")
    parser.add_argument("--ansi_log", action="store_true", help="Show the dynamic ANSI progress log; leave off for large HPC runs.")
    parser.add_argument("--full_reports", action="store_true", help="Also write the Nextflow HTML report, timeline, and DAG; leave off for 200k+ jobs.")
    parser.add_argument("--print_logs", action="store_true", help="Print the Nextflow run history and exit.")
    parser.add_argument("--clean", action="store_true", help="Remove all Nextflow files of the latest run, including logs and cache, and exit.")
    args = parser.parse_args()

    pipeline_dir = os.path.dirname(os.path.abspath(__file__))
    for name in ("output_dir", "subjects", "dwi", "mask", "bval", "bvec", "b_table", "atlas", "dsi_studio", "conda_env"):
        if getattr(args, name) is not None:
            setattr(args, name, os.path.abspath(getattr(args, name)))
    if shutil.which("nextflow") is None:
        parser.error("nextflow was not found on PATH.")
    if args.print_logs or args.clean:
        return args

    missing = [f"--{name}" for name in ("dataset", "subjects", "dwi", "profile") if getattr(args, name) is None]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    if not args.dwi.endswith((".nii", ".nii.gz", ".nii*", ".sz")):
        parser.error("--dwi must be a NIfTI (.nii / .nii.gz) or DSI-Studio source (.sz) path.")
    if not args.dwi.endswith(".sz") and (args.mask is None or (args.b_table is None and None in (args.bval, args.bvec))):
        parser.error("--mask and either --b_table or --bval/--bvec are required for NIfTI input.")

    args.atlas = args.atlas or f"{pipeline_dir}/atlas"
    missing_atlas = [name for name in ATLAS_CONTENTS if not os.path.exists(f"{args.atlas}/{name}")]
    if missing_atlas:
        parser.error(f"--atlas {args.atlas} is missing: {', '.join(missing_atlas)}")

    profiles = args.profile.split(",")
    executors = [p for p in profiles if p in ("local", "sge", "slurm", "pbs", "pbspro", "lsf")]
    engines = [p for p in profiles if p in ("docker", "apptainer", "singularity", "conda", "hybrid")]
    if len(executors) != 1 or len(engines) != 1:
        parser.error("--profile must include exactly one executor (local, sge, slurm, pbs, pbspro, lsf) and one engine (docker, apptainer, singularity, conda, hybrid).")
    executor, engine = executors[0], engines[0]
    if engine in ("conda", "hybrid") and args.conda_env is None:
        parser.error(f"--conda_env is required with the {engine} engine.")
    if engine == "conda" and args.dsi_studio is None:
        parser.error("--dsi_studio is required with the conda engine.")
    if args.conda_env is not None and not os.path.isdir(args.conda_env):
        parser.error(f"--conda_env directory not found: {args.conda_env}")
    if args.dsi_studio is not None and shutil.which(args.dsi_studio) is None:
        parser.error(f"--dsi_studio is not an executable file: {args.dsi_studio}")
    if engine == "docker":
        args.container = args.container or "etractometry:1.0.0"
    elif engine in ("apptainer", "singularity", "hybrid"):
        args.container = args.container or f"{pipeline_dir}/bin/eTractometry.sif"
        if "://" not in args.container:
            args.container = os.path.abspath(args.container)
            if not os.path.isfile(args.container):
                parser.error(f"--container .sif file not found: {args.container}")

    if args.n_parallel < 1:
        parser.error("--n_parallel must be a positive integer.")
    if args.n_parallel > 1000:
        logging.warning(f"--n_parallel {args.n_parallel} is high for a 10 GB Nextflow head node. Consider 300-500 for 200k+ jobs.")

    percentiles = args.similarity_percentile.replace(" ", "")
    if not re.fullmatch(r"\d+(,\d+)*", percentiles):
        parser.error("--similarity_percentile must be a comma-separated list of integers, e.g. 70,80,90.")
    percentiles = [int(p) for p in percentiles.split(",")]
    if max(percentiles) > 100 or len(set(percentiles)) < len(percentiles):
        parser.error("--similarity_percentile values must be unique integers in [0, 100].")
    if 50 not in percentiles:
        percentiles.append(50)
    args.similarity_percentile = ",".join(str(p) for p in percentiles)

    if args.extra_maps is not None:
        if not all(re.fullmatch(r"\w+=.+\.nii(\.gz)?", m) for m in args.extra_maps):
            parser.error("--extra_maps must be name=pattern pairs of NIfTI maps, e.g. icvf=/data/{subject}_icvf.nii.gz.")
        extra_maps = {name: os.path.abspath(pattern) for name, pattern in (m.split("=", 1) for m in args.extra_maps)}
        if len(extra_maps) < len(args.extra_maps) or set(extra_maps) & set(args.metrics.replace(" ", "").split(",")):
            parser.error("--extra_maps names must be unique and differ from the --metrics names.")
        args.extra_maps = extra_maps

    return args


def main():
    """Collect the subject inputs into a CSV and launch the Nextflow workflow."""
    args = parse_args()
    pipeline_dir = os.path.dirname(os.path.abspath(__file__))
    reports_dir = f"{args.output_dir}/reports"
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    os.makedirs(f"{reports_dir}/logs", exist_ok=True)
    os.environ["NXF_SYNTAX_PARSER"] = "v2"
    os.environ["NXF_LOG_FILE"] = f"{reports_dir}/log_{timestamp}.txt"
    os.environ["NXF_CACHE_DIR"] = f"{args.output_dir}/.nextflow_cache"

    ## main.nf reads atlas/ relative:
    os.chdir(pipeline_dir)

    if args.print_logs:
        os.execvp("nextflow", ["nextflow", "log"])
    if args.clean:
        logging.warning("--clean removes all Nextflow files of the latest run, including logs and cache. Press Enter to continue or Ctrl+C to cancel (continues in 10 seconds).")
        select.select([sys.stdin], [], [], 10)
        os.execvp("nextflow", ["nextflow", "clean", "-f"])

    input_csv = f"{args.output_dir}/spreadsheets/{args.dataset}_input_data.csv"
    os.makedirs(os.path.dirname(input_csv), exist_ok=True)
    python = sys.executable if args.conda_env is None else f"{args.conda_env}/bin/python"
    csv_cmd = [python, "bin/get_dMRI_data.py", "--subject_IDs", args.subjects, "--dwi_format", args.dwi, "--output", input_csv]
    for name in ("mask", "bval", "bvec", "b_table"):
        if getattr(args, name) is not None:
            csv_cmd += [f"--{name}_format", getattr(args, name)]
    if args.extra_maps is not None:
        csv_cmd += ["--extra_maps_format"] + [f"{name}={pattern}" for name, pattern in args.extra_maps.items()]
    logging.info(f"Collecting input files for subjects in {args.subjects}")
    if subprocess.run(csv_cmd).returncode != 0:
        sys.exit("Failed to collect the input files.")

    atlas_pngs_dir = f"{args.output_dir}/QC_HTML/atlas_pngs"
    shutil.copytree(f"{args.atlas}/full/pngs", atlas_pngs_dir, dirs_exist_ok=True)

    ## Launch Nextflow:
    nf_cmd = ["nextflow", "run", "main.nf", "-profile", args.profile, "-queue-size", str(args.n_parallel), "-ansi-log", str(args.ansi_log).lower(),
        "-work-dir", f"{args.output_dir}/work", "-output-dir", f"{args.output_dir}/subjects", "-with-trace", f"{reports_dir}/trace_{timestamp}.tsv"]
    if not args.restart:
        nf_cmd.append("-resume")
    if args.queue is not None:
        nf_cmd += ["-process.queue", args.queue]
    if args.full_reports:
        nf_cmd += ["-with-report", f"{reports_dir}/tract_report_{timestamp}.html", "-with-timeline", f"{reports_dir}/tract_timeline_{timestamp}.html", "-with-dag", f"{reports_dir}/tract_dag_{timestamp}.html"]

    params = {
        "output_dir": args.output_dir,
        "dataset": args.dataset,
        "methods": args.methods,
        "bundle_selection": args.bundles,
        "metrics": args.metrics,
        "extra_maps": None if args.extra_maps is None else ",".join(args.extra_maps),
        "similarity_percentile": args.similarity_percentile,
        "subjects_list": args.subjects,
        "input_csv": input_csv,
        "atlas": args.atlas,
        "cortical_atlas_mni": f"{args.atlas}/HCP-MMP.nii.gz",
        "mni_qa_template_1mm": f"{args.atlas}/human_qa.1mm.nii.gz",
        "mni_qa_template_2mm": f"{args.atlas}/human_qa.2mm.nii.gz",
        "atlas_bundle_pngs": atlas_pngs_dir,
        "bundle_atlas_dir": f"{args.atlas}/sparse",
        "container": args.container,
        "dsi_studio": args.dsi_studio,
        "conda_env": args.conda_env
    }
    for name, value in params.items():
        if value is not None:
            nf_cmd += [f"--{name}", value]

    logging.info(f"Nextflow log: {os.environ['NXF_LOG_FILE']}")
    logging.info(f"Running: {shlex.join(nf_cmd)}")
    os.execvp("nextflow", nf_cmd)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
