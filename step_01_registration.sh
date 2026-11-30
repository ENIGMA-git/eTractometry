#!/bin/bash
#$ -S /bin/bash
#$ -cwd 
#$ -N registration
#$ -q compute9.q
#$ -t 1-2
#$ -o /scratch/faculty/njahansh/nerds/JD/ENIGMA_Tractometry/optimization/registration/logs/step01 -j y

echo "=================================================="
echo "Start Time:         $(date)"
echo "Logged-in User:     $(whoami) (UID: $UID)"
echo "Current Node/Host:  $(hostname)"
echo "Current Directory:  $(pwd)"
echo "Script Path:        $(realpath "$0")"
echo "Process ID (PID):   $$"
echo "=================================================="

## setting environment ##
set -ue
# FSL:
FSLDIR=/usr/local/fsl-6.0.1
. ${FSLDIR}/etc/fslconf/fsl.sh
PATH=${FSLDIR}/bin:${PATH}
export FSLDIR PATH

dsi=/scratch/faculty/njahansh/nerds/JD/ENIGMA_Tractometry/ENIGMA_Tractometry/tools/apptainer/dsistudio.sif

SUBJECTS=( 135_S_6411_20180604_A3_DWI_GE36 HCA6439780 )
subject=${SUBJECTS[$SGE_TASK_ID-1]}
baseDir="/scratch/faculty/njahansh/nerds/JD/ENIGMA_Tractometry"
workDir="${baseDir}/optimization/registration/data/${subject}"
source="${workDir}/${subject}.odf.gqi.fz"
cd "$workDir"
## environment set ##

# Exporting subject maps
qa_subj=${workDir}/${subject}.qa.nii.gz
iso_subj=${workDir}/${subject}.iso.nii.gz
rd_subj=${workDir}/${subject}.rd.nii.gz
if [[ ! -s "$qa_subj" || ! -s "$iso_subj" || ! -s "$rd_subj" ]]; then
        echo "Exporting ${subject}'s ISO, QA, and RD ..."
        apptainer exec -B /scratch:/scratch "$dsi" dsi_studio --action=exp \
                --source="${source}" \
                --export=qa,rd

        mv "${source}.qa.nii.gz" "${qa_subj}"
        mv "${source}.rd.nii.gz" "${rd_subj}"
fi

# Finding references with same vox dim
dim=$(fslval ${workDir}/${subject}.qa.nii.gz pixdim1)
qa_ref=${baseDir}/ENIGMA_Tractometry/atlas/human_qa.${dim%.*}mm.nii.gz
rd_ref=${baseDir}/ENIGMA_Tractometry/atlas/human_rd.${dim%.*}mm.nii.gz

# Multi-modal registration with qa and rd with more local/lenient parameters
mapping="${workDir}/${subject}.2qard.r1s01.mz"
qa_wp="${workDir}/${subject}.qa.2qard.r1s01.nii.gz"
rd_wp="${workDir}/${subject}.rd.2qard.r1s01.nii.gz"
if [[ ! -s "$rd_wp" || ! -s "$qa_wp" ]]; then
        echo "Warping maps to MNI space with QA and RD ... "
        echo "More local/lenient parameters"
        apptainer exec -B /scratch:/scratch "$dsi" dsi_studio --action=reg \
                --source="${qa_subj},${rd_subj}" \
                --to="${qa_ref},${rd_ref}" \
                --output_mapping="$mapping" \
                --resolution=1 --smoothing=0.1

        mv "${workDir}/${subject}.qa.nii.gz.wp.nii.gz" "$qa_wp"
        mv "${workDir}/${subject}.rd.nii.gz.wp.nii.gz" "$rd_wp"
fi

# Registration with QA
mapping="${workDir}/${subject}.qa.mni.mz"
qa_mni=${workDir}/${subject}.qa.mni.nii.gz
if [[ ! -s "$qa_mni" ]]; then
        echo "Exporting ${subject}'s QA in MNI ..."
        apptainer exec -B /scratch:/scratch "$dsi" dsi_studio --action=exp \
                --source="${source}" \
                --export=qa --export_to_mni

        mv "${source}.qa.nii.gz" "$qa_mni"
        mv "${source}.human.mz" "$mapping"
fi

echo "done... $(date)"