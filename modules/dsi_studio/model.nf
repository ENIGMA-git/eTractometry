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
    // tuple val(subject), val(is_sz), path(bval), path(bvec), path(b_table), val(has_b_table), path(dwi), path(mask), val(has_mask), val(resample_to)
    tuple val(subject), val(is_sz), path(bval, stageAs: 'aux.bval'), path(bvec, stageAs: 'aux.bvec'), path(b_table, stageAs: 'aux.b_table.txt'), val(has_b_table), path(dwi), path(mask, stageAs: 'aux.mask'), val(has_mask), val(resample_to)
    val metrics

    output:
    tuple val(subject), path("model/${subject}.sz"),                                                      emit: sz
    tuple val(subject), path("model/${subject}.sz.txt"),                                                  emit: qc_dwi
    tuple val(subject), path("model/${subject}.odf.gqi.fz"),                                              emit: gqi_model
    tuple val(subject), path("model/${subject}.odf.gqi.fz.txt"),                                          emit: qc_model
    tuple val(subject), path("model/${subject}.odf.gqi.fz.human.mz"),                                     emit: mapping_mz
    tuple val(subject), path("maps/${subject}.qa.mni.nii.gz"),                                            emit: qa_mni
    tuple val(subject), path("model/${subject}.1Warp.nii.gz"),                                            emit: warp
    tuple val(subject), path("model/${subject}.1InverseWarp.nii.gz"),                                     emit: inverse_warp
    tuple val(subject), path("${gqiMapGlob(subject, metrics)}"),                                          emit: metric_maps
    path "${requiredGqiMap(params.output_dir, subject, metrics)}"

    script:
    def sz_name       = "${subject}.sz"
    def threads       = Math.max(1, task.cpus - 1)
    def req_metrics   = parseMetrics(metrics)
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

    # Make GQI model
    dsi_studio --action=rec \\
        --thread_count=${threads} \\
        --source="${subject}.sz" \\
        ${mask_arg} \\
        --method=4 --param=1.25 --other_output=all \\
        --check_btable=1 \\
        ${make_iso_arg} \\
        --output="${subject}.odf.gqi.fz"

    # QC GQI
    dsi_studio --action=qc \\
        --thread_count=${threads} \\
        --source="${subject}.odf.gqi.fz" \\
        --output="${subject}.odf.gqi.fz.txt"

    # Warp QA to MNI space (for registration QC)
    dsi_studio --action=exp \\
        --thread_count=${threads} \\
        --source="${subject}.odf.gqi.fz" \\
        --export=qa,iso --export_to_mni
    mv "${subject}.odf.gqi.fz.qa.nii.gz" "${subject}.qa.mni.nii.gz"
    mv "${subject}.odf.gqi.fz.iso.nii.gz" "${subject}.iso.mni.nii.gz"

    # Export DSI-Studio's transform as ANTs-style 1Warp / 1InverseWarp NIFTIs.
    dsi_studio --action=reg \\
        --thread_count=${threads} \\
        --to="${subject}.qa.mni.nii.gz,${subject}.iso.mni.nii.gz" \\
        --mapping="${subject}.odf.gqi.fz.human.mz" \\
        --output_mapping="${subject}.transform.nii.gz"
    mv "${subject}.transform.nii.gz"     "${subject}.1Warp.nii.gz"
    mv "${subject}.transform.inv.nii.gz" "${subject}.1InverseWarp.nii.gz"

    for m in ${req_metrics.join(' ')}; do
        dsi_studio --action=exp \\
            --thread_count=${threads} \\
            --source="${subject}.odf.gqi.fz" \\
            --export="\${m}"
    done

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
    mv "${subject}.qa.mni.nii.gz" ${map_files} maps/
    """
}
