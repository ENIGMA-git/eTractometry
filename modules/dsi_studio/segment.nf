def bundleGroupGlob(bundles) {
    return bundles.size() > 1 ? "{${bundles.join(',')}}" : bundles[0]
}

def bundleComplete(base, subject, b) {
    return file("${base}/${b}/${subject}.${b}.no_result.txt").exists() ||
        (file("${base}/${b}/${subject}.${b}.tt.gz").exists() && file("${base}/${b}/${subject}.${b}.tt.gz.stat.txt").exists())
}

def requiredSegmentFile(output_dir, subject, bundles) {
    def base = "${output_dir}/subjects/${subject}/tracts"
    def missing = bundles.find { b -> !bundleComplete(base, subject, b) }
    if (!missing) {
        return "${bundles[0]}/${subject}.${bundles[0]}.{tt.gz,no_result.txt}"
    }
    def has_tt = file("${base}/${missing}/${subject}.${missing}.tt.gz").exists()
    return "${missing}/${subject}.${missing}.${has_tt ? '{tt.gz.stat.txt,no_result.txt}' : '{tt.gz,no_result.txt}'}"
}

process SEGMENT_BUNDLES {

    label 'medium'
    label 'dsi_studio'

    tag "${subject}_${cfg.bundles.join('+')}"
    
    storeDir "${params.output_dir}/subjects/${subject}/tracts"

    input:
    tuple val(subject), path(model), path(mapping_mz), val(cfg)
    path atlas

    output:
    tuple val(subject), path("${bundleGroupGlob(cfg.bundles)}/${subject}.*.tt.gz"),          optional: true, emit: tracts
    tuple val(subject), path("${bundleGroupGlob(cfg.bundles)}/${subject}.*.tt.gz.stat.txt"), optional: true, emit: tract_stats
    path "${bundleGroupGlob(cfg.bundles)}/${subject}.*.no_result.txt",                       optional: true
    path "${requiredSegmentFile(params.output_dir, subject, cfg.bundles)}"


    script:
    def threads      = Math.max(1, task.cpus - 1)
    def bundles      = cfg.bundles.join(',')
    def bundles_sh   = cfg.bundles.join(' ')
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
    
    # segment bundles for subject (group key: ${cfg.bundles[0]})
    dsi_studio --action=atk \\
        --thread_count=${threads} \\
        --source="${model}" \\
        --output="./" \\
        --tractography_atlas="${atlas}/human.tt.gz" \\
        --track_id=${bundles} \\
        --template=${cfg.template} \\
        --otsu_threshold=${cfg.otsu_threshold} \\
        --fa_threshold=${cfg.fa_threshold} \\
        --turning_angle=${cfg.turning_angle} \\
        --smoothing=${cfg.smoothing} \\
        --step_size=${cfg.step_size} \\
        --tolerance=${cfg.tolerance} \\
        --track_voxel_ratio=${cfg.track_voxel_ratio} \\
        --tip_iteration=${cfg.tip_iteration} \\
        --check_ending=${cfg.check_ending} \\
        --use_roi=${cfg.use_roi} \\
        --overwrite=0

    # outputs out into storeDir subdirs:
    for b in ${bundles_sh}; do
        mkdir -p "\$b"
        if [ -e "${subject}.\${b}.no_result.txt" ]; then
            mv "${subject}.\${b}.no_result.txt" "\$b/"
        else
            mv "${subject}.\${b}.tt.gz" "${subject}.\${b}.tt.gz.stat.txt" "\$b/"
        fi
    done
    """
}
