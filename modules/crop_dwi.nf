process CROP_DWI {
    label 'medium'
    label 'python_tools'

    tag "${meta[0]}"
    storeDir "${params.output_dir}/subjects/${meta[0]}/model"

    input:
    tuple val(meta), path(dwi), path(mask, stageAs: 'mask/*')

    output:
    tuple val(meta),
        path('crop_input/*_crop.nii.gz'),
        path('crop_input/*_mcrop.nii.gz'), emit: cropped
    tuple val(meta[0]), path('crop_input/*_crop_report.json'), emit: report

    script:
    def mask_flag = meta[8] ? '--mask' : '--bval'
    """
    crop_dwi.py --dwi "${dwi}" ${mask_flag} "${mask}" --out-dir crop_input
    """
}
