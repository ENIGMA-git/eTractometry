def parseMetrics(metrics) {
    return metrics.tokenize(',').collect { it.trim() }.findAll { it }
}

def gqiMapGlob(subject, metrics) {
    def req = parseMetrics(metrics)
    return "maps/${subject}.odf.gqi.fz.${req.size() > 1 ? '{' + req.join(',') + '}' : req[0]}.nii.gz"
}

def requiredGqiMap(output_dir, subject, metrics) {
    def paths = parseMetrics(metrics).collect { m -> "maps/${subject}.odf.gqi.fz.${m}.nii.gz" }
    return paths.find { p -> !file("${output_dir}/subjects/${subject}/${p}").exists() } ?: paths[0]
}

process RECONSTRUCT_GQI {

    label 'medium'
    label 'dsi_studio'

    tag "${subject}"
    
    storeDir "${params.output_dir}/subjects/${subject}"

    input:
    tuple val(subject), val(is_sz), path(bval, stageAs: 'aux.bval'), path(bvec, stageAs: 'aux.bvec'), path(b_table, stageAs: 'aux.b_table.txt'), val(has_b_table), path(dwi), path(mask, stageAs: 'aux.mask'), val(has_mask), val(resample_to)
    val metrics
    path mni_qa_template
    path mni_iso_template

    output:
    tuple val(subject), path("model/${subject}.sz"),                    emit: sz
    tuple val(subject), path("model/${subject}.sz.txt"),                emit: qc_dwi
    tuple val(subject), path("model/${subject}.odf.gqi.fz"),            emit: gqi_model
    tuple val(subject), path("model/${subject}.odf.gqi.fz.txt"),        emit: qc_model
    tuple val(subject), path("model/${subject}.odf.gqi.fz.human.mz"),   emit: mapping_mz
    tuple val(subject), path("maps/${subject}.qa.mni.nii.gz"),          emit: qa_mni
    tuple val(subject), path("maps/${subject}.iso.mni.nii.gz"),         emit: iso_mni
    tuple val(subject), path("model/${subject}.1Warp.nii.gz"),          emit: warp
    tuple val(subject), path("model/${subject}.1InverseWarp.nii.gz"),   emit: inverse_warp
    tuple val(subject), path("${gqiMapGlob(subject, metrics)}"),        emit: metric_maps
    path "${requiredGqiMap(params.output_dir, subject, metrics)}"

    script:
    def sz_name       = "${subject}.sz"
    def threads       = Math.max(1, task.cpus - 1)
    def req_metrics   = parseMetrics(metrics)
    def exp_metrics   = (['qa', 'iso'] + req_metrics).unique().join(',')
    def map_files     = req_metrics.collect { m -> "\"${subject}.odf.gqi.fz.${m}.nii.gz\"" }.join(' ')
    def gradient_args = has_b_table ? "--b_table=\"${b_table}\"" : "--bval=\"${bval}\" --bvec=\"${bvec}\""
    def src_step = is_sz
        ? "[ \"${dwi}\" = \"${sz_name}\" ] || ln -sf \"${dwi}\" \"${sz_name}\""
        : """dsi_studio --action=src \\
        --thread_count=${threads} \\
        --source=\"${dwi}\" \\
        ${gradient_args} \\
        --output=\"${sz_name}\""""
    
    // Brain mask is optional with .sz
    def mask_arg     = has_mask ? "--mask=\"${mask}\"" : ''
    def make_iso_arg = resample_to.toString() == '0' ? '' : "--make_isotropic=${resample_to}"
    """
    export OMP_NUM_THREADS=${task.cpus}
    export HOME="\${PWD}/.home"
    export XDG_DATA_HOME="\${PWD}/.xdg_data"
    export XDG_CACHE_HOME="\${PWD}/.xdg_cache"
    export XDG_CONFIG_HOME="\${PWD}/.xdg_config"
    mkdir -p "\${HOME}" "\${XDG_DATA_HOME}" "\${XDG_CACHE_HOME}" "\${XDG_CONFIG_HOME}"
    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8
    echo "HOME=\${HOME}"
    echo "XDG_DATA_HOME=\${XDG_DATA_HOME}"

    # source: build .sz from NIfTI when needed, else reuse the existing .sz
    ${src_step}

    # QC source
    dsi_studio --action=qc \\
        --thread_count=${threads} \\
        --source="${subject}.sz" \\
        --output="${subject}.sz.txt"

    # Create GQI model and QC
    dsi_studio --action=rec \\
        --thread_count=${threads} \\
        --source="${subject}.sz" \\
        ${mask_arg} \\
        --method=4 --param=1.25 --other_output=all \\
        --check_btable=1 \\
        ${make_iso_arg} \\
        --output="${subject}.odf.gqi.fz"

    dsi_studio --action=qc \\
        --thread_count=${threads} \\
        --source="${subject}.odf.gqi.fz" \\
        --output="${subject}.odf.gqi.fz.txt"

    # Export QA, ISO, and requested diffusion metric maps
    dsi_studio --action=exp \\
        --thread_count=${threads} \\
        --source="${subject}.odf.gqi.fz" \\
        --export=${exp_metrics}
    cp "${subject}.odf.gqi.fz.qa.nii.gz"  "${subject}.qa.nii.gz"
    cp "${subject}.odf.gqi.fz.iso.nii.gz" "${subject}.iso.nii.gz"

    # Register QA + ISO to human MNI templates
    dsi_studio --action=reg \\
        --thread_count=${threads} \\
        --source="${subject}.qa.nii.gz,${subject}.iso.nii.gz" \\
        --to="${mni_qa_template},${mni_iso_template}" \\
        --match_vs=0 --reg_type=1 \\
        --cost_function=corr --resolution=1.0 \\
        --smoothing=0.10 --speed=0.30 \\
        --large_deform=0 --overwrite=1 \\
        --output_mapping="${subject}.odf.gqi.fz.human.mz"

    # Restore .mz subject space to full .fz grid for ATK and full-grid NIfTI warps
    restore_mz_grid.py \\
        --mz "${subject}.odf.gqi.fz.human.mz" \\
        --fz "${subject}.odf.gqi.fz"

    # Warp full-grid QA and ISO to MNI and export 1Warp / 1InverseWarp NIfTIs
    dsi_studio --action=reg \\
        --thread_count=${threads} \\
        --source="${subject}.qa.nii.gz,${subject}.iso.nii.gz" \\
        --mapping="${subject}.odf.gqi.fz.human.mz" \\
        --output_mapping="${subject}.transform.nii.gz"
    mv "${subject}.qa.nii.gz.wp.nii.gz"  "${subject}.qa.mni.nii.gz"
    mv "${subject}.iso.nii.gz.wp.nii.gz" "${subject}.iso.mni.nii.gz"
    mv "${subject}.transform.nii.gz"     "${subject}.1Warp.nii.gz"
    mv "${subject}.transform.inv.nii.gz" "${subject}.1InverseWarp.nii.gz"

    # Outputs out into storeDir subdirs
    mkdir -p model maps
    ${is_sz ? 'cp -L' : 'mv'} "${subject}.sz" model/
    mv "${subject}.sz.txt" \\
        "${subject}.odf.gqi.fz" \\
        "${subject}.odf.gqi.fz.txt" \\
        "${subject}.odf.gqi.fz.human.mz" \\
        "${subject}.1Warp.nii.gz" \\
        "${subject}.1InverseWarp.nii.gz" \\
        model/
    mv "${subject}.qa.mni.nii.gz" "${subject}.iso.mni.nii.gz" ${map_files} maps/
    """
}
