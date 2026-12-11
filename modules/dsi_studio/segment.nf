def requiredSegmentFile(output_dir, subject, bundles) {
    def paths = bundles.collectMany { b -> ["${b}/${subject}.${b}.tt.gz", "${b}/${subject}.${b}.tt.gz.stat.txt"] }
    return paths.find { p -> !file("${output_dir}/subjects/${subject}/tracts/${p}").exists() } ?: paths[0]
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
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}.*.tt.gz"),          emit: tracts
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}.*.tt.gz.stat.txt"), emit: tract_stats
    path "${requiredSegmentFile(params.output_dir, subject, cfg.bundles)}"


    script:
    def bundles      = cfg.bundles.join(',')
    def bundles_sh   = cfg.bundles.join(' ')
    """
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
        --thread_count=${task.cpus - 1} \\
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
        mv "${subject}.\${b}.tt.gz" "${subject}.\${b}.tt.gz.stat.txt" "\$b/"
    done
    """
}
